# core/llm_interface.py
import json
import base64
import hashlib
import os
import re
import shutil
import threading
import aiofiles
import asyncio
import subprocess
import tempfile
import time
from collections import OrderedDict
#import requests    # 使用网络访问链接LLM（已弃用）
from openai import OpenAI
import datetime
from utils.monitor import append_log
from utils.metrics_probe import PROBE
from utils.dialogue_state import get_state, set_state

from config.api_config import config
from config.constants import BOT_NAME
from .llm_profile import LLMProfile

client = OpenAI(
    api_key=config["primary_api_key"],
    base_url=config["primary_base_url"],
)

client_ = OpenAI(
    api_key=config["secondary_api_key"],
    base_url=config["secondary_base_url"],
)

MODEL = config["primary_model"]
MODEL_ = config["secondary_model"]

# 认证失败/占位 Key 保护：避免每次认知循环都发 401 请求刷爆日志。
_PLACEHOLDER_KEYS = {
    "", "YOUR_API_KEY_HERE", "YOUR_API_KEY", "sk-xxx", "sk-your-key",
    "none", "null", "changeme",
}
_auth_backoff_until = 0.0
_auth_logged_keys = set()
_auth_lock = threading.Lock()
_placeholder_warned = False


def _key_looks_valid(key: str) -> bool:
    key = str(key or "").strip()
    if key.lower() in _PLACEHOLDER_KEYS:
        return False
    if key.upper().startswith("YOUR_"):
        return False
    return True


def _key_for_profile(profile: LLMProfile = None) -> str:
    if profile is not None:
        try:
            return str(profile.resolved().api_key or "")
        except Exception:
            return ""
    return str(config.get("primary_api_key") or "")


def api_key_status() -> str:
    """给面板/日志用的配置提示；不暴露 Key 内容。"""
    if not _key_looks_valid(config.get("primary_api_key") or ""):
        return "未配置有效的 primary API Key，请在配置页填写后再使用对话/思考功能"
    with _auth_lock:
        if time.time() < _auth_backoff_until:
            return "API 认证失败，已暂停请求 60 秒；请检查 API Key 与 Base URL"
    return ""

# 插件行为 LLM 的客户端缓存：{(base_url, api_key): OpenAI}
# 同一插件每轮都会调用一次行为思考，不能每次都新建客户端。
_profile_clients = {}
_profile_clients_lock = threading.Lock()


def _client_for(profile: LLMProfile = None) -> OpenAI:
    """按行为 LLM 配置取客户端；未配置的字段回落到 primary。"""
    if profile is None:
        return client
    resolved = profile.resolved()
    base_url = resolved.base_url
    api_key = resolved.api_key
    if (base_url, api_key) == (config.get("primary_base_url"), config.get("primary_api_key")):
        return client
    key = (base_url, api_key)
    with _profile_clients_lock:
        cached = _profile_clients.get(key)
        if cached is None:
            cached = OpenAI(api_key=api_key, base_url=base_url)
            _profile_clients[key] = cached
        return cached


def reload_clients():
    """按当前全局 config 就地重建 API 客户端与模型名（配置热更新）。

    开放给面板在保存配置后调用，使新的 base_url / api_key / model 立即生效，
    无需重启进程。正在飞行中的请求不受影响，后续调用使用新客户端；
    模块级名字在函数内是调用时解析的，因此重绑定后各处引用自动生效。
    """
    global client, client_, MODEL, MODEL_, _auth_backoff_until
    _auth_backoff_until = 0.0
    with _auth_lock:
        _auth_logged_keys.clear()
    client = OpenAI(
        api_key=config.get("primary_api_key"),
        base_url=config.get("primary_base_url"),
    )
    client_ = OpenAI(
        api_key=config.get("secondary_api_key"),
        base_url=config.get("secondary_base_url"),
    )
    MODEL = config.get("primary_model")
    MODEL_ = config.get("secondary_model")
    with _profile_clients_lock:
        _profile_clients.clear()
    append_log(f"[API] 配置已热重载：主模型={MODEL}，副模型={MODEL_}")


def add_to_history(sender_name: str, user_text: str, bot_reply: str, source="QQ", quote=None, target=None):
    """写入对话历史，返回最后写入条目的序号（无写入时返回 None）。

    返回 seq 是为了让调用方能在发送失败时回填"（消息发送失败）"标记（F20）。
    target: 可选的说话/回应对象（如 "@辉夜" 时为 BOT_NAME，"@张三" 时为 "张三"）。
    quote: 可选引用信息 {"sender": 被引用者, "text": 被引用的原话}，
    只随用户消息记录，供短期上下文还原"这句话在回应什么"。
    """
    from utils.message_history import add_message
    seq = None
    if user_text:
        seq = add_message(sender_name, user_text, source, quote=quote, target=target)
    if bot_reply:
        seq = add_message(BOT_NAME, bot_reply, source)
    return seq


def load_dialogue_history():
    from utils.message_history import load_state
    load_state()

def get_history_context() -> str:
    """生成格式化的对话历史（xx说 / 我说）"""
    from utils.message_history import get_recent
    text = get_recent(10)
    if not text:
        return ""
    result = "【近期对话】\n" + text
    append_log(result)
    return result

def _record_usage(kind: str, response):
    """记录一次 LLM 调用的 token 用量（字段存在时）。"""
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        PROBE.bump(f"tokens.{kind}.prompt", prompt_tokens)
        PROBE.bump(f"tokens.{kind}.completion", int(getattr(usage, "completion_tokens", 0) or 0))

        # DeepSeek 风格：prompt_cache_hit_tokens / prompt_cache_miss_tokens
        hit = getattr(usage, "prompt_cache_hit_tokens", None)
        miss = getattr(usage, "prompt_cache_miss_tokens", None)
        if hit is None:
            # OpenAI/Gemini 兼容层：prompt_tokens_details.cached_tokens
            details = getattr(usage, "prompt_tokens_details", None)
            if isinstance(details, dict):
                cached = details.get("cached_tokens")
            else:
                cached = getattr(details, "cached_tokens", None) if details is not None else None
            if cached is not None:
                hit = int(cached or 0)
                miss = max(0, prompt_tokens - hit)
        # 只回了命中数时，未命中数用 prompt 总数倒推
        if hit is not None and miss is None and prompt_tokens:
            miss = max(0, prompt_tokens - int(hit or 0))
        if hit is not None:
            PROBE.bump(f"tokens.{kind}.cache_hit", int(hit or 0))
        if miss is not None:
            PROBE.bump(f"tokens.{kind}.cache_miss", int(miss or 0))
    except Exception:
        pass


def fingerprint_prompt(kind: str, system_prompt: str, profile: LLMProfile = None) -> str:
    """记录静态 system prompt 的指纹，用于确认缓存前缀是否稳定。

    前缀缓存的前提是“每次请求的静态段逐字节相同”。这里只统计，不修改内容；
    指纹变化说明提示词被改过（应显式提升版本号，而不是悄悄漂移）。
    插件行为 LLM 换模型时提示词本身不变，但缓存前缀不同，因此把模型名一起计入指纹。
    """
    if profile is None:
        payload = system_prompt or ""
    else:
        payload = f"{profile.model or ''}\x00{system_prompt or ''}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    PROBE.gauge(f"prompt.{kind}.fingerprint", digest)
    PROBE.bump(f"prompt.{kind}.calls")
    return digest


def call_api_thinking(messages, max_tokens=None, thinking=True, timeout=None, profile: LLMProfile = None,
                      return_reasoning: bool = False):
    """
    LLM思考模式唯一外部调用接口。

    profile: 插件配置的行为 LLM（core.llm_profile.LLMProfile）。
             为 None 时使用全局 primary 配置，保持旧调用方语义不变。
    thinking=False 时关闭推理（不发送 reasoning_effort / thinking 字段），
    用于“输出一句 JSON 短句”这类不需要推理的调用，可大幅降低输出 token。
    return_reasoning=True 时返回 (content, reasoning)，供动作模型按插件设置读取
    语言层的思考过程；默认仍只返回 content。
    timeout: 单次请求超时（秒）。默认 60 秒，避免网络挂起把认知循环与关停一起拖住。
    """
    global _placeholder_warned, _auth_backoff_until
    api_key = _key_for_profile(profile)
    if not _key_looks_valid(api_key):
        if not _placeholder_warned:
            _placeholder_warned = True
            append_log(
                "[API] 未配置有效的 API Key（当前是占位值/空值），"
                "已跳过请求。请到控制面板配置页填写 primary_api_key。"
            )
        return (None, "") if return_reasoning else None
    with _auth_lock:
        if time.time() < _auth_backoff_until:
            return (None, "") if return_reasoning else None
    resolved = profile.resolved() if profile is not None else None
    model = (resolved.model if resolved is not None else None) or MODEL
    temperature = resolved.temperature if resolved is not None else 0.1
    if temperature is None:
        temperature = 0.1
    profile_max_tokens = resolved.max_tokens if resolved is not None else None
    if max_tokens is None:
        max_tokens = profile_max_tokens or 8000
    elif profile_max_tokens:
        # 插件配置的 max_tokens 作为上限，不放大调用方为短 JSON 设定的预算
        max_tokens = min(int(max_tokens), int(profile_max_tokens))
    if timeout is None:
        timeout = resolved.timeout if resolved is not None and resolved.timeout else 60.0

    kwargs = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
        "timeout": timeout,
    }
    if thinking:
        kwargs["reasoning_effort"] = "high"
        kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
    PROBE.bump("llm.calls")
    try:
        with PROBE.timed("llm.call_ms"):
            response = _client_for(profile).chat.completions.create(**kwargs)
        _record_usage("thinking", response)
        message = response.choices[0].message
        content = message.content
        reasoning = ""
        if return_reasoning:
            reasoning = (
                getattr(message, "reasoning_content", None)
                or getattr(message, "reasoning", None)
                or ""
            )
            reasoning = str(reasoning).strip()
        if return_reasoning:
            return (content.strip() if content else None, reasoning)
        return content.strip() if content else None
    except Exception as e:
        PROBE.bump("llm.errors")
        err_text = str(e)
        lower = err_text.lower()
        if any(token in lower for token in (
            "401", "unauthorized", "authentication", "invalid_api_key",
            "invalid api key",
        )):
            with _auth_lock:
                _auth_backoff_until = time.time() + 60.0
            log_key = f"{model}|{config.get('primary_base_url')}"
            if log_key not in _auth_logged_keys:
                _auth_logged_keys.add(log_key)
                append_log(
                    "[API] 认证失败（401）：请检查配置页的 API Key 与 Base URL。"
                    "已暂停请求 60 秒，避免高频重试刷日志。"
                )
        else:
            print(f"[API Error] {e}")
        return (None, "") if return_reasoning else None

def decompose_input(user_input: str) -> tuple:
    """
    将用户输入拆解为记忆片段，同时输出处理模式、概念与时间指代。
    返回: (memories_list, mode_str, new_state_dict, keywords, concept, time_intent)
    mode_str: "存储" | "询问" | "纠错"
    concept: 概念名，空字符串表示无明确事件（不入概念层）
    time_intent: 时间指代枚举 none/latest/recent/earlier/any，系统据此做数值换算
    """
    state = get_state()

    # 缩减为英文，减少tokens消耗，这里使用临时映射，不影响全局中文键名
    normalized_state = {
        "participants": state.get("参与者", []),
        "topic": state.get("最近话题", "")
    }
    state_str = json.dumps(normalized_state, ensure_ascii=False)
    now = datetime.datetime.now()

    system_prompt = f"""任务：把输入转换为“我”的第一人称记忆片段，并提取检索关键词。
规则：
1. 代词按当前状态换成确定名称，人称按对话关系转换（如“我”改为“你”、“你”改为“我”）。
2. 每条记忆是完整清晰的第一人称陈述，明确谁说了什么、对谁说，不删减、不凭空添加。
3. 纯指令、重复输入、无实质内容时不生成记忆。
4. 关键词：从输入提取 1-3 个原词，不做联想。
5. 概念：用 6~20 字概括“发生了什么”，包含人物或对象；寒暄无实质事件时返回空字符串。
6. 时间指代只从 none/latest/recent/earlier/any 中选一个，不计算或输出日期。
7. 只使用上述给出信息。

输出严格只包含 JSON：
{{"k":["关键词1","关键词2"], "m":"store|ask|normal", "mem":["记忆1"], "s":{{"participants":["{BOT_NAME}"],"topic":"话题"}}, "c":"概念名或空字符串", "t":"none"}}
"""

    history = get_history_context()
    user_parts = [
        f"当前状态：{state_str}",
        f"现在时间为{str(now.time())[:2]}时{str(now.time())[3:5]}分",
    ]
    if history:
        user_parts.append(history)
    user_parts.append(f"【输入】\n{user_input}")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
    fingerprint_prompt("decompose", system_prompt)

    # 打印日志
    append_log("="*30+"发送信息"+"="*30)
    append_log(str(user_input))

    PROBE.bump("llm.decompose.calls")
    try:
        with PROBE.timed("llm.decompose_ms"):
            response = client.chat.completions.create(
                model=MODEL,
                messages=messages,
                max_tokens=800,
                temperature=0.1,
                stream=False,
                response_format={"type": "json_object"},
                extra_body={"thinking": {"type": "disabled"}},
                timeout=30.0,
            )
        _record_usage("decompose", response)
        result = response.choices[0].message.content
    except Exception as e:
        PROBE.bump("llm.decompose.errors")
        append_log(f"[API Error] {e}")
        result = None

    # 打印日志
    append_log("="*30+"LLM理解"+"="*30)
    append_log(str(result))

    if not result:  # 判空
        append_log("*"*30+"警告"+"*"*30)
        append_log("返回为空")
        return [f"对方说：{user_input}"], "普通", None, None, "", "none"

    # 尝试解析 JSON
    try:
        cleaned = result.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.removeprefix("```").removeprefix("json").removesuffix("```").strip()
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        append_log("*"*30+"警告"+"*"*30)
        append_log("JSON解析失败，降级处理")
        append_log(f"内容：{result}")
        fallback = user_input.replace("我", "本系统由乐知网络技术部提出并完善严禁转载抄袭")
        fallback = fallback.replace("你", "我")
        fallback = fallback.replace("本系统由乐知网络技术部提出并完善严禁转载抄袭", "你")
        return [f"你告诉我，{fallback}"], "普通", None, [], "", "none"

    # 类型校验：模型可能返回 null / 字符串 / 数组等畸形结构，
    # 此前直接 data.get 后按假设使用，会 AttributeError 或在字符串上按字符迭代
    # 产生垃圾记忆（F19）。这里逐字段归一化，非法值一律退回安全默认。
    if not isinstance(data, dict):
        append_log("*"*30+"警告：LLM 返回的顶层不是对象，降级处理"+"*"*30)
        fallback = user_input.replace("我", "本系统由乐知网络技术部提出并完善严禁转载抄袭")
        fallback = fallback.replace("你", "我")
        fallback = fallback.replace("本系统由乐知网络技术部提出并完善严禁转载抄袭", "你")
        return [f"你告诉我，{fallback}"], "普通", None, [], "", "none"

    def _as_str_list(value):
        """只接受 list[str]；其余（None/str/dict/数字）一律丢弃。"""
        if not isinstance(value, list):
            return []
        return [str(v) for v in value if isinstance(v, str) and v.strip()]

    # 提取字段
    keywords = _as_str_list(data.get("k", []))
    mode_raw = data.get("m", "normal")
    memories = _as_str_list(data.get("mem", []))
    new_state = data.get("s", None)
    # 概念层：概念名与时间指代枚举（旧模型不返回时给安全默认值）
    concept = str(data.get("c") or "").strip() if isinstance(data.get("c"), str) else ""
    try:
        from .concept_store import VALID_TIME_INTENTS
    except Exception:
        VALID_TIME_INTENTS = {"none", "latest", "recent", "earlier", "any"}
    time_intent = data.get("t")
    time_intent = time_intent.strip().lower() if isinstance(time_intent, str) else "none"
    if time_intent not in VALID_TIME_INTENTS:
        time_intent = "none"

    # 反向映射：将 LLM 返回的英文字段转回中文键名，兼容原有系统
    if isinstance(new_state, dict):
        participants = new_state.get("participants", [])
        topic = new_state.get("topic", "")
        new_state = {
            "参与者": _as_str_list(participants),
            "最近话题": topic if isinstance(topic, str) else "",
        }
    else:
        # 不是 dict（None/str/list）时忽略状态更新，避免 AttributeError
        new_state = None

    # 模式映射：store -> 存储, ask -> 询问, 其他 -> 普通
    # mode_raw 可能是 list/dict 等不可哈希类型，用类型检查兜住（原实现会 TypeError）
    mode_map = {"store": "存储", "ask": "询问", "normal": "普通"}
    mode = mode_map.get(mode_raw, "普通") if isinstance(mode_raw, str) else "普通"

    # 如果 memories 为空，则使用兜底逻辑
    if not memories:
        fallback = user_input.replace("我", "本系统由乐知网络技术部提出并完善严禁转载抄袭")
        fallback = fallback.replace("你", "我")
        fallback = fallback.replace("本系统由乐知网络技术部提出并完善严禁转载抄袭", "你")
        memories = [f"你告诉我，{fallback}"]

    # 同步搜索输入内容（测试）
    # 注意：不再把整句 user_input 追加进关键词。整句会污染检索和反刍判定，
    # 也会让缓存前缀失去稳定性；全文只作为输入文本使用。
    if not keywords:
        keywords = []

    append_log("="*30+"解析结果"+"="*30)
    append_log(f"记忆：{memories}\n模式：{mode}\n状态：{new_state}\n关键词：{keywords}\n"
               f"概念：{concept or '（无）'}\n时间指代：{time_intent}")

    return memories, mode, new_state, keywords, concept, time_intent

def _coerce_bool(value) -> bool:
    """把模型给出的松散值严格转成布尔。

    不能直接用 bool()——字符串 "false" 是非空字符串，bool("false") 会得到 True，
    于是模型明确表示"不要说出口"时反而被当成要发言（F19）。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "yes", "1"):
            return True
        if v in ("false", "no", "0", ""):
            return False
        return False      # 无法识别时保守取 False（不发言更安全）
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _safe_json_parse(text: str) -> dict:
    """
    容错解析 LLM 返回的简单 JSON 片段。
    处理 code block 包裹、text 字段中未转义半角引号等问题。
    返回提取到的字段 dict（不保证包含所有字段）。
    """
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```").removeprefix("json").removesuffix("```").strip()

    # 优先标准 JSON 解析
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    result = {}

    # say → bool
    m = re.search(r'"say"\s*:\s*(true|false)', cleaned, re.IGNORECASE)
    if m:
        result["say"] = m.group(1).lower() == "true"

    # text → string（值中可能含未转义引号，使用贪婪匹配到最后的 " 前）
    m = re.search(r'"text"\s*:\s*"(.+)"\s*\}', cleaned, re.DOTALL)
    if m:
        raw = m.group(1)
        raw = raw.replace('\\"', "\u201c").replace('"', "\u201d").replace("'", "\u2018").replace("'", "\u2019")
        result["text"] = raw

    # keywords → list
    m = re.search(r'"keywords"\s*:\s*(\[[\s\S]*?\])\s*\}', cleaned, re.DOTALL)
    if m:
        try:
            result["keywords"] = json.loads(m.group(1))
        except json.JSONDecodeError:
            items = re.findall(r'"([^"]*)"', m.group(1))
            if items:
                result["keywords"] = list(items)

    return result


def verbalize(memories: list, keywords: list = None, new_state: dict = None, user_input: str = None,
              pinned: list = None, timestamps: list = None, pinned_timestamps: list = None,
              body_state: str = None, profile: LLMProfile = None) -> dict:
    """
    根据记忆生成内心独白和发言决策。
    返回: {"say": bool, "text": str}
    - say: True=应该说出口, False=仅内心思考
    - text: 内心独白或要说的话
    - pinned: 必须保留并传给 LLM 的记忆条目（如历史对话、上一轮回复），不被关键词过滤丢弃
    - timestamps: 与 memories 对齐的真实时间戳列表；提供时按时间升序排序（越早越靠前），否则保持原顺序（最新在前）
    - pinned_timestamps: 与 pinned 对齐的时间戳列表
    - body_state: 身体状态文本（睡前/刚醒），作为独立提示行，不写成记忆
    - profile: 插件配置的行为 LLM；None 表示全局 primary

    实现已迁移到 core/behavior.py。这里保留同名入口，避免旧调用方与测试失效。
    """
    from .behavior import BehaviorEngine
    return BehaviorEngine(profile=profile).think(
        memories=memories,
        keywords=keywords,
        new_state=new_state,
        user_input=user_input,
        pinned=pinned,
        timestamps=timestamps,
        pinned_timestamps=pinned_timestamps,
        body_state=body_state,
    )


DEFAULT_IMAGE_PROMPT = (
    "客观描述这张图片：主体是什么、关键可见文字有哪些，最多40字。"
    "文字只摘录关键片段，不要逐字复述；不要猜测人物身份、关系、情绪或意图。"
)
DEFAULT_STICKER_PROMPT = (
    "客观描述这个表情包：画面主体和关键文字，最多30字。"
    "不要猜测人物身份、关系、情绪或意图。"
)
DEFAULT_IMAGE_FULL_PROMPT = (
    "请完整、客观地分析这张图片：\n"
    "1. 画面主体、场景、人物外观与动作；\n"
    "2. 所有可见文字逐字转录（保留换行/标点）；\n"
    "3. 图片类型（照片/截图/表情包/海报等）、构图与明显细节；\n"
    "4. 不确定的地方明确说“不确定”，不要猜测身份、关系或意图。\n"
    "输出可以较长，不要省略关键信息。"
)
DEFAULT_STICKER_FULL_PROMPT = (
    "请完整分析这个表情包：画面主体、角色/物体外观、动作、所有可见文字逐字转录、"
    "是否为动图以及可能的循环动作。不要猜测人物身份、关系、情绪或意图；"
    "不确定就写“不确定”。输出可以较长，不要只给一句概括。"
)

_MEDIA_FAILURE_PREFIXES = (
    "[图片识别失败",
    "[图片文件不存在",
    "[文件不存在",
    "[video识别失败",
    "[video未能解析",
    "[audio识别失败",
    "[音频识别失败",
)


def is_media_failure_text(text) -> bool:
    """判断一段文本是否是多模态解析失败产生的错误/占位文本。"""
    value = str(text or "").strip()
    if not value:
        return False
    return any(value.startswith(prefix) for prefix in _MEDIA_FAILURE_PREFIXES)

_DESC_CACHE_FILE = "data/test/media_desc_cache.json"
_DESC_CACHE_VERSION = "v3"
_desc_cache = OrderedDict()
_desc_cache_lock = __import__("threading").RLock()


def _load_desc_cache():
    global _desc_cache
    if _desc_cache:
        return
    try:
        if os.path.exists(_DESC_CACHE_FILE):
            with open(_DESC_CACHE_FILE, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if isinstance(value, str):
                        _desc_cache[key] = value
    except Exception:
        _desc_cache = OrderedDict()


def _save_desc_cache():
    try:
        os.makedirs(os.path.dirname(_DESC_CACHE_FILE), exist_ok=True)
        tmp = _DESC_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(_desc_cache), f, ensure_ascii=False)
        os.replace(tmp, _DESC_CACHE_FILE)
    except Exception:
        pass


def _clip_desc(text: str, max_chars: int = None) -> str:
    """清理并截断描述：去换行/引号/多余空白，在标点处截断。"""
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip().strip("“”\"'` ")
    if not max_chars or len(cleaned) <= max_chars:
        return cleaned
    head = cleaned[:max_chars]
    cut = max(head.rfind(p) for p in "。！？；，、,.!?;")
    if cut >= max_chars // 2:
        return head[:cut].rstrip("，、,;；")
    return head.rstrip()


def _sniff_image_mime(raw: bytes) -> str:
    """按文件头判断图片类型，识别不了返回空串。

    下载的临时文件后缀不可信：NapCat 的图片 URL 没有扩展名时，
    调用方会按 "amr" 落盘，只看扩展名就会把 GIF 当 JPEG 发给视觉模型。
    """
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    return ""


async def describe_image_from_path(image_path: str, prompt: str = None, max_chars: int = None,
                                   max_tokens: int = None, timeout: float = 30.0,
                                   full: bool = False, sticker: bool = False) -> str:
    """从本地路径读取图片，返回描述。

    - 默认短描述：max_tokens=160、图片 60 字/表情包 30 字；
    - full=True：使用完整分析提示词、默认 3000 tokens、不截断，存完整内容；
    - 相同文件 + 相同提示词命中内容哈希缓存，不再调用视觉模型。
    """
    if not os.path.exists(image_path):
        return f"[图片文件不存在: {image_path}]"

    if prompt is None:
        if full:
            prompt = DEFAULT_STICKER_FULL_PROMPT if sticker else DEFAULT_IMAGE_FULL_PROMPT
        else:
            prompt = DEFAULT_STICKER_PROMPT if sticker else DEFAULT_IMAGE_PROMPT
    if full:
        if max_tokens is None:
            try:
                max_tokens = int(config.get("media_full_max_tokens", 3000))
            except (TypeError, ValueError):
                max_tokens = 3000
        max_chars = None
    else:
        if max_tokens is None:
            max_tokens = 160
        if max_chars is None:
            try:
                max_chars = int(config.get("image_desc_max_chars", 60))
            except (TypeError, ValueError):
                max_chars = 60

    try:
        async def read_and_encode():
            async with aiofiles.open(image_path, "rb") as f:
                data = await f.read()
                return data, base64.b64encode(data).decode('utf-8')

        raw_bytes, base64_str = await read_and_encode()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        cache_key = f"{_DESC_CACHE_VERSION}|{digest}|{prompt}|{max_chars}|{max_tokens}|{int(full)}"

        _load_desc_cache()
        with _desc_cache_lock:
            cached = _desc_cache.get(cache_key)
            if cached:
                _desc_cache.move_to_end(cache_key)
                PROBE.bump("vision.cache_hit")
                return cached

        ext = os.path.splitext(image_path)[1].lower()
        mime_map = {
            '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
            '.png': 'image/png', '.gif': 'image/gif',
            '.webp': 'image/webp', '.bmp': 'image/bmp'
        }
        mime_type = _sniff_image_mime(raw_bytes) or mime_map.get(ext, 'image/jpeg')

        async def _vision_call(tokens: int):
            return await asyncio.to_thread(
                lambda: client_.chat.completions.create(
                    model=MODEL_,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": f"data:{mime_type};base64,{base64_str}"
                                    }
                                },
                            ],
                        }
                    ],
                    stream=False,
                    max_tokens=int(tokens),
                    temperature=0,
                    timeout=float(timeout),
                )
            )

        PROBE.bump("vision.calls")
        with PROBE.timed("vision.ms"):
            response = await _vision_call(int(max_tokens))
        _record_usage("vision", response)
        content = response.choices[0].message.content
        # 推理型视觉模型可能把 token 全花在 reasoning 上，full 模式空结果时扩容重试一次。
        # 只判断“完全为空”：像网格坐标 C8 这种极短但有效的答案不能触发重试。
        if full and not str(content or "").strip() and int(max_tokens) < 6000:
            with PROBE.timed("vision.ms"):
                response = await _vision_call(max(4000, int(max_tokens) * 2))
            _record_usage("vision", response)
            content = response.choices[0].message.content
        reply = _clip_desc(content or "", max_chars)
        append_log("="*30+"多模态理解"+"="*30)
        append_log(reply)
        PROBE.record_ms("vision.desc_chars", len(reply))

        try:
            with _desc_cache_lock:
                _desc_cache[cache_key] = reply
                _desc_cache.move_to_end(cache_key)
                try:
                    limit = max(1, int(config.get("media_desc_cache_size", 500)))
                except (TypeError, ValueError):
                    limit = 500
                while len(_desc_cache) > limit:
                    _desc_cache.popitem(last=False)
                _save_desc_cache()
        except Exception:
            pass
        return reply
    except Exception as e:
        PROBE.bump("vision.errors")
        return f"[图片识别失败: {e}]"

async def describe_image_full(image_path: str, prompt: str = None, max_tokens: int = None,
                              timeout: float = 120.0, sticker: bool = False) -> str:
    """完整图片/表情包分析（不截断，默认 3000 tokens）。"""
    return await describe_image_from_path(
        image_path,
        prompt=prompt,
        max_tokens=max_tokens,
        timeout=timeout,
        full=True,
        sticker=sticker,
    )


async def describe_audio_from_path(audio_path: str, prompt: str = "请描述这段音频内容") -> str:
    return await _describe_media_from_path(audio_path, "audio", prompt)

async def describe_video_from_path(video_path: str, prompt: str = "请描述这段视频内容") -> str:
    return await _describe_media_from_path(video_path, "video", prompt)


def _media_ffmpeg_exe() -> str:
    env = os.environ.get("NHY_FFMPEG", "").strip()
    if env and os.path.isfile(env):
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        from imageio_ffmpeg import get_ffmpeg_exe

        path = get_ffmpeg_exe()
        if path and os.path.isfile(path):
            return path
    except Exception:
        pass
    return ""


def _probe_video_duration(video_path: str) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nk=1:nw=1", video_path],
            capture_output=True, text=True, timeout=15,
        )
        return float(result.stdout.strip() or 0)
    except Exception:
        return 0.0


def _extract_video_frames(video_path: str, count: int = 4) -> tuple[list[str], str]:
    """用 ffmpeg 抽取关键帧，返回 (帧路径列表, 临时目录)。

    上游中转站只接受 text/image_url/file，不支持 video_url；视频改走
    “抽帧 → 图片理解”，既兼容接口又避免整段视频 base64 过大。
    """
    ffmpeg = _media_ffmpeg_exe()
    if not ffmpeg:
        return [], ""
    count = max(1, min(int(count or 4), 6))
    out_dir = tempfile.mkdtemp(prefix="nhy_video_frames_")
    scale = "scale=640:640:force_original_aspect_ratio=decrease"
    frames = []
    try:
        duration = _probe_video_duration(video_path)
        if duration > 0:
            for index in range(count):
                timestamp = duration * (index + 0.5) / count
                target = os.path.join(out_dir, f"frame_{index:02d}.jpg")
                subprocess.run(
                    [ffmpeg, "-hide_banner", "-loglevel", "error",
                     "-ss", f"{timestamp:.2f}", "-i", video_path,
                     "-frames:v", "1", "-vf", scale, "-q:v", "5", target],
                    capture_output=True, timeout=30,
                )
                if os.path.isfile(target) and os.path.getsize(target) > 0:
                    frames.append(target)
        else:
            pattern = os.path.join(out_dir, "frame_%02d.jpg")
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video_path,
                 "-vf", f"fps=1/2,{scale}", "-frames:v", str(count),
                 "-q:v", "5", pattern],
                capture_output=True, timeout=60,
            )
            for index in range(1, count + 1):
                target = os.path.join(out_dir, f"frame_{index:02d}.jpg")
                if os.path.isfile(target) and os.path.getsize(target) > 0:
                    frames.append(target)
        if not frames:
            target = os.path.join(out_dir, "frame_first.jpg")
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video_path,
                 "-frames:v", "1", "-vf", scale, "-q:v", "5", target],
                capture_output=True, timeout=30,
            )
            if os.path.isfile(target) and os.path.getsize(target) > 0:
                frames.append(target)
    except Exception:
        pass
    return frames, out_dir


async def _describe_video_by_frames(video_path: str, prompt: str) -> str:
    frames, out_dir = _extract_video_frames(video_path)
    if not frames:
        return ""
    try:
        frame_descs = []
        for index, frame in enumerate(frames):
            desc = await describe_image_from_path(
                frame, prompt=prompt, max_chars=120, timeout=60.0,
            )
            if desc and not is_media_failure_text(desc):
                frame_descs.append(f"第{index + 1}帧：{desc}")
        if not frame_descs:
            return ""
        reply = "\n".join(frame_descs)
        append_log("=" * 30 + "多模态理解" + "=" * 30)
        append_log(reply)
        return reply
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


async def _describe_media_from_path(file_path: str, media_type: str, prompt: str) -> str:
    """通用媒体描述（供音频/视频调用）。

    - audio：转 wav 后走 input_audio；
    - video：先抽帧再走 image_url，绝不发送上游不支持的 video_url。
    """
    if not os.path.exists(file_path):
        return f"[文件不存在: {file_path}]"
    if media_type == "video":
        desc = await _describe_video_by_frames(file_path, prompt)
        return desc or "[video未能解析]"
    try:
        source_path = file_path
        converted_path = None
        if media_type == "audio":
            source_path = await _convert_audio_to_wav(file_path)
            converted_path = source_path if source_path != file_path else None

        # 读取并编码
        async with aiofiles.open(source_path, "rb") as f:
            data = await f.read()
            base64_str = base64.b64encode(data).decode('utf-8')
        content = [
            {"type": "text", "text": prompt},
            {"type": "input_audio", "input_audio": {"data": base64_str, "format": "wav"}},
        ]

        response = await asyncio.to_thread(
            lambda: client_.chat.completions.create(
                model=MODEL_,
                messages=[{"role": "user", "content": content}],
                stream=False,
                max_tokens=200,
                timeout=60.0,
            )
        )
        response_content = response.choices[0].message.content
        reply = response_content.strip() if response_content else ""
        append_log("="*30+"多模态理解"+"="*30)
        append_log(reply)
        return reply
    except Exception as e:
        print(f"[API ERROR] 多模态解析：{e}")
        return f"[{media_type}识别失败: {e}]"
    finally:
        if 'converted_path' in locals() and converted_path:
            try:
                os.remove(converted_path)
            except OSError:
                pass


async def _convert_audio_to_wav(audio_path: str) -> str:
    """将 NapCat 常见的 AMR/音频文件转换为 Lucis 可接受的 WAV。"""
    if os.path.splitext(audio_path)[1].lower() == ".wav":
        return audio_path

    fd, wav_path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-y", "-i", audio_path, "-ar", "16000", "-ac", "1", wav_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return wav_path
    except Exception:
        try:
            os.remove(wav_path)
        except OSError:
            pass
        raise RuntimeError("语音格式转换失败，请确认 ffmpeg 已安装且支持 NapCat 音频格式")
