# core/chat_pipeline.py
# ========================================================================
# 本地聊天（CLI）输入管线。
#
# 之前 main.py 的 CLI 走的是 generate_response 同步路径：记忆能写，
# 但不进概念层、不进关键词信箱、时间戳也按虚拟加速钟走，于是后台
# 认知循环“看不见”CLI 里发生的对话，部分内容后来就召回不到。
#
# 这里把 QQ 链路已经验证过的顺序抽出来，CLI 与后续本地入口共用：
#   理解层拆解 → 用户记忆入库 → 概念归档 → 关键词/整句/时间意图注入
#   → 本轮消息作为一次性 pinned → 写入对话历史
#
# 注意：本模块不负责生成回复。回复由全局认知循环统一产生，
# 这样 CLI 才能和 QQ/微信共享同一个意识循环。
# ========================================================================

from __future__ import annotations

import time

from core.cognition import (
    MODE_HALF_LIFE,
    extract_keywords_jieba,
    inject_chat_message,
    inject_keywords,
    inject_time_intent,
    inject_user_input,
)
from core.llm_interface import add_to_history, decompose_input
from core.memory_engine import DEFAULT_HALF_LIFE, create_memory
from utils.dialogue_state import set_state
from utils.monitor import append_log
from utils.persistence import save_state


def _write_memory(fragment: str, half_life: float, occurred_at: float,
                  attempts: int = 2) -> str | None:
    """写入一条用户记忆。

    向量服务偶发超时不应当让整句话消失：短重试一次即可。
    维度/配置类 ValueError 重试没有意义，直接记录并放弃这一条。
    """
    last_error = None
    for attempt in range(max(1, attempts)):
        try:
            return create_memory(
                fragment, half_life=half_life, occurred_at=occurred_at
            )
        except ValueError as e:
            last_error = e
            break
        except Exception as e:
            last_error = e
            if attempt + 1 < attempts:
                time.sleep(0.4 * (attempt + 1))
    append_log(f"[CLI] 记忆入库失败: {fragment[:60]} — {last_error}")
    return None


def ingest_user_message(text: str, speaker: str = "你", source: str = "CLI",
                        occurred_at: float = None) -> dict:
    """处理用户刚说的一句话，返回本轮拆解结果（供测试/调试）。

    只做“读入与归档”，不调用语言层生成回复。调用方收到结果后，
    全局认知循环会在下一轮取到关键词与本轮消息并生成回复。
    """
    raw = str(text or "").strip()
    if not raw:
        return {
            "text": "", "fragments": [], "mode": "普通", "keywords": [],
            "concept": "", "memory_ids": [], "occurred_at": None,
        }
    if occurred_at is None:
        occurred_at = time.time()

    # 用户在终端对她说话，等于把她叫醒；睡梦中被叫醒的措辞由生物钟负责。
    try:
        from core.biorhythm import BIORHYTHM
        if BIORHYTHM.is_asleep():
            BIORHYTHM.wake("local_chat")
    except Exception as e:
        append_log(f"[CLI] 唤醒生物钟失败: {e}")

    fragments, mode, new_state, keywords, concept, time_intent = decompose_input(raw)
    fragments = [str(f).strip() for f in (fragments or []) if str(f).strip()]
    keywords = [str(k).strip() for k in (keywords or []) if str(k).strip()]

    if new_state:
        set_state(new_state)
        save_state()

    half_life = MODE_HALF_LIFE.get(mode, DEFAULT_HALF_LIFE)
    memory_ids = []
    for fragment in fragments:
        mem_id = _write_memory(fragment, half_life, occurred_at)
        if mem_id:
            memory_ids.append(mem_id)

    if concept and memory_ids:
        try:
            from core.concept_store import record_concept
            # 用户原话作为别名：换个相近说法也能命中这个事件。
            record_concept(concept, memory_ids, alias=raw)
        except Exception as e:
            append_log(f"[CLI] 概念层写入失败: {e}")

    # 本轮消息作为 pinned 进入紧接着的一轮思考：
    # 没有它，理解层片段可能被关键词过滤掉，回复就会答非所问。
    # 先注入它再注入关键词：关键词会立刻唤醒循环，先保证它已经能看到
    # “刚刚这句话”，而不是只拿关键词去检索旧记忆。
    inject_chat_message(
        fragments or [f"你告诉我，{raw}"],
        real_ts=occurred_at,
    )

    inject_user_input(raw)
    inject_time_intent(time_intent)

    # 关键词 = 理解层提取词 + 原文 jieba 词；两者都进信箱，
    # 避免模型漏词时整句在检索里完全不可见。
    merged_keywords = list(keywords)
    for kw in extract_keywords_jieba(raw):
        if kw not in merged_keywords:
            merged_keywords.append(kw)
    if merged_keywords:
        inject_keywords(merged_keywords, "cli_msg")

    add_to_history(speaker, raw, None, source=source)

    return {
        "text": raw,
        "fragments": fragments,
        "mode": mode,
        "keywords": merged_keywords,
        "concept": concept,
        "time_intent": time_intent,
        "memory_ids": memory_ids,
        "occurred_at": occurred_at,
    }


__all__ = ["ingest_user_message"]
