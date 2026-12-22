# panel_runtime.py
# ========================================================================
# 面板共享运行环境（无 GUI 依赖）。
#
# 桌面控制面板（control_panel.py，PyQt5）与 Web 控制面板（web_panel.py）
# 共用这里的 Runtime：负责 Ollama 启停、插件服务线程、伪造思考、管理员消息注入、
# 落盘与关停。此前这些逻辑内嵌在 control_panel.py 里，
# 导致 Web 面板被迫 import PyQt5；抽出后两个面板互不依赖，
# 核心代码（认知循环、记忆引擎、生物钟）仍一行不动。
#
# 约束：本模块不得 import 任何 GUI 库（PyQt5 等）。
# ========================================================================

import asyncio
import json
import logging
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
try:
    import fcntl
except ImportError:
    import msvcrt
    fcntl = None
from datetime import datetime
from pathlib import Path

from config.api_config import DEFAULT_CONFIG
from config.constants import BOT_NAME
from utils.atomic_io import atomic_write_json

PROJECT_DIR = Path(__file__).resolve().parent
RUN_DIR = PROJECT_DIR / "run"
LOG_DIR = RUN_DIR / "logs"
SESSION_LOG = LOG_DIR / f"panel_{datetime.now():%Y%m%d_%H%M%S}.log"
PANEL_LOCK_FILE = RUN_DIR / "control_panel.lock"

LOG_CAT_RUNTIME = "runtime"
LOG_CAT_THINKING = "thinking"
LOG_CAT_PLUGIN = "plugin"
LOG_CAT_OLLAMA = "ollama"
LOG_CAT_CONNECTION = "connection"
# 终端日志写线程：与核心日志解耦，避免控制台阻塞把认知循环一起拖死。
_TERMINAL_LISTENER = None
_OLLAMA_EXTERNAL = False
_OLLAMA_HINT = "ollama复用本地模型，无日志"
_OLLAMA_HINT_SENT = False

_LOG_LINE_RE = re.compile(
    r"\[(DEBUG|INFO|WARNING|ERROR|CRITICAL)\]\s+\[[^\]]*\]\s+([^:]+):\s?(.*)"
)
_LEVEL_ERROR_RE = re.compile(r"(失败|异常|错误|无法|拒绝|traceback|critical|fatal|error)", re.I)
_LEVEL_WARN_RE = re.compile(r"(警告|超时|未找到|跳过|未配置|缺失|warning|warn)", re.I)


def _set_ollama_external(external: bool):
    """记录 Ollama 是否复用外部/既有服务；外部模式只保留一条提示。"""
    global _OLLAMA_EXTERNAL, _OLLAMA_HINT_SENT
    _OLLAMA_EXTERNAL = bool(external)
    if _OLLAMA_EXTERNAL and not _OLLAMA_HINT_SENT:
        _OLLAMA_HINT_SENT = True
        logging.info("[Ollama] %s", _OLLAMA_HINT)


def ollama_external_mode() -> bool:
    return bool(_OLLAMA_EXTERNAL)


def _is_connection_log(name: str, msg: str) -> bool:
    nl = str(name or "").lower()
    text = str(msg or "").lower()
    if nl in ("websockets", "websockets.server", "aiohttp.access", "webpanel"):
        return True
    if "websocket" in nl or "aiohttp" in nl:
        return True
    keywords = (
        "websocket", "ws://", "wss://", "napcat", "qq bot", "qq 服务",
        "微信桥", "已连接", "连接已断开", "连接失败", "连接超时",
        "http://", "https://", "[api]", "api error", "embedding",
        "发送信息", "llm理解", "llm特供记忆", "理解回复", "语言层思考过程",
        "多模态理解", "模型调用", "请求失败", "请求超时", "prompt_tokens",
    )
    return any(k in text for k in keywords)


def _is_plugin_log(name: str, msg: str) -> bool:
    nl = str(name or "").lower()
    text = str(msg or "").strip().lower()
    if nl in ("qqbot", "wechat", "plugins", "bilibili", "browser", "web", "qq_napcat"):
        return True
    if "动作抉择" in text or "软件动作" in text:
        return True
    prefixes = (
        "[qq软件]", "[qq", "[微信", "[插件", "[bilibili", "[浏览器",
        "[动作抉择]", "[富消息]", "[聊天记录]", "[小程序]",
    )
    return any(text.startswith(p) for p in prefixes)


def _is_thinking_log(name: str, msg: str) -> bool:
    if str(name or "") != "Nascence.Processing":
        return False
    text = str(msg or "").strip()
    if any(tag in text for tag in ("【内心】", "【发言】")):
        return True
    prefixes = (
        "[认知循环]", "[反刍抑制]", "[概念层]", "[行为思考]",
        "[记忆检索]", "[扩散]",
    )
    return any(text.startswith(p) for p in prefixes)


def classify_log(name: str, msg: str, levelno: int = logging.INFO) -> str:
    """把一条日志归入运行/思考/插件/Ollama/连接。"""
    text = str(msg or "")
    low = text.lower()
    nl = str(name or "").lower()
    if "ollama" in nl or "[ollama]" in low or "ollama" in low:
        if _OLLAMA_EXTERNAL and _OLLAMA_HINT not in text:
            return LOG_CAT_CONNECTION
        return LOG_CAT_OLLAMA
    if _is_connection_log(name, text):
        return LOG_CAT_CONNECTION
    if _is_plugin_log(name, text):
        return LOG_CAT_PLUGIN
    if _is_thinking_log(name, text):
        return LOG_CAT_THINKING
    return LOG_CAT_RUNTIME


def log_level_name(levelno: int, msg: str = "") -> str:
    text = str(msg or "")
    if levelno >= logging.ERROR or _LEVEL_ERROR_RE.search(text):
        return "error"
    if levelno >= logging.WARNING or _LEVEL_WARN_RE.search(text):
        return "warning"
    return "info"


def classify_log_line(line: str):
    """解析日志文件行，返回 (分类, 等级)；用于 WebSocket 回填。"""
    text = str(line or "")
    match = _LOG_LINE_RE.search(text)
    if match:
        level_name, logger_name, message = match.groups()
        levelno = getattr(logging, level_name, logging.INFO)
    else:
        logger_name, message, levelno = "", text, logging.INFO
    return classify_log(logger_name, message, levelno), log_level_name(levelno, message)


class SignalLogHandler(logging.Handler):
    """把日志转发到事件总线，供面板（桌面或 Web）实时显示。"""

    def emit(self, record):
        try:
            from utils.event_bus import BUS
            message = record.getMessage() if hasattr(record, "getMessage") else str(record.msg)
            cat = classify_log(record.name, message, record.levelno)
            line = self.format(record)
            level = log_level_name(record.levelno, message)
            BUS.log.emit(cat, line)
            BUS.log_event.emit(cat, line, level)
        except Exception:
            pass

# 面板显示上限：只保留最近 N 个文本块，避免长时间运行后控件占用持续膨胀。
# 注意这是"显示"上限，磁盘日志仍由 RotatingFileHandler 独立轮转。
LOG_VIEW_MAX_BLOCKS = 500
CHAT_VIEW_MAX_BLOCKS = 300        # 对话测试页气泡上限
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024
LOG_FILE_BACKUPS = 3


def _check_clock_offset(clock):
    """启动自检：虚拟时钟换算后应与墙钟一致。

    正常启动路径（enable_qq_mode 的 else 分支）会重锚基准，使
    to_real_time(now()) == time.time()。若偏差过大，通常是存档被外部脚本
    以不完整流程写入（未经 enable_qq_mode 重锚），此时相对时间短语会整体失真。
    这里只告警、不修改时钟，避免掩盖问题。
    """
    try:
        drift = abs(clock.to_real_time(clock.now()) - time.time())
    except Exception:
        return
    if drift > 3600:
        logging.warning(
            "虚拟时钟偏移异常：to_real_time(now) 与墙钟相差 %.1f 小时，"
            "相对时间短语可能失真（若为外部脚本写入的存档，重启一次即可重锚）",
            drift / 3600,
        )


class StreamToLogger:
    def __init__(self, logger, level):
        self.logger = logger
        self.level = level
        self.buffer = ""

    def write(self, text):
        self.buffer += str(text)
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            if line:
                # jieba 把构建词典的进度写到 stderr；这不是错误，别刷成 [ERROR]。
                if line.startswith((
                    "Building prefix dict",
                    "Loading model from cache",
                    "Loading model cost",
                    "Prefix dict has been built",
                )):
                    self.logger.info(line)
                else:
                    self.logger.log(self.level, line)
        return len(str(text))

    def flush(self):
        if self.buffer:
            self.logger.log(self.level, self.buffer)
            self.buffer = ""

    def isatty(self):
        return False


def configure_logging():
    """统一日志配置：轮转写盘 + 终端输出 + 事件总线转发。

    桌面面板与 Web 面板都调用它，保证日志页/日志推送的内容一致。

    终端输出走独立线程 + 有界队列：Windows 控制台一旦进入“选择”模式，
    任何 stdout 写入都会阻塞。若日志在认知循环/事件循环线程里直接写终端，
    控制台的选择状态就会把整个运行环境冻住（2026-11-21 实际发生过）。
    现在队列满时直接丢弃终端副本，磁盘日志与事件总线不受影响。
    """
    global _TERMINAL_LISTENER
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(levelname)s] [%(threadName)s] %(name)s: %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    # 重新配置时先停掉旧的终端写线程；只等 1 秒，避免它正卡在控制台写入时
    # 反过来拖住启动/关停（线程本身是 daemon，进程退出时会被回收）。
    if _TERMINAL_LISTENER is not None:
        try:
            _TERMINAL_LISTENER.stop()
        except Exception:
            pass
        _TERMINAL_LISTENER = None

    # 轮转写盘：单文件超过上限自动切分并保留有限份数，避免长时间运行撑满磁盘
    from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

    file_handler = RotatingFileHandler(
        SESSION_LOG, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUPS, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    signal_handler = SignalLogHandler()
    signal_handler.setFormatter(formatter)
    root.addHandler(signal_handler)

    class _DropQueueHandler(QueueHandler):
        """队列满时丢弃终端的副本，绝不阻塞日志调用方。"""

        dropped = 0

        def enqueue(self, record):
            try:
                self.queue.put_nowait(record)
            except queue.Full:
                type(self).dropped += 1

    class _ResilientQueueListener(QueueListener):
        """停止时只等 1 秒：写线程可能正卡在被选中的控制台上。"""

        def stop(self):
            try:
                self.enqueue_sentinel()
            except Exception:
                pass
            thread = getattr(self, "_thread", None)
            if thread is not None:
                thread.join(timeout=1.0)
            self._thread = None

    original_stdout = sys.__stdout__
    terminal_handler = logging.StreamHandler(original_stdout)
    terminal_handler.setFormatter(formatter)
    terminal_queue = queue.Queue(maxsize=2000)
    root.addHandler(_DropQueueHandler(terminal_queue))
    listener = _ResilientQueueListener(terminal_queue, terminal_handler)
    listener.start()
    _TERMINAL_LISTENER = listener

    sys.stdout = StreamToLogger(logging.getLogger("stdout"), logging.INFO)
    sys.stderr = StreamToLogger(logging.getLogger("stderr"), logging.ERROR)


def acquire_panel_lock():
    """单实例锁：同一时间只允许一个面板（桌面或 Web）管理运行环境。

    返回已持有的锁文件对象；已被其他面板占用时返回 None。
    """
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    try:
        lock_file = PANEL_LOCK_FILE.open("w", encoding="utf-8")
    except (OSError, PermissionError):
        return None
    if fcntl:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return None
    else:
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            lock_file.close()
            return None
    try:
        lock_file.write(str(os.getpid()))
        lock_file.flush()
    except OSError:
        pass
    return lock_file


def release_panel_lock(lock_file):
    if lock_file is None:
        return
    try:
        if fcntl:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        else:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
    except (OSError, PermissionError):
        pass
    try:
        lock_file.close()
    except OSError:
        pass


class Runtime:
    def __init__(self):
        self.initialized = False
        self.ollama_process = None
        self._ollama_job = None
        self.qq_thread = None
        self.qq_loop = None
        self.qq_task = None
        # 全局认知循环：与任何插件连接解耦，只跑一个。
        self.cognitive_thread = None
        self.cognitive_loop = None
        self.cognitive_task = None
        # 停止是异步的：一轮 LLM/嵌入调用可能超过 join 超时。
        # 这段时间里点“启动”不能静默丢掉，先登记，等旧线程退出后自动拉起。
        self._cognitive_lock = threading.RLock()
        self._cognitive_stopping = threading.Event()
        self._cognitive_restart_pending = threading.Event()
        self._cognitive_restart_allowed = threading.Event()
        self._lock = threading.Lock()
        self._fake_lock = threading.Lock()
        self._shutdown_done = False
        # 面板模式负责插件生命周期；本地聊天室只初始化核心，不碰插件。
        self.manage_plugins = True

    @staticmethod
    def _attach_kill_on_close_job(process):
        """Windows：把 Ollama 子进程放进 Job Object，宿主进程退出即一起结束。

        避免终端窗口被关闭/进程被强杀后，Ollama 变成孤立后台进程。
        非 Windows 或分配失败时返回 None（不影响正常启停路径）。
        """
        if sys.platform != "win32" or process is None:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_ulonglong),
                    ("WriteOperationCount", ctypes.c_ulonglong),
                    ("OtherOperationCount", ctypes.c_ulonglong),
                    ("ReadTransferCount", ctypes.c_ulonglong),
                    ("WriteTransferCount", ctypes.c_ulonglong),
                    ("OtherTransferCount", ctypes.c_ulonglong),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
            JobObjectExtendedLimitInformation = 9

            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD
            ]
            kernel32.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE, wintypes.HANDLE
            ]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                job, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info),
            ):
                kernel32.CloseHandle(job)
                return None
            handle = wintypes.HANDLE(int(process._handle))
            if not kernel32.AssignProcessToJobObject(job, handle):
                # 父进程本身已在不允许 breakaway 的 Job 里时会失败；
                # 此时不能启用 kill-on-close，否则关闭空 Job 没有意义。
                kernel32.CloseHandle(job)
                return None
            return job
        except Exception:
            try:
                logging.getLogger("Nascence.Runtime").exception(
                    "Ollama Job Object 绑定失败，跳过孤立进程保护"
                )
            except Exception:
                pass
            return None

    def start_ollama(self):
        import requests
        import shutil
        import urllib.parse
        session = requests.Session()
        session.trust_env = False

        cfg = load_panel_config()
        # 优先读取环境变量 OLLAMA_BASE_URL 或配置中的服务地址
        raw_base_url = (
            os.environ.get("OLLAMA_BASE_URL")
            or cfg.get("ollama_base_url")
            or "http://127.0.0.1:11434"
        ).strip().rstrip("/")
        if not raw_base_url.startswith(("http://", "https://")):
            raw_base_url = "http://" + raw_base_url

        api_url = f"{raw_base_url}/api/tags"

        # 同步更新内存中的向量模型服务地址
        try:
            from core import memory_engine as me
            me.OLLAMA_BASE_URL = raw_base_url
        except Exception:
            pass

        parsed = urllib.parse.urlparse(raw_base_url)
        target_host = parsed.hostname or "127.0.0.1"
        target_port = parsed.port or (443 if parsed.scheme == "https" else 11434)
        is_local_host = target_host in ("127.0.0.1", "localhost", "0.0.0.0", "::1")
        is_container = os.path.exists("/.dockerenv") or os.environ.get("CONTAINER") == "docker"

        def api_ready(timeout=1.5):
            try:
                response = session.get(api_url, timeout=timeout)
                return response.status_code == 200
            except Exception:
                return False

        # 优先探测目标 Ollama 服务（无论本地或外部）是否已经就绪
        if api_ready():
            _set_ollama_external(True)
            logging.info("Ollama 服务已就绪（%s），直接复用", raw_base_url)
            return

        # 若目标地址为外部/宿主机（如 host.docker.internal / 局域网 IP），或当前运行在容器环境中：
        # 服务由外部或宿主机托管，容器内部绝不能去启动本地二进制，更不能因缺少二进制文件报错终止！
        if not is_local_host or is_container:
            _set_ollama_external(True)
            logging.info("检测到配置的外部/宿主机 Ollama（%s），等待服务连通...", raw_base_url)
            for _ in range(6):
                time.sleep(1.0)
                if api_ready():
                    logging.info("已成功连接到外部 Ollama 服务（%s）", raw_base_url)
                    return
            logging.warning(
                "未能连接到配置的外部 Ollama 服务（%s）。"
                "若使用宿主机服务，请确保宿主机 Ollama 已启动且允许外部访问（可在宿主机设置 OLLAMA_HOST=0.0.0.0:11434）。"
                "核心将继续启动，待服务就绪后自动重连。",
                raw_base_url,
            )
            return

        # 本地环境：检查目标本地端口是否已被其他程序占用
        def port_in_use():
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.2)
                return sock.connect_ex((target_host, target_port)) == 0

        if port_in_use():
            _set_ollama_external(True)
            logging.info("检测到 %s:%s 端口已有服务，等待 Ollama 完成启动", target_host, target_port)
            for _ in range(30):
                if api_ready():
                    logging.info("已连接到现有 Ollama 服务")
                    return
                time.sleep(0.5)
            logging.warning("本地端口 %s:%s 已被占用，但 Ollama API 响应超时。跳过本地启动。", target_host, target_port)
            return

        # 查找本地可执行程序：环境变量优先 -> 系统 PATH -> 项目内置目录
        candidate_binaries = []
        for env_key in ("OLLAMA_BIN", "OLLAMA_PATH"):
            val = os.environ.get(env_key)
            if val and os.path.isfile(val):
                candidate_binaries.append(Path(val))

        which_ollama = shutil.which("ollama.exe" if sys.platform == "win32" else "ollama")
        if which_ollama and os.path.isfile(which_ollama):
            candidate_binaries.append(Path(which_ollama))

        binary_name = "ollama.exe" if sys.platform == "win32" else "ollama"
        candidate_binaries.append(PROJECT_DIR / "ollama" / "bin" / binary_name)

        binary = None
        for cand in candidate_binaries:
            if cand.is_file():
                binary = cand
                break

        if not binary:
            logging.warning(
                "未找到本地 Ollama 可执行程序（已检索环境变量 OLLAMA_BIN、系统 PATH 与项目目录 ollama/bin），"
                "且目标服务 %s 未就绪。跳过启动本地 Ollama 进程。如需使用外部服务请设置环境变量 OLLAMA_BASE_URL。",
                raw_base_url,
            )
            return

        _set_ollama_external(False)
        logging.info("正在启动本地 Ollama 服务: %s", binary)
        env = os.environ.copy()
        env["OLLAMA_HOME"] = str(PROJECT_DIR / "ollama" / "home")
        env["OLLAMA_MODELS"] = str(PROJECT_DIR / "ollama" / "home" / "models")
        self.ollama_process = subprocess.Popen(
            [str(binary), "serve"],
            cwd=PROJECT_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self._ollama_job = self._attach_kill_on_close_job(self.ollama_process)
        if self._ollama_job:
            logging.info("Ollama 已绑定到 Job Object：宿主退出时自动结束")
        threading.Thread(
            target=self._pipe_process_output,
            args=(self.ollama_process, "Ollama"),
            daemon=True,
        ).start()
        for _ in range(60):
            if self.ollama_process.poll() is not None:
                if api_ready():
                    self.ollama_process = None
                    _set_ollama_external(True)
                    logging.info("检测到其他 Ollama 已接管服务，直接复用")
                    return
                logging.warning("本地 Ollama 进程异常退出，跳过本地进程托管")
                return
            if api_ready():
                logging.info("本地 Ollama 服务启动完成")
                return
            time.sleep(0.5)
        logging.warning("等待本地 Ollama 启动超时，跳过阻塞")

    @staticmethod
    def _pipe_process_output(process, name):
        if process.stdout:
            for line in process.stdout:
                logging.info("[%s] %s", name, line.rstrip("\n"))

    # 初始化阶段进度（供面板显示；值为中文阶段名）
    init_stage = "未开始"
    init_started_at = None
    initialized = False
    # 关停请求标志：面板收到关闭指令后置位，供请求处理器拒绝新操作
    shutdown_requested = False

    def request_shutdown(self):
        """由面板调用：置位关停标志，后续操作请求会被拒绝。"""
        self.shutdown_requested = True

    def _set_stage(self, text: str, done: bool = False):
        self.init_stage = text
        if done:
            self.init_started_at = None
        try:
            from utils.event_bus import BUS
            # 用独立 stage 信号：面板据此更新"正在初始化"提示，
            # 不占用 status（后者用于服务状态与弹窗提醒）
            BUS.stage.emit(text, done)
        except Exception:
            pass

    def init_elapsed(self) -> float:
        """初始化已耗时（秒）；已结束或未开始返回 0。"""
        if self.init_started_at is None:
            return 0.0
        return time.time() - self.init_started_at

    def initialize(self, autostart_plugins: bool = True):
        with self._lock:
            if self.initialized:
                return
            self.manage_plugins = bool(autostart_plugins)
            t_start = time.time()
            state = {"name": None, "t": t_start}

            def stage(text: str, done: bool = False):
                now = time.time()
                # 先结算上一阶段：耗时归它自己，不能记到即将进入的阶段名下。
                # 此前的写法让 "加载概念层（+612.8s）" 看起来像概念层花了 10 分钟，
                # 实际那是"预热模型与加载记忆"的耗时。
                if state["name"]:
                    logging.info("初始化阶段完成：%s，耗时 %.1fs",
                                 state["name"], now - state["t"])
                if done:
                    state["name"] = None
                else:
                    state["name"] = text
                    state["t"] = now
                    logging.info("初始化阶段开始：%s（累计 %.1fs）", text, now - t_start)
                self._set_stage(text, done)

            logging.info("开始初始化 Nascence 运行环境")
            self.init_started_at = time.time()
            stage("加载核心模块")

            # 重型模块的导入全部收敛在初始化线程里完成。
            # 这样面板线程（事件循环）不会在轮询时撞上导入锁而卡住——
            # 曾经的"卡在加载核心"就是两侧同时在事件循环上做秒级导入造成的。
            from core.memory_engine import get_model, memories, _init_metrics_counters
            from core.virtual_clock import clock
            from main import cold_start_batch_injection
            from utils.persistence import load_all_data, load_state, save_all_data, save_state
            from core.llm_interface import load_dialogue_history

            from config.api_config import config as _cfg
            embedding_mode = str(_cfg.get("embedding_api_mode", "ollama") or "ollama").lower()
            router_mode = str(_cfg.get("app_router_mode", "rule") or "rule").lower()
            router_base = str(_cfg.get("app_router_base_url", "") or "").lower()
            needs_local_ollama = (
                embedding_mode != "openai"
                or (
                    router_mode == "local_llm"
                    and any(h in router_base for h in ("127.0.0.1", "localhost", "::1"))
                )
            )
            if needs_local_ollama:
                stage("启动 Ollama")
                self.start_ollama()
            else:
                stage("使用网络模型")
                logging.info("embedding/门控使用网络模型，跳过本地 Ollama 启动")

            # 模型预热与记忆加载互不依赖：并行执行以缩短总时长
            #（Ollama 首次 embedding 调用需要几秒加载模型权重）。
            stage("预热模型与加载记忆")
            warm_error = []

            def _warm():
                try:
                    get_model()
                except Exception as e:
                    warm_error.append(e)

            warm_thread = threading.Thread(target=_warm, name="ModelWarmup", daemon=True)
            warm_thread.start()

            clock.enable_qq_mode()
            clock.set_speed(1)
            _check_clock_offset(clock)
            load_all_data()
            load_state()
            load_dialogue_history()
            _init_metrics_counters()
            # 启动自检：把计数器口径与数据规模写进日志（只读，不改计数）
            try:
                from core.memory_engine import log_metrics_status
                log_metrics_status()
            except Exception:
                logging.exception("计数器自检失败（不影响启动）")
            # 记忆写者与热集规划器：单写者线程 + 独立淘汰规划
            try:
                from core.memory_writer import start_default_workers
                start_default_workers()
            except Exception:
                logging.exception("记忆写者启动失败，退化为直接同步写")
            # 预热失败不能拖住初始化：给足冷加载时间（首次拉取模型另计），
            # 超时后照常放行，后续首次向量化会自行重试。
            warm_thread.join(timeout=120)
            if warm_error:
                logging.warning("语义模型预热失败（不影响面板与服务启动）：%s", warm_error[0])

            stage("加载概念层")
            try:
                from core.concept_store import reload_from_db, stats as concept_stats
                reload_from_db()
                logging.info("概念层已加载：%s", concept_stats())
            except Exception:
                logging.exception("概念层初始化失败，本次运行将不启用概念检索")

            if not memories:
                stage("注入冷启动记忆")
                cold_start_batch_injection()
                save_all_data()
                save_state()
            self.initialized = True
            stage("就绪", done=True)
            logging.info("运行环境初始化完成，记忆数=%d，总耗时 %.1fs",
                         len(memories), time.time() - t_start)
            # 认知循环与插件连接彻底解耦：核心就绪即启动全局唯一循环。
            # 插件服务可以在之后任意启动/停止，只影响“软件”能否收发。
            try:
                self._start_cognitive_thread()
            except Exception:
                logging.exception("全局认知循环启动失败（面板仍可用）")
            # 按上次面板关闭前的启停状态恢复插件服务（用户点过“启动”的才恢复）。
            # 本地聊天室模式不需要这些软件服务，保持终端干净、启动更快。
            if autostart_plugins:
                try:
                    self._start_autostart_plugins()
                except Exception:
                    logging.exception("插件自动启动调度失败（面板仍可用）")

    def _start_autostart_plugins(self):
        """面板启动后，自动拉起上次处于“运行中”的插件。"""
        try:
            from plugins import registry

            cfg = registry.load_config()
            entries = cfg.get("plugins") or {}
            targets = [
                pid for pid in registry.plugin_ids()
                if (entries.get(pid) or {}).get("enabled")
                and (entries.get(pid) or {}).get("autostart")
            ]
        except Exception:
            logging.exception("读取插件自动启动配置失败")
            return
        if not targets:
            return

        def _run():
            import asyncio

            for plugin_id in targets:
                if getattr(self, "shutdown_requested", False):
                    break
                try:
                    from plugins import registry as reg

                    plugin = reg.get_plugin(plugin_id)
                    if plugin is None or not getattr(plugin, "implemented", True):
                        continue
                    if plugin.is_running():
                        continue
                    asyncio.run(plugin.start())
                    logging.info("[插件] 已按上次状态自动启动：%s", plugin_id)
                except Exception:
                    logging.exception("[插件] 自动启动失败：%s", plugin_id)

        threading.Thread(target=_run, name="PluginAutostart", daemon=True).start()

    def _start_cognitive_thread(self):
        """启动全局唯一认知循环（幂等；不依赖 QQ/微信连接）。

        返回 "started" / "running" / "restart_pending"。
        如果旧循环还在停止收尾（join 超时），不能直接忽略启动请求：
        登记一次重启，由 `_restart_when_cognitive_stops` 在旧线程退出后拉起。
        """
        with self._cognitive_lock:
            old = self.cognitive_thread
            if old and old.is_alive():
                if self._cognitive_stopping.is_set():
                    self._cognitive_restart_pending.set()
                    self._cognitive_restart_allowed.set()
                    logging.info("认知循环正在停止，已登记重启（旧线程退出后自动启动）")
                    threading.Thread(
                        target=self._restart_when_cognitive_stops,
                        args=(old,),
                        name="CognitiveRestart",
                        daemon=True,
                    ).start()
                    return "restart_pending"
                return "running"
            self._cognitive_stopping.clear()
            self._cognitive_restart_allowed.clear()
            self.cognitive_thread = threading.Thread(
                target=self._cognitive_main,
                name="CognitiveLoop",
                daemon=True,
            )
            self.cognitive_thread.start()
            # 通知插件动作层：认知循环已恢复，可以重新接收任务。
            self._notify_plugins_cognition(True)
            return "started"

    def _notify_plugins_cognition(self, running: bool, reason: str = "") -> None:
        """把认知循环的启停状态同步给插件。

        插件可以自己实现 on_cognition_start/on_cognition_stop；电脑插件用它在
        停止认知时立刻取消当前动作循环，并拒绝新的电脑任务。
        """
        if not self.manage_plugins:
            # CLI 本地聊天室不碰插件，避免为了一个通知实例化全部插件。
            return
        try:
            from plugins import registry

            for plugin_id in registry.plugin_ids():
                plugin = registry.get_plugin(plugin_id)
                if plugin is None:
                    continue
                hook_name = "on_cognition_start" if running else "on_cognition_stop"
                hook = getattr(plugin, hook_name, None)
                if not callable(hook):
                    continue
                try:
                    if running:
                        hook()
                    else:
                        try:
                            hook(reason)
                        except TypeError:
                            hook()
                except Exception:
                    logging.exception(
                        "[插件] 认知%s通知失败：%s",
                        "启动" if running else "停止", plugin_id,
                    )
        except Exception:
            logging.exception("同步认知循环状态到插件失败")

    def _restart_when_cognitive_stops(self, old):
        """等旧认知线程真正退出后，如果有登记的启动请求就拉起新循环。"""
        old.join()
        with self._cognitive_lock:
            if not self._cognitive_restart_pending.is_set():
                return
            if not self._cognitive_restart_allowed.is_set():
                logging.info("停止请求已覆盖待重启，取消重启")
                return
            self._cognitive_restart_pending.clear()
            self._cognitive_restart_allowed.clear()
            if self.shutdown_requested or self._shutdown_done:
                logging.info("面板正在关闭，取消认知循环重启")
                return
            if self.cognitive_thread is old:
                self.cognitive_thread = None
            logging.info("旧认知循环已退出，执行登记的重新启动")
            # 持有同一把锁启动：与 stop_cognitive 的“置停止标志 + 取线程”
            # 串行化，避免刚决定重启就被 stop 漏掉。
            self._start_cognitive_thread()

    def _cognitive_main(self):
        from core.cognition import cognitive_loop
        try:
            self.cognitive_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.cognitive_loop)
            self.cognitive_task = self.cognitive_loop.create_task(cognitive_loop())
            # 启动窗口内就被要求停止：此时 stop_cognitive 可能还看不到 task，
            # 必须在任务真正跑起来前补一次取消，否则 cognitive_loop 会把
            # request_graceful_stop 的清零掉，停止请求就丢了。
            if self._cognitive_stopping.is_set():
                self.cognitive_task.cancel()
                logging.info("认知循环启动时已收到停止请求，直接取消")
            logging.info("全局认知循环已启动（语言模型 primary）")
            self.cognitive_loop.run_until_complete(self.cognitive_task)
        except asyncio.CancelledError:
            pass
        except Exception:
            logging.exception("全局认知循环异常退出")
        finally:
            loop = self.cognitive_loop
            if loop is not None:
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                except Exception:
                    pass
                try:
                    loop.close()
                except Exception:
                    pass
            self.cognitive_loop = None
            self.cognitive_task = None
            logging.info("全局认知循环已停止")

    def start_cognitive(self):
        """供插件/面板调用：确保核心与全局认知循环已启动。"""
        self.initialize()
        return self._start_cognitive_thread()

    def stop_cognitive(self):
        """停止全局认知循环；插件服务可以继续独立停止。

        返回 "stopped" / "stopping"。一轮 LLM/嵌入调用可能让 join 超时，
        这时只标记停止中，不做强杀；下一次启动会登记为等待重启。
        """
        # 停止优先于尚未执行的“启动”：先撤销待重启请求。
        # 与 _restart_when_cognitive_stops 共用同一把锁，避免“刚决定重启就被 stop 漏掉”。
        with self._cognitive_lock:
            self._cognitive_restart_pending.clear()
            self._cognitive_restart_allowed.clear()
            self._cognitive_stopping.set()
            loop = self.cognitive_loop
            task = self.cognitive_task
            thread = self.cognitive_thread
        try:
            from core.cognition import request_graceful_stop
            request_graceful_stop()
        except Exception:
            pass
        # 先让插件动作层收到停止信号，再取消当前认知任务。
        self._notify_plugins_cognition(False, reason="认知循环停止")
        if loop is not None and task is not None and not task.done():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            if thread.is_alive():
                thread.join(timeout=5.0)
            if not thread.is_alive():
                with self._cognitive_lock:
                    if self.cognitive_thread is thread:
                        self.cognitive_thread = None
                return "stopped"
            logging.info("认知循环仍在收尾（当前一轮未结束），已标记停止中")
            return "stopping"
        return "stopped"

    def start_qq(self):
        self.initialize()
        if self.qq_thread and self.qq_thread.is_alive():
            logging.info("QQ 服务已经在运行")
            return
        self.qq_thread = threading.Thread(target=self._qq_main, name="QQBotService", daemon=True)
        self.qq_thread.start()

    def _qq_main(self):
        from utils.event_bus import BUS
        try:
            import qq_bot

            self.qq_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.qq_loop)
            qq_bot.init_sleep_state()
            self.qq_task = self.qq_loop.create_task(qq_bot.start_server())
            BUS.status.emit("QQ 服务运行中")
            logging.info("QQ Bot 后台服务已启动")
            self.qq_loop.run_until_complete(self.qq_task)
        except asyncio.CancelledError:
            pass
        except Exception:
            logging.exception("QQ Bot 服务异常退出")
        finally:
            if self.qq_loop:
                pending = asyncio.all_tasks(self.qq_loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.qq_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                self.qq_loop.close()
            self.qq_loop = None
            self.qq_task = None
            BUS.status.emit("QQ 服务已停止")
            logging.info("QQ Bot 后台服务已停止")

    def stop_qq(self):
        if not self.qq_loop or not self.qq_task:
            return
        # 优雅停止：置位停止信号 → start_server 先等认知循环完成当前轮，再断开 NapCat
        try:
            import qq_bot

            def _trigger():
                if qq_bot._shutdown_event is None:
                    # 服务尚未初始化停止信号，退化为直接取消
                    if not self.qq_task.done():
                        self.qq_task.cancel()
                else:
                    qq_bot.request_shutdown()

            self.qq_loop.call_soon_threadsafe(_trigger)
        except Exception:
            try:
                self.qq_loop.call_soon_threadsafe(self.qq_task.cancel)
            except Exception:
                pass
        if self.qq_thread:
            # 关停已走优雅路径（等认知循环收尾 + 落盘），给足时间但不再无限等待
            self.qq_thread.join(timeout=30)
            if not self.qq_thread.is_alive():
                self.qq_thread = None

    def set_speed(self, speed):
        self.initialize()
        from core.virtual_clock import clock

        if clock.qq_mode:
            raise RuntimeError("QQ 模式下虚拟时间与真实时间同步，无法修改倍速")
        value = clock.set_speed(speed)
        clock.save_state()
        logging.info("虚拟时间倍速已调整为 %s", value)
        return value

    def fake_think(self, text):
        self.initialize()
        with self._fake_lock:
            from core.cognition import (
                generate_response, inject_keywords, inject_user_input,
                extract_keywords_jieba,
            )
            from utils.message_history import add_message
            from utils.persistence import save_all_data, save_state

            # 内部推演：即使语言层 say=true，也只作为“我想”，不会当作对外发言。
            reply, _, _new_mem_ids, _should_speak = generate_response(text, internal=True)
            reply = str(reply or "（静默）").strip()
            memory_text = f"我想：{reply}"
            add_message(BOT_NAME, memory_text, "伪造思考")
            # 让全局认知循环下一轮能继续围绕这段思考检索/联想。
            try:
                inject_user_input(text)
                keywords = extract_keywords_jieba(text + " " + reply)
                if keywords:
                    inject_keywords(keywords, "fake_think")
            except Exception:
                pass
            save_all_data()
            save_state()
            logging.info("伪造思考完成：输入=%s 想法=%s", text, reply)
            return reply

    def inject_memory(self, content):
        self.initialize()
        content = str(content or "").strip()
        if not content:
            raise ValueError("注入内容为空")
        from core.memory_engine import create_memory
        from core.cognition import (
            inject_keywords, inject_user_input, inject_chat_message,
            extract_keywords_jieba,
        )
        from utils.persistence import save_all_data

        memory_id = create_memory(content)
        try:
            # 先放一次性 pinned 上下文，再写当前输入与关键词信箱并唤醒：
            # 下一轮一定能在提示词里看到这条注入，不依赖关键词检索是否碰巧命中。
            inject_chat_message([content], real_ts=time.time())
            inject_user_input(content)
            keywords = extract_keywords_jieba(content)
            if keywords:
                inject_keywords(keywords, "admin_inject")
        except Exception:
            pass
        save_all_data()
        logging.info("管理员注入记忆成功，ID=%s，内容=%s", memory_id, content)
        return memory_id

    def save(self, force: bool = False):
        if not self.initialized:
            return
        from utils.persistence import save_all_data, save_state

        save_all_data(force=force)
        save_state()
        logging.info("记忆和对话状态已完整保存")

    def _stop_all_plugins(self):
        """面板关停时，把所有处于运行中的插件一起停掉（避免留下工作桌面孤儿进程）。"""
        try:
            import asyncio

            from plugins import registry

            entries = (registry.load_config().get("plugins") or {})
            for plugin_id in registry.plugin_ids():
                plugin = registry.get_plugin(plugin_id)
                if plugin is None or not getattr(plugin, "implemented", True):
                    continue
                entry = entries.get(plugin_id) or {}
                try:
                    if not entry.get("autostart") and not plugin.is_running():
                        continue
                    asyncio.run(plugin.stop())
                    logging.info("[插件] 已随面板停止：%s", plugin_id)
                except Exception:
                    logging.exception("[插件] 停止失败：%s", plugin_id)
        except Exception:
            logging.exception("停止插件时出错")

    def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        logging.info("控制面板正在停止全部服务")
        if self.manage_plugins:
            self._stop_all_plugins()
        self.stop_cognitive()
        self.stop_qq()
        try:
            # 关停是最后一次落盘机会，绕过节流确保写入
            self.save(force=True)
        except Exception:
            logging.exception("退出保存失败")
        # 对话历史缓冲一并落盘（与桌面面板的关停流程保持一致）
        try:
            from utils.message_history import flush_to_file
            flush_to_file()
        except Exception:
            logging.exception("对话历史落盘失败")
        if self.ollama_process and self.ollama_process.poll() is None:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.ollama_process.pid)],
                                   capture_output=True, timeout=5)
                else:
                    os.killpg(os.getpgid(self.ollama_process.pid), signal.SIGTERM)
                self.ollama_process.wait(timeout=8)
            except Exception:
                try:
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.ollama_process.pid)],
                                       capture_output=True, timeout=5)
                    else:
                        os.killpg(os.getpgid(self.ollama_process.pid), signal.SIGKILL)
                except Exception:
                    pass
        if self._ollama_job is not None:
            try:
                import ctypes
                from ctypes import wintypes
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(self._ollama_job)
            except Exception:
                pass
            self._ollama_job = None
        # 停止 multiprocessing 写者/子进程；否则面板重启后旧子进程会变成孤儿。
        try:
            import multiprocessing

            for child in multiprocessing.active_children():
                try:
                    child.terminate()
                    child.join(timeout=2)
                except Exception:
                    pass
        except Exception:
            pass
        logging.info("全部服务已停止")


RUNTIME = Runtime()


# ---------- 配置文件读写（供两个面板共用） ----------

def load_panel_config():
    """读取配置并自动应用环境变量覆盖（容器支持）与缺省值补齐。"""
    from config.api_config import load_config
    return load_config()


def save_panel_config(cfg):
    path = PROJECT_DIR / "config" / "api_config.json"
    # 原子写：运行中的 QQ 服务会热重载读取同一个文件，直接 open('w') 可能被读到半截
    if not atomic_write_json(str(path), cfg):
        raise OSError(f"配置写入失败: {path}")


def reload_biorhythm_params():
    """把最新配置里的生物钟参数热加载进动力学模块。"""
    try:
        from core import biorhythm as _bio
        _bio._load_params()
        # “永不会困”开关的生效/恢复也在这里处理。
        _bio.BIORHYTHM.apply_config()
    except Exception:
        logging.exception("生物钟参数热加载失败")


def apply_config_hot_reload(cfg: dict):
    """保存配置后的热刷新（应在工作线程执行，含重型模块导入）。

    覆盖运行期依赖：
      - config.api_config 全局字典（所有动态读取方）
      - QQ 侧模块级缓存（BOT_QQ / 群号 / Token）
      - API 客户端与模型名（llm_interface.reload_clients）
      - Ollama 地址与嵌入模型（memory_engine 模块级常量）
      - 生物钟动力学参数
    """
    from config.api_config import reload_config
    reload_config()
    try:
        import qq_bot
        qq_bot.BOT_QQ = qq_bot.get_bot_qq()
        qq_bot.ACTIVE_GROUP_ID = qq_bot.get_active_group_id()
        qq_bot.HTTP_ACCESS_TOKEN = qq_bot.get_napcat_token()
        qq_bot.WS_ACCESS_TOKEN = qq_bot.get_napcat_token()
        qq_bot.HTTP_API_BASE = qq_bot.get_napcat_http_url()
    except Exception:
        pass
    try:
        from core.llm_interface import reload_clients
        reload_clients()
    except Exception:
        logging.exception("API 客户端热重载失败（保存的配置仍会在下次启动生效）")
    try:
        from plugins import registry as plugin_registry
        plugin_registry.reload()
    except Exception:
        logging.exception("插件配置热重载失败（保存的配置仍会在下次启动生效）")
    try:
        from core.short_term import SHORT_TERM
        SHORT_TERM.reset_limit()
    except Exception:
        logging.exception("短期记忆窗口热更新失败")
    try:
        # 门控模型/跟随开关可能刚改过；清掉旧的失败锁定，让新配置立即生效。
        from core.app_router import APP_ROUTER
        APP_ROUTER.reset()
    except Exception:
        pass
    try:
        from core import memory_engine as me
        old_mode = getattr(me, "EMBEDDING_API_MODE", "")
        old_model = getattr(me, "OLLAMA_EMBED_MODEL", "")
        new_mode = str(cfg.get("embedding_api_mode", old_mode) or "ollama").strip().lower()
        new_model = str(cfg.get("ollama_embed_model", old_model) or "").strip()
        me.OLLAMA_BASE_URL = cfg.get("ollama_base_url", me.OLLAMA_BASE_URL)
        me.OLLAMA_EMBED_MODEL = new_model
        me.EMBEDDING_API_MODE = new_mode
        me.EMBEDDING_API_KEY = str(cfg.get("embedding_api_key") or "").strip()
        try:
            new_dim = max(1, int(cfg.get("embedding_dim", me.EMBED_DIM)))
        except (TypeError, ValueError):
            new_dim = me.EMBED_DIM
        if new_dim != me.EMBED_DIM:
            logging.warning(
                "embedding_dim=%s 需要重启并重建向量索引；当前运行仍使用 %s",
                new_dim, me.EMBED_DIM,
            )
        if (old_mode and new_mode != old_mode) or (old_model and new_model != old_model):
            logging.warning(
                "embedding 模式/模型已变更（%s/%s → %s/%s）；"
                "已有记忆向量不会自动重算，请重建向量索引后再检索",
                old_mode, old_model, new_mode, new_model,
            )
    except Exception:
        pass
    reload_biorhythm_params()
    logging.info("配置已保存并热刷新（API 客户端已重建）")


def format_error(details):
    """从 traceback 文本里提取最后一行作为简短错误信息。"""
    if not details:
        return "未知错误"
    last = details.strip().split("\n")[-1]
    return last if last else "未知错误"
