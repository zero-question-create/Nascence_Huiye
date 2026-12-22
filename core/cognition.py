# core/cognition.py
# ========================================================================
# 本地认知循环（平台无关）。
#
# 这里只做本地计算：关键词信箱、概念/向量检索、图扩散、反刍抑制、
# 短期想法窗口、软件上下文合并、记忆写入。它不知道 QQ/微信/网页的存在。
#
# 每一轮的“语言思考”通过 BehaviorEngine 交给全局 primary LLM；
# 插件只负责软件读写（打开/关闭、对话内容）与行为通道；打开软件后，
# 当前软件的行为模型决定软件动作。插件不得向行为提示词注入平台元数据。
# ========================================================================

import inspect
import re
import asyncio
import datetime
import threading
import time
import random
from collections import deque

import jieba

from .memory_engine import (
    create_memory, retrieve_similar, add_link, pathfind_activation, retrieve_by_exact_keywords, _load_memory_from_db, 
    DEFAULT_HALF_LIFE
)
from .llm_interface import decompose_input, verbalize
from .behavior import BehaviorEngine
from .short_term import SHORT_TERM
from .apps import APP_CONTEXT
from .app_router import APP_ROUTER
from .virtual_clock import clock
from .biorhythm import BIORHYTHM
from .repetition import ACTION_GUARD, OUTPUT_GUARD
from .action_valve import ACTION_VALVE, ActionIntent, state_token as valve_state
from config.constants import BOT_NAME
from utils.dialogue_state import set_state, reset_state, get_state
from utils.persistence import save_state
from utils.monitor import append_log

# 不同模式的半衰期配置
MODE_HALF_LIFE = {
    "存储": 7 * 24 * 3600,   # 7天
    "询问": DEFAULT_HALF_LIFE,  # 2天
    "普通": DEFAULT_HALF_LIFE,  # 2天
}

# 不同模式的检索数量
MODE_RETRIEVAL_K = {
    "存储": 5,
    "询问": 8,
    "普通": 5,
}

current_speaker: str = None

# 念头里出现明确的动作意图时，即使没有说话/没有新媒体，也应该问一次动作模型。
# 只收“要动手”的动词，避免“看看/想想”这种观察词把每轮都变成动作抉择。
_ACTION_INTENT_RE = re.compile(
    r"(打开|启动|运行|点开|双击|点击|点一下|输入|搜索|搜一下|发给|发送|"
    r"关闭|关掉|切到|切换|复制|粘贴|保存|删除|停止|取消)"
)


def _looks_like_action_intent(*texts) -> bool:
    return any(_ACTION_INTENT_RE.search(str(text or "")) for text in texts)


# ========== 反刍抑制常量 ==========
RUMINATION_THRESHOLD = 2                            # 关键词连续出现 >= 此值，触发抑制
SEED_INHIBIT_ROUNDS = RUMINATION_THRESHOLD * 3      # 种子抑制轮数
EDGE_INHIBIT_ROUNDS = RUMINATION_THRESHOLD * 3      # 路径抑制轮数
KEYWORD_INHIBIT_ROUNDS = RUMINATION_THRESHOLD * 3   # 关键词抑制轮数，触发的关键词在此轮数内跳过检索

# ========== 永续认知循环全局 ==========
_keyword_queue = deque(maxlen=100)           # 关键词消费队列（每轮取空处理）
_shallow_pool = deque(maxlen=20)             # 浅层意识池
_cognitive_running = False                   # 循环运行状态
_graceful_stop = False                       # 优雅停止标志（完成当前轮，不复搜）

# ========== 本地聊天通道 ==========
# CLI 聊天室注册一个本地通道后，没有打开任何“软件”时，认知循环的发言
# 就落在终端里。它不是插件，也不参与软件门控；QQ/微信等正式运行时不会设置它。
_local_channel = None
_local_chat_active = False

# ========== 认知循环唤醒信号 ==========
# 输入线程写入关键词后不必等循环的 3~10 秒休眠走完，立即唤醒本轮。
_wake_lock = threading.Lock()
_wake_loop = None
_wake_event = None

# ========== 本轮用户消息（一次性 pinned）==========
# CLI 收到的一句话必须先作为“对方刚说的话”进入本轮思考，否则它可能
# 被关键词过滤掉，辉夜只对旧记忆作答。这里与记事本回看一样是一次性通道。
_pending_chat_lock = threading.Lock()
_pending_chat_messages = []                   # [(真实时间戳, 带时间标签的文本)]


class KeywordMailbox:
    """关键词信箱：本轮在用的关键词 + 待并入的关键词。

    旧实现每轮用新批次**替换** current_keywords，导致上一轮还在进行的
    话题被瞬间丢掉。这里改为“追加合并”：新消息、上一轮回复、媒体描述
    依次入 pending，每轮开始时并入 active 并去重、截断。

    来源标记只用于日志与排障，不进入提示词。
    """

    def __init__(self, max_active: int = 12):
        self.max_active = max(1, int(max_active))
        self._pending = []          # [(source, keyword)]
        self._active = []           # [keyword]

    def add(self, keywords, source: str = "msg"):
        for kw in keywords or []:
            text = str(kw or "").strip()
            if text:
                self._pending.append((source, text))

    def merge(self) -> tuple:
        """把 pending 并入 active，返回 (本轮关键词, 来源摘要)。"""
        if self._pending:
            # 保留 active 里仍在队列的，优先本轮新增
            merged = []
            seen = set()
            for _source, kw in self._pending:
                if kw not in seen:
                    seen.add(kw)
                    merged.append(kw)
            for kw in self._active:
                if kw not in seen:
                    seen.add(kw)
                    merged.append(kw)
            self._active = merged[:self.max_active]
            sources = {}
            for source, _kw in self._pending:
                sources[source] = sources.get(source, 0) + 1
            self._pending = []
        else:
            sources = {}
        return list(self._active), sources

    def retain(self, keywords):
        """用实际参与检索的关键词回写 active（例如反刍抑制过滤之后）。"""
        self._active = [str(k) for k in (keywords or []) if str(k).strip()][:self.max_active]

    def clear(self):
        self._pending = []
        self._active = []

    def __len__(self):
        return len(self._active)

# ========== 关键词抽取（jieba 搜索引擎模式）==========
_KEYWORD_STOPWORDS = {
    "的", "了", "是", "在", "我", "你", "他", "她", "它", "我们", "你们", "他们",
    "这", "那", "这个", "那个", "这样", "那样", "什么", "怎么", "为什么", "没有",
    "可以", "知道", "觉得", "然后", "一个", "一种", "有点", "有些", "就是", "不是",
    "不会", "不要", "都会", "真的", "但是", "因为", "所以", "如果", "虽然", "而且",
    "其实", "还是", "已经", "现在", "刚才", "之后", "以前", "时候", "一次", "一下",
    "哈哈", "哈哈哈", "嘿嘿", "嘻嘻", "啊啊", "嗯嗯", "哦哦", "好的", "知道", "好吗",
}

def extract_keywords_jieba(text: str, max_keywords: int = 8) -> list:
    """用 jieba 搜索引擎模式分词，过滤停用词/单字/纯标点，返回检索关键词。

    关键词来源：上一轮的回复（心理活动或发送消息）与接收到的消息。
    """
    if not text:
        return []
    result = []
    seen = set()
    for w in jieba.cut_for_search(str(text)):
        w = w.strip()
        if len(w) < 2 or w in _KEYWORD_STOPWORDS:
            continue
        if not re.search(r"[0-9a-zA-Z\u4e00-\u9fff]", w):
            continue
        if w not in seen:
            seen.add(w)
            result.append(w)
        if len(result) >= max_keywords:
            break
    return result

def inject_message_keywords(keywords: list):
    """由消息处理层调用，将消息 jieba 分词后的关键词加入消费队列"""
    if keywords:
        _keyword_queue.append(keywords)
        _wake_cognitive_loop()


def _wake_cognitive_loop():
    """从任意线程唤醒认知循环，让它立刻处理刚注入的输入。"""
    with _wake_lock:
        loop = _wake_loop
        event = _wake_event
    if loop is None or event is None:
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        # 循环已经关闭；注入内容留在信箱里，下次启动仍会读到。
        pass


def wake_cognitive_loop():
    """公开版本：插件/动作运行时完成回执后调用。"""
    _wake_cognitive_loop()


def notify_action_receipt(receipt: dict) -> None:
    """把动作循环状态写进软件上下文，并立即唤醒认知循环。

    回执是“覆盖式状态”，同一 key 只保留最新一条，避免每步都追加。
    """
    receipt = receipt if isinstance(receipt, dict) else {}
    state = str(receipt.get("state") or "").strip()
    task = str(receipt.get("task") or "").strip()
    step = receipt.get("step")
    window = receipt.get("step_window")
    elapsed = receipt.get("elapsed")
    summary = str(receipt.get("summary") or "").strip()
    can_stop = bool(receipt.get("can_stop", state not in ("done", "failed", "cancelled")))
    parts = [f"[电脑回执] 状态={state or 'unknown'}"]
    if task:
        parts.append(f"任务={task[:80]}")
    if step is not None:
        parts.append(f"步数={step}" + (f"/{window}" if window else ""))
    if elapsed is not None:
        try:
            parts.append(f"耗时={float(elapsed):.1f}s")
        except (TypeError, ValueError):
            pass
    parts.append("可停止=" + ("是" if can_stop else "否"))
    if receipt.get("verified"):
        parts.append("已校验")
    if summary:
        parts.append(f"摘要={summary[:160]}")
    text = "；".join(parts)
    try:
        APP_CONTEXT.remember_state("desktop_receipt", text)
    except Exception:
        pass
    try:
        from utils.event_bus import BUS

        BUS.status.emit(text)
    except Exception:
        pass
    _wake_cognitive_loop()


def set_local_channel(channel):
    """注册/注销本地聊天通道（CLI 用）。

    channel 为 None 时注销。注册后，没有打开任何软件时认知循环的
    发言会交给它；语言模型仍是全局 primary，提示词不变。
    """
    global _local_channel, _local_chat_active
    _local_channel = channel
    _local_chat_active = channel is not None


def get_local_channel():
    return _local_channel


def is_local_chat_active() -> bool:
    return bool(_local_chat_active)


def inject_chat_message(texts, real_ts: float = None):
    """把用户刚说的一句话挂到下一轮，作为一次性 pinned 记忆。

    texts 是理解层拆出的第一人称片段；没有片段时由调用方给原文兜底。
    只消费一次，避免同一句话在后续轮次里被反复当成新消息。
    """
    if not texts:
        return
    from utils.time_phrases import get_relative_time_phrase

    ts = float(real_ts if real_ts is not None else time.time())
    phrase = get_relative_time_phrase(ts)
    items = []
    for text in texts:
        text = str(text or "").strip()
        if text:
            items.append((ts, f"[{phrase}] {text}"))
    if not items:
        return
    with _pending_chat_lock:
        _pending_chat_messages.extend(items)
    _wake_cognitive_loop()


def _has_pending_chat() -> bool:
    with _pending_chat_lock:
        return bool(_pending_chat_messages)


def _consume_chat_messages() -> list:
    with _pending_chat_lock:
        items = list(_pending_chat_messages)
        _pending_chat_messages.clear()
    return items


def _restore_chat_messages(items) -> None:
    if not items:
        return
    with _pending_chat_lock:
        _pending_chat_messages[:0] = list(items)
    _wake_cognitive_loop()


def _clear_chat_messages() -> None:
    with _pending_chat_lock:
        _pending_chat_messages.clear()


# ========== 关键词信箱（模块级单例）==========
# 认知循环每轮从这里取合并后的关键词；消息层/媒体层/上一轮回复都往这里追加。
KEYWORDS = KeywordMailbox(max_active=12)


def inject_keywords(keywords: list, source: str = "msg"):
    """把关键词追加进信箱（不立即消费），供下一轮合并使用。"""
    KEYWORDS.add(keywords, source)
    _wake_cognitive_loop()


def keyword_snapshot() -> tuple:
    """取出本轮应使用的关键词（pending 与 active 合并）。"""
    return KEYWORDS.merge()


# ========== 时间指代通道 ==========
# 理解层给出的时间枚举（latest/recent/earlier/any），供概念路做时间窗筛选。
# 只存最近一次：时间指代描述的是"当前这句话"的意图，跨轮沿用会失真。
_time_intent: str = "none"


def inject_time_intent(intent: str):
    """由消息处理层调用，记录本轮消息的时间指代意图。"""
    global _time_intent
    if intent:
        _time_intent = str(intent).strip().lower()
        _wake_cognitive_loop()


def consume_time_intent() -> str:
    """取出并重置时间指代（一次性，避免影响后续轮次）。"""
    global _time_intent
    intent = _time_intent
    _time_intent = "none"
    return intent


# ========== 当前输入通道 ==========
# 消息层把这一轮的整句输入放进来，供概念路做整句向量召回。
# 只存最近一次：整句描述的是"当前这句话"，跨轮沿用会把旧问题当成新问题。
_pending_user_input: str = ""


def inject_user_input(text: str):
    """由消息处理层调用，记录本轮用户输入的整句原文。"""
    global _pending_user_input
    if text:
        _pending_user_input = str(text).strip()
        _wake_cognitive_loop()


def consume_user_input() -> str:
    """取出并重置本轮整句输入（一次性）。"""
    global _pending_user_input
    text = _pending_user_input
    _pending_user_input = ""
    return text

# ========== 反刍抑制状态 ==========
_keyword_continuity: dict = {}                      # {关键词: 连续出现次数}
_inhibited_seeds: dict = {}                         # {种子节点ID: 剩余抑制轮数}
_inhibited_edges: dict = {}                         # {(src_id, tgt_id): 剩余抑制轮数}
_inhibited_keywords: dict = {}                      # {关键词: 剩余抑制轮数}


def _decay_inhibition() -> None:
    """推进一轮抑制计时，把到期的种子/边/关键词放出来。

    必须每轮调用一次，包括“无相关记忆，跳过本轮”这类提前 continue 的轮次。
    原先只在产出回复的轮末衰减：关键词被抑制后检索必然为空、那一轮直接跳过，
    计数永远等不到归零，信箱又把这些词原样回灌，认知循环就卡在空转里。
    """
    expired_seeds = 0
    for sid in list(_inhibited_seeds):
        _inhibited_seeds[sid] -= 1
        if _inhibited_seeds[sid] <= 0:
            del _inhibited_seeds[sid]
            expired_seeds += 1
    expired_edges = 0
    for edge in list(_inhibited_edges):
        _inhibited_edges[edge] -= 1
        if _inhibited_edges[edge] <= 0:
            del _inhibited_edges[edge]
            expired_edges += 1
    expired_keywords = 0
    for kw in list(_inhibited_keywords):
        _inhibited_keywords[kw] -= 1
        if _inhibited_keywords[kw] <= 0:
            del _inhibited_keywords[kw]
            expired_keywords += 1
    if expired_seeds > 0 or expired_edges > 0 or expired_keywords > 0:
        append_log(f"[反刍抑制] 解除：{expired_seeds} 个种子节点，{expired_edges} 条边，{expired_keywords} 个关键词已恢复")


# ========== 记事本回看通道（一次性）==========
# 读文件或写文件时，把文件内容留给下一轮作为特供记忆（pinned）呈现。
# 只在这一轮有效，用过即清；内容不进记忆库（不入库）。
_pending_note_memory: str = None

# 每轮扩散记录（注入抑制时记录当前轮使用的种子和边）
_current_round_seeds: list = []
_current_round_edges: list = []

# ========== 睡眠配置 ==========
# 睡眠时机不再由固定钟点决定，改由 core.biorhythm 的睡眠压力涌现。
# 该常量保留仅为兼容旧引用，不再参与睡眠判定。
DROWSY_MARGIN = 15              # 保留字段：兼容旧引用


def _get_drowsy_memory() -> str:
    """
    返回应注入的第一人称身体感受（睡前/刚醒），由生物钟状态生成。
    这是"内心感受"通道：让辉夜自己感到累，而不只是内部数值。
    只作为 verbalize 的 body_state 提示行，不写成记忆。
    """
    return BIORHYTHM.body_state_text()


def _strip_trailing_period(text: str) -> str:
    """去掉句末的一个句号。

    只处理末尾这一个"。"，句中的标点与其他收尾标点（？！）一律保留；
    放在入库与对话历史之前，保证记忆、历史、发送三者用的是同一份文本。
    """
    if text.endswith("。"):
        return text[:-1]
    return text

def retrieve_and_diffuse(keywords: list, max_memories: int = 10,
                         inhibited_seeds: set = None,
                         inhibited_edges: set = None) -> list:
    """
    关键词检索 + 受限BFS扩散，返回带时间标记的记忆片段列表。
    每个元素为 (real_timestamp, "[时间短语] 内容")。
    供 cognitive_loop 调用。
    inhibited_seeds: 被抑制的种子ID集合，检索后从候选种子中移除
    inhibited_edges: 被抑制的边集合 (src_id, tgt_id)，扩散时跳过
    """
    if not keywords:
        return []

    if inhibited_seeds is None:
        inhibited_seeds = set()
    if inhibited_edges is None:
        inhibited_edges = set()

    global _current_round_seeds, _current_round_edges

    # 精力调制思考深度：精力越低，检索面越窄、扩散越浅（想得浅一点）
    depth = BIORHYTHM.depth_factor()
    retr_k = max(2, round(5 * depth))
    max_mem = max(4, round(max_memories * depth))
    bfs_stamina = max(1.5, 3.0 * depth)
    bfs_topk = max(4, round(8 * depth))

    # 语义检索（faiss）
    seed_ids = []
    faiss_results = []
    for kw in keywords:
        similar = retrieve_similar(kw, k=retr_k)
        for score, mem in similar:
            if mem["id"] not in seed_ids:
                seed_ids.append(mem["id"])
            faiss_results.append((score, mem))

    # 精确关键词检索（词网）
    exact_results = retrieve_by_exact_keywords(keywords, k=retr_k)
    for score, mem in exact_results:
        if mem["id"] not in seed_ids:
            seed_ids.append(mem["id"])

    # 应用种子抑制过滤
    seed_ids = [sid for sid in seed_ids if sid not in inhibited_seeds]

    # BFS扩散（同时记录本轮遍历的边）
    _current_round_edges = []
    activated_memories = []
    if seed_ids:
        activated = pathfind_activation(seed_ids, max_stamina=bfs_stamina, top_k=bfs_topk,
                                        inhibited_edges=inhibited_edges,
                                        output_visited_edges=_current_round_edges)
        activated_memories = [(mem, score) for mem, score in activated]

    # 记录本轮实际使用的种子
    _current_round_seeds = list(seed_ids)

    # 合并扩散结果 + 检索结果
    combined = {}
    for mem, score in activated_memories:
        mem_id = mem["id"]
        content = mem["content"]
        if mem_id not in combined or score > combined[mem_id][0]:
            combined[mem_id] = (score, content, mem)

    for score, mem in faiss_results + exact_results:
        mem_id = mem["id"]
        content = mem["content"]
        if mem_id not in combined or score > combined[mem_id][0]:
            combined[mem_id] = (score, content, mem)

    # 排序、去重、截断
    sorted_mems = sorted(combined.values(), key=lambda x: x[0], reverse=True)
    seen_texts = set()
    final_mem_objects = []
    for score, content, mem in sorted_mems:
        if content not in seen_texts:
            seen_texts.add(content)
            final_mem_objects.append(mem)
        if len(final_mem_objects) >= max_mem:
            break

    # 添加时间标记
    from utils.time_phrases import get_relative_time_phrase

    timed_memories = []
    for mem in final_mem_objects:
        virtual_ts = mem.get("creation_time", 0)
        real_ts = clock.to_real_time(virtual_ts)
        phrase = get_relative_time_phrase(real_ts)
        timed_memories.append((real_ts, f"[{phrase}] {mem['content']}"))

    return timed_memories


def retrieve_by_concept(keywords: list, time_intent: str = "none",
                        query_text: str = "", top_k: int = 2) -> tuple:
    """概念定向检索：整句 + 关键词命中概念 → 取若干事件段 → 段内按时间倒序直读。

    与向量检索的区别在于段内不做相似度排序：概念已经把话题定死，
    段内记忆又是同一次交互里的连续内容，直接按时间读即可。
    最多带回 top_k 个概念（不再 first-match-wins），各概念的段合并去重。

    返回 (timed_memories, concept_names, degraded)：
      timed_memories 形如 [(real_ts, "[时间短语] 内容"), ...]
      concept_names 为命中的概念名列表；未命中时为空列表
      degraded 表示时间窗内无记录、已降级为"最近若干段"
    """
    q = str(query_text or "").strip()
    if not keywords and not q:
        return [], [], False

    from .concept_store import match_concepts, select_episodes, fetch_members
    from utils.time_phrases import get_relative_time_phrase

    try:
        matches = match_concepts(q, keywords, top_k=top_k)
    except Exception as e:
        append_log(f"[概念路] 概念匹配失败，跳过: {e}")
        return [], [], False
    if not matches:
        return [], [], False

    names = [m["name"] for m in matches]
    for m in matches:
        append_log(f"[概念路] 命中概念「{m['name']}」（{m['how']}）")
    append_log("[概念路] 命中 %d 个概念：%s" % (
        len(matches), "、".join(f"「{m['name']}」（{m['how']}）" for m in matches)))

    episodes = []
    seen_episode_ids = set()
    degraded = False
    for m in matches:
        try:
            selected, deg = select_episodes(m["id"], time_intent)
        except Exception as e:
            append_log(f"[概念路] 概念「{m['name']}」事件段选择失败，跳过: {e}")
            continue
        degraded = degraded or deg
        for ep in selected:
            if ep["id"] in seen_episode_ids:
                continue
            seen_episode_ids.add(ep["id"])
            episodes.append(ep)
    if not episodes:
        append_log(f"[概念路] 命中的概念下没有事件段，跳过: {names}")
        return [], names, degraded

    # 多概念合并后按时间倒序，保证段间顺序与单概念时一致
    episodes.sort(key=lambda e: e.get("end_time") or 0, reverse=True)
    if degraded:
        append_log(f"[概念路] 时间窗内无记录（意图={time_intent}），降级为最近 {len(episodes)} 段")

    try:
        members = fetch_members(episodes)
    except Exception as e:
        append_log(f"[概念路] 成员展开失败，跳过: {e}")
        return [], names, degraded

    timed = []
    seen_texts = set()
    for mem, real_ts in members:
        text = f"[{get_relative_time_phrase(real_ts)}] {mem['content']}"
        key = (round(float(real_ts), 3), text)
        if key in seen_texts:
            continue
        seen_texts.add(key)
        timed.append((real_ts, text))
    label = "、".join(names)
    append_log(f"[概念路] 概念「{label}」带回 {len(timed)} 条（{len(episodes)} 段，意图={time_intent}）")
    return timed, names, degraded


# 统一检索补充：相似度匹配之后再做分词概念命中与同段相邻记忆，不抢在主检索前。
TERM_CONCEPT_MIN_HITS = 1
TERM_TIME_MAX_GAP_SECONDS = 300.0
TERM_TIME_MAX_SPAN_SECONDS = 900.0
TERM_TIME_MAX_HOPS = 3
TERM_TIME_MAX_NEIGHBORS = 8


def _unified_post_similarity_supplement(query_text: str, keywords: list,
                                       seed_ids=None, limit: int = 6) -> list:
    """相似度检索后的统一存储补充（概念命中 + 同段时间邻居）。

    顺序：先在主路径完成相似度/关键词/BFS 检索，再用新存储做补充：
      1) 分词概念命中数 >= TERM_CONCEPT_MIN_HITS 的记忆；
      2) 从主检索种子与概念命中出发，沿 memory_time_edges 找同段记忆
         （gap_seconds 只做窗口筛选，不参与评分排序）。
    所有补入的记忆仍走统一 recall_weight 生命周期门槛并更新 access_memory。
    """
    try:
        from core import retrieval_store as RS
        from core.memory_engine import (
            memories, _load_memory_from_db, access_memory,
            recall_weight, RETRIEVAL_MIN_EFFECTIVE,
        )
    except Exception:
        return []
    try:
        hits = RS.concept_hits(
            query_text, keywords, min_hits=TERM_CONCEPT_MIN_HITS,
            limit=max(12, int(limit) * 3),
        )
    except Exception as e:
        append_log(f"[统一检索] 分词概念命中失败: {e}")
        hits = []

    now = clock.now()
    out = []
    seen_ids = set()

    def _accept(memory_id):
        if not memory_id or memory_id in seen_ids:
            return None
        seen_ids.add(memory_id)
        mem = memories.get(memory_id) or _load_memory_from_db(memory_id)
        if not mem or not mem.get("content"):
            return None
        if recall_weight(mem, now) < RETRIEVAL_MIN_EFFECTIVE:
            return None
        access_memory(memory_id)
        from utils.time_phrases import get_relative_time_phrase
        real_ts = clock.to_real_time(mem.get("creation_time", 0))
        return real_ts, f"[{get_relative_time_phrase(real_ts)}] {mem['content']}"

    hit_ids = []
    for entry in hits:
        mid = entry.get("memory_id")
        if not mid:
            continue
        pair = _accept(mid)
        if pair:
            hit_ids.append(mid)
            out.append(pair)
            if len(out) >= limit:
                return out

    seeds = []
    for mid in list(seed_ids or []) + hit_ids:
        if mid and mid not in seeds:
            seeds.append(mid)
    if seeds:
        try:
            neighbors = RS.expand_time_neighbors(
                seeds[:8],
                max_gap_seconds=TERM_TIME_MAX_GAP_SECONDS,
                max_span_seconds=TERM_TIME_MAX_SPAN_SECONDS,
                max_hops=TERM_TIME_MAX_HOPS,
                max_neighbors=TERM_TIME_MAX_NEIGHBORS,
            )
        except Exception as e:
            append_log(f"[统一检索] 同段时间邻居扩展失败: {e}")
            neighbors = []
        for item in neighbors:
            pair = _accept(item.get("memory_id"))
            if pair:
                out.append(pair)
                if len(out) >= limit:
                    break
    return out


def mask_brackets(text: str) -> str:
    """
    移除 text 中所有成对括号及其内部内容。
    支持：()、（）、[]、【】——中英文半角全角。
    未匹配的括号保留原样。
    """
    # 定义括号对（左->右）
    PAIRS = {
        '(': ')', '（': '）',
        '[': ']', '【': '】',
    }
    RIGHT_TO_LEFT = {v: k for k, v in PAIRS.items()}  # 右括号反查左括号

    stack = []          # 栈，记录每个左括号在结果串中的位置
    output = []         # 输出字符列表
    removal_ranges = [] # 待删除区间 [start, end]（含两端）

    for i, ch in enumerate(text):
        if ch in PAIRS:                     # 左括号
            stack.append(len(output))       # 记下当前位置（在 output 中的索引）
            output.append(ch)               # 暂时保留
        elif ch in RIGHT_TO_LEFT:           # 右括号
            if stack:                       # 有匹配的左括号
                left_pos = stack.pop()
                removal_ranges.append((left_pos, len(output)))
                output.append(ch)           # 暂时保留
            else:
                output.append(ch)           # 多余的右括号，保留
        else:
            output.append(ch)               # 普通字符

    # 栈中剩余未匹配的左括号位置（保留不删）
    unmatched = set(stack)

    # 构建最终结果
    result = []
    skip_until = -1
    for idx, ch in enumerate(output):
        if idx <= skip_until:
            continue
        # 检查是否在某个要删除的区间内
        removed = False
        for start, end in removal_ranges:
            if start <= idx <= end:
                skip_until = end
                removed = True
                break
        if not removed:
            result.append(ch)

    return ''.join(result)

def generate_response(user_input: str, current_speaker: str = None,
                      internal: bool = False) -> tuple:
    """
    同步回复逻辑（控制面板“伪造思考”等兼容入口）：
    1、预处理输入
    2、LLM拆解
    3、概念/语义/精确关键词检索 + 体力行走扩散
    4、LLM拼接
    5、把本轮输入与回复写入记忆

    返回 (reply, user_input, new_mem_ids, should_speak)：
      reply        —— 生成的文本（可能是内心独白）
      user_input   —— 原始输入（保持既有调用方兼容）
      new_mem_ids  —— **本轮**新建的记忆 ID 列表（按轮次返回，不依赖全局累加器）
      should_speak —— 本轮是否应把 reply 公开说出口；False 表示这是内心话，
                      调用方不应显示/发送，记忆里也已记为"我想"而非"我说"
      internal     —— True 表示伪造思考/内部推演：即使模型说 say=true，
                      也只记为"我想"，不当作对外发言
    """
    # 预处理
    #clear_log()     # 可选择不清空，不清空的话直接把这行注释掉
    user_input = user_input.replace("*","")     # 对输入进行预处理，防止污染，必要时可以注释这一行
    user_input = mask_brackets(user_input)      # 对输入进行预处理，防止污染，必要时可以注释这一行

    # 阶段A：LLM 拆解输入，拿到关键词、概念与时间指代
    mem_fragments, mode, new_state, keywords, concept, time_intent = decompose_input(user_input)
    keywords = list(keywords or [])

    # 更新对话状态
    if new_state:
        set_state(new_state)
        save_state()

    # 存储记忆（按模式设置半衰期），不去重。
    # 单条失败不能拖垮整轮对话：记录日志后继续，下一轮仍可再次写入。
    # 伪造思考/内部推演不是“别人告诉她的话”，不生成用户消息记忆。
    half_life = MODE_HALF_LIFE.get(mode, DEFAULT_HALF_LIFE)
    user_mem_ids = []
    if not internal:
        for frag in mem_fragments:
            try:
                user_mem_ids.append(create_memory(frag, half_life=half_life))
            except Exception as e:
                append_log(f"[CLI] 用户记忆入库失败: {frag[:40]} — {e}")
        if concept and user_mem_ids:
            try:
                from .concept_store import record_concept
                record_concept(concept, user_mem_ids, alias=user_input)
            except Exception as e:
                append_log(f"[概念层] 概念写入失败: {e}")

    # 同步路径也要把本轮输入交给后台认知循环。
    # 此前 CLI 只在这里算完一轮，概念层与关键词信箱完全收不到，
    # 后台循环因此“看不见”CLI 里发生过的对话。
    # 伪造思考/内部推演不走这里：由维护入口在回复与历史落盘后
    # 单独投递一次，避免额外触发一轮不受控的认知/发言。
    if not internal:
        try:
            inject_user_input(user_input)
            inject_time_intent(time_intent)
            merged_keywords = list(keywords)
            for kw in extract_keywords_jieba(user_input):
                if kw not in merged_keywords:
                    merged_keywords.append(kw)
            if merged_keywords:
                inject_keywords(merged_keywords, "generate_response")
        except Exception as e:
            append_log(f"[CLI] 关键词注入失败: {e}")

    # 阶段B：语义检索 + 精确关键词检索 + 体力行走式扩散（相似度优先）
    seed_ids = []
    faiss_results = []
    if keywords:
        for kw in keywords:
            try:
                similar = retrieve_similar(kw, k=5)
            except Exception as e:
                append_log(f"[检索] 向量检索失败（{kw}）: {e}")
                continue
            for score, mem in similar:
                if mem["id"] not in seed_ids:
                    seed_ids.append(mem["id"])
                faiss_results.append((score, mem))

    exact_results = []
    if keywords:
        try:
            exact_results = retrieve_by_exact_keywords(keywords, k=5)
        except Exception as e:
            append_log(f"[检索] 精确关键词检索失败: {e}")
        for score, mem in exact_results:
            if mem["id"] not in seed_ids:
                seed_ids.append(mem["id"])

    activated_memories = []
    if seed_ids:
        try:
            activated = pathfind_activation(seed_ids, max_stamina=3, top_k=8)
            activated_memories = [(mem, score) for mem, score in activated]
        except Exception as e:
            append_log(f"[扩散] 激活失败: {e}")

    # 合并：扩散结果 + 向量检索 + 精确关键词检索。
    # 旧实现里这段被复制了两遍，第二遍把 all_retrieved 重置成纯向量结果，
    # 精确关键词命中的记忆因此在合并前被丢掉，表现为“明明记得却搜不到”。
    combined = {}
    for mem, score in activated_memories:
        mem_id = mem["id"]
        if mem_id not in combined or score > combined[mem_id][0]:
            combined[mem_id] = (score, mem)

    for score, mem in faiss_results + exact_results:
        mem_id = mem["id"]
        if mem_id not in combined or score > combined[mem_id][0]:
            combined[mem_id] = (score, mem)

    # 阶段C：概念命中后置到相似度匹配之后（事件概念 + 统一存储分词概念/时间邻居）
    concept_memories = []
    try:
        concept_memories, _names, _degraded = retrieve_by_concept(
            keywords, time_intent, query_text=user_input, top_k=2
        )
    except Exception as e:
        append_log(f"[概念路] 同步检索失败: {e}")
    unified_pairs = _unified_post_similarity_supplement(
        user_input, keywords, seed_ids=seed_ids, limit=6
    )

    # 在生成带时间标记的记忆文本处
    from core.virtual_clock import clock
    from utils.time_phrases import get_relative_time_phrase

    def _content_key(text: str) -> str:
        return re.sub(r"^\[[^\]]+\]\s*", "", str(text or ""))

    timed_memories = []
    timestamps = []
    seen_contents = set()

    # 1) 相似度匹配结果优先
    sorted_mems = sorted(combined.values(), key=lambda x: x[0], reverse=True)
    for _score, mem in sorted_mems:
        if len(timed_memories) >= 10:
            break
        content = mem["content"]
        key = _content_key(content)
        if key in seen_contents:
            continue
        seen_contents.add(key)
        virtual_ts = mem.get("creation_time", 0)
        real_ts = clock.to_real_time(virtual_ts)
        phrase = get_relative_time_phrase(real_ts)
        timed_memories.append(f"[{phrase}] {content}")
        timestamps.append(real_ts)

    # 2) 概念命中与同段时间补充后置
    for real_ts, text in list(concept_memories[:6]) + list(unified_pairs):
        if len(timed_memories) >= 10:
            break
        key = _content_key(text)
        if key in seen_contents:
            continue
        seen_contents.add(key)
        timed_memories.append(text)
        timestamps.append(real_ts)

    # 阶段D：LLM 拼接回复（传入关键词作为指引）
    # 身体状态作为独立提示行，不再混进记忆列表（避免被排序/去重/随机轮次消耗）
    # 她自己的近期想法必须一起带上，CLI 才有连续的人格与上下文。
    short_pairs = SHORT_TERM.recent()
    pinned = [text for _, text in short_pairs]
    pinned_ts = [ts for ts, _ in short_pairs]
    result = verbalize(
        timed_memories, keywords, new_state, user_input,
        pinned=pinned, timestamps=timestamps, pinned_timestamps=pinned_ts,
        body_state=_get_drowsy_memory(),
    )
    reply = ""
    should_speak = False
    if isinstance(result, dict):
        reply = result.get("text", "")
        should_speak = bool(result.get("say", False))
    elif result:
        reply = str(result)
        should_speak = True

    if internal:
        # 伪造思考/内部推演：可以产生“想说的话”，但不当作对外发言。
        should_speak = False

    if reply:
        reply = reply.strip("“")
        reply = reply.strip("”")
        # 去掉句末句号（入库之前，只去末尾这一个）
        reply = _strip_trailing_period(reply)

        # 理解层的回复统一记为“我想”；say 只作为插件是否发送的参考。
        reply_memory = f"我想：{reply}"
        if OUTPUT_GUARD.is_repeat(reply):
            append_log(f"[重复抑制] CLI 回复近重复，未写入记忆：{reply[:40]}")
        else:
            OUTPUT_GUARD.add(reply)
            try:
                bot_mem_id = create_memory(reply_memory, dedup=True, dedup_window=300.0)
            except Exception as e:
                bot_mem_id = None
                append_log(f"[CLI] 回复记忆入库失败: {reply[:40]} — {e}")
            if bot_mem_id:
                user_mem_ids.append(bot_mem_id)
                if len(user_mem_ids) > 1:
                    try:
                        add_link(user_mem_ids[0], bot_mem_id, 0.8, "causal")
                    except Exception as e:
                        append_log(f"[CLI] 回复记忆建链失败: {e}")
                # 与全局认知循环一致：回复追加到最近概念，方便以后
                # “你上次说什么”一类问题把她说过的话也召回。
                try:
                    from .concept_store import append_member, get_last_concept_id
                    last_cid = get_last_concept_id()
                    if last_cid:
                        append_member(last_cid, bot_mem_id)
                except Exception as e:
                    append_log(f"[概念层] 回复追加失败: {e}")
            # 与全局认知循环一致：自己的近期想法进入 4~6 条短期窗口。
            SHORT_TERM.add_thought(reply, False)
    return reply, user_input, user_mem_ids, should_speak

def reset_dialogue():
    reset_state()

# ====== 附加功能：QQ接口 ======

import asyncio
from typing import Tuple, List

# process_dialogue 已移除：它唯一的调用方是控制面板的"对话测试"页，
# 该页已随 F10 删除。CLI（main.py）直接调用 generate_response。


def request_graceful_stop():
    """
    请求认知循环在完成当前轮次后优雅停止。
    当前轮会正常输出回复，但跳过复搜步骤，然后退出。
    """
    global _graceful_stop, _cognitive_running
    _graceful_stop = True
    _cognitive_running = False  # 阻止在空闲时启动新的一轮


def is_cognitive_running() -> bool:
    """全局认知循环是否处于运行状态；插件动作层用它判断是否还该继续动手。"""
    return bool(_cognitive_running)


def _select_dialogue_window(history: list, dialogue_count: int) -> list:
    """兼容旧调用保留：按“最近 N 条他人消息”定位对话窗口。

    新的认知循环已经不再使用这个窗口：
      - 短期记忆只保留她自己的 4~6 条近期想法（core/short_term.py）；
      - 插件内容通过 AppContext 传入（core/apps.py）。
    函数保留给历史测试与外部调用方，避免一次性删除造成兼容问题。
    """
    other_idx = [i for i, m in enumerate(history) if m.get("sender") != BOT_NAME]
    if not other_idx:
        return []
    # 他人消息足够时取倒数第 dialogue_count 条的起始位置；
    # 不足时退回到第一条他人消息，保证窗口从对话真正开始处起算。
    anchor = other_idx[-dialogue_count] if len(other_idx) >= dialogue_count else other_idx[0]
    return history[anchor:]


def _resolve_target_group(fallback: str) -> str:
    """解析本轮主动发言的目标（兼容无插件的旧调用路径）。

    插件通道会用自己的 resolve_target（例如 QQ 动态读取 active_group_id）；
    这里只在没有 channel 时兜底，直接读配置，避免认知层反向依赖平台模块。
    """
    try:
        from config.api_config import config as _cfg
        current = str(_cfg.get("active_group_id") or "").strip()
        if current:
            return current
    except Exception:
        pass
    return fallback


def _send_kwargs_for(send_func, kwargs: dict) -> dict:
    """按发送函数的真实签名裁剪可选参数。

    send_func 可能是旧签名的自定义/测试发送函数，直接传 reply_msg_id/at_qq
    会抛 TypeError。这里用签名过滤而不是 try/except 重试：发送中途抛 TypeError
    时消息可能已经发出，重试会造成重复发言。
    """
    try:
        params = inspect.signature(send_func).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


class _LegacyChannel:
    """没有插件时，把旧的 send_func/media_send_func 包成行为通道。

    只保留最基础的发送能力；@/引用属于 QQ 插件的平台语义，由插件通道提供。
    这层用于 CLI 调试、旧测试与外部调用方的平滑迁移。
    """

    plugin_id = "legacy"
    source = "QQ"

    def __init__(self, send_func=None, media_send_func=None):
        self.send_func = send_func
        self.media_send_func = media_send_func

    def llm_profile(self):
        # None 表示走全局 primary 模型（旧行为）
        return None

    def resolve_target(self, fallback=None):
        return _resolve_target_group(fallback)

    def outbound_options(self, target):
        return {}

    async def send_text(self, target, text, **kwargs) -> bool:
        if not self.send_func:
            return False
        return await self.send_func(target, text, **_send_kwargs_for(self.send_func, kwargs))

    async def send_media(self, target, path, as_sticker: bool = False) -> bool:
        if not self.media_send_func:
            return False
        return await self.media_send_func(target, path, as_sticker=as_sticker)

    def emit_outbound(self, text, kind: str = "text"):
        from utils.event_bus import BUS
        BUS.message.emit(BOT_NAME, text, self.source)


def _emit_outbound(channel, text, kind: str = "text"):
    """把行为结果广播给面板；来源跟随当前软件，无插件时用 Core。"""
    if channel is not None:
        try:
            channel.emit_outbound(text, kind)
            return
        except Exception as e:
            append_log(f"[认知循环] 行为通道广播失败: {e}")
    source = "Core"
    try:
        plugin = APP_CONTEXT.current_plugin()
        if plugin is not None:
            source = plugin.label or plugin.plugin_id or source
    except Exception:
        pass
    from utils.event_bus import BUS
    BUS.message.emit(BOT_NAME, text, source)


def _round_channel(default_channel=None):
    """本轮行为通道。

    本地聊天室模式直接使用本地通道：终端只聊天，不实例化任何插件，
    也不检查软件是否打开（CLI 不启动插件服务）。
    非本地模式：打开软件时跟随当前软件，否则用调用方给的默认通道。
    """
    if _local_chat_active and _local_channel is not None:
        return _local_channel
    try:
        if APP_CONTEXT.any_app_open():
            return APP_CONTEXT.current_channel()
    except Exception:
        pass
    if default_channel is not None:
        return default_channel
    return _local_channel


def _resolve_send_target(round_channel, fallback=None):
    """解析本轮可发送目标；没有通道/对话/发送能力时返回空目标。"""
    if round_channel is None:
        return "", False
    try:
        target = round_channel.resolve_target(fallback)
    except Exception:
        target = ""
    can_send = getattr(round_channel, "send_func", True) is not None
    return (str(target or ""), can_send)


def _consume_note_memory():
    """取出并清空记事本回看通道，返回 (内容, 真实时间戳)；无内容时返回 (None, None)。

    一次性：取走即清，保证文件内容只在紧接着的下一轮出现一次，且不进记忆库。
    """
    global _pending_note_memory
    if not _pending_note_memory:
        return None, None
    mem = _pending_note_memory
    _pending_note_memory = None
    return mem, clock.to_real_time(clock.now())


def _thought_ngrams(text: str, size: int = 2) -> set:
    content = re.sub(r"^\[[^\]]+\]\s*", "", str(text or ""))
    content = content.replace("我想：", "").replace("我说：", "")
    content = re.sub(r"[\W_]+", "", content, flags=re.UNICODE)
    if len(content) <= size:
        return {content} if content else set()
    return {content[i:i + size] for i in range(len(content) - size + 1)}


def _seed_repeats_recent(text: str) -> bool:
    """种子是否只是最近几轮想法的换皮重复。

    反刍抑制能拦住关键词，但如果随机种子又抽到刚写下的同一条想法，
    下一轮仍会原样复述。这里按 2-gram 相似度挡掉近重复种子。
    """
    current = _thought_ngrams(text)
    if not current:
        return False
    try:
        if OUTPUT_GUARD.is_repeat(text):
            return True
    except Exception:
        pass
    try:
        recent = SHORT_TERM.texts()
    except Exception:
        return False
    for item in recent:
        other = _thought_ngrams(item)
        if not other:
            continue
        union = current | other
        if union and len(current & other) / len(union) >= 0.85:
            return True
    return False


def _seed_conflicts_with_reality(text: str) -> bool:
    """记忆里的未读状态和当前软件状态相反时，不要拿它当种子。

    记忆只是当时看到的状态，重启/读完后会过时：没有未读时还念叨
    “99条未读”，或明明有未读却记着“没有未读”，都会让辉夜对现实判断
    失真。这里只挡与当前未读状态直接矛盾的念头，不碰普通话题。
    """
    content = str(text or "")
    if "未读" not in content:
        return False
    try:
        statuses = APP_CONTEXT.prompt_state()
    except Exception:
        return False
    if not statuses:
        return False
    unread = sum(max(0, int(item.get("unread") or 0)) for item in statuses)
    if unread <= 0:
        return True
    return bool(re.search(r"(?:没有|没|无)\s*未读|(?<!\d)(?:0|零)\s*条未读", content))


def _pick_seed_text() -> str | None:
    """取一条记忆当检索种子：优先浅层意识池，池空或内容缺失时退回随机记忆。

    返回截断到 50 字的内容；记忆库为空或只剩与当前软件状态矛盾的
    未读旧念头时返回 None。
    """
    from .memory_engine import get_random_memory_id, get_memory_content, access_memory
    candidates = list(_shallow_pool)
    random.shuffle(candidates)
    for mem_id in candidates[:20]:
        content = get_memory_content(mem_id)
        if (content
                and not _seed_conflicts_with_reality(content)
                and not _seed_repeats_recent(content)):
            return content[:50]
    for _ in range(8):
        mem_id = get_random_memory_id()
        if not mem_id:
            break
        content = get_memory_content(mem_id)
        if (content
                and not _seed_conflicts_with_reality(content)
                and not _seed_repeats_recent(content)):
            access_memory(mem_id)
            return content[:50]
    return None


async def _run_action_decision(loop, thought_text, should_speak, talk_sent,
                               keywords, media_send_func, target_group_id,
                               context_hint: str = "", channel=None,
                               reasoning: str = ""):
    """执行一次动作抉择并落实动作。返回描述字符串（无动作时返回 None）。

    抉择本身是同步 LLM 调用，放进线程池执行；语义上仍属于本轮的最后一步。
    channel 为插件行为通道；为 None 时退化为旧的 send_func/media_send_func。
    软件未打开时，行为模型不参与；打开软件由本地 AppRouter 负责。
    """
    from .action_layer import decide_action, action_enabled, APP_ACTIONS
    from .llm_interface import add_to_history

    global _pending_note_memory

    # 已收到停止信号：不再发起新的 LLM 抉择，让本轮尽快收尾。
    # 抉择一轮最多要连发 5 次 API 请求（翻页），会把关停拖住。
    if _graceful_stop:
        return None

    # 本地聊天室只收发文字：不读软件状态、不实例化插件、不进入动作决策。
    if channel is not None and getattr(channel, "local_chat", False):
        return None

    if not action_enabled():
        return None

    # 本轮手里有没有可用的东西：收藏、刚收到的媒体、记事本，或软件状态
    # 记事本允许从零开始写，故开启时即便收藏为空也值得询问一次
    from . import asset_library as ASSETS
    from .action_layer import note_enabled
    apps = APP_CONTEXT.prompt_state()
    open_apps = [app for app in apps if app.get("open")]
    # 行为模型只在有软件可用时参与；打开/退出软件由本地 AppRouter 负责。
    # “可动手”的工具型软件（电脑/虚拟桌面）不要求先打开：
    # 它由 app_do 任务自己启动工作区，不算绕过本地门控。
    action_apps = open_apps + [
        app for app in apps if app.get("actionable") and not app.get("open")
    ]
    # 之前 has_app_action 恒为 True，导致只要有任何软件打开就每轮必问动作层，
    # 同一动作因此容易被反复触发。现在只有“本轮确有新信息”才算主动作。
    pending = ASSETS.list_pending()
    spoke_now = bool(talk_sent)
    note_changed = bool(_pending_note_memory)
    extra_actions = {}
    try:
        from plugins import registry as _plugin_registry
        # 额外动作可能来自“技能”这类工具插件（不在软件清单里），
        # 所以遍历所有已启用插件，而不只是当前打开/可动手的软件。
        for plugin_id in _plugin_registry.plugin_ids():
            plugin = _plugin_registry.get_plugin(plugin_id)
            if plugin is None or not getattr(plugin, "enabled", False):
                continue
            if not (getattr(plugin, "is_app", False) or plugin.available_for_actions()):
                continue
            extra_actions.update(plugin.extra_actions() or {})
    except Exception:
        extra_actions = {}
    if not action_apps and not extra_actions:
        return None
    if not (ASSETS.available_kinds() or pending or note_enabled() or action_apps or extra_actions):
        return None

    # 调用门槛：不再因为“有 keywords”就每轮都问一次动作层。
    # 旧条件是 `talk_sent or keywords`，而关键词几乎每轮都有，等价于每轮必调。
    # 现在只有三种情形会问：
    #   1) 本轮收到新媒体（可能想收藏）；
    #   2) 记事本刚被读写过（可能想继续整理）；
    #   3) 刚说过话；没说上话的轮次只按 action_spontaneous_prob 小概率触发。
    action_intent = _looks_like_action_intent(thought_text, context_hint)
    if not pending and not note_changed and not spoke_now and not action_intent:
        try:
            from config.api_config import config as _cfg
            prob = float(_cfg.get("action_spontaneous_prob", 0.25))
        except (TypeError, ValueError):
            prob = 0.25
        if random.random() > max(0.0, min(1.0, prob)):
            return None
    elif action_intent and not (pending or note_changed or spoke_now):
        append_log("[动作抉择] 检测到动作意图，本轮主动询问动作模型")

    # 动作模型属于“当前打开的软件”；没有打开软件时沿用通道的默认动作模型。
    try:
        fallback_profile = channel.action_llm_profile() if channel is not None else None
        profile = APP_CONTEXT.action_llm_profile(fallback=fallback_profile)
    except Exception as e:
        append_log(f"[动作抉择] 读取当前软件行为模型失败，回落 primary: {e}")
        profile = None
    try:
        fallback_reasoning = bool(channel and channel.action_include_reasoning())
        use_reasoning = APP_CONTEXT.action_include_reasoning(fallback=fallback_reasoning)
        language_trace = reasoning if use_reasoning else ""
    except Exception:
        language_trace = ""
    # 只有当前通道真的能把媒体发出去（软件已打开且停在可用对话）时，
    # 才把 image/sticker 发送类动作提供给动作模型；收藏类 save_* 不受影响。
    allow_media_send = False
    if channel is not None and not getattr(channel, "local_chat", False):
        try:
            target = channel.resolve_target(target_group_id)
        except Exception:
            target = None
        if target:
            if hasattr(channel, "media_send_func"):
                allow_media_send = channel.media_send_func is not None
            else:
                allow_media_send = callable(getattr(channel, "send_media", None))
    elif media_send_func is not None and target_group_id:
        allow_media_send = True
    result = await loop.run_in_executor(
        None, lambda: decide_action(
            thought_text=thought_text,
            should_speak=should_speak,
            said_text=thought_text if talk_sent else "",
            keywords=keywords,
            context_hint=context_hint or ("刚刚有人在群里说话" if keywords else ""),
            profile=profile,
            apps=action_apps,
            language_trace=language_trace,
            extra_actions=extra_actions,
            allow_media_send=allow_media_send,
        )
    )
    if not result:
        return None
    action = result.get("action")
    if not action or action == "none":
        return None
    detail = result.get("detail") or ""
    if action in ("image", "sticker") and not allow_media_send:
        append_log("[动作抉择] 没有可用的媒体发送通道，放弃")
        return None

    # 软件正在执行上一个任务时，不再接受新的 app_do。
    # 语言层每轮都会看到旧回执和旧念头；如果只靠提示词约束，
    # 它会把同一件事换个说法再交一次，动作层就重复前面的动作。
    if action == "app_do":
        target_id = str(result.get("app_id") or "").strip()
        actionable = [app for app in action_apps if app.get("actionable")]
        if target_id:
            busy = any(
                str(app.get("id") or "") == target_id and app.get("busy")
                for app in actionable
            )
        else:
            busy = bool(actionable) and all(
                bool(app.get("busy")) for app in actionable
            )
        if busy:
            append_log("[动作抉择] 跳过 app_do：软件正在执行上一个任务，等回执")
            return None

    # app_do 与媒体发送保留动作签名冷却；软件动作交给通用动作阀，
    # 它会在“界面/上下文确实变化”时允许合法重复（例如重新打开有 NEW 的会话）。
    if action in ("app_do", "image", "sticker", "send_clipboard"):
        if action == "app_do":
            signature = "app_do:" + "".join(str(result.get("task") or "").split()).lower()
        elif action == "send_clipboard":
            signature = "send_clipboard"
        else:
            entry = result.get("entry") or {}
            signature = f"{action}:{entry.get('id') or result.get('detail') or ''}"
        # app_do 的重交窗口短一些：失败后换个准确名字应该尽快能重试；
        # 图片/表情/剪贴板仍保留原来的 90 秒防连发。
        ttl = 30.0 if action == "app_do" else 90.0
        if ACTION_GUARD.is_duplicate(signature, ttl=ttl):
            append_log(f"[重复抑制] 动作刚做过，跳过：{signature[:60]}")
            return None
        ACTION_GUARD.add(signature)

    # -------- 软件动作：打开/关闭软件、点开对话、翻看更早 --------
    if action in APP_ACTIONS:
        valve_intent = None
        valve_state_token = ""
        if action not in ("app_do", "send_clipboard", "cancel_desktop"):
            try:
                valve_state_token = valve_state(*APP_CONTEXT.texts())
            except Exception:
                valve_state_token = ""
            valve_intent = ActionIntent(
                action=action,
                target=str(
                    result.get("conversation") or result.get("id")
                    or result.get("app_id") or result.get("url")
                    or result.get("media_id") or result.get("bvid") or ""
                ),
                payload=str(
                    result.get("task") or result.get("request")
                    or result.get("detail") or ""
                ),
                goal_id="cognition",
                user_override=bool(result.get("repeat_override")),
            )
            verdict = ACTION_VALVE.check(valve_intent, valve_state_token)
            if verdict.decision in ("block", "abort"):
                append_log(f"[动作阀] 阻止 {action}：{verdict.reason}")
                return None
            if verdict.decision == "replan":
                ACTION_VALVE.mark_replan("cognition")
                append_log(f"[动作阀] 要求换动作：{action}（{verdict.reason}）")
                return None
            if verdict.decision == "wait" and verdict.delay > 0:
                await asyncio.sleep(min(2.0, verdict.delay))
        outcome = await APP_CONTEXT.execute(action, result)
        if valve_intent is not None:
            ACTION_VALVE.record(
                valve_intent, valve_state_token,
                ok=bool(outcome) and not str(outcome).startswith(("失败", "没有", "找不到")),
                detail=str(outcome or "")[:200],
            )
        if outcome:
            append_log(f"[动作抉择] 软件动作 {action}: {outcome}")
            return outcome
        return None

    # -------- 发送类：把描述直接补进历史记忆 --------
    if action in ("image", "sticker"):
        entry = result.get("entry") or {}
        path = entry.get("path")
        kind = entry.get("kind") or ASSETS.IMAGE
        tag = "图片" if kind == ASSETS.IMAGE else "表情包"
        if not path:
            return None
        # 目标由插件通道动态解析（QQ 插件会重新读取 active_group_id）
        target_group = (
            channel.resolve_target(target_group_id) if channel is not None
            else _resolve_target_group(target_group_id)
        )
        if not target_group:
            append_log("[动作抉择] 没有可用的发送目标，放弃")
            return None
        # 按类型走对应发送方式：表情包需带 sub_type，否则 QQ 会当普通图片显示
        if channel is not None:
            ok = await channel.send_media(target_group, path, as_sticker=(kind == ASSETS.STICKER))
        elif media_send_func is not None:
            ok = await media_send_func(target_group, path, as_sticker=(kind == ASSETS.STICKER))
        else:
            append_log("[动作抉择] 没有可用的媒体发送通道，放弃")
            return None
        if not ok:
            append_log("[动作抉择] 媒体发送失败，未记入历史")
            return None
        ASSETS.mark_sent(kind, detail, record_id=str(entry.get("id") or ""))
        measure = "张" if kind == ASSETS.IMAGE else "个"
        create_memory(f"我发了{measure}{tag}，内容是：{detail}")
        add_to_history(None, None, f"（我发了{measure}{tag}，内容是：{detail}）")
        _emit_outbound(channel, f"[{tag}] {detail}", "media")
        # 行为执行结果进入软件上下文：下一轮作为 pinned 记忆被语言层看到。
        APP_CONTEXT.remember(f"我刚发了{measure}{tag}，内容是：{detail}")
        return f"发送{tag}: {detail}"

    # -------- 收藏类 --------
    if action in ("save_image", "save_sticker"):
        if not result.get("added"):
            return None
        # 以实际入库的类型为准（暂存时可能按真实格式重新归类）
        saved = result.get("saved") or {}
        kind = saved.get("kind") or (ASSETS.IMAGE if action == "save_image" else ASSETS.STICKER)
        tag = "图片" if kind == ASSETS.IMAGE else "表情包"
        measure = "张" if kind == ASSETS.IMAGE else "个"
        favorite_mem_id = create_memory(f"我收藏了{measure}{tag}，内容是：{detail}")
        # 收藏这件事紧贴在被收藏的图片记忆之后：同一时间戳 + 因果边，
        # 让记忆图里“我看到这张图”与“我把它收下了”连成一段，而不是散落两处。
        for media_mem_id in (result.get("memory_ids") or []):
            try:
                add_link(media_mem_id, favorite_mem_id, 1.0, "causal")
            except Exception as e:
                append_log(f"[认知循环] 收藏记忆建链失败: {e}")
        add_to_history(None, None, f"（我收藏了{measure}{tag}，内容是：{detail}）")
        _emit_outbound(channel, result.get("reply") or f"（收下了这个{tag}）", "media")
        APP_CONTEXT.remember(f"我收藏了{measure}{tag}，内容是：{detail}")
        return f"收藏{tag}: {detail}"

    # -------- 记事本：写入/修改/删除/翻开，内容留给下一轮特供记忆（不入库）--------
    if action in ("write_txt", "edit_txt", "delete_txt", "read_txt"):
        name = result.get("note_name") or ""
        text = result.get("note_text") or ""
        # 行为记录与"全文回看"解耦：文件被改成空时，行为仍要留痕。
        if text:
            # 形如：[现在]我打开了我写的“xxx”文件，内容是：xxx
            _pending_note_memory = f"[现在]我打开了我写的“{name}”文件，内容是：{text}"
        elif action == "read_txt":
            return None

        if action == "write_txt":
            written = result.get("written") or ""
            suffix = "（内容过长，已截断）" if result.get("truncated") else ""
            create_memory(f"我在记事本「{name}」里写下：{written}{suffix}")
            add_to_history(None, None, f"（我在记事本「{name}」里写下：{written}{suffix}）")
            _emit_outbound(channel, f"[笔记] {written}", "note")
            APP_CONTEXT.remember(f"我在记事本「{name}」里写下：{written}{suffix}")
            return f"写笔记: {name}"

        if action == "edit_txt":
            # 修改既有条目：记下"改了什么"，便于日后追溯（伦理上改动需留痕）
            old_text = result.get("old_text") or ""
            new_text = result.get("new_text") or ""
            create_memory(f"我把记事本「{name}」里的「{old_text}」改成了「{new_text}」")
            add_to_history(None, None, f"（我把记事本「{name}」里的「{old_text}」改成了「{new_text}」）")
            _emit_outbound(channel, f"[笔记] {new_text}", "note")
            APP_CONTEXT.remember(f"我把记事本「{name}」里的「{old_text}」改成了「{new_text}」")
            return f"改笔记: {name}"

        if action == "delete_txt":
            old_text = result.get("old_text") or ""
            create_memory(f"我把记事本「{name}」里的「{old_text}」划掉了")
            add_to_history(None, None, f"（我把记事本「{name}」里的「{old_text}」划掉了）")
            _emit_outbound(channel, f"[笔记] 划掉了：{old_text}", "note")
            APP_CONTEXT.remember(f"我把记事本「{name}」里的「{old_text}」划掉了")
            return f"删笔记行: {name}"

        append_log(f"[认知循环] 记事本「{name}」内容已载入下一轮特供记忆")
        return f"翻开笔记: {name}"

    return None


async def cognitive_loop(send_func=None, target_group_id: str = None, media_send_func=None,
                         channel=None):
    """
    永续认知循环 —— 全局唯一的“默认模式网络”，与插件服务解耦。
    无论是否有用户输入，循环始终运行：
      消费队列关键词 → 本地检索/扩散 → 全局语言模型(生成想法 + say 意图)
      → 存入记忆 → 回复jieba分词入队 → 检查新消息 → 循环

    关键词来源：上一轮的回复（心理活动或发送消息）与接收到的消息，
    均以 jieba 搜索引擎模式分词后进入消费队列，每轮取空队列处理全部关键词。

    语言模型始终是全局 primary（意识连续性）；插件不再提供语言模型。
    channel 只是兼容旧调用（CLI/测试）的默认通道；正式运行时由本轮
    “当前打开的软件”动态决定行为通道。没有打开软件时不发送任何消息。
    """
    global _keyword_queue, _shallow_pool, _cognitive_running, _graceful_stop
    global _keyword_continuity, _inhibited_seeds, _inhibited_edges, _inhibited_keywords
    global _pending_note_memory
    global _wake_loop, _wake_event

    from .llm_interface import add_to_history
    # 强制转向分支要按 ID 取记忆内容，必须在本函数作用域内可见
    from .memory_engine import memories, access_memory, get_memory_content

    # 重置停止标志和抑制状态，允许新会话启动
    _graceful_stop = False
    _cognitive_running = True
    _pending_note_memory = None
    _keyword_continuity.clear()
    _inhibited_seeds.clear()
    _inhibited_edges.clear()
    _inhibited_keywords.clear()
    _keyword_queue.clear()
    KEYWORDS.clear()
    _clear_chat_messages()
    SHORT_TERM.clear()
    APP_CONTEXT.clear()
    APP_ROUTER.reset()
    # 认知层动作也走同一套动作阀；这个 goal 随认知循环启动/重启而重置。
    ACTION_VALVE.begin_goal(
        "cognition", text="认知动作",
        deadline=30 * 24 * 3600, max_actions=100000,
        max_replans=1000, max_no_progress=2,
    )
    current_keywords = []

    # 唤醒信号：消息/关键词注入线程通过 _wake_cognitive_loop() 立即打断休眠。
    loop = asyncio.get_event_loop()
    with _wake_lock:
        _wake_loop = loop
        _wake_event = asyncio.Event()

    async def _nap(seconds: float):
        """可被输入唤醒的休眠；没有新输入时按 seconds 正常走完。

        用 asyncio.sleep 作为计时任务（而不是只等 Event），
        这样测试里 patch asyncio.sleep 时仍能按轮次推进；
        新输入到来时 Event 先完成，计时任务被取消。
        """
        event = _wake_event
        if event is None:
            await asyncio.sleep(seconds)
            return
        sleeper = asyncio.ensure_future(asyncio.sleep(max(0.1, seconds)))
        waiter = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait(
                {sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (sleeper, waiter):
                if not task.done():
                    task.cancel()
            for task in (sleeper, waiter):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            event.clear()

    # 兼容旧调用：只有显式给了发送回调/通道时才保留默认通道。
    # 正式全局循环不传这些参数，因此没有打开软件时不会主动发言。
    default_channel = channel
    if default_channel is None and (send_func is not None or media_send_func is not None):
        default_channel = _LegacyChannel(
            send_func=send_func, media_send_func=media_send_func,
        )

    append_log("="*40)
    append_log("[认知循环] 全局认知循环启动（语言模型：primary；"
               "行为模型随当前打开的软件）")
    append_log("="*40)

    while not _graceful_stop:
        # 睡眠暂停：由生物钟的睡眠压力涌现判定，而非固定钟点。
        # 入睡后当前轮会自然跑完，从下一轮开始挂起，直到精力恢复自然醒来。
        BIORHYTHM.tick()
        if BIORHYTHM.is_asleep():
            append_log("[认知循环] 生物钟判定已入睡，认知循环挂起")
            while not _graceful_stop and BIORHYTHM.is_asleep():
                await asyncio.sleep(5)
                BIORHYTHM.tick()
            append_log("[认知循环] 自然醒来（或被唤醒），认知循环恢复")
            # 醒来即清掉睡前残留：睡前关键词、上一轮回复、反刍计数都不该带进新的一觉。
            KEYWORDS.clear()
            _keyword_queue.clear()
            SHORT_TERM.clear()
            OUTPUT_GUARD.clear()
            ACTION_GUARD.clear()
            APP_CONTEXT.clear()
            APP_ROUTER.reset()
            current_keywords = []
            _keyword_continuity.clear()
            _inhibited_seeds.clear()
            _inhibited_edges.clear()
            _inhibited_keywords.clear()
            continue

        try:
            loop = asyncio.get_event_loop()

            # 抑制计时每轮推进一次，跳过本轮（检索为空）的轮次也算一轮
            _decay_inhibition()

            # 软件状态每轮刷新：未打开时只留下“某软件有 N 条未读”的提醒；
            # 打开后由插件把对话内容作为 AppContext 条目送进来。
            # 本地聊天室不碰插件：跳过刷新，避免实例化/轮询任何插件。
            if not _local_chat_active:
                try:
                    APP_CONTEXT.refresh()
                except Exception as e:
                    append_log(f"[认知循环] 刷新软件状态失败: {e}")

            # 本地软件门控：打开/退出软件由本地层决定，不经过插件动作 LLM。
            # 打开后软件内容会立即进入 AppContext，供本轮语言思考使用。
            # 本地聊天室模式不跑这一层：终端聊天不需要后台去开 QQ/微信。
            if not _local_chat_active:
                try:
                    statuses = APP_CONTEXT.prompt_state()
                    decision = await loop.run_in_executor(
                        None,
                        APP_ROUTER.tick,
                        statuses,
                        SHORT_TERM.texts(),
                        APP_CONTEXT.last_content_ts(),
                    )
                    if decision:
                        outcome = await APP_CONTEXT.execute(decision.get("action"), decision)
                        append_log(f"[认知循环] 软件门控: {decision} → {outcome}")
                except Exception as e:
                    append_log(f"[认知循环] 软件门控异常: {e}")

            # 本轮行为通道：打开软件后跟随该软件插件；没打开软件时为空。
            # 语言模型不随通道改变，仍由下面的全局 primary 完成。
            round_channel = _round_channel(default_channel)

            # ============================
            # Step 1: 合并关键词信箱（追加，而不是整批替换）
            # ============================
            while _keyword_queue:
                kws = _keyword_queue.popleft()
                KEYWORDS.add(kws, "queue")

            merged_keywords, kw_sources = keyword_snapshot()
            if merged_keywords:
                current_keywords = merged_keywords
                src_note = ""
                if kw_sources:
                    src_note = "（" + "，".join(f"{k}:{v}" for k, v in kw_sources.items()) + "）"
                append_log(f"[认知循环] 合并关键词{src_note}: {current_keywords}")

            # ============================
            # Step 2: 若无关键词，从记忆库取种子（线程安全）
            # ============================
            if not current_keywords:
                if _has_pending_chat():
                    # 对方刚说的一句话即使没有提取出关键词，也必须进入本轮思考；
                    # 否则它会被“随机种子”挤掉，变成答非所问。
                    append_log("[认知循环] 无关键词，但有一句刚收到的话，继续本轮")
                else:
                    seed_text = _pick_seed_text()
                    if seed_text:
                        current_keywords = [seed_text]
                        append_log(f"[认知循环] 无新消息，随机种子: {seed_text[:30]}...")
                    elif APP_CONTEXT.has_context():
                        # 没有检索种子，但软件有未读提醒/打开着；仍然要进入行为思考，
                        # 否则动作层永远没有机会“打开软件”。
                        append_log("[认知循环] 无关键词/种子，但软件上下文存在，继续本轮")
                    else:
                        await _nap(10)
                        continue

            # ============================
            # 阶段0：过滤被抑制的关键词
            # ============================
            if current_keywords and _inhibited_keywords:
                old_len = len(current_keywords)
                current_keywords = [kw for kw in current_keywords if kw not in _inhibited_keywords]
                if len(current_keywords) < old_len:
                    append_log(f"[反刍抑制] 过滤 {old_len - len(current_keywords)} 个被抑制关键词，剩余: {current_keywords}")
                    # 被抑制的词不能留在信箱里：下一轮合并会把它们原样带回，形成空转
                    KEYWORDS.retain(current_keywords)
                    if not current_keywords:
                        # 全被抑制光了，检索必然为空；换一个新种子，别硬跑空轮
                        seed_text = _pick_seed_text()
                        if seed_text:
                            current_keywords = [seed_text]
                            append_log(f"[反刍抑制] 关键词全部被抑制，改用新种子: {seed_text[:30]}...")

            # ============================
            # 阶段1：更新关键词计数器，检测反刍
            # ============================
            if current_keywords:
                # 添加上轮不存在的关键词
                for kw in current_keywords:
                    _keyword_continuity[kw] = _keyword_continuity.get(kw, 0) + 1
                # 删除本轮不存在的旧关键词
                for kw in list(_keyword_continuity):
                    if kw not in current_keywords:
                        del _keyword_continuity[kw]

                # 检测反刍
                is_ruminating = any(
                    count >= RUMINATION_THRESHOLD
                    for kw, count in _keyword_continuity.items()
                )
            else:
                is_ruminating = False

            # ============================
            # 阶段2：抑制触发（强制转向）
            # ============================
            if is_ruminating:
                triggered_kws = [kw for kw, count in _keyword_continuity.items()
                                 if count >= RUMINATION_THRESHOLD]
                for kw in triggered_kws:
                    append_log(f"[反刍抑制] 检测到关键词重复: '{kw}' 连续 {_keyword_continuity[kw]} 次")

                # 抑制本轮使用的种子和边
                seed_count = 0
                for sid in _current_round_seeds:
                    if sid not in _inhibited_seeds:
                        _inhibited_seeds[sid] = SEED_INHIBIT_ROUNDS
                        seed_count += 1
                edge_count = 0
                for edge in _current_round_edges:
                    if edge not in _inhibited_edges:
                        _inhibited_edges[edge] = EDGE_INHIBIT_ROUNDS
                        edge_count += 1

                # 抑制触发了反刍的关键词本身
                kw_inhibit_count = 0
                for kw in triggered_kws:
                    if kw not in _inhibited_keywords:
                        _inhibited_keywords[kw] = KEYWORD_INHIBIT_ROUNDS
                        kw_inhibit_count += 1

                append_log(f"[反刍抑制] 触发：抑制 {seed_count} 个种子节点（{SEED_INHIBIT_ROUNDS}轮），{edge_count} 条边（{EDGE_INHIBIT_ROUNDS}轮），{kw_inhibit_count} 个关键词（{KEYWORD_INHIBIT_ROUNDS}轮）")

                # 强制转向：从浅层意识池随机抽取新种子
                forced_seed_id = None
                if _shallow_pool:
                    forced_seed_id = random.choice(list(_shallow_pool))
                    forced_content = get_memory_content(forced_seed_id)
                    if (forced_content
                            and not _seed_conflicts_with_reality(forced_content)
                            and not _seed_repeats_recent(forced_content)):
                        current_keywords = [forced_content[:50]]
                        append_log(f"[反刍抑制] 强制转向：从浅层池抽取新种子 {forced_seed_id[:8]}...")
                    else:
                        forced_seed_id = None

                if not forced_seed_id:
                    # 浅层池不可用，清空关键词触发重选
                    current_keywords = []
                    append_log("[反刍抑制] 强制转向：浅层池为空，清空关键词")

                # 清空触发了反刍的关键词计数器
                for kw in triggered_kws:
                    if kw in _keyword_continuity:
                        del _keyword_continuity[kw]

            # ============================
            # 本轮查询输入与时间意图只消费一次
            query_text = consume_user_input()
            time_intent = consume_time_intent()

            # ============================
            # Step 3: 向量检索与扩散（相似度匹配优先）
            # ============================
            related_pairs = retrieve_and_diffuse(
                current_keywords, max_memories=10,
                inhibited_seeds=set(_inhibited_seeds.keys()),
                inhibited_edges=set(_inhibited_edges.keys())
            )
            round_seed_ids = list(_current_round_seeds) if current_keywords else []

            # ============================
            # Step 3.1: 概念定向检索（后置到相似度匹配之后）
            # 关键词命中概念时，走"概念 → 事件段 → 段内直读"，不做相似度排序。
            # 这批记忆随后作为 pinned 进入提示词，不参与评分也不被关键词过滤丢弃。
            # ============================
            concept_memories, concept_names, concept_degraded = retrieve_by_concept(
                current_keywords, time_intent, query_text=query_text, top_k=2,
            )
            concept_texts = [text for _, text in concept_memories]
            concept_ts = [ts for ts, _ in concept_memories]

            # ============================
            # Step 3.2: 统一存储补充（分词概念命中 + 同段时间邻居，后置）
            # ============================
            unified_pairs = _unified_post_similarity_supplement(
                query_text, current_keywords, seed_ids=round_seed_ids, limit=6,
            )
            unified_texts = [text for _, text in unified_pairs]
            unified_ts = [ts for ts, _ in unified_pairs]

            if (not related_pairs and not concept_memories and not unified_pairs
                    and not APP_CONTEXT.has_context()
                    and not _has_pending_chat()):
                append_log("[认知循环] 无相关记忆，跳过本轮")
                current_keywords = []
                # 检索不到东西的关键词留在信箱里，只会每 3 秒被原样回灌一次
                KEYWORDS.retain(current_keywords)
                await _nap(3)
                continue

            related_memories = [text for _, text in related_pairs]
            related_ts = [ts for ts, _ in related_pairs]

            # ============================
            # Step 3b: 软件上下文（插件传入主进程）
            # 不再按“最近 4~6 条别人的消息”截短期窗口：
            #   - 她自己的近期想法由 SHORT_TERM 保存（4~6 条）；
            #   - 软件未读提醒、打开的对话内容由 APP_CONTEXT 保存；
            #   - 两者随后作为 pinned 进入行为思考，不参与关键词过滤。
            # ============================
            app_pairs = APP_CONTEXT.snapshot()
            app_memories = [text for _, text in app_pairs]
            app_ts = [ts for ts, _ in app_pairs]
            action_context = APP_CONTEXT.latest_line()
            if app_memories:
                append_log(f"[认知循环] 软件上下文并入 {len(app_memories)} 条: {app_memories[:3]}")

            # ============================
            # Step 3c: 身体状态（睡前 / 刚醒）
            # 只作为独立提示行传给行为思考，不写成记忆，也不参与排序去重。
            # ============================
            body_state = BIORHYTHM.body_state_text()

            # ============================
            # Step 3e: 记事本回看附加（一次性）
            # 上一轮读过或写过文件时，把内容作为特供记忆呈现给这一轮；用过即清，不入库。
            # ============================
            note_mem, note_ts = _consume_note_memory()
            if note_mem:
                related_memories.append(note_mem)
                related_ts.append(note_ts)
                append_log(f"[认知循环] 记事本内容并入本轮特供记忆: {note_mem[:60]}...")

            # ============================
            # Step 3f: 本地聊天室刚收到的一句话（一次性）
            # 作为 pinned 进入本轮，确保她是在回应“刚刚这句话”，
            # 而不是只凭关键词检索到的旧记忆答非所问。
            # ============================
            chat_pairs = _consume_chat_messages()
            if chat_pairs:
                append_log(f"[认知循环] 本地聊天消息并入本轮: {[t for _, t in chat_pairs]}")

            # ============================
            # Step 4: 拼接层处理
            # ============================
            state = get_state()

            short_pairs = SHORT_TERM.recent()
            pinned_memories = (
                [text for _, text in short_pairs]
                + app_memories
                + ([note_mem] if note_mem else [])
                + [text for _, text in chat_pairs]
                # 概念路带回的记忆作为特供：不参与评分、不被关键词过滤丢弃
                + concept_texts
                # 统一存储的分词概念/同段邻居补充
                + unified_texts
            )
            pinned_ts = (
                [ts for ts, _ in short_pairs]
                + app_ts
                + ([note_ts] if note_ts is not None else [])
                + [ts for ts, _ in chat_pairs]
                + concept_ts
                + unified_ts
            )

            # 本地检索/扩散已完成；最后一步“行为思考”始终使用全局语言模型。
            # 提示词只包含名字与记忆（见 core/behavior.py），不注入平台信息；
            # 插件不能覆盖语言模型，否则会破坏意识连续性。
            if _local_chat_active:
                # 本地聊天不实例化插件，动作模型参数自然也不参与。
                app_plugin = None
                include_reasoning = False
            else:
                app_plugin = APP_CONTEXT.current_plugin()
                try:
                    fallback_reasoning = bool(
                        app_plugin and app_plugin.action_include_reasoning()
                    )
                    include_reasoning = bool(
                        APP_CONTEXT.any_app_open()
                        and APP_CONTEXT.action_include_reasoning(fallback=fallback_reasoning)
                    )
                except Exception:
                    include_reasoning = False

            try:
                result = await loop.run_in_executor(
                    None, lambda: BehaviorEngine(
                        profile=None,
                        plugin_id=APP_CONTEXT.current_app or "global",
                    ).think(
                        related_memories, current_keywords, state,
                        pinned=pinned_memories,
                        timestamps=related_ts,
                        pinned_timestamps=pinned_ts,
                        body_state=body_state,
                        include_reasoning=include_reasoning,
                    )
                )
            except Exception:
                # 语言层调用失败时，别把本轮用户消息吃掉：放回信箱，
                # 等 API 恢复后还能再回应这句话。
                _restore_chat_messages(chat_pairs)
                raise

            if not result or not isinstance(result, dict):
                _restore_chat_messages(chat_pairs)
                current_keywords = []
                #await asyncio.sleep(3)
                continue

            thought_text = result.get("text", "").strip()
            should_speak = result.get("say", False)
            reasoning = str(result.get("reasoning") or "") if include_reasoning else ""

            # 去掉句末句号（在做入库与对话历史之前，只去末尾这一个）
            thought_text = _strip_trailing_period(thought_text)

            if not thought_text:
                append_log("[认知循环] 行为思考返回空，跳过")
                _restore_chat_messages(chat_pairs)
                #await asyncio.sleep(3)
                continue

            # 输出级重复保护：同一句话/近重复不能再写记忆、再发言。
            # 这里只跳过本轮并清空关键词，下一轮换种子；最多连续跳过几轮后
            # 由关键词清空自然恢复，不会形成新的无限循环。
            if OUTPUT_GUARD.is_repeat(thought_text):
                append_log(f"[重复抑制] 跳过近重复念头：{thought_text[:40]}")
                _restore_chat_messages(chat_pairs)
                current_keywords = []
                KEYWORDS.retain([])
                await _nap(3)
                continue
            OUTPUT_GUARD.add(thought_text)

            # 她自己的近期想法进入短期记忆窗口（4~6 条）；
            # 理解层回复统一按“想”记录，是否真的发送由插件结果单独记录。
            target_group, can_send = _resolve_send_target(
                round_channel, target_group_id,
            )

            # ============================
            # Step 5: 存入记忆库
            # ============================
            # 理解层的所有回复都先记为“我想”。
            # say 只是给插件/发送层的参考，不改变记忆语义；真正送没送到
            # 由 Step 6 的历史和发送日志记录。
            memory_text = f"我想：{thought_text}"

            # F08：写记忆含同步嵌入请求，放线程池避免阻塞事件循环；
            # 同一次写入里把她的回复追加到刚刚归入的概念，让"你上次说什么"也能召回。
            # 写库失败不能拖垮发送：本轮思想仍应显示/送达，只是这条记忆暂缺。
            def _write_reply_memory():
                try:
                    mid = create_memory(memory_text, dedup=True, dedup_window=300.0)
                except Exception as exc:
                    append_log(f"[认知循环] 回复记忆入库失败: {thought_text[:40]} — {exc}")
                    return None
                try:
                    from .concept_store import append_member, get_last_concept_id
                    last_cid = get_last_concept_id()
                    if last_cid:
                        append_member(last_cid, mid)
                except Exception as exc:
                    append_log(f"[概念层] 回复追加失败: {exc}")
                return mid

            mem_id = await loop.run_in_executor(None, _write_reply_memory)
            if mem_id:
                _shallow_pool.append(mem_id)

            append_log(f"[认知循环] 【回复】: {thought_text}")

            # ============================
            # Step 6: 发送消息（若应发言）
            # 先发、再按**实际送达结果**决定怎么记历史：
            #   送达成功 → 记为"我说"，下一轮正常并入；
            #   未送达   → 仍记入历史但追加"（消息发送失败）"后缀，
            #              下一轮读到的是带标记的文本，不会被误当成"已经说出口"。
            # ============================
            talk_sent = False
            # target_group / can_send 在 Step 5 前已解析，本轮复用同一结果。
            # say 只表示语言层“想不想说”；真正发送由当前软件插件执行。
            if should_speak and thought_text and target_group and can_send:
                # @/引用等平台语义由插件决定（QQ 插件只回应冲她来的消息）
                try:
                    options = round_channel.outbound_options(target_group) or {}
                except Exception as e:
                    append_log(f"[认知循环] 解析发送选项失败: {e}")
                    options = {}

                delivered = await round_channel.send_text(target_group, thought_text, **options)
                talk_sent = delivered is not False     # 兼容未返回值的旧签名
                if delivered is False:
                    append_log(f"[认知循环] 消息发送失败，历史标记为未送达: {thought_text[:30]}")
                # 历史来源跟随本轮通道：本地聊天记为 CLI，插件记为插件来源。
                channel_source = str(getattr(round_channel, "source", "") or "QQ")
                seq = add_to_history(None, None, thought_text, source=channel_source)
                if delivered is False:
                    try:
                        from utils.message_history import mark_delivery_failed
                        mark_delivery_failed(seq)
                    except Exception as e:
                        append_log(f"[认知循环] 标记发送失败时出错: {e}")
                _emit_outbound(round_channel, thought_text, "text")
                APP_ROUTER.note_activity()
            elif should_speak and round_channel is None:
                # 没有“当前软件通道”时，按实际前台决定落点：
                # QQ 窗口在前台就发 QQ；否则才写进虚拟桌面记事本。
                delivered = False
                try:
                    from plugins import registry

                    qq_plugin = registry.get_plugin("qq_desktop")
                    if (
                        qq_plugin is not None
                        and qq_plugin.is_running()
                        and qq_plugin.window_hwnd()
                        and qq_plugin.window_foreground()
                    ):
                        qq_channel = qq_plugin.channel()
                        qq_target = (
                            qq_channel.resolve_target()
                            if qq_channel is not None
                            else qq_plugin.current_conversation()
                        )
                        delivered = bool(
                            await qq_plugin.send_text_to_current(
                                qq_target, thought_text
                            )
                        )
                        if delivered:
                            talk_sent = True
                            add_to_history(None, None, thought_text)
                            append_log("[认知循环] 没有软件通道，已把回复发到当前前台 QQ 会话")
                except Exception as e:
                    append_log(f"[认知循环] 发送到前台 QQ 失败: {e}")

                if not delivered:
                    try:
                        plugin = registry.get_plugin("desktop")
                        if plugin is not None and plugin.is_running():
                            delivered = bool(
                                await loop.run_in_executor(
                                    None, plugin.deliver_text, thought_text
                                )
                            )
                    except Exception as e:
                        append_log(f"[认知循环] 写入虚拟桌面记事本失败: {e}")
                    if delivered:
                        talk_sent = True
                        add_to_history(None, None, thought_text)
                        append_log("[认知循环] 没有聊天通道，已把回复写进虚拟桌面记事本")
                    else:
                        append_log("[认知循环] 没有聊天通道，say=true 只作为想说的话保留")

            # 短期里也统一记为“想”：say 只控制插件要不要发送。
            SHORT_TERM.add_thought(thought_text, False)

            # ============================
            # Step 6b: 动作抉择（本能冲动，本轮最后一步）
            # 本轮必须等抉择完成才继续；实际执行在线程池中，
            # 以免阻塞事件循环导致 NapCat 收消息与生物钟 tick 停摆。
            # ============================
            try:
                acted = await _run_action_decision(
                    loop, thought_text, should_speak, talk_sent, current_keywords,
                    media_send_func, target_group_id, action_context, channel=round_channel,
                    reasoning=reasoning,
                )
                if acted:
                    append_log(f"[认知循环] 动作抉择已执行: {acted}")
                    APP_ROUTER.note_activity()
            except Exception as e:
                append_log(f"[认知循环] 动作抉择异常: {e}")

            # ============================
            # Step 7: 优雅停止检查（不复搜）
            # ============================
            if _graceful_stop:
                append_log("[认知循环] 收到停止信号，完成本轮回复，跳过复搜")
                break

            # ============================
            # Step 7b: 关键词信箱 —— 本轮回复分词后追加（下一轮合并消费）
            # ============================
            reply_keywords = extract_keywords_jieba(thought_text)
            if reply_keywords:
                KEYWORDS.add(reply_keywords, "reply")
                append_log(f"[认知循环] 回复分词入信箱: {reply_keywords}")

            # 本轮实际参与检索的关键词留在信箱里继续生效；
            # 只有被抑制/被过滤掉的才去掉。下一轮会把新消息关键词追加进来。
            KEYWORDS.retain(current_keywords)

            # ============================
            # Step 8: 休眠
            # 抑制计数已在本轮开头推进（见 _decay_inhibition），不再在轮末衰减：
            # 放在这里时，“跳过本轮”的分支会直接 continue，衰减永远走不到。
            # ============================
            await _nap(3)

            # ============================
            # 阶段6：热记忆下沉交给 HotSetPlanner + MemoryWriter
            # 认知循环不再自己触发淘汰（避免与 drift_loop、auto_save 三处重复）。
            # ============================

        except asyncio.CancelledError:
            append_log("[认知循环] 已停止")
            break
        except Exception as e:
            append_log(f"[认知循环] 异常: {e}")
            import traceback
            traceback.print_exc()
            await asyncio.sleep(10)

    _cognitive_running = False
    with _wake_lock:
        _wake_loop = None
        _wake_event = None
    append_log("[认知循环] 已退出")