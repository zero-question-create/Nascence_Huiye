# core/apps.py
# ========================================================================
# “软件”上下文：插件以 App 的形式向主进程传递状态与内容。
#
# 未打开软件时：这里只保留“某软件有 N 条未读”的提醒，不塞入消息正文。
# 打开软件/对话后：插件把内容作为 AppContext 条目传进主进程，
# 认知循环再把这些条目作为 pinned 记忆交给行为思考。
#
# 插件不直接改行为提示词，也不把平台元数据写进提示词；AppContext
# 只追加“她现在看到/知道的内容”，与自己的短期想法相互独立。
# ========================================================================

import threading
import time
from collections import deque
from typing import List, Tuple

from config.api_config import config
from core.virtual_clock import clock
from utils.time_phrases import get_relative_time_phrase


def _max_lines_from_config() -> int:
    try:
        return max(5, int(config.get("app_context_max_lines", 40)))
    except (TypeError, ValueError):
        return 40


class AppContext:
    """主进程侧的软件上下文缓冲区（线程安全）。"""

    def __init__(self, max_lines: int = None):
        self._lock = threading.RLock()
        self._max_lines = max(5, int(max_lines)) if max_lines else _max_lines_from_config()
        self._entries: deque = deque(maxlen=self._max_lines)
        # 可视窗口（游戏/Unity/自绘界面）的逐步解读单独放一条有界队列：
        # 动作层每步写入，认知循环从 snapshot 读取；不覆盖、不等待，
        # 也不会把普通软件的未读/对话上下文挤掉。
        self._visual_entries: deque = deque(maxlen=8)
        self._notifications: dict = {}
        self._states: dict = {}
        # 未读提醒只在数量变化时进上下文，避免每轮都把“90条未读”
        # 重新摆在辉夜眼前，把她带进反复念叨同一个数字的循环。
        self._unread_notified: dict = {}
        self._current_app = ""
        self._current_conversation = ""

    # ---------- 基础读写 ----------
    @staticmethod
    def _timestamp(real_ts=None) -> float:
        if real_ts is not None:
            try:
                return float(real_ts)
            except (TypeError, ValueError):
                pass
        return clock.to_real_time(clock.now())

    @staticmethod
    def _format_line(real_ts: float, text: str) -> str:
        """相对时间标签在每次读取时重算，避免旧条目永久写着“[现在]”。"""
        try:
            phrase = get_relative_time_phrase(float(real_ts))
        except (TypeError, ValueError, OSError):
            phrase = "现在"
        return f"[{phrase}] {text}"

    def remember(self, text: str, real_ts=None):
        """插件/动作把“她现在看到的内容”送进主进程（保留真实发生时间）。"""
        text = str(text or "").strip()
        if not text:
            return
        ts = self._timestamp(real_ts)
        with self._lock:
            # 同一段内容被连续轮询重复送来时只保留一条；这不是消息去重，
            # 只挡住紧挨着的同一行，不会吞掉隔开的重复消息。
            if self._entries and self._entries[-1][1] == text:
                return
            self._entries.append((ts, text))

    def remember_state(self, key: str, text: str, real_ts=None):
        """按 key 保存“当前状态”，同 key 覆盖而不是追加。

        桌面概览、任务进度这类每轮都成立的状态用这个接口，
        避免像 remember 那样越积越多、每轮重复并入提示词。
        传空字符串表示清除该状态。
        """
        key = str(key or "").strip()
        if not key:
            return
        text = str(text or "").strip()
        with self._lock:
            if not text:
                self._states.pop(key, None)
                return
            self._states[key] = (self._timestamp(real_ts), text)

    def remember_visual(self, source: str, text: str, summary: str = "",
                        real_ts=None) -> None:
        """动作层每步截图后回传：完整可读文字 + 一句画面描述。

        单独有界队列，不进入 latest_line()，避免动作层被剧情正文干扰；
        认知循环通过 snapshot() 把它作为 pinned 上下文读取。
        """
        source = str(source or "").strip()
        text = str(text or "").strip()
        summary = str(summary or "").strip()
        if not text and not summary:
            return
        head = f"{source}画面" if source else "画面"
        body = f"{head}：{summary or '（没有场景描述）'}"
        if text:
            body += f"\n画面文字：{text}"
        ts = self._timestamp(real_ts)
        with self._lock:
            if self._visual_entries and self._visual_entries[-1][1] == body:
                return
            self._visual_entries.append((ts, body))

    def state_text(self, key: str) -> str:
        with self._lock:
            item = self._states.get(str(key or "").strip())
        if not item:
            return ""
        return self._format_line(item[0], item[1])

    def forget_prefix(self, prefixes) -> int:
        """删除以指定前缀开头的追加条目（不动 states / 其他插件上下文）。"""
        prefixes = tuple(str(p or "") for p in (prefixes or ()) if str(p or ""))
        if not prefixes:
            return 0
        with self._lock:
            before = len(self._entries)
            self._entries = [
                (ts, text) for ts, text in self._entries
                if not text.startswith(prefixes)
            ]
            return before - len(self._entries)

    def snapshot(self) -> List[Tuple[float, str]]:
        """返回 (时间戳, 文本)，供行为思考作为 pinned 记忆。"""
        with self._lock:
            now_ts = clock.to_real_time(clock.now())
            lines = []
            for ts, text in self._states.values():
                lines.append((ts, self._format_line(ts, text)))
            for text in self._notifications.values():
                lines.append((now_ts, self._format_line(now_ts, text)))
            for ts, text in self._entries:
                lines.append((ts, self._format_line(ts, text)))
            for ts, text in self._visual_entries:
                lines.append((ts, self._format_line(ts, text)))
            return lines

    def texts(self) -> List[str]:
        return [text for _, text in self.snapshot()]

    def timestamps(self) -> List[float]:
        return [ts for ts, _ in self.snapshot()]

    def latest_line(self) -> str:
        with self._lock:
            if self._notifications:
                text = next(iter(self._notifications.values()))
                return self._format_line(
                    clock.to_real_time(clock.now()), text
                )
            if self._entries:
                ts, text = self._entries[-1]
                return self._format_line(ts, text)
            if self._states:
                ts, text = max(self._states.values(), key=lambda item: item[0])
                return self._format_line(ts, text)
        return ""

    def last_content_ts(self) -> float:
        """最近一次软件内容/状态写入时间，供本地路由判断是否还在活动。"""
        with self._lock:
            return float(self._entries[-1][0]) if self._entries else 0.0

    def has_context(self) -> bool:
        with self._lock:
            return bool(
                self._states or self._notifications
                or self._entries or self._visual_entries
            )

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._visual_entries.clear()
            self._notifications.clear()
            self._states.clear()
            self._unread_notified.clear()
            self._current_app = ""
            self._current_conversation = ""

    @property
    def current_app(self) -> str:
        with self._lock:
            return self._current_app

    @property
    def current_conversation(self) -> str:
        with self._lock:
            return self._current_conversation

    # ---------- 软件状态 ----------
    @staticmethod
    def _plugins():
        try:
            from plugins import registry
            return registry.app_plugins()
        except Exception:
            return []

    @staticmethod
    def _all_plugins():
        """所有已发现插件（含技能等工具型插件）。"""
        try:
            from plugins import registry
            return [
                plugin for plugin in (
                    registry.get_plugin(plugin_id)
                    for plugin_id in registry.plugin_ids()
                )
                if plugin is not None
            ]
        except Exception:
            return []

    def prompt_state(self) -> List[dict]:
        """给动作 LLM 的软件清单：只含状态，不含消息正文。"""
        result = []
        for plugin in self._plugins():
            try:
                state = plugin.app_status()
            except Exception:
                continue
            if not isinstance(state, dict):
                continue
            item = {
                "id": str(state.get("id") or plugin.plugin_id),
                "label": str(state.get("label") or plugin.label or plugin.plugin_id),
                "open": bool(state.get("open")),
                "unread": int(state.get("unread") or 0),
                "current_conversation": str(state.get("current_conversation") or ""),
                "at_bottom": state.get("at_bottom"),
                "actionable": bool(plugin.available_for_actions()),
                "busy": bool(state.get("busy")),
                "task": str(state.get("task") or ""),
                "workspace": state.get("workspace") or {},
                "conversations": list(state.get("conversations") or [])[:10],
            }
            result.append(item)
        return result

    def refresh(self):
        """按插件当前状态重建打开提醒与“变化过的”未读提醒。

        未读数量不变时不再每轮重复塞进提示词：只报一次（或隔 15 分钟
        再提醒一次），否则辉夜会盯着同一个数字反复念叨。
        """
        notifications = {}
        current_app = ""
        current_conversation = ""
        now = time.time()
        seen = set()
        for app in self.prompt_state():
            app_id = app["id"]
            seen.add(app_id)
            if app["open"]:
                current_app = app_id
                current_conversation = app["current_conversation"]
                state = f"{app['label']}打开着"
                if current_conversation:
                    state += f"，正在看{self._conversation_label(app, current_conversation)}"
                notifications[f"__open__{app_id}"] = state
            # 未读数量单独按“变化”提醒；即使软件开着，也不每轮把数字
            # 塞回打开状态里，否则她会一直盯着同一个未读数。
            if app["unread"] > 0:
                last = self._unread_notified.get(app_id)
                if not last or last[0] != app["unread"] or now - last[1] >= 900:
                    notifications[app_id] = (
                        f"{app['label']}有 {self._unread_text(app['unread'])} 条未读消息"
                        "（只报数量，不自己逐个翻）"
                    )
                    self._unread_notified[app_id] = (app["unread"], now)
            else:
                self._unread_notified.pop(app_id, None)
        for app_id in list(self._unread_notified):
            if app_id not in seen:
                self._unread_notified.pop(app_id, None)
        with self._lock:
            self._notifications = notifications
            self._current_app = current_app
            self._current_conversation = current_conversation

    @staticmethod
    def _unread_text(value) -> str:
        """未读数只作为提示，不把几万条原始计数直接灌进提示词。"""
        try:
            count = max(0, int(value or 0))
        except (TypeError, ValueError):
            count = 0
        if count >= 1000:
            return "999+"
        if count >= 100:
            return "99+"
        return str(count)

    @staticmethod
    def _conversation_label(app: dict, conversation_id: str) -> str:
        for conv in app.get("conversations") or []:
            if str(conv.get("id")) == str(conversation_id):
                return str(conv.get("label") or conversation_id)
        return str(conversation_id)

    def has_actions(self) -> bool:
        """是否有值得让动作层决断的软件事项（未读或已打开）。"""
        return any(app.get("unread") or app.get("open") for app in self.prompt_state())

    def any_app_open(self) -> bool:
        """当前是否有软件处于打开状态。"""
        return any(bool(app.get("open")) for app in self.prompt_state())

    def open_apps(self) -> List[dict]:
        return [app for app in self.prompt_state() if app.get("open")]

    def current_plugin(self):
        """当前打开软件的插件实例；没有打开软件时返回 None。"""
        app_id = self.current_app
        if not app_id:
            return None
        try:
            from plugins import registry
            return registry.get_plugin(app_id)
        except Exception:
            return None

    def current_channel(self):
        """当前打开软件的行为通道；没有打开软件/插件无通道时返回 None。

        认知循环每轮都通过它取通道，因此“打开哪个软件，行为就落到哪个
        插件”；语言模型不受影响。
        """
        plugin = self.current_plugin()
        if plugin is None:
            return None
        try:
            return plugin.channel()
        except Exception:
            return None

    def action_llm_profile(self, fallback=None):
        """当前软件的动作 LLM；没有打开软件时用调用方给的 fallback。"""
        plugin = self.current_plugin()
        if plugin is not None:
            try:
                return plugin.action_llm()
            except Exception:
                pass
        return fallback

    def action_include_reasoning(self, fallback: bool = False) -> bool:
        """当前软件是否要求动作模型接收语言层思考过程。"""
        plugin = self.current_plugin()
        if plugin is not None:
            try:
                return bool(plugin.action_include_reasoning())
            except Exception:
                pass
        return bool(fallback)

    # ---------- 动作执行 ----------
    @staticmethod
    def _plugin_for(app_id: str):
        try:
            from plugins import registry
            if app_id:
                plugin = registry.get_plugin(app_id)
                if plugin is not None:
                    return plugin
                # 容忍模型把软件名当 id 输出
                for candidate in registry.app_plugins():
                    if app_id in (candidate.plugin_id, candidate.label):
                        return candidate
            # 没有有效 id 时优先留在当前软件，其次选第一个已启用软件；
            # 不再使用旧 active 字段，避免 active 与并行软件语义冲突。
            if self.current_app:
                plugin = registry.get_plugin(self.current_app)
                if plugin is not None:
                    return plugin
            for candidate in registry.app_plugins():
                return candidate
        except Exception:
            pass
        return None

    def _remember_result(self, res: dict) -> str:
        if not isinstance(res, dict):
            return ""
        detail = str(res.get("detail") or "").strip()
        # 冷却/去重/硬拒绝这类“没有真正执行”的结果只回给动作层，
        # 不再写进 pinned 记忆；否则同一句“电脑刚失败过”会每轮出现。
        if res.get("silent"):
            return detail or "没有新内容"
        timed_content = res.get("timed_content_lines")
        if not isinstance(timed_content, list) or not timed_content:
            timed_content = res.get("content_lines") or []
        if isinstance(timed_content, str):
            timed_content = [timed_content]
        try:
            timed_content = list(timed_content)
        except TypeError:
            timed_content = []
        if detail:
            self.remember(detail)
        for item in timed_content[:12]:
            ts = None
            text = ""
            if isinstance(item, dict):
                ts = item.get("ts", item.get("real_ts"))
                text = item.get("text") or item.get("line") or ""
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                ts, text = item[0], item[1]
            else:
                text = item
            text = str(text or "").strip()
            if text:
                self.remember(text, real_ts=ts)
        pieces = [detail] if detail else []
        pieces.extend(str(x) for x in timed_content[:3] if str(x or "").strip())
        return "；".join(p for p in pieces if p) or "没有新内容"

    def _fail(self, message: str) -> str:
        """动作失败也作为“她看到的结果”进入上下文，下一轮可感知。"""
        self.remember(message)
        return message

    async def _observe_with_reader(self) -> None:
        """软件打开后，让“会看窗口”的插件（电脑）读一眼当前窗口。

        只有当前软件显式声明 delegates_reading() 时才读；平台插件默认自己解析。
        """
        app_id = self.current_app
        if not app_id:
            return
        app_plugin = self._plugin_for(app_id)
        if app_plugin is None:
            return
        try:
            if not app_plugin.delegates_reading():
                return
        except Exception:
            return
        for plugin in self._plugins():
            try:
                if not plugin.provides_reading():
                    continue
                await plugin.observe_app(app_id)
                return
            except Exception:
                continue

    async def execute(self, action: str, data: dict) -> str:
        """执行动作层选出的软件动作，并把结果写入软件上下文。"""
        data = data if isinstance(data, dict) else {}
        action = str(action or "").strip().lower()
        try:
            if action == "open_app":
                app_id = str(data.get("app_id") or data.get("id") or "").strip()
                plugin = self._plugin_for(app_id)
                if plugin is None:
                    return self._fail("找不到这个软件")
                res = await plugin.open_app()
                if isinstance(res, dict) and res.get("ok", True):
                    with self._lock:
                        self._current_app = plugin.plugin_id
                    current = str(res.get("current_conversation") or "").strip()
                    if current:
                        with self._lock:
                            self._current_conversation = current
                    await self._observe_with_reader()
                return self._remember_result(res)

            if action == "close_app":
                app_id = str(data.get("app_id") or data.get("id") or self.current_app).strip()
                plugin = self._plugin_for(app_id)
                if plugin is None:
                    return self._fail("没有打开着的软件")
                res = await plugin.close_app()
                # 退出软件后不再把刚才的对话内容当作“眼前正在发生的事”；
                # 只保留一条“我关掉了软件”的状态。长期记忆不受影响。
                with self._lock:
                    self._entries.clear()
                    self._notifications.clear()
                    self._states.clear()
                    self._current_app = ""
                    self._current_conversation = ""
                try:
                    from core.app_router import APP_ROUTER
                    APP_ROUTER.reset()
                except Exception:
                    pass
                return self._remember_result(res)

            if action == "open_conversation":
                plugin = self._plugin_for(self.current_app)
                if plugin is None:
                    return self._fail("还没有打开软件")
                conversation_id = str(
                    data.get("conversation") or data.get("conversation_id")
                    or data.get("id") or ""
                ).strip()
                res = await plugin.open_conversation(conversation_id)
                if isinstance(res, dict) and res.get("ok", True):
                    with self._lock:
                        self._current_conversation = (
                            str(res.get("conversation") or "").strip() or conversation_id
                        )
                    await self._observe_with_reader()
                return self._remember_result(res)

            if action == "close_conversation":
                plugin = self._plugin_for(self.current_app)
                if plugin is None:
                    return self._fail("还没有打开软件")
                res = await plugin.close_conversation()
                with self._lock:
                    self._current_conversation = ""
                return self._remember_result(res)

            if action == "read_earlier":
                plugin = self._plugin_for(self.current_app)
                if plugin is None:
                    return self._fail("还没有打开软件")
                res = await plugin.read_earlier(self.current_conversation)
                return self._remember_result(res)

            if action == "send_clipboard":
                # 剪贴板发送走聊天插件自己的输入/发送链路，不让电脑插件
                # 去点聊天窗口：后者会 snapshot 十几步也找不到输入框。
                plugin = self._plugin_for(self.current_app)
                if plugin is None or not hasattr(plugin, "send_clipboard_to_current"):
                    plugin = None
                    for candidate in self._plugins():
                        if hasattr(candidate, "send_clipboard_to_current"):
                            plugin = candidate
                            break
                if plugin is None:
                    return self._fail("当前软件不支持发送剪贴板内容")
                res = await plugin.send_clipboard_to_current()
                return self._remember_result(res)

            if action == "read_notepad":
                plugin = self._plugin_for("desktop")
                if plugin is None or not hasattr(plugin, "read_notepad"):
                    for candidate in self._all_plugins():
                        if hasattr(candidate, "read_notepad"):
                            plugin = candidate
                            break
                if plugin is None:
                    return self._fail("找不到电脑插件")
                try:
                    page = int(data.get("page") or 1)
                except (TypeError, ValueError):
                    page = 1
                page_lines = data.get("page_lines")
                try:
                    page_lines = int(page_lines) if page_lines else None
                except (TypeError, ValueError):
                    page_lines = None
                import asyncio

                loop = asyncio.get_running_loop()
                res = await loop.run_in_executor(
                    None, lambda: plugin.read_notepad(page, page_lines)
                )
                if isinstance(res, dict) and res.get("ok"):
                    self.remember_state(
                        "desktop_notepad_page",
                        f"[记事本第 {res.get('page')}/{res.get('pages')} 页]\n"
                        f"{res.get('content') or ''}",
                    )
                return self._remember_result(res)

            if action == "cancel_desktop":
                plugin = self._plugin_for("desktop")
                if plugin is None or not hasattr(plugin, "cancel_current_task"):
                    for candidate in self._all_plugins():
                        if hasattr(candidate, "cancel_current_task"):
                            plugin = candidate
                            break
                if plugin is None:
                    return self._fail("找不到正在运行的电脑插件")
                res = plugin.cancel_current_task("cognition")
                return self._remember_result(res)

            if action == "app_do":
                # 通用任务接口：把一件事交给“可动手”的插件（电脑/虚拟桌面等）。
                app_id = str(data.get("app_id") or "").strip()
                plugin = self._plugin_for(app_id) if app_id else None
                if plugin is None:
                    # 模型没写 app_id 时，优先选声明了“可动手”的软件，
                    # 而不是当前正开着的聊天软件；正在执行任务的软件放到后面，
                    # 避免认知层在旧回执上反复交同一件事。
                    idle = None
                    for candidate in self._plugins():
                        try:
                            if not candidate.available_for_actions():
                                continue
                            state = candidate.app_status()
                            if state.get("busy"):
                                continue
                            idle = candidate
                            break
                        except Exception:
                            continue
                    plugin = idle
                if plugin is None:
                    try:
                        if any(
                            candidate.available_for_actions()
                            for candidate in self._plugins()
                        ):
                            return self._fail("电脑正在执行上一个任务，等完成后再交新任务")
                    except Exception:
                        pass
                if plugin is None:
                    plugin = self._plugin_for(self.current_app)
                if plugin is None:
                    return self._fail("找不到这个软件")
                task = str(data.get("task") or "").strip()
                if not task:
                    return self._fail("没有要交办的事")
                res = await plugin.perform_task(task, context=self.latest_line())
                return self._remember_result(res)

            # 插件自述动作：动作名由 extra_actions() 声明，执行走 perform_action()。
            # 动作可能来自“技能”这类工具插件，而当前打开的软件是 QQ；
            # 因此不能只看 current_app，要遍历所有插件找到声明者。
            app_id = str(data.get("app_id") or self.current_app or "").strip()
            plugin = self._plugin_for(app_id)
            declared = {}
            if plugin is not None:
                try:
                    declared = plugin.extra_actions() or {}
                except Exception:
                    declared = {}
            if action not in declared:
                for candidate in self._all_plugins():
                    try:
                        candidate_actions = candidate.extra_actions() or {}
                    except Exception:
                        candidate_actions = {}
                    if action in candidate_actions:
                        plugin = candidate
                        declared = candidate_actions
                        break
            if plugin is not None and action in declared:
                res = await plugin.perform_action(action, data)
                return self._remember_result(res)

            if action == "scroll_to_bottom":
                plugin = self._plugin_for(self.current_app)
                if plugin is None:
                    return self._fail("还没有打开软件")
                res = await plugin.scroll_to_bottom()
                return self._remember_result(res)

            return ""
        except NotImplementedError:
            return self._fail("这个软件还不支持这个动作")
        except Exception as e:
            return self._fail(f"软件操作失败：{e}")


APP_CONTEXT = AppContext()
