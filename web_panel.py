# web_panel.py
# ========================================================================
# Nascence_Huiye Web 控制面板
#
# 背景：原控制面板是 PyQt5 桌面程序（control_panel.py）。本模块提供等价的
# Web 形态：同一套后端 Runtime（panel_runtime.py），通过 HTTP + WebSocket
# 暴露给浏览器。
#
# 设计约束（见实施文档第 5 章）：
#   - 只替换"面板"这一层，核心逻辑一行不改（认知循环、记忆引擎、
#     生物钟、概念层、动作层、QQ 接入均原样复用）。
#   - 关闭浏览器**不应**停止插件服务与认知循环：服务在独立线程的事件循环里跑。
#   - 不引入新的第三方依赖：只用 aiohttp（项目已有），且不依赖 PyQt5。
#
# 启动：python web_panel.py [--host 127.0.0.1] [--port 32123] [--open]
# 端口可在控制面板页面中配置（默认 32123，保存后下次启动生效）。
# ========================================================================

import argparse
import asyncio
import hmac
import ipaddress
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
os.chdir(PROJECT_DIR)

from aiohttp import web, WSMsgType, WSCloseCode

import panel_runtime as panel
from config.constants import BOT_NAME
from utils.event_bus import BUS
from web_page import LOGIN_HTML, PAGE_HTML

logger = logging.getLogger("WebPanel")

# 事件积压上限：订阅方（浏览器）断线时不能让内存无限增长
_MAX_EVENT_QUEUE = 500
_MAX_RECENT_MESSAGES = 50


class EventHub:
    """把 EventBus 的事件转成可推送给浏览器的队列。

    事件可能来自任意线程（插件服务线程、认知循环、面板线程）。
    每个 WebSocket 连接拥有独立的有序发送队列，由单一 writer 协程串行
    写出，避免并发 send_json 导致丢消息；最近消息保留环形缓存，浏览器
    刷新或断线重连后会自动回放，不再只补发日志。
    """

    def __init__(self, connect_bus: bool = True):
        self._subscribers = {}       # ws -> asyncio.Queue
        self._lock = threading.Lock()
        self._loop = None
        self._pending = []           # 尚无事件循环时先缓存的非消息事件
        self._recent_messages = deque(maxlen=_MAX_RECENT_MESSAGES)
        self._message_seq = 0
        self._instance_id = secrets.token_hex(4)
        if connect_bus:
            # 订阅 EventBus：核心侧无需知道 Web 面板存在
            BUS.log_event.connect(
                lambda cat, line, level: self._publish(
                    {"type": "log", "cat": cat, "line": line, "level": level}
                )
            )
            BUS.status.connect(lambda text: self._publish({"type": "status", "text": text}))
            BUS.stage.connect(lambda text, done: self._publish(
                {"type": "stage", "text": text, "done": bool(done)}))
            BUS.message.connect(lambda s, c, src: self._publish(
                {"type": "message", "sender": s, "content": c, "source": src}))
            BUS.task_error.connect(lambda text: self._publish({"type": "error", "text": text}))

    def bind_loop(self, loop):
        """绑定推送用的事件循环（由 Web 服务启动时调用）。"""
        with self._lock:
            self._loop = loop

    @staticmethod
    def _enqueue_nowait(queue, payload: dict):
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            # 浏览器长期卡住时丢弃最旧事件，保证最新消息仍能送达。
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _publish(self, payload: dict):
        with self._lock:
            loop = self._loop
            is_message = payload.get("type") == "message"
            if is_message:
                self._message_seq += 1
                payload = dict(payload)
                payload["id"] = f"{self._instance_id}-{self._message_seq}"
                self._recent_messages.append(payload)
            if loop is None:
                if not is_message:
                    self._pending.append(payload)
                    if len(self._pending) > _MAX_EVENT_QUEUE:
                        del self._pending[:-_MAX_EVENT_QUEUE]
                return
            queues = list(self._subscribers.values())
            for queue in queues:
                try:
                    loop.call_soon_threadsafe(self._enqueue_nowait, queue, payload)
                except RuntimeError:
                    pass

    def subscribe(self, ws):
        """注册连接并把积压事件 + 最近消息按顺序放入它的发送队列。"""
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue(maxsize=_MAX_EVENT_QUEUE)
        with self._lock:
            # 事件循环可能因面板重启/测试切换；以当前连接所在循环为准。
            self._loop = loop
            pending, self._pending = self._pending, []
            recent = list(self._recent_messages)
            self._subscribers[ws] = queue
            for payload in pending:
                self._enqueue_nowait(queue, payload)
            for payload in recent:
                self._enqueue_nowait(queue, payload)
        return queue

    def unsubscribe(self, ws):
        with self._lock:
            self._subscribers.pop(ws, None)

    async def writer(self, ws, queue):
        """单连接串行写出队列；任何发送异常都退出并由 WS 处理器清理。"""
        try:
            while True:
                payload = await queue.get()
                await ws.send_json(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self.unsubscribe(ws)

    def notify(self, payload: dict):
        """向全部浏览器直推一条事件（关停通知等，不经 EventBus）。"""
        with self._lock:
            loop = self._loop
            queues = list(self._subscribers.values())
            if loop is None:
                return
            for queue in queues:
                try:
                    loop.call_soon_threadsafe(self._enqueue_nowait, queue, payload)
                except RuntimeError:
                    pass

    def close_all(self):
        """关停时主动断开所有浏览器连接。

        不做这一步，aiohttp 的 runner.cleanup() 会等 WebSocket 长连接
        自然超时（两个 60s 超时叠加 = 实测 120 秒），而浏览器每 3 秒还在
        自动重连，于是"关闭面板"看起来像死机。这里由面板主动发关闭帧。
        """
        with self._lock:
            subs, self._subscribers = list(self._subscribers), {}
            loop = self._loop
        if loop is None:
            return
        for ws in subs:
            try:
                asyncio.run_coroutine_threadsafe(_close_ws(ws), loop)
            except Exception:
                pass


async def _close_ws(ws):
    try:
        await ws.close(code=WSCloseCode.GOING_AWAY, message=b"panel shutting down")
    except Exception:
        pass


async def _safe_send(ws, payload: dict):
    try:
        await ws.send_json(payload)
    except Exception:
        # 连接已断，交由 WebSocket 处理器清理
        pass


HUB = EventHub()


def _install_graceful_exception_handler(loop):
    """静默 Windows Proactor 的断连竞态噪声。

    浏览器刷新/关闭时连接被强行重置，ProactorEventLoop 会在
    _call_connection_lost 里弹 ConnectionResetError（WinError 10054）。
    这是关连瞬态，不是错误；与 qq_bot.py 的关机过滤同一思路。
    """
    orig_handler = loop.get_exception_handler()

    def _handler(current_loop, context):
        exc = context.get("exception")
        if isinstance(exc, ConnectionResetError):
            return
        if isinstance(exc, AssertionError) and "_attach" in str(context.get("handle", "")):
            return
        if orig_handler:
            orig_handler(current_loop, context)
        else:
            current_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


# ---------- HTTP 处理器 ----------

async def handle_index(request):
    """面板首页（内联 HTML，避免额外静态文件依赖）。"""
    return web.Response(text=PAGE_HTML.replace("{{BOT_NAME}}", BOT_NAME),
                        content_type="text/html", charset="utf-8")


async def handle_healthz(request):
    """容器/守护探活接口：不触发核心初始化，也不受登录口令影响。"""
    return web.json_response({"ok": True, "service": "nhy-panel"})


async def handle_favicon(request):
    """NHY 图标：浏览器标签页与服务图标。"""
    path = PROJECT_DIR / "assets" / "logo.ico"
    if not path.is_file():
        return web.Response(status=404)
    return web.FileResponse(
        path,
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _collect_stats() -> dict:
    """在工作线程里收集统计信息。

    这里的导入（core.memory_engine / core.biorhythm / qq_bot）绝不能放在
    事件循环线程上执行：首次导入是秒级操作，且会与核心初始化线程争抢
    模块导入锁——这正是"启动卡在加载核心"的成因。统一丢进线程池后，
    事件循环始终可以及时响应 HTTP/WebSocket。
    """
    data = {}
    try:
        from core.memory_engine import provide_for_monitor
        from core.virtual_clock import clock
        import datetime as dtmod

        mem, links, words = provide_for_monitor()
        data["memory"] = mem
        data["links"] = links
        data["words"] = words
        data["clock"] = round(clock.now(), 1)

        elapsed = clock.get_real_runtime()
        h = int(elapsed // 3600)
        m = int((elapsed % 3600) // 60)
        s = int(elapsed % 60)
        data["runtime"] = f"{h:02d}:{m:02d}:{s:02d}"

        if clock.qq_mode:
            real_ts = clock.to_real_time(clock.now())
            dt = dtmod.datetime.fromtimestamp(real_ts)
            data["clock_text"] = dt.strftime("%H:%M:%S") + f"  ×{clock.speed:g}"
        else:
            virt_now = clock.now()
            days = int(virt_now // 86400)
            hours = int((virt_now % 86400) // 3600)
            mins = int((virt_now % 3600) // 60)
            data["clock_text"] = f"{days}d {hours:02d}:{mins:02d}  ×{clock.speed:g}"
    except Exception as e:
        data["stats_error"] = str(e)
    # 观测探针：LLM 调用/耗时/token、锁等待、事件循环阻塞、缓存命中
    try:
        from utils.metrics_probe import PROBE
        data["probe"] = PROBE.snapshot()
    except Exception:
        pass
    try:
        from core.biorhythm import BIORHYTHM
        snap = BIORHYTHM.snapshot()
        data["energy"] = snap.get("energy")
        data["state"] = snap.get("state")
        data["circadian"] = snap.get("circadian")
        data["rhythm_nights"] = snap.get("rhythm_nights")
        data["sleep_hours"] = BIORHYTHM.rhythm_hours()
    except Exception as e:
        data["biorhythm_error"] = str(e)
    data["qq_running"] = bool(panel.RUNTIME.qq_thread and panel.RUNTIME.qq_thread.is_alive())
    data["cognitive_running"] = bool(
        panel.RUNTIME.cognitive_thread and panel.RUNTIME.cognitive_thread.is_alive()
    )
    data["core_ready"] = panel.RUNTIME.initialized
    data["init_stage"] = panel.RUNTIME.init_stage
    data["init_elapsed"] = round(panel.RUNTIME.init_elapsed(), 1)
    data["shutting_down"] = panel.RUNTIME.shutdown_requested
    try:
        from core.llm_interface import api_key_status
        data["api_status"] = api_key_status()
    except Exception:
        data["api_status"] = ""
    try:
        import qq_bot
        data["napcat_connected"] = qq_bot._napcat_websocket is not None
        data["qq_identity"] = qq_bot.get_qq_identity()
        data["qq_app"] = qq_bot.app_status()
    except Exception:
        data["napcat_connected"] = False
        data["qq_identity"] = {}
        data["qq_app"] = {}
    try:
        from plugins.registry import active_plugin, get_active_id
        data["active_plugin"] = get_active_id()
        active = active_plugin()
        data["active_plugin_label"] = active.label if active else ""
    except Exception as e:
        data["plugin_error"] = str(e)
    return data


async def handle_stats(request):
    """总览数据（重型导入都在线程池执行，不阻塞事件循环）。"""
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, _collect_stats)
    return web.json_response(data)


def _collect_panel_pages() -> list:
    from plugins import registry

    return registry.panel_pages()


async def handle_panel_pages(request):
    """所有正在运行插件自述的独立页面。"""
    loop = asyncio.get_running_loop()
    try:
        pages = await loop.run_in_executor(None, _collect_panel_pages)
        return web.json_response({"ok": True, "pages": pages})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


def _collect_plugin_page(plugin_id: str, page_id: str, query: dict) -> dict:
    from plugins import registry

    return registry.panel_page_data(plugin_id, page_id, query)


async def handle_plugin_page(request):
    """插件独立页面数据；核心面板不关心页面内容来自哪个插件。"""
    plugin_id = str(request.query.get("plugin") or "").strip()
    page_id = str(request.query.get("page") or "").strip()
    if not plugin_id or not page_id:
        return web.json_response({"ok": False, "error": "缺少 plugin/page 参数"}, status=400)
    query = {key: value for key, value in request.query.items()}
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None, _collect_plugin_page, plugin_id, page_id, query
        )
        if not isinstance(result, dict):
            result = {"ok": False, "error": "页面没有返回数据"}
        result.setdefault("plugin", plugin_id)
        result.setdefault("page", page_id)
        return web.json_response(result, status=200 if result.get("ok") else 400)
    except Exception as e:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(e))}, status=500
        )


async def handle_config_get(request):
    cfg = panel.load_panel_config()
    safe = {k: v for k, v in cfg.items() if "key" not in k and k != "panel_token"}
    safe["_has_panel_token"] = bool(str(cfg.get("panel_token") or "").strip())
    safe["_has_primary_key"] = str(cfg.get("primary_api_key") or "").strip() not in ("", "YOUR_API_KEY_HERE")
    safe["_has_secondary_key"] = str(cfg.get("secondary_api_key") or "").strip() not in ("", "YOUR_API_KEY_HERE")
    safe["_has_embedding_key"] = bool(str(cfg.get("embedding_api_key") or "").strip())
    safe["_has_app_router_key"] = bool(str(cfg.get("app_router_api_key") or "").strip())
    return web.json_response(safe)


# API Key / 文本字段 / 数值字段分别处理：空值不覆盖，数字容错转换。
_CONFIG_STR_KEYS = (
    "primary_base_url", "primary_model",
    "behavior_base_url", "behavior_model",
    "secondary_base_url", "secondary_model",
    "ollama_base_url", "ollama_embed_model",
    "embedding_api_mode",
    "bot_qq", "active_group_id", "napcat_token", "napcat_http_url",
    "app_router_mode", "app_router_base_url", "app_router_model",
    "browser_mode", "browser_dynamic_url", "browser_summary_base_url", "browser_summary_model",
)
_CONFIG_KEY_KEYS = (
    "primary_api_key", "behavior_api_key", "secondary_api_key", "embedding_api_key",
    "app_router_api_key",
    "browser_dynamic_api_key", "browser_summary_api_key",
)
_CONFIG_BOOL_KEYS = (
    "app_router_follow_global_behavior",
    "biorhythm_never_sleep",
    "panel_animations",
)
_CONFIG_FLOAT_KEYS = (
    "biorhythm_wake_seconds", "biorhythm_sleep_seconds",
    "biorhythm_onset_threshold", "biorhythm_wake_threshold",
    "biorhythm_rhythm_weight", "biorhythm_idle_to_sleep",
)
_CONFIG_INT_KEYS = (
    "biorhythm_rhythm_min_nights", "biorhythm_rhythm_full_nights", "panel_port",
    "embedding_dim",
    "app_open_after_unread_rounds", "app_close_conversation_idle_rounds",
    "app_close_idle_rounds", "app_router_timeout", "app_router_max_tokens",
)


async def handle_config_post(request):
    """保存配置。API Key 为空表示"不修改"，避免掩码回写把密钥清掉。"""
    body = await request.json()
    cfg = panel.load_panel_config()

    for key in _CONFIG_STR_KEYS:
        if key in body and body[key] not in (None, ""):
            cfg[key] = str(body[key])
    for key in _CONFIG_KEY_KEYS:
        if body.get(key):
            cfg[key] = str(body[key])
    for key in _CONFIG_BOOL_KEYS:
        if key in body:
            cfg[key] = bool(body[key])
    for key in _CONFIG_FLOAT_KEYS:
        if key in body and body[key] not in (None, ""):
            try:
                cfg[key] = float(body[key])
            except (TypeError, ValueError):
                pass
    for key in _CONFIG_INT_KEYS:
        if key in body and body[key] not in (None, ""):
            try:
                cfg[key] = int(float(body[key]))
            except (TypeError, ValueError):
                pass

    panel.save_panel_config(cfg)
    # 热刷新里包含 qq_bot / memory_engine 等重型导入，必须放线程池：
    # 事件循环线程执行秒级导入会把整个面板卡住（与 /api/stats 同一教训）。
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, panel.apply_config_hot_reload, cfg)
    return web.json_response({"ok": True})


async def handle_qq_start(request):
    try:
        loop = asyncio.get_running_loop()
        # 初始化（启动 Ollama、加载记忆）可能耗时，放线程池避免卡住 HTTP
        await loop.run_in_executor(None, panel.RUNTIME.start_qq)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugins_get(request):
    """插件运行状态与行为模型配置（API Key 不明文返回）。

    首次访问会触发插件模块导入（QQ 运行时含 faiss 等重型依赖），
    必须丢线程池，避免卡住面板事件循环。
    """
    def _collect():
        from plugins import registry
        plugins = registry.list_plugins()
        return {
            "ok": True,
            "active": registry.get_active_id(),
            "plugins": plugins,
            "path": registry.plugin_config_path(),
        }

    try:
        data = await asyncio.get_running_loop().run_in_executor(None, _collect)
        return web.json_response(data)
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugins_post(request):
    """保存插件启用状态与行为模型配置。"""
    try:
        body = await request.json()
        from plugins import registry
        result = await asyncio.get_running_loop().run_in_executor(
            None, registry.update_from_panel, body
        )
        return web.json_response({"ok": True, **result})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugin_start(request):
    """通用插件启动入口（QQ 会复用现有 QQ 服务线程）。"""
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        from plugins.registry import get_plugin, update_from_panel
        plugin = get_plugin(plugin_id)
        if plugin is None:
            return web.json_response({"ok": False, "error": "插件不存在"}, status=404)
        # 从插件页直接点“启动”时顺手启用，避免启动了一个未启用、不会进入软件门控的插件。
        if not plugin.enabled:
            await asyncio.get_running_loop().run_in_executor(
                None, update_from_panel, {"plugin_id": plugin_id, "enabled": True}
            )
            plugin = get_plugin(plugin_id)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: asyncio.run(plugin.start()))
        # 启动成功才记为“自动启动”：下次面板启动时按这个标记恢复运行。
        await loop.run_in_executor(
            None, update_from_panel,
            {"plugin_id": plugin_id, "enabled": True, "autostart": True},
        )
        return web.json_response({"ok": True})
    except NotImplementedError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=501)
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugin_stop(request):
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        from plugins.registry import get_plugin, update_from_panel
        plugin = get_plugin(plugin_id)
        if plugin is None:
            return web.json_response({"ok": False, "error": "插件不存在"}, status=404)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: asyncio.run(plugin.stop()))
        # 插件页只有“启动/停止”一个开关：停止即退出运行与软件门控，
        # 同时清掉自动启动标记，下次面板启动不会再拉起。
        await loop.run_in_executor(
            None, update_from_panel,
            {"plugin_id": plugin_id, "enabled": False, "autostart": False},
        )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugin_panel_save(request):
    """保存插件自述面板的字段；写哪个配置文件由插件自己决定。"""
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        values = body.get("values")
        from plugins import registry
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, registry.save_panel, plugin_id, values if isinstance(values, dict) else {}
        )
        if not result.get("ok", True):
            return web.json_response(
                {"ok": False, "error": result.get("error") or "保存失败"}, status=400
            )
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_plugin_readme(request):
    """读取已安装插件的 README（只允许插件目录内文件）。"""
    try:
        plugin_id = str(request.query.get("id") or "").strip()
        if not plugin_id or "/" in plugin_id or "\\" in plugin_id or ".." in plugin_id:
            return web.json_response({"ok": False, "error": "插件 id 非法"}, status=400)
        from plugins import registry
        from core.plugin_manifest import read_manifest, normalize_manifest

        plugin_dir = PROJECT_DIR / "plugins" / plugin_id
        manifest = normalize_manifest(read_manifest(plugin_dir), fallback_id=plugin_id)
        readme_name = str(manifest.get("readme") or "README.md")
        readme_path = (plugin_dir / readme_name).resolve()
        root = plugin_dir.resolve()
        if root != readme_path and root not in readme_path.parents:
            return web.json_response({"ok": False, "error": "README 路径越界"}, status=400)
        text = ""
        if readme_path.is_file():
            text = readme_path.read_text(encoding="utf-8", errors="replace")[:200000]
        return web.json_response({"ok": True, "id": plugin_id, "readme": text})
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_plugin_panel_action(request):
    """执行插件面板上声明的动作（自测、收起工作桌面等）。"""
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        key = str(body.get("key") or "").strip()
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        from plugins import registry
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, registry.panel_action, plugin_id, key, payload
        )
        if not result.get("ok", True):
            return web.json_response(
                {"ok": False, "error": result.get("error") or "执行失败"}, status=400
            )
        return web.json_response({"ok": True, "detail": result.get("detail") or ""})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


def _forwarded_client_hosts(request):
    """提取反代传入的客户端地址（反代在本机回环时用它区分远程访问）。"""
    hosts = []
    xff = str(request.headers.get("X-Forwarded-For") or "")
    for item in xff.split(","):
        item = item.strip()
        if item:
            hosts.append(item)
    for header in ("X-Real-IP", "CF-Connecting-IP", "True-Client-IP"):
        value = str(request.headers.get(header) or "").strip()
        if value:
            hosts.append(value)
    forwarded = str(request.headers.get("Forwarded") or "")
    for entry in forwarded.split(","):
        for part in entry.split(";"):
            key, _, value = part.partition("=")
            if key.strip().lower() != "for":
                continue
            raw = value.strip().strip('"')
            if raw.startswith("["):
                raw = raw[1:].split("]", 1)[0]
            elif raw.count(":") == 1:
                raw = raw.split(":", 1)[0]
            if raw:
                hosts.append(raw)
    return hosts


def _is_loopback(request) -> bool:
    try:
        peer = request.transport.get_extra_info("peername") if request.transport else None
        host = str((peer or ("", 0))[0])
        if not ipaddress.ip_address(host).is_loopback:
            return False
    except Exception:
        return False
    # 反代可能在本机回环上：Host 或转发头指向外部时都按远程处理。
    host_header = str(request.headers.get("Host") or "").split(",")[0].strip().lower()
    if host_header:
        host_name = host_header
        if host_name.startswith("["):
            host_name = host_name[1:].split("]", 1)[0]
        elif host_name.count(":") == 1:
            host_name = host_name.split(":", 1)[0]
        if host_name != "localhost":
            try:
                if not ipaddress.ip_address(host_name).is_loopback:
                    return False
            except ValueError:
                return False
    for host in _forwarded_client_hosts(request):
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _token_equal(provided: str, expected: str) -> bool:
    return hmac.compare_digest(
        str(provided or "").encode("utf-8"),
        str(expected or "").encode("utf-8"),
    )


_PANEL_SESSION_COOKIE = "nhy_session"
_PANEL_SESSION_TTL = 7 * 24 * 3600
_PANEL_SESSIONS = {}
_PANEL_SESSION_LOCK = threading.Lock()


def _panel_token() -> str:
    try:
        from config.api_config import config
        return str(config.get("panel_token") or "").strip()
    except Exception:
        return ""


def _auth_mode_log() -> str:
    if _panel_token():
        return "已启用 panel_token 登录保护（浏览器访问需先输入管理口令）"
    return "未配置 panel_token（远程只读，安装/更新/重启等管理操作被拒绝）"


def _request_token(request) -> str:
    return str(
        request.headers.get("X-NHY-Token")
        or request.query.get("token")
        or ""
    ).strip()


def _request_is_https(request) -> bool:
    try:
        if request.scheme == "https":
            return True
        proto = str(request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"
    except Exception:
        return False


def _cleanup_sessions(now: float = None) -> None:
    now = time.time() if now is None else now
    with _PANEL_SESSION_LOCK:
        expired = [sid for sid, exp in _PANEL_SESSIONS.items() if exp <= now]
        for sid in expired:
            _PANEL_SESSIONS.pop(sid, None)


def _create_session() -> str:
    now = time.time()
    _cleanup_sessions(now)
    sid = secrets.token_urlsafe(32)
    with _PANEL_SESSION_LOCK:
        _PANEL_SESSIONS[sid] = now + _PANEL_SESSION_TTL
    return sid


def _session_valid(sid: str) -> bool:
    sid = str(sid or "").strip()
    if not sid:
        return False
    now = time.time()
    with _PANEL_SESSION_LOCK:
        expiry = _PANEL_SESSIONS.get(sid)
        if expiry is None:
            return False
        if expiry <= now:
            _PANEL_SESSIONS.pop(sid, None)
            return False
        return True


def _request_authenticated(request, expected: str = None) -> bool:
    expected = _panel_token() if expected is None else str(expected or "").strip()
    if not expected:
        return True
    if _session_valid(request.cookies.get(_PANEL_SESSION_COOKIE, "")):
        return True
    provided = _request_token(request)
    return bool(provided) and _token_equal(provided, expected)


@web.middleware
async def _panel_auth_middleware(request, handler):
    """配置 panel_token 后，所有浏览器/API 访问都必须先登录。

    不再按来源 IP 豁免：反向代理与面板同机时 peer 也是 127.0.0.1，
    豁免回环会让公网访问直接绕过登录。仅 /healthz 等探活/登录接口放行。
    """
    expected = _panel_token()
    if not expected:
        return await handler(request)
    path = request.path
    if path in (
        "/healthz", "/favicon.ico", "/login", "/api/auth/login",
        "/api/auth/status", "/api/auth/logout",
    ):
        return await handler(request)
    if _request_authenticated(request, expected):
        return await handler(request)
    if path in ("/", "/index.html"):
        return web.Response(
            text=LOGIN_HTML.replace("{{BOT_NAME}}", BOT_NAME),
            content_type="text/html",
            charset="utf-8",
            status=200,
        )
    if path.startswith("/api/"):
        return web.json_response(
            {"ok": False, "error": "请先登录", "auth_required": True},
            status=401,
        )
    return web.Response(text="请先登录", status=401)


async def handle_login_page(request):
    expected = _panel_token()
    if not expected or _request_authenticated(request, expected):
        raise web.HTTPFound("/")
    return web.Response(
        text=LOGIN_HTML.replace("{{BOT_NAME}}", BOT_NAME),
        content_type="text/html",
        charset="utf-8",
    )


async def handle_auth_login(request):
    expected = _panel_token()
    if not expected:
        return web.json_response(
            {"ok": False, "error": "面板未配置 panel_token，无法登录"},
            status=400,
        )
    try:
        body = await request.json()
    except Exception:
        body = {}
    if isinstance(body, dict):
        provided = str(body.get("token") or "").strip()
    else:
        provided = ""
    if not provided or not _token_equal(provided, expected):
        await asyncio.sleep(0.4)
        return web.json_response(
            {"ok": False, "error": "管理口令不正确"}, status=401
        )
    sid = _create_session()
    response = web.json_response({"ok": True})
    response.set_cookie(
        _PANEL_SESSION_COOKIE,
        sid,
        max_age=_PANEL_SESSION_TTL,
        httponly=True,
        samesite="Lax",
        path="/",
        secure=_request_is_https(request),
    )
    return response


async def handle_auth_status(request):
    expected = _panel_token()
    local = _is_loopback(request)
    if not expected:
        return web.json_response({
            "ok": True,
            "configured": False,
            "authenticated": True,
            "requires_login": False,
            "local_bypass": local,
        })
    authenticated = _request_authenticated(request, expected)
    return web.json_response({
        "ok": True,
        "configured": True,
        "authenticated": bool(authenticated),
        "requires_login": not authenticated,
        "local_bypass": False,
    })


async def handle_auth_logout(request):
    sid = request.cookies.get(_PANEL_SESSION_COOKIE, "")
    with _PANEL_SESSION_LOCK:
        _PANEL_SESSIONS.pop(sid, None)
    response = web.json_response({"ok": True})
    response.del_cookie(_PANEL_SESSION_COOKIE, path="/")
    return response


def _community_guard(request):
    """安装/更新/导入/重启的写操作保护。

    本机访问默认放行；远程（Docker/反代）必须配置 panel_token，
    否则任何人都能通过面板安装并执行插件代码。
    """
    from config.api_config import config

    try:
        enabled = bool(config.get("community_install_enabled", True))
    except Exception:
        enabled = True
    if not enabled:
        return web.json_response({"ok": False, "error": "插件安装已在配置中关闭"}, status=403)
    expected = str(config.get("panel_token") or "").strip()
    if expected:
        # 已登录的浏览器会话、X-NHY-Token / ?token= 都算通过；
        # 配置口令后本机访问同样需要登录，避免反代回环绕过。
        if not _request_authenticated(request, expected):
            return web.json_response(
                {"ok": False, "error": "需要登录（管理口令不正确或会话已过期）"},
                status=403,
            )
    elif not _is_loopback(request):
        return web.json_response(
            {"ok": False, "error": "远程管理操作需要先配置 panel_token"},
            status=403,
        )
    return None


async def handle_community_plugins(request):
    """返回 GitHub/cached catalog + 本机安装摘要。"""
    try:
        force = str(request.query.get("refresh") or "") in ("1", "true", "yes")
        from core import plugin_market

        loop = asyncio.get_running_loop()
        catalog, installed = await asyncio.wait_for(
            asyncio.gather(
                loop.run_in_executor(None, plugin_market.get_catalog, force),
                loop.run_in_executor(None, plugin_market.installed_summary),
            ),
            timeout=30,
        )
        return web.json_response({
            "ok": True,
            "plugins": catalog.get("plugins") or [],
            "installed": installed,
            "stale": bool(catalog.get("stale")),
            "error": catalog.get("error") or "",
            "fetched_at": catalog.get("fetched_at"),
        })
    except asyncio.TimeoutError:
        from core import plugin_market

        cached = plugin_market.get_catalog(force=False)
        return web.json_response({
            "ok": True,
            "plugins": cached.get("plugins") or [],
            "installed": plugin_market.installed_summary(),
            "stale": True,
            "error": "GitHub 目录刷新超时，当前显示本地缓存",
            "fetched_at": cached.get("fetched_at"),
        })
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_config(request):
    """社区设置：GitHub token/账号/topic/安装开关。"""
    from config.api_config import load_config

    if request.method == "GET":
        cfg = load_config()
        return web.json_response({
            "ok": True,
            "github_token_configured": bool(str(cfg.get("community_github_token") or "").strip()),
            "github_user": str(cfg.get("community_github_user") or ""),
            "topic": str(cfg.get("community_topic") or "nhy-plugin"),
            "install_enabled": bool(cfg.get("community_install_enabled", True)),
            "allow_git": bool(cfg.get("community_allow_git", True)),
        })
    denied = _community_guard(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
        cfg = load_config()
        token = str(body.get("github_token") or "").strip()
        if token:
            cfg["community_github_token"] = token
        if body.get("clear_token"):
            cfg["community_github_token"] = ""
        if "github_user" in body:
            cfg["community_github_user"] = str(body.get("github_user") or "").strip()
        if "topic" in body:
            cfg["community_topic"] = str(body.get("topic") or "nhy-plugin").strip()
        if "install_enabled" in body:
            cfg["community_install_enabled"] = bool(body.get("install_enabled"))
        if "allow_git" in body:
            cfg["community_allow_git"] = bool(body.get("allow_git"))
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, panel.save_panel_config, cfg)
        await loop.run_in_executor(None, panel.apply_config_hot_reload, cfg)
        return web.json_response({"ok": True})
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_readme(request):
    try:
        plugin_id = str(request.query.get("id") or "").strip()
        if not plugin_id:
            return web.json_response({"ok": False, "error": "缺少插件 id"}, status=400)
        from core import plugin_market

        text = await asyncio.get_running_loop().run_in_executor(
            None, plugin_market.read_readme, plugin_id
        )
        return web.json_response({"ok": True, "id": plugin_id, "readme": text})
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_install(request):
    denied = _community_guard(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        if not plugin_id:
            return web.json_response({"ok": False, "error": "缺少插件 id"}, status=400)
        from core import plugin_market

        result = await asyncio.get_running_loop().run_in_executor(
            None, plugin_market.install_plugin, plugin_id, bool(body.get("force"))
        )
        if result.get("ok"):
            from plugins import registry
            await asyncio.get_running_loop().run_in_executor(None, registry.reload)
        return web.json_response(result, status=200 if result.get("ok") else 400)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_update(request):
    denied = _community_guard(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        if not plugin_id:
            return web.json_response({"ok": False, "error": "缺少插件 id"}, status=400)
        from core import plugin_market

        result = await asyncio.get_running_loop().run_in_executor(
            None, plugin_market.update_plugin, plugin_id
        )
        if result.get("ok"):
            from plugins import registry
            await asyncio.get_running_loop().run_in_executor(None, registry.reload)
        return web.json_response(result, status=200 if result.get("ok") else 400)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_uninstall(request):
    denied = _community_guard(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
        plugin_id = str(body.get("id") or "").strip()
        if not plugin_id:
            return web.json_response({"ok": False, "error": "缺少插件 id"}, status=400)
        from core import plugin_market

        result = await asyncio.get_running_loop().run_in_executor(
            None, plugin_market.uninstall, plugin_id, bool(body.get("purge"))
        )
        if result.get("ok"):
            from plugins import registry
            await asyncio.get_running_loop().run_in_executor(None, registry.reload)
        return web.json_response(result, status=200 if result.get("ok") else 400)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_community_import(request):
    """导入本地插件：支持 zip 上传或本机路径。"""
    denied = _community_guard(request)
    if denied is not None:
        return denied
    try:
        from core.plugin_install import install_from_directory, install_from_zip

        content_type = str(request.headers.get("Content-Type") or "")
        path = ""
        upload = None
        if content_type.startswith("multipart/"):
            reader = await request.multipart()
            field = await reader.next()
            while field is not None:
                if field.name == "path":
                    path = (await field.text()).strip()
                elif field.name == "file" and field.filename:
                    suffix = Path(field.filename).suffix or ".zip"
                    upload_dir = PROJECT_DIR / "data" / "test" / "plugin_uploads"
                    upload_dir.mkdir(parents=True, exist_ok=True)
                    upload = upload_dir / f"upload_{int(time.time())}{suffix}"
                    with upload.open("wb") as handle:
                        while True:
                            chunk = await field.read_chunk()
                            if not chunk:
                                break
                            handle.write(chunk)
                field = await reader.next()
        else:
            body = await request.json()
            path = str(body.get("path") or "").strip()

        if upload is not None:
            result = install_from_zip(upload, source="local-upload")
            upload.unlink(missing_ok=True)
        elif path:
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                candidate = PROJECT_DIR / candidate
            if candidate.is_dir():
                result = install_from_directory(candidate, source="local-import")
            elif candidate.is_file():
                result = install_from_zip(candidate, source="local-import")
            else:
                return web.json_response({"ok": False, "error": "路径不存在"}, status=400)
        else:
            return web.json_response({"ok": False, "error": "请上传 zip 或填写路径"}, status=400)
        if result.get("ok"):
            from plugins import registry
            await asyncio.get_running_loop().run_in_executor(None, registry.reload)
        return web.json_response(result, status=200 if result.get("ok") else 400)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_restart(request):
    denied = _community_guard(request)
    if denied is not None:
        return denied
    if request.app.get("embedded"):
        return web.json_response(
            {"ok": False, "error": "终端聊天模式与面板共用一套进程，请退出终端后重新启动"},
            status=400,
        )
    try:
        request.app["restart_event"] = True

        async def _later():
            await asyncio.sleep(0.6)
            request.app["stop_event"].set()

        asyncio.create_task(_later())
        return web.json_response({"ok": True, "detail": "正在重启面板"})
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_update_check(request):
    """扫描 GitHub 最新版本，只读检查。"""
    force = str(request.query.get("force") or "").lower() in ("1", "true", "yes")
    try:
        from core import updater

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None, lambda: updater.check_for_update(force=force)
        )
        return web.json_response(result)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=200
        )


async def handle_update_apply(request):
    """一键下载 GitHub 最新源码、只覆盖代码文件，然后重启面板。"""
    denied = _community_guard(request)
    if denied is not None:
        return denied
    if request.app.get("embedded"):
        return web.json_response(
            {"ok": False, "error": "终端聊天模式与面板共用一套进程，请退出终端后重新启动以更新"},
            status=400,
        )
    try:
        from core import updater

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, updater.apply_update)
        if not result.get("ok"):
            return web.json_response(result, status=400)
        request.app["update_restart_event"] = True
        request.app["restart_event"] = True

        async def _later():
            await asyncio.sleep(0.8)
            request.app["stop_event"].set()

        asyncio.create_task(_later())
        return web.json_response(result)
    except Exception as exc:
        return web.json_response(
            {"ok": False, "error": panel.format_error(str(exc))}, status=500
        )


async def handle_cognitive_start(request):
    """总览页：启动全局认知循环。"""
    try:
        loop = asyncio.get_running_loop()
        state = await loop.run_in_executor(None, panel.RUNTIME.start_cognitive)
        return web.json_response({"ok": True, "state": state or "started"})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_cognitive_stop(request):
    """总览页：停止全局认知循环（插件服务不受影响）。"""
    try:
        loop = asyncio.get_running_loop()
        state = await loop.run_in_executor(None, panel.RUNTIME.stop_cognitive)
        return web.json_response({"ok": True, "state": state or "stopped"})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_qq_stop(request):
    try:
        await asyncio.get_running_loop().run_in_executor(None, panel.RUNTIME.stop_qq)
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_save(request):
    """立即保存全部数据（绕过节流）。"""
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: panel.RUNTIME.save(force=True))
        return web.json_response({"ok": True})
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_maintenance(request):
    """维护动作：伪造思考 / 管理员记忆注入。"""
    body = await request.json()
    kind = body.get("kind")
    text = str(body.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "内容为空"}, status=400)
    loop = asyncio.get_running_loop()
    try:
        if kind == "fake_think":
            reply = await loop.run_in_executor(None, panel.RUNTIME.fake_think, text)
            return web.json_response({"ok": True, "detail": reply})
        if kind == "inject":
            mid = await loop.run_in_executor(None, panel.RUNTIME.inject_memory, text)
            return web.json_response({"ok": True, "detail": f"记忆ID {mid}"})
        return web.json_response({"ok": False, "error": "未知操作"}, status=400)
    except Exception as e:
        return web.json_response({"ok": False, "error": panel.format_error(str(e))}, status=500)


async def handle_shutdown(request):
    """面板"关闭"按钮：优雅停止全部服务并退出。

    只负责置位停止信号；真正的关停顺序（先断 WebSocket → 停服务 →
    落盘 → 清理 HTTP）在主循环里统一执行，避免重入。
    """
    if request.app["stop_event"].is_set():
        return web.json_response({"ok": True, "detail": "已在关闭中"})
    panel.RUNTIME.request_shutdown()
    request.app["stop_event"].set()
    logging.info("收到面板关闭请求，正在停止全部服务…")
    return web.json_response({"ok": True})


async def _replay_log_tail(ws, max_lines: int = 200):
    """连接建立时补发本次会话日志的尾部，避免刷新页面后日志页空白。"""
    try:
        if not panel.SESSION_LOG.exists():
            return
        with panel.SESSION_LOG.open("r", encoding="utf-8-sig", errors="replace") as f:
            lines = f.readlines()[-max_lines:]
        for line in lines:
            line = line.rstrip("\n")
            if line:
                cat, level = panel.classify_log_line(line)
                await ws.send_json({
                    "type": "log", "cat": cat, "line": line, "level": level,
                })
    except Exception:
        logging.exception("日志回填失败")


async def handle_ws(request):
    """事件推送：日志、状态、消息、错误。"""
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    queue = HUB.subscribe(ws)
    await _replay_log_tail(ws)
    writer_task = asyncio.create_task(HUB.writer(ws, queue))
    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        writer_task.cancel()
        try:
            await writer_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        HUB.unsubscribe(ws)
    return ws


# ---------- 启动 ----------

def _build_app():
    app = web.Application(middlewares=[_panel_auth_middleware])
    app.router.add_get("/", handle_index)
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/favicon.ico", handle_favicon)
    app.router.add_get("/login", handle_login_page)
    app.router.add_post("/api/auth/login", handle_auth_login)
    app.router.add_get("/api/auth/status", handle_auth_status)
    app.router.add_post("/api/auth/logout", handle_auth_logout)
    app.router.add_get("/api/stats", handle_stats)
    app.router.add_get("/api/panel/pages", handle_panel_pages)
    app.router.add_get("/api/plugin/page", handle_plugin_page)
    app.router.add_get("/api/config", handle_config_get)
    app.router.add_post("/api/config", handle_config_post)
    app.router.add_post("/api/qq/start", handle_qq_start)
    app.router.add_post("/api/qq/stop", handle_qq_stop)
    app.router.add_get("/api/plugins", handle_plugins_get)
    app.router.add_post("/api/plugins", handle_plugins_post)
    app.router.add_post("/api/plugins/start", handle_plugin_start)
    app.router.add_post("/api/plugins/stop", handle_plugin_stop)
    app.router.add_post("/api/plugins/panel", handle_plugin_panel_save)
    app.router.add_get("/api/plugins/readme", handle_plugin_readme)
    app.router.add_post("/api/plugins/panel/action", handle_plugin_panel_action)
    app.router.add_get("/api/community/plugins", handle_community_plugins)
    app.router.add_get("/api/community/config", handle_community_config)
    app.router.add_post("/api/community/config", handle_community_config)
    app.router.add_get("/api/community/readme", handle_community_readme)
    app.router.add_post("/api/community/install", handle_community_install)
    app.router.add_post("/api/community/update", handle_community_update)
    app.router.add_post("/api/community/uninstall", handle_community_uninstall)
    app.router.add_post("/api/community/import", handle_community_import)
    app.router.add_post("/api/restart", handle_restart)
    app.router.add_get("/api/update/check", handle_update_check)
    app.router.add_post("/api/update/apply", handle_update_apply)
    app.router.add_post("/api/cognitive/start", handle_cognitive_start)
    app.router.add_post("/api/cognitive/stop", handle_cognitive_stop)
    app.router.add_post("/api/save", handle_save)
    app.router.add_post("/api/shutdown", handle_shutdown)
    app.router.add_post("/api/maintenance", handle_maintenance)
    app.router.add_get("/ws", handle_ws)
    return app


def _panel_url(host: str, port: int) -> str:
    """把监听地址转换成浏览器可访问的 URL。"""
    probe_host = host
    if not probe_host or probe_host in ("0.0.0.0", "::", "::0"):
        probe_host = "127.0.0.1"
    return f"http://{probe_host}:{port}"


def _existing_panel_ready(host: str, port: int) -> bool:
    """已有面板进程时，确认它真的在提供 HTTP 服务。"""
    import urllib.request

    url = _panel_url(host, port) + "/healthz"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as response:
            return 200 <= int(getattr(response, "status", 0)) < 500
    except Exception:
        return False


def _auto_refresh_seconds(key: str, default: float = 300.0) -> float:
    try:
        from config.api_config import config
        return max(30.0, float(config.get(key) or default))
    except Exception:
        return default


async def _auto_refresh_loop(stop_event=None):
    """后台持续扫描：插件目录 + 核心更新；失败按指数退避自动重试。"""
    loop = asyncio.get_running_loop()
    now = time.time()
    next_plugin = now + 2.0
    next_update = now + 3.0
    plugin_fail = 0
    update_fail = 0
    while not (stop_event is not None and stop_event.is_set()):
        now = time.time()
        if now >= next_plugin:
            ok = False
            detail = ""
            try:
                from core import plugin_market

                result = await loop.run_in_executor(
                    None, lambda: plugin_market.get_catalog(force=True)
                )
                ok = bool(result.get("plugins")) and not result.get("error") and not result.get("stale")
                detail = str(result.get("error") or "")
            except Exception as exc:
                detail = str(exc)
            if ok:
                if plugin_fail:
                    logger.info("[自动刷新] 插件目录已恢复")
                plugin_fail = 0
                next_plugin = now + _auto_refresh_seconds("community_auto_refresh_seconds")
            else:
                plugin_fail += 1
                if plugin_fail == 1:
                    logger.info("[自动刷新] 插件目录扫描失败，将自动重试：%s", detail[:120])
                delay = min(300.0, 15.0 * (2 ** min(plugin_fail - 1, 4)))
                next_plugin = now + delay
        if now >= next_update:
            ok = False
            detail = ""
            try:
                from core import updater

                result = await loop.run_in_executor(
                    None, lambda: updater.check_for_update(force=True)
                )
                ok = bool(result.get("ok"))
                detail = str(result.get("error") or "")
            except Exception as exc:
                detail = str(exc)
            if ok:
                if update_fail:
                    logger.info("[自动刷新] 版本检查已恢复")
                update_fail = 0
                next_update = now + _auto_refresh_seconds("update_auto_check_seconds")
            else:
                update_fail += 1
                if update_fail == 1:
                    logger.info("[自动刷新] 版本检查失败，将自动重试：%s", detail[:120])
                delay = min(300.0, 15.0 * (2 ** min(update_fail - 1, 4)))
                next_update = now + delay
        wake = min(next_plugin, next_update) - time.time()
        await asyncio.sleep(max(0.5, min(5.0, wake)))


class EmbeddedPanelServer:
    """在终端聊天进程内启动 Web 控制面板（共享同一个 Runtime）。

    终端与面板是一套系统：面板关闭会通知终端退出，终端退出也会关闭面板。
    本类不负责核心初始化，也不在关停时直接 shutdown Runtime——顺序由
    CLI 统一处理（先停输入线程，再停认知循环/落盘/Ollama），避免竞态。
    """

    def __init__(self, host: str, port: int, on_shutdown=None):
        self.host = host
        self.port = int(port)
        self.on_shutdown = on_shutdown
        self.url = _panel_url(host, self.port)
        self.lock = None
        self.loop = None
        self.thread = None
        self.app = None
        self.error = None
        self.ready = threading.Event()
        self.stop_event = threading.Event()

    def start(self, timeout: float = 20.0) -> tuple[bool, str]:
        self.lock = panel.acquire_panel_lock()
        if self.lock is None:
            return False, "already_running"
        self.thread = threading.Thread(
            target=self._run, name="EmbeddedWebPanel", daemon=True
        )
        self.thread.start()
        if not self.ready.wait(timeout):
            self.stop()
            return False, "timeout"
        if self.error is not None:
            message = str(self.error)
            self.stop()
            return False, message
        return True, ""

    def _run(self):
        try:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self._main())
        except Exception as e:
            self.error = e
            self.ready.set()
            logging.getLogger("WebPanel").exception("嵌入式控制面板异常退出")
        finally:
            try:
                if self.loop is not None:
                    self.loop.close()
            except Exception:
                pass

    async def _main(self):
        app = _build_app()
        self.app = app
        app["stop_event"] = self.stop_event
        app["restart_event"] = False
        app["update_restart_event"] = False
        app["panel_lock"] = self.lock
        app["embedded"] = True

        runner = web.AppRunner(app, shutdown_timeout=3)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        HUB.bind_loop(asyncio.get_running_loop())
        logging.getLogger("WebPanel").info(
            "嵌入式控制面板已启动：%s（与终端共享认知循环）", self.url
        )
        logging.getLogger("WebPanel").info("控制面板认证：%s", _auth_mode_log())
        self.ready.set()
        scanner_task = asyncio.create_task(_auto_refresh_loop(self.stop_event))

        while not self.stop_event.is_set():
            await asyncio.sleep(0.3)
        scanner_task.cancel()

        logging.getLogger("WebPanel").info("嵌入式控制面板正在关闭…")
        HUB.notify({"type": "shutdown"})
        try:
            await site.stop()
        except Exception:
            pass
        HUB.close_all()
        await asyncio.sleep(0.2)
        await runner.cleanup()
        if self.on_shutdown is not None:
            try:
                self.on_shutdown()
            except Exception:
                logging.getLogger("WebPanel").exception("通知终端退出失败")
        logging.getLogger("WebPanel").info("嵌入式控制面板已退出")

    def stop(self, timeout: float = 30.0):
        self.stop_event.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=timeout)
        if self.lock is not None:
            try:
                panel.release_panel_lock(self.lock)
            except Exception:
                pass
            self.lock = None


def start_embedded_server(host=None, port=None, on_shutdown=None):
    """按面板配置启动嵌入式 Web 面板；返回 (server, error_text)。"""
    cfg = panel.load_panel_config()
    if host is None:
        host = str(cfg.get("panel_host") or "127.0.0.1")
    if port is None:
        try:
            port = int(cfg.get("panel_port") or 32123)
        except (TypeError, ValueError):
            port = 32123
    server = EmbeddedPanelServer(host, port, on_shutdown=on_shutdown)
    ok, error = server.start()
    return (server if ok else None), error


def run(host=None, port=None, open_browser=False):
    """启动 Web 面板（阻塞）。插件服务在独立线程里运行，不受面板开关影响。"""
    panel.configure_logging()
    # 每 5 秒一次的轮询统计不该刷满日志页：访问日志只保留告警以上
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    cfg = panel.load_panel_config()
    if host is None:
        host = str(cfg.get("panel_host") or "127.0.0.1")
    if port is None:
        try:
            port = int(cfg.get("panel_port") or 32123)
        except (TypeError, ValueError):
            port = 32123

    lock = panel.acquire_panel_lock()
    if lock is None:
        # 已有面板在运行：如果它能正常响应，直接复用并把浏览器指过去，
        # 不再让用户看到“控制面板无法连接/已经在运行”的死路。
        reuse_port = port
        if not _existing_panel_ready(host, port):
            try:
                configured = int(panel.load_panel_config().get("panel_port") or 32123)
            except (TypeError, ValueError):
                configured = 32123
            if configured != port and _existing_panel_ready(host, configured):
                reuse_port = configured
        if _existing_panel_ready(host, reuse_port):
            url = _panel_url(host, reuse_port)
            print(f"控制面板已在运行，已复用现有实例：{url}", file=sys.__stderr__)
            if open_browser:
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
            return 0
        print(
            "检测到控制面板进程仍持有单实例锁，但端口没有响应。"
            "请先关闭卡住的旧面板（或结束对应 Python 进程）后再启动。",
            file=sys.__stderr__,
        )
        return 2

    app = _build_app()
    stop_event = threading.Event()
    # 让 /api/shutdown 处理器能触达同一个停止信号
    app["stop_event"] = stop_event
    app["restart_event"] = False
    app["update_restart_event"] = False
    app["panel_lock"] = lock

    def _on_signal(*_):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass
    if hasattr(signal, "SIGBREAK"):
        # Windows 控制台的 Ctrl+Break / 关闭终端前的 CTRL_BREAK 事件
        try:
            signal.signal(signal.SIGBREAK, _on_signal)
        except (ValueError, OSError):
            pass
    if hasattr(signal, "SIGHUP"):
        try:
            signal.signal(signal.SIGHUP, _on_signal)
        except (ValueError, OSError):
            pass

    def _disable_console_quick_edit():
        """避免控制台进入选择模式后把整个面板进程冻住。"""
        if os.name != "nt":
            return
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_uint()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                # ENABLE_QUICK_EDIT_MODE = 0x0040
                kernel32.SetConsoleMode(handle, mode.value & ~0x0040)
        except Exception:
            pass


    def _init_core():
        try:
            panel.RUNTIME.initialize()
            BUS.status.emit("核心已就绪")
        except Exception as e:
            logging.exception("运行环境初始化失败（面板仍会启动）")
            BUS.task_error.emit(f"核心初始化失败：{panel.format_error(str(e))}")

    async def _main():
        _disable_console_quick_edit()
        _install_graceful_exception_handler(asyncio.get_running_loop())
        # shutdown_timeout 默认 60s：aiohttp 会为尚未关闭的长连接等满超时，
        # 多条叠加后正是实测的 120 秒"关不掉"。真正断开由下面主动 close_all 完成，
        # 这里把兜底超时压到 3 秒，确保任何残余连接都不会再拖住退出。
        runner = web.AppRunner(app, shutdown_timeout=3)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        HUB.bind_loop(asyncio.get_running_loop())
        url = f"http://{host}:{port}"
        logger.info(f"Web 控制面板已启动：{url}")
        logger.info("控制面板认证：%s", _auth_mode_log())
        if open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass

        # 核心初始化放后台线程：面板先可用，不阻塞首屏
        threading.Thread(target=_init_core, name="PanelInit", daemon=True).start()
        scanner_task = asyncio.create_task(_auto_refresh_loop(stop_event))

        while not stop_event.is_set():
            await asyncio.sleep(0.3)
        scanner_task.cancel()

        logging.info("收到退出信号，正在停止服务并保存数据…")
        # 关停顺序很重要：
        #   1) 通知浏览器停止重连（否则它会每 3 秒重连、把清理拖住）
        #   2) 停止监听新连接
        #   3) 主动断开既有 WebSocket
        #   4) 停服务并落盘（可能较慢，放线程池）
        #   5) HTTP runner 清理（此时已无长连接，秒级完成）
        HUB.notify({"type": "shutdown"})
        try:
            await site.stop()
        except Exception:
            pass
        HUB.close_all()
        await asyncio.sleep(0.2)   # 让关闭帧发出
        await asyncio.get_running_loop().run_in_executor(None, panel.RUNTIME.shutdown)
        await runner.cleanup()
        if app.get("restart_event"):
            logging.info("Web 控制面板正在重启…")
            try:
                panel.release_panel_lock(app.get("panel_lock"))
            except Exception:
                pass
            args = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
            # Docker 内当前进程就是容器 PID 1：execv 原地换成新代码，
            # 不能只 Popen + 退出，否则容器会停掉/留下双进程。
            in_container = (
                os.path.exists("/.dockerenv")
                or os.environ.get("CONTAINER") == "docker"
            )
            if in_container:
                logging.info("容器内更新重启：execv 重新加载 web_panel.py")
                os.execv(sys.executable, args)
            kwargs = {
                "cwd": str(PROJECT_DIR),
                "close_fds": True,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = (
                    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen(args, **kwargs)
            # 旧进程必须彻底退出，避免 venv launcher + 新面板留下双进程。
            os._exit(0)
        logging.info("Web 控制面板已退出")

    try:
        asyncio.run(_main())
    except OSError as e:
        if getattr(e, "errno", None) in (48, 98, 10048, 10049) or "in use" in str(e).lower():
            print(f"端口 {port} 已被占用，请换一个端口（--port）或关闭占用程序。",
                  file=sys.__stderr__)
        else:
            print(f"Web 面板启动失败：{e}", file=sys.__stderr__)
        return 1
    except KeyboardInterrupt:
        pass
    finally:
        panel.release_panel_lock(lock)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Nascence Huiye Web 控制面板")
    parser.add_argument("--host", default=None, help="监听地址（默认从配置读取或 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认从配置读取或 32123）")
    parser.add_argument("--open", action="store_true", dest="open_browser",
                        help="启动后自动打开浏览器")
    args = parser.parse_args()
    raise SystemExit(run(args.host, args.port, open_browser=args.open_browser))
