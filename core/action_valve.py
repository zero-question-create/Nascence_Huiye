# core/action_valve.py
# ========================================================================
# 通用动作阀：区分“合法重复”和“无进展空转”。
#
# 设计要点：
# - 动作身份不是临时 UIA ref，而是“动作类别 + 稳定目标 + 载荷哈希”；
# - 每次动作记录执行前的界面状态指纹；下一次同一动作若指纹没变，才视为空转；
# - 滚动/翻页等 navigate 类允许连续执行，只要内容真的在变；
# - 发消息/写文件/删除等 side_effect 类走 exactly-once，必须显式 override；
# - 用户明确要求“再做一次”时，用 override 预算放行，而不是改全局冷却。
# ========================================================================

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Set

_WS_RE = re.compile(r"\s+")
_REF_GEN_RE = re.compile(r"g\d+$", re.IGNORECASE)

# 动作类别：决定重复策略，而不是一刀切冷却。
NAVIGATE = "navigate"
OBSERVE = "observe"
CLICK = "click"
TOGGLE = "toggle"
INPUT = "input"
KEY = "key"
LAUNCH = "launch"
CLOSE = "close"
WAIT = "wait"
SIDE_EFFECT = "side_effect"

_NAVIGATE_ACTIONS = {
    "scroll", "scroll_at", "pageup", "pagedown", "read_earlier",
    "scroll_to_bottom", "image_next_page", "sticker_next_page",
    "links", "next_page", "open_conversation",
}
_OBSERVE_ACTIONS = {
    "snapshot", "url", "clipboard_get", "read_txt", "read_media",
    "screenshot", "bilibili_video", "read_notepad",
}
_CLICK_ACTIONS = {"click", "click_at", "focus", "focus_at", "select"}
_INPUT_ACTIONS = {
    "set_value", "type_text", "type_at", "paste", "clipboard_set",
    "write_txt", "edit_txt",
}
_KEY_ACTIONS = {"key", "press_key"}
_LAUNCH_ACTIONS = {"launch", "open_url", "open_app"}
_CLOSE_ACTIONS = {
    "close_window", "close_app", "close_conversation", "delete_txt",
}
_SIDE_EFFECT_ACTIONS = {
    "send", "send_clipboard", "image", "sticker", "save_image",
    "save_sticker", "plugin_forge",
}
_TOGGLE_ACTIONS = {"toggle"}


def classify_action(action: str) -> str:
    """把动作名归入重复策略类别。未知动作按 click 处理。"""
    name = str(action or "").strip().lower()
    if name in _NAVIGATE_ACTIONS:
        return NAVIGATE
    if name in _OBSERVE_ACTIONS:
        return OBSERVE
    if name in _CLICK_ACTIONS:
        return CLICK
    if name in _INPUT_ACTIONS:
        return INPUT
    if name in _KEY_ACTIONS:
        return KEY
    if name in _LAUNCH_ACTIONS:
        return LAUNCH
    if name in _CLOSE_ACTIONS:
        return CLOSE
    if name in _SIDE_EFFECT_ACTIONS:
        return SIDE_EFFECT
    if name in _TOGGLE_ACTIONS:
        return TOGGLE
    return CLICK


def _normalize_target(target: str) -> str:
    text = _WS_RE.sub(" ", str(target or "").strip().lower())
    # 临时 ref 的世代后缀不参与身份判断；调用方最好直接传稳定身份。
    text = _REF_GEN_RE.sub("", text)
    return text[:160]


def _payload_hash(payload: str) -> str:
    text = _WS_RE.sub(" ", str(payload or "").strip())
    if not text:
        return ""
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


@dataclass
class ActionIntent:
    action: str
    target: str = ""
    payload: str = ""
    goal_id: str = ""
    step: int = 0
    user_override: bool = False
    kind: str = ""

    def signature(self) -> tuple[str, str]:
        kind = self.kind or classify_action(self.action)
        raw = "|".join((
            kind,
            str(self.action or "").strip().lower(),
            _normalize_target(self.target),
            _payload_hash(self.payload),
        ))
        digest = hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]
        return kind, f"{kind}:{digest}"


@dataclass
class Verdict:
    decision: str          # allow / wait / replan / block / abort
    reason: str = ""
    delay: float = 0.0
    signature: str = ""
    kind: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def blocked(self) -> bool:
        return self.decision in ("block", "abort")


@dataclass
class _GoalState:
    goal_id: str
    text: str
    created_at: float
    deadline: float
    max_actions: int
    max_replans: int
    max_no_progress: int
    actions: int = 0
    replans: int = 0
    no_progress: int = 0
    blocked: Set[str] = field(default_factory=set)
    overrides: Dict[str, int] = field(default_factory=dict)
    history: Dict[str, dict] = field(default_factory=dict)
    last_sig: str = ""
    last_kind: str = ""


class ActionValve:
    """线程安全的通用动作阀。一个实例可供认知层和桌面运行时共用。"""

    def __init__(self, defaults: Optional[dict] = None):
        defaults = defaults or {}
        self.default_deadline = float(defaults.get("deadline", 180.0))
        self.default_max_actions = int(defaults.get("max_actions", 40))
        self.default_max_replans = int(defaults.get("max_replans", 2))
        self.default_max_no_progress = int(defaults.get("max_no_progress", 2))
        self._lock = threading.RLock()
        self._goals: Dict[str, _GoalState] = {}

    # ---------- 目标生命周期 ----------
    def begin_goal(self, goal_id: str = "", text: str = "",
                   deadline: Optional[float] = None,
                   max_actions: Optional[int] = None,
                   max_replans: Optional[int] = None,
                   max_no_progress: Optional[int] = None) -> str:
        gid = str(goal_id or "").strip() or f"goal_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock:
            # 防止长期运行后 goal 字典无限增长；只保留最近的活跃目标。
            if len(self._goals) > 80:
                expired = [
                    key for key, item in self._goals.items()
                    if item.deadline < now - 3600
                ]
                for key in expired:
                    self._goals.pop(key, None)
            if len(self._goals) > 80:
                oldest = sorted(
                    self._goals, key=lambda key: self._goals[key].created_at
                )[: len(self._goals) - 60]
                for key in oldest:
                    self._goals.pop(key, None)
            self._goals[gid] = _GoalState(
                goal_id=gid,
                text=str(text or ""),
                created_at=now,
                deadline=now + float(
                    self.default_deadline if deadline is None else deadline
                ),
                max_actions=max(1, int(
                    self.default_max_actions if max_actions is None else max_actions
                )),
                max_replans=max(0, int(
                    self.default_max_replans if max_replans is None else max_replans
                )),
                max_no_progress=max(1, int(
                    self.default_max_no_progress
                    if max_no_progress is None else max_no_progress
                )),
            )
        return gid

    def end_goal(self, goal_id: str) -> None:
        with self._lock:
            self._goals.pop(str(goal_id or ""), None)

    def grant_override(self, goal_id: str, signature: str = "", budget: int = 3) -> None:
        """用户明确要求重复时使用；signature 为空表示该 goal 内所有动作。"""
        with self._lock:
            goal = self._goals.get(str(goal_id or ""))
            if goal is None:
                return
            key = str(signature or "*")
            goal.overrides[key] = max(1, int(budget))

    def mark_replan(self, goal_id: str) -> bool:
        """记录一次“要求换动作”；返回 False 表示重规划预算已耗尽。"""
        with self._lock:
            goal = self._goals.get(str(goal_id or ""))
            if goal is None:
                return False
            goal.replans += 1
            return goal.replans <= goal.max_replans

    # ---------- 判定 ----------
    def check(self, intent: ActionIntent, state_token: str = "") -> Verdict:
        kind, signature = intent.signature()
        goal_id = str(intent.goal_id or "").strip()
        state = str(state_token or "")
        now = time.time()
        with self._lock:
            if not goal_id:
                goal_id = self.begin_goal(text=intent.action)
                intent.goal_id = goal_id
            goal = self._goals.get(goal_id)
            if goal is None:
                goal_id = self.begin_goal(text=intent.action)
                intent.goal_id = goal_id
                goal = self._goals[goal_id]

            if now > goal.deadline:
                return Verdict("abort", "目标已超时", signature=signature, kind=kind)
            if goal.actions >= goal.max_actions:
                return Verdict("abort", "目标动作预算已用完", signature=signature, kind=kind)
            if signature in goal.blocked:
                entry = goal.history.get(signature) or {}
                if not state or entry.get("state") == state:
                    return Verdict(
                        "block", "这个动作在本目标内已被封禁",
                        signature=signature, kind=kind,
                    )
                # 界面已经变化（例如按钮从灰变亮），解除对该动作的封禁再判断。
                goal.blocked.discard(signature)

            override = goal.overrides.get(signature, 0) or goal.overrides.get("*", 0)
            if intent.user_override or override > 0:
                return Verdict("allow", "用户显式允许重复", signature=signature, kind=kind)

            entry = goal.history.get(signature)
            if entry is None:
                return Verdict("allow", signature=signature, kind=kind)

            same_state = bool(state) and entry.get("state") == state
            changed = bool(state) and entry.get("state") != state
            no_progress = int(entry.get("no_progress") or 0)

            # 副作用动作只允许一次；重复发送/写入必须显式 override。
            if kind in (SIDE_EFFECT,):
                if int(entry.get("count") or 0) > 0:
                    return Verdict(
                        "block",
                        "副作用动作已经执行过一次，不允许自动重复",
                        signature=signature,
                        kind=kind,
                    )
                return Verdict("allow", signature=signature, kind=kind)

            if changed:
                return Verdict("allow", "界面状态已变化", signature=signature, kind=kind)

            if not same_state:
                return Verdict("allow", signature=signature, kind=kind)

            if goal.no_progress >= goal.max_no_progress:
                return Verdict("abort", "连续多次没有进展", signature=signature, kind=kind)

            if kind == NAVIGATE:
                if no_progress == 0:
                    return Verdict(
                        "wait", "翻页/滚动后界面可能还在加载", 0.4,
                        signature=signature, kind=kind,
                    )
                return Verdict(
                    "block", "已经到边界，继续同一方向不会有新内容",
                    signature=signature, kind=kind,
                )

            if kind in (OBSERVE, WAIT):
                if no_progress >= 2:
                    return Verdict(
                        "replan", "反复观察但没有新信息，换一个动作",
                        signature=signature, kind=kind,
                    )
                return Verdict("allow", signature=signature, kind=kind)

            if kind in (LAUNCH, CLOSE):
                if no_progress >= 1:
                    return Verdict(
                        "block", "启动/关闭没有生效，不再重复",
                        signature=signature, kind=kind,
                    )
                return Verdict(
                    "wait", "等待程序启动/窗口关闭", 0.8,
                    signature=signature, kind=kind,
                )

            if kind in (TOGGLE,):
                if no_progress >= 1:
                    return Verdict(
                        "block", "开关状态没有变化，重复点击会来回翻转",
                        signature=signature, kind=kind,
                    )
                return Verdict("allow", signature=signature, kind=kind)

            # click / input / key / 未知动作
            if no_progress == 0:
                return Verdict(
                    "wait", "上一步没有让界面变化，先等加载再重试", 0.5,
                    signature=signature, kind=kind,
                )
            if no_progress == 1:
                return Verdict(
                    "replan", "同一个动作已经无进展，换一个动作",
                    signature=signature, kind=kind,
                )
            return Verdict(
                "block", "同一动作连续无进展，已封禁",
                signature=signature, kind=kind,
            )

    # ---------- 记录 ----------
    def record(self, intent: ActionIntent, state_token: str = "",
               ok: bool = True, detail: str = "") -> None:
        kind, signature = intent.signature()
        goal_id = str(intent.goal_id or "").strip()
        state = str(state_token or "")
        now = time.time()
        with self._lock:
            goal = self._goals.get(goal_id)
            if goal is None:
                return
            entry = goal.history.setdefault(signature, {
                "state": "",
                "count": 0,
                "no_progress": 0,
                "fails": 0,
                "last_at": 0.0,
                "last_detail": "",
            })
            same_state = bool(state) and entry.get("state") == state and entry.get("count", 0) > 0
            if same_state:
                entry["no_progress"] = int(entry.get("no_progress") or 0) + 1
                goal.no_progress += 1
            else:
                entry["no_progress"] = 0
                goal.no_progress = 0
            entry["state"] = state
            entry["count"] = int(entry.get("count") or 0) + 1
            entry["last_at"] = now
            entry["last_detail"] = str(detail or "")[:200]
            if ok:
                entry["fails"] = 0
            else:
                entry["fails"] = int(entry.get("fails") or 0) + 1
                # 失败本身也算一次无进展，避免“失败后原样重试”空转。
                entry["no_progress"] = max(1, int(entry.get("no_progress") or 0))
                goal.no_progress = max(1, goal.no_progress)
            goal.actions += 1
            goal.last_sig = signature
            goal.last_kind = kind

            override = goal.overrides.get(signature, 0) or goal.overrides.get("*", 0)
            if override > 0:
                key = signature if signature in goal.overrides else "*"
                goal.overrides[key] = int(goal.overrides[key]) - 1
                if goal.overrides[key] <= 0:
                    goal.overrides.pop(key, None)

            if not ok and int(entry.get("fails") or 0) >= 3:
                goal.blocked.add(signature)

    # ---------- 观测 ----------
    def status(self, goal_id: str = "") -> dict:
        with self._lock:
            if goal_id:
                goal = self._goals.get(str(goal_id))
                return self._goal_snapshot(goal) if goal else {}
            return {
                "goals": len(self._goals),
                "active": [
                    self._goal_snapshot(goal) for goal in self._goals.values()
                ],
            }

    def _goal_snapshot(self, goal: _GoalState) -> dict:
        return {
            "goal_id": goal.goal_id,
            "text": goal.text[:120],
            "actions": goal.actions,
            "max_actions": goal.max_actions,
            "replans": goal.replans,
            "max_replans": goal.max_replans,
            "no_progress": goal.no_progress,
            "blocked": sorted(goal.blocked),
            "overrides": dict(goal.overrides),
            "last_sig": goal.last_sig,
            "last_kind": goal.last_kind,
            "expires_in": max(0.0, goal.deadline - time.time()),
        }


ACTION_VALVE = ActionValve()


def state_token(*parts) -> str:
    """把任意状态片段压成稳定指纹；空值返回空串。"""
    raw = "\n".join(str(part or "") for part in parts)
    if not raw.strip():
        return ""
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]
