# core/cli_chat.py
# ========================================================================
# 本地聊天室（终端）。
#
# 目标：
#   - 终端只出现“你: …”和“辉夜: …”，不打印运行日志；
#   - 辉夜的全局认知循环在后台持续运行，随时可以主动发消息；
#   - 用户输入走与 QQ 相同的理解/记忆/概念管线，后台循环负责生成回复。
#
# 实现要点：
#   1. 复用 panel_runtime.Runtime 初始化 Ollama、记忆、概念层与全局
#      唯一认知循环（不自动启动任何插件，保持本地聊天干净）。
#   2. 向 core.cognition 注册本地行为通道；没有打开软件时，
#      认知循环的发言落在终端。
#   3. prompt_toolkit 负责行编辑与“消息从提示符上方滚出”；
#      未安装或非交互环境退回普通 input()，此时异步消息在提交后补齐。
#   4. 所有 print/第三方输出重定向到 run/logs/cli_console.log，
#      聊天内容单独写真实终端，保证终端只有对话。
# ========================================================================

from __future__ import annotations

import io
import logging
import os
import queue
import shutil
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.constants import BOT_NAME

PROJECT_DIR = Path(__file__).resolve().parent.parent
RUN_DIR = PROJECT_DIR / "run"
LOG_DIR = RUN_DIR / "logs"
CHAT_LOG = LOG_DIR / "cli.log"
CONSOLE_LOG = LOG_DIR / "cli_console.log"

USER_PROMPT = "你: "


def _prepare_console():
    """Windows 控制台切到 UTF-8，避免直接 `python main.py` 时中文乱码。

    start.bat 已经 chcp 65001；这里兜住直接运行、且没有设置 UTF-8 的情况。
    """
    if sys.platform != "win32":
        return
    try:
        if sys.__stdout__ is not None and sys.__stdout__.isatty():
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    for stream in (sys.stdin, sys.__stdout__, sys.__stderr__):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _setup_logging() -> None:
    """日志只写文件；终端留给聊天。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(levelname)s] [%(threadName)s] %(name)s: %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    handler = RotatingFileHandler(
        CHAT_LOG, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)
    # 嵌入式 Web 面板通过事件总线实时显示日志（仍然只写文件，不打印到终端）。
    try:
        from panel_runtime import SignalLogHandler
        signal_handler = SignalLogHandler()
        signal_handler.setFormatter(formatter)
        root.addHandler(signal_handler)
    except Exception:
        pass


class _OutputRouter(io.TextIOBase):
    """把 sys.stdout / sys.stderr 的杂项输出全部写进日志文件。"""

    def __init__(self, path: Path):
        self._file = open(path, "a", encoding="utf-8", buffering=1)
        self._lock = threading.RLock()

    @property
    def encoding(self):
        return "utf-8"

    @property
    def errors(self):
        return "replace"

    def write(self, text):
        text = str(text)
        with self._lock:
            try:
                self._file.write(text)
            except Exception:
                pass
        return len(text)

    def flush(self):
        with self._lock:
            try:
                self._file.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        return self._file.fileno()

    def close(self):
        with self._lock:
            try:
                self._file.close()
            except Exception:
                pass
        super().close()


class ChatConsole:
    """聊天室的输入/输出层。"""

    def __init__(self):
        self._real_out = sys.__stdout__ or sys.stdout
        self._real_err = sys.__stderr__ or sys.stderr
        self._is_tty = bool(getattr(self._real_out, "isatty", lambda: False)())
        try:
            self._interactive_input = bool(sys.stdin and sys.stdin.isatty())
        except Exception:
            self._interactive_input = False
        self._lock = threading.RLock()
        self._reading = False
        self._deferred = []
        self._mode = "plain"
        self._session = None
        self._proxy = None
        self._router = None
        self._closed = False
        self._stop_event = threading.Event()

    # ---------- 初始化 ----------
    def setup(self):
        # prompt_toolkit 必须在 sys.stdout 被替换前创建，
        # 否则它会认为当前输出不是终端（从而拿不到真实输出）。
        self._init_prompt_toolkit()
        try:
            self._router = _OutputRouter(CONSOLE_LOG)
            sys.stdout = self._router
            sys.stderr = self._router
        except Exception:
            self._router = None

    def _init_prompt_toolkit(self):
        """有真实终端时优先用 prompt_toolkit：异步消息可出现在输入行上方。"""
        if not self._is_tty:
            return
        try:
            if not (sys.stdin and sys.stdin.isatty()):
                return
        except Exception:
            return
        try:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.application.current import get_app_session
            from prompt_toolkit.history import InMemoryHistory
            from prompt_toolkit.patch_stdout import StdoutProxy

            # 先让 AppSession 用真实 stdout 创建 Output，再交给提示会话，
            # 这样聊天输出与提示符重绘落在同一个终端上。
            real_output = get_app_session().output
            self._session = PromptSession(
                output=real_output,
                history=InMemoryHistory(),
                enable_history_search=False,
                complete_while_typing=False,
            )
            self._proxy = StdoutProxy(raw=True)
            self._mode = "prompt_toolkit"
        except Exception:
            logging.getLogger(__name__).exception(
                "prompt_toolkit 初始化失败，退回普通输入模式"
            )
            self._session = None
            self._proxy = None
            self._mode = "plain"

    # ---------- 输出 ----------
    def _write_console(self, text: str):
        if not text or self._closed:
            return
        try:
            self._real_out.write(text)
            self._real_out.flush()
        except Exception:
            pass

    def write_console_direct(self, text: str):
        """不经过聊天队列、直接写终端（启动状态/致命错误用）。"""
        self._write_console(text)

    def bot_message(self, text: str):
        text = str(text or "").strip()
        if not text:
            return
        lines = text.splitlines() or [""]
        payload = f"{BOT_NAME}: {lines[0]}\n"
        for line in lines[1:]:
            payload += f"{' ' * (len(BOT_NAME) + 2)}{line}\n"
        with self._lock:
            if self._proxy is not None:
                try:
                    self._proxy.write(payload)
                    self._proxy.flush()
                    return
                except Exception:
                    logging.getLogger(__name__).exception("聊天输出失败")
            if self._reading and self._interactive_input:
                self._deferred.append(payload)
            else:
                self._write_console(payload)

    # ---------- 输入 ----------
    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def supports_async_stop(self) -> bool:
        """输入层能否被其它线程立即打断（prompt_toolkit 可以，input() 不行）。"""
        return self._mode == "prompt_toolkit" and self._session is not None

    def request_stop(self):
        """控制面板关闭时调用：让终端聊天尽快退出。"""
        self._stop_event.set()
        session = self._session
        if session is None:
            return
        try:
            app = session.app
            loop = getattr(app, "loop", None)
            if loop is not None:
                loop.call_soon_threadsafe(lambda: app.exit(exception=EOFError))
            else:
                app.exit(exception=EOFError)
        except Exception:
            logging.getLogger(__name__).exception("停止终端输入失败")

    def read_line(self):
        if self._stop_event.is_set():
            return None
        with self._lock:
            self._reading = True
        try:
            if self._mode == "prompt_toolkit":
                try:
                    line = self._session.prompt(USER_PROMPT)
                    return None if self._stop_event.is_set() else line
                except (EOFError, KeyboardInterrupt):
                    return None
                except Exception:
                    # 某些终端（老式控制台/被重定向）不支持 prompt_toolkit；
                    # 退回普通 input，不中断聊天。
                    logging.getLogger(__name__).exception(
                        "prompt_toolkit 输入失败，切换到普通输入模式"
                    )
                    self._mode = "plain"
            self._write_console(USER_PROMPT)
            try:
                line = input()
                return None if self._stop_event.is_set() else line
            except (EOFError, KeyboardInterrupt):
                return None
        finally:
            with self._lock:
                self._reading = False
                pending = self._deferred
                self._deferred = []
            for payload in pending:
                self._write_console(payload)

    # ---------- 关闭 ----------
    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._proxy is not None:
            try:
                self._proxy.close()
            except Exception:
                pass
            self._proxy = None
        try:
            sys.stdout = self._real_out
            sys.stderr = self._real_err
        except Exception:
            pass
        if self._router is not None:
            try:
                self._router.close()
            except Exception:
                pass
            self._router = None


def _shutdown_runtime(runtime) -> None:
    """关停本地运行时（Ollama 由 Runtime 统一关闭，不留下孤立进程）。"""
    if runtime is None:
        return
    runtime.shutdown()


class _StatusLine:
    """初始化期间的一行状态；就绪后擦除，终端只留下聊天内容。"""

    def __init__(self, console: ChatConsole):
        self._console = console
        self._last_len = 0
        self._enabled = console._is_tty

    def update(self, text: str):
        if not self._enabled:
            return
        try:
            width = max(20, shutil.get_terminal_size((80, 24)).columns - 1)
        except Exception:
            width = 79
        text = str(text or "").replace("\r", " ").replace("\n", " ")
        if len(text) > width:
            text = text[:width - 1] + "…"
        pad = max(0, self._last_len - len(text))
        self._console.write_console_direct("\r" + text + (" " * pad))
        self._last_len = len(text)

    def clear(self):
        if not self._enabled or not self._last_len:
            return
        self._console.write_console_direct("\r" + (" " * self._last_len) + "\r")
        self._last_len = 0


class LocalChatChannel:
    """给全局认知循环用的本地行为通道。

    只需要实现认知层实际调用的接口；它不是插件，不会出现在插件列表里。
    """

    plugin_id = "cli_chat"
    source = "CLI"
    local_chat = True
    label = "本地聊天"

    def __init__(self, console: ChatConsole):
        self.console = console

    def llm_profile(self):
        return None

    def action_llm_profile(self):
        return None

    def action_include_reasoning(self) -> bool:
        return False

    def resolve_target(self, fallback=None):
        return "local"

    def outbound_options(self, target):
        return {}

    async def send_text(self, target, text, **kwargs) -> bool:
        self.console.bot_message(text)
        return True

    async def send_media(self, target, path, as_sticker: bool = False) -> bool:
        return False

    def emit_outbound(self, text, kind: str = "text"):
        # 聊天内容已直接写到终端；不再广播，避免其它订阅方重复显示。
        return None


def _ingest_worker(work_queue: "queue.Queue", stop_event: threading.Event):
    """串行处理用户输入：保持消息顺序，且不阻塞终端继续输入。"""
    while not stop_event.is_set():
        text = work_queue.get()
        if text is None:
            break
        try:
            from core.chat_pipeline import ingest_user_message
            ingest_user_message(text, speaker="你", source="CLI")
        except Exception:
            logging.getLogger(__name__).exception("[CLI] 输入处理失败: %s", text[:80])


def run() -> int:
    """启动本地聊天室，返回进程退出码。"""
    _prepare_console()
    _setup_logging()
    console = ChatConsole()
    console.setup()
    status = _StatusLine(console)
    status.update(f"{BOT_NAME}正在准备…")

    runtime = None
    panel_server = None
    # 主线程已经在正常关停时，面板停止回调不要再触发“强制退出”线程，
    # 否则 os._exit 会抢在 stop_default_workers 之前结束进程，留下写者孤儿。
    stopping = threading.Event()
    channel = LocalChatChannel(console)
    try:
        from panel_runtime import RUNTIME
        from utils.event_bus import BUS
        from web_panel import start_embedded_server

        runtime = RUNTIME

        def _on_stage(text, done=False):
            if not done:
                status.update(f"{BOT_NAME}正在{text}…")

        def _on_panel_shutdown():
            """面板点了关闭：终端也要一起退出（一套系统）。"""
            if stopping.is_set():
                return
            console.request_stop()
            if not console.supports_async_stop():
                # 普通 input() 无法从其它线程打断；面板关停后兜底结束进程。
                def _force_exit():
                    time.sleep(1.0)
                    if stopping.is_set():
                        return
                    try:
                        _shutdown_runtime(runtime)
                    except Exception:
                        pass
                    try:
                        from core.memory_writer import stop_default_workers
                        stop_default_workers()
                    except Exception:
                        pass
                    try:
                        console.close()
                    except Exception:
                        pass
                    os._exit(0)

                threading.Thread(target=_force_exit, name="CLIForceExit", daemon=True).start()

        # 先把面板建起来（与终端共用同一个 Runtime/认知循环），再初始化核心。
        # 若已有面板在运行，说明系统已存在；终端不再另起一套。
        panel_server, panel_error = start_embedded_server(on_shutdown=_on_panel_shutdown)
        if panel_server is None:
            status.clear()
            if panel_error == "already_running":
                console.write_console_direct(
                    "控制面板已在运行（终端与面板共用一套系统）。"
                    "请直接使用现有面板，或先关闭它再启动终端聊天。\n"
                )
            else:
                console.write_console_direct(f"控制面板启动失败：{panel_error}\n")
            console.close()
            return 2
        status.update(f"{BOT_NAME}正在准备… 控制面板：{panel_server.url}")

        try:
            BUS.stage.connect(_on_stage)
        except Exception:
            pass

        # 先注册本地通道，再初始化：Runtime 初始化末尾就会启动认知循环，
        # 这样循环的第一轮也不会在“没有通道”的空窗里跑到别处去。
        from core.cognition import set_local_channel
        set_local_channel(channel)

        # 终端与内嵌面板共用一套 Runtime：按控制面板保存的插件开关恢复运行，
        # 这样在面板里启动/停止插件的状态不会因下次启动终端而丢失。
        runtime.initialize()
        runtime.start_cognitive()

        try:
            BUS.stage.disconnect(_on_stage)
        except Exception:
            pass
    except KeyboardInterrupt:
        status.clear()
        stopping.set()
        try:
            if panel_server is not None:
                panel_server.stop()
        except Exception:
            pass
        try:
            _shutdown_runtime(runtime)
        except Exception:
            pass
        console.close()
        return 130
    except Exception as e:
        logging.getLogger(__name__).exception("本地聊天启动失败")
        status.clear()
        console.write_console_direct(f"启动失败：{e}（详情见 run/logs/cli.log）\n")
        stopping.set()
        try:
            if panel_server is not None:
                panel_server.stop()
        except Exception:
            pass
        try:
            _shutdown_runtime(runtime)
        except Exception:
            pass
        console.close()
        return 1

    status.clear()

    work_queue: "queue.Queue" = queue.Queue()
    stop_event = threading.Event()
    worker = threading.Thread(
        target=_ingest_worker,
        args=(work_queue, stop_event),
        name="CLIIngest",
        daemon=True,
    )
    worker.start()

    try:
        while not stop_event.is_set():
            line = console.read_line()
            if line is None:
                break
            text = str(line).strip()
            if not text:
                continue
            if text.lower() in ("exit", "quit", "/exit", "/quit"):
                break
            work_queue.put(text)
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        stop_event.set()
        work_queue.put(None)
        worker.join(timeout=10.0)

        # 先注销本地通道，再停循环，避免关停过程里再往终端写消息。
        try:
            from core.cognition import set_local_channel
            set_local_channel(None)
        except Exception:
            pass

        status.update("正在保存…")
        try:
            if panel_server is not None:
                panel_server.stop()
        except Exception:
            logging.getLogger(__name__).exception("关闭嵌入式控制面板失败")
        try:
            _shutdown_runtime(runtime)
        except Exception:
            logging.getLogger(__name__).exception("关停保存失败")
        try:
            from core.memory_writer import stop_default_workers
            stop_default_workers()
        except Exception:
            pass
        status.clear()
        console.close()
    return 0


__all__ = ["run", "ChatConsole", "LocalChatChannel"]
