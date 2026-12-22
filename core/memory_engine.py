# core/memory_engine.py
import uuid
#import heapq   # Dijkstra算法（已弃用）
import jieba
import os
import time
import json
import requests
import faiss
import numpy as np
import sqlite3
import threading
import random
from collections import deque
from .virtual_clock import clock
from utils.monitor import append_log
from utils.metrics_probe import PROBE, TimedRLock

_data_lock = TimedRLock("data")

# ========== 配置常量 ==========
from config.api_config import config
OLLAMA_BASE_URL = config["ollama_base_url"]
OLLAMA_EMBED_MODEL = config["ollama_embed_model"]
EMBEDDING_API_MODE = str(config.get("embedding_api_mode", "ollama") or "ollama").strip().lower()
EMBEDDING_API_KEY = str(config.get("embedding_api_key") or "").strip()
try:
    EMBED_DIM = max(1, int(config.get("embedding_dim", 768)))
except (TypeError, ValueError):
    EMBED_DIM = 768
DB_FILE = "data/test/memory.db"     # 冷热数据交换保存地址
SIMILARITY_THRESHOLD = 0.22         # 建立语义链接的最低相似度
DEDUP_THRESHOLD = 0.92              # 余弦相似度超过此值视为重复
DEFAULT_HALF_LIFE = 2 * 24 * 3600   # 默认记忆半衰值2天
LINK_HALF_LIFE = 7 * 24 * 3600      # 统一链接半衰值7天
TEMP_HALF_LIFE = 600                # 临时记忆半衰值10分钟
STRENGTHEN_BASE = 12 * 3600         # 基础强化量12小时
INTERVAL_K = 6 * 3600               # 间隔折扣时间常数K=6小时
K_RETRIEVAL = 8                     # 半衰期常数k=5
RETRIEVAL_DEDUP_THRESHOLD = 0.75    # 检索结果去冗余弦相似度
RETRIEVAL_MIN_EFFECTIVE = 0.02      # 有效相似度最低门槛
WORDWEB_WINDOW_SIZE = 5             # 滑动窗口大小（以词为单位）
WORDWEB_MIN_COOCCURRENCE = 2        # 最小共现次数，低于此值不参与后期扩散
MAX_OUT_EDGES = 5                   # 每个节点从 links 中保留的最强出边数
MAX_QUEUE_SIZE = 2000               # 队列硬上限，防止爆炸
MAX_HOT_SIZE = 1500                 # 热记忆节点硬上限，防止爆炸
MAX_HOT_LINKS = 5000                # 热链接硬上限，防止爆炸（冷链接落入 SQLite）

# ========== 体力消耗系数 ==========
COST_FACTOR = {
    "causal": 0.5,        # 因果链接，最容易追溯
    "temporal": 1.0,      # 时序链接，正常消耗
    "semantic": 1.5,      # 系统建立的语义链接
    "semantic_fast": 2.0, # faiss 快速召回，消耗更高（联想更费力）
}
# ========== 全局状态 ==========
wordweb = {}    # {(词A, 词B): {"forward_count": int, "avg_distance": float, "last_updated": float}}
memories = {}   # {memory_id: memory_dict}
links = {}      # {(src_id, tgt_id): {"weight": float, "type": str}}
pending_deletion = set()            # 待删除记忆集合
_faiss_index = None                 # faiss 索引实例
_faiss_to_mem = []                  # faiss_id → memory_id
_mem_to_faiss = {}                  # memory_id → faiss_id
_db_conn = None                     # 全局数据库实例
hot_ids = set()                     # 当前在内存中的记忆 ID
# 注：曾用 _last_created_ids 全局累加新建记忆 ID，但 QQ 链路与认知循环都绕过清理点，
# 导致长跑中无限增长。现改为 create_memory 直接返回 id、由调用方按轮次收集（F29）。
word_to_memories = {}               # {词: set(memory_id)}

# ========== 链接增量同步标记 ==========
# 热链接的改动记在这里，保存时只落这部分，避免每次全量重写整张 links 表。
# 规模较大时（实测 9 万行）全量重写要十几秒，而绝大多数行并未变化。
_dirty_links = set()                # {(src, tgt)}：新增或权重/类型有变化
_deleted_links = set()              # {(src, tgt)}：已从内存移除，需要从 SQLite 删除
# 热记忆里发生时间/半衰期变化的 ID。保存时只同步这些行，
# 不再每次把全部热记忆 UPDATE 一遍（1500 行 × 每次保存）。
_dirty_memory_ids = set()

# ========== 每日指标计数器 ==========
# 当日累计值（每次事件发生时 +1）
_count_mem_created = 0
_count_mem_deleted = 0
_count_link_created = 0
_count_link_deleted = 0
_count_wordweb_created = 0

# 其他指标计数器（在 qq_bot 中递增）
_count_message_sent = 0
_count_self_ref = 0
_count_active_attempt = 0
_count_active_success = 0

def _bump_message_sent():
    """发送消息计数器 +1（跨模块递增必须用函数，直接 import 变量 += 不会写回）"""
    global _count_message_sent
    _count_message_sent += 1

def _bump_self_ref():
    """消息含"我"的自指计数器 +1"""
    global _count_self_ref
    _count_self_ref += 1

def _bump_link_deleted():
    """链接删除计数器 +1"""
    global _count_link_deleted
    _count_link_deleted += 1

# 日志文件路径
METRICS_LOG_FILE = "data/test/metrics_daily.jsonl"
METRICS_BASELINE_FILE = "data/test/metrics_baseline.json"

def _write_daily_metrics():
    """每日24点调用：计算今日增量，写入日志，更新基线"""
    # 读取昨日基线
    if os.path.exists(METRICS_BASELINE_FILE):
        with open(METRICS_BASELINE_FILE, 'r', encoding='utf-8-sig') as f:
            baseline = json.load(f)
    else:
        baseline = {}

    # 计算今日增量
    increments = {
        "date": time.strftime("%Y-%m-%d", time.localtime()),
        "mem_created": _count_mem_created - baseline.get("mem_created", 0),
        "mem_deleted": _count_mem_deleted - baseline.get("mem_deleted", 0),
        "link_created": _count_link_created - baseline.get("link_created", 0),
        "link_deleted": _count_link_deleted - baseline.get("link_deleted", 0),
        "wordweb_created": _count_wordweb_created - baseline.get("wordweb_created", 0),
        "msg_sent": _count_message_sent - baseline.get("msg_sent", 0),
        "self_ref": _count_self_ref - baseline.get("self_ref", 0),
        "active_attempt": _count_active_attempt - baseline.get("active_attempt", 0),
        "active_success": _count_active_success - baseline.get("active_success", 0),
    }

    # 写入日志（追加一行）
    os.makedirs(os.path.dirname(METRICS_LOG_FILE), exist_ok=True)
    with open(METRICS_LOG_FILE, 'a', encoding='utf-8') as f:
        f.write(json.dumps(increments, ensure_ascii=False) + "\n")

    # 更新基线（保存当前累计值）
    new_baseline = {
        "mem_created": _count_mem_created,
        "mem_deleted": _count_mem_deleted,
        "link_created": _count_link_created,
        "link_deleted": _count_link_deleted,
        "wordweb_created": _count_wordweb_created,
        "msg_sent": _count_message_sent,
        "self_ref": _count_self_ref,
        "active_attempt": _count_active_attempt,
        "active_success": _count_active_success,
    }
    with open(METRICS_BASELINE_FILE, 'w', encoding='utf-8') as f:
        json.dump(new_baseline, f, ensure_ascii=False)

def _init_metrics_counters():
    """启动时调用：从基线文件恢复上次保存的计数器累计值"""
    global _count_mem_created, _count_mem_deleted
    global _count_link_created, _count_link_deleted
    global _count_wordweb_created
    global _count_message_sent, _count_self_ref
    global _count_active_attempt, _count_active_success

    if not os.path.exists(METRICS_BASELINE_FILE):
        # 首次运行，没有基线文件，所有计数器保持为 0
        return

    try:
        with open(METRICS_BASELINE_FILE, 'r', encoding='utf-8-sig') as f:
            baseline = json.load(f)

        _count_mem_created = baseline.get("mem_created", 0)
        _count_mem_deleted = baseline.get("mem_deleted", 0)
        _count_link_created = baseline.get("link_created", 0)
        _count_link_deleted = baseline.get("link_deleted", 0)
        _count_wordweb_created = baseline.get("wordweb_created", 0)
        _count_message_sent = baseline.get("msg_sent", 0)
        _count_self_ref = baseline.get("self_ref", 0)
        _count_active_attempt = baseline.get("active_attempt", 0)
        _count_active_success = baseline.get("active_success", 0)

        print(f"[指标] 计数器已从基线恢复，累计值："
              f"记忆+{_count_mem_created}/-{_count_mem_deleted}，"
              f"链接+{_count_link_created}/-{_count_link_deleted}，"
              f"消息{_count_message_sent}")
    except Exception as e:
        print(f"[指标] 基线文件读取失败，计数器保持为0: {e}")

def _export_metrics_counters() -> dict:
    """导出所有当前计数器值，供持久化使用"""
    return {
        "mem_created": _count_mem_created,
        "mem_deleted": _count_mem_deleted,
        "link_created": _count_link_created,
        "link_deleted": _count_link_deleted,
        "wordweb_created": _count_wordweb_created,
        "msg_sent": _count_message_sent,
        "self_ref": _count_self_ref,
        "active_attempt": _count_active_attempt,
        "active_success": _count_active_success,
    }

def _import_metrics_counters(data: dict):
    """从持久化数据中恢复计数器值"""
    global _count_mem_created, _count_mem_deleted
    global _count_link_created, _count_link_deleted
    global _count_wordweb_created
    global _count_message_sent, _count_self_ref
    global _count_active_attempt, _count_active_success

    _count_mem_created = data.get("mem_created", _count_mem_created)
    _count_mem_deleted = data.get("mem_deleted", _count_mem_deleted)
    _count_link_created = data.get("link_created", _count_link_created)
    _count_link_deleted = data.get("link_deleted", _count_link_deleted)
    _count_wordweb_created = data.get("wordweb_created", _count_wordweb_created)
    _count_message_sent = data.get("msg_sent", _count_message_sent)
    _count_self_ref = data.get("self_ref", _count_self_ref)
    _count_active_attempt = data.get("active_attempt", _count_active_attempt)
    _count_active_success = data.get("active_success", _count_active_success)


def log_metrics_status():
    """启动自检：把计数器与数据规模写进日志，便于确认读取口径。

    只读，不修改任何计数。每日文件允许多行（读取端按日期合并求和），
    这里只报告“今日合并后的增量”，不判断重复。
    """
    counters = _export_metrics_counters()
    baseline = {}
    try:
        if os.path.exists(METRICS_BASELINE_FILE):
            with open(METRICS_BASELINE_FILE, "r", encoding="utf-8-sig") as f:
                baseline = json.load(f)
    except Exception as e:
        append_log(f"[指标自检] 基线读取失败: {e}")
    today = time.strftime("%Y-%m-%d", time.localtime())
    daily_today = {}
    rows_today = 0
    try:
        if os.path.exists(METRICS_LOG_FILE):
            with open(METRICS_LOG_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if str(rec.get("date", "")) != today:
                        continue
                    rows_today += 1
                    for key, _ in (
                        ("mem_created", ""), ("mem_deleted", ""), ("link_created", ""),
                        ("link_deleted", ""), ("wordweb_created", ""), ("msg_sent", ""),
                        ("self_ref", ""), ("active_attempt", ""), ("active_success", ""),
                    ):
                        daily_today[key] = daily_today.get(key, 0) + int(rec.get(key, 0) or 0)
    except Exception as e:
        append_log(f"[指标自检] 每日日志读取失败: {e}")

    db_count = _db_memory_count_safe()
    faiss_count = getattr(_faiss_index, "ntotal", 0) if _faiss_index is not None else 0
    append_log(
        f"[指标自检] counters={counters} baseline={baseline} "
        f"今日合并({rows_today}行)={daily_today} "
        f"memories_db={db_count} hot={len(hot_ids)} links_hot={len(links)} "
        f"faiss={faiss_count}"
    )
    PROBE.gauge("memory.db_rows", db_count)
    PROBE.gauge("memory.hot", len(hot_ids))
    PROBE.gauge("links.hot", len(links))
    PROBE.gauge("faiss.ntotal", faiss_count)


def _db_memory_count_safe() -> int:
    try:
        return int(_get_db().execute("SELECT COUNT(*) FROM memories").fetchone()[0])
    except Exception:
        return 0

# ========== 全局数据库 ==========
def _get_db():
    """获取全局数据库连接（惰性初始化）"""
    global _db_conn
    if _db_conn is None:
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
        _db_conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        _db_conn.execute("PRAGMA journal_mode=WAL")  # 提高并发读性能
        # 记忆数据可容忍断电丢最后少量事务，换取明显更快的批量写入
        _db_conn.execute("PRAGMA synchronous=NORMAL")
        # 概念层使用独立连接写同一个库；给主连接留出等待时间，避免瞬时报锁
        _db_conn.execute("PRAGMA busy_timeout=5000")
        _db_conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                vector BLOB NOT NULL,
                half_life REAL NOT NULL,
                last_accessed REAL NOT NULL,
                creation_time REAL NOT NULL,
                last_strengthen_time REAL NOT NULL,
                concept_tag_ids TEXT DEFAULT '[]'
            )
        """)
        _db_conn.execute("""
            CREATE TABLE IF NOT EXISTS links (
                src TEXT NOT NULL,
                tgt TEXT NOT NULL,
                weight REAL NOT NULL,
                type TEXT NOT NULL,
                last_accessed REAL NOT NULL,
                creation_time REAL NOT NULL,
                PRIMARY KEY (src, tgt)
            )
        """)
        # 主键 (src, tgt) 已能服务 src 前缀查询，idx_links_src 属重复索引，只拖慢写入。
        # idx_links_tgt 供"邻居查询"（src=? OR tgt=?）使用，保留。
        _db_conn.execute("DROP INDEX IF EXISTS idx_links_src")
        _db_conn.execute("CREATE INDEX IF NOT EXISTS idx_links_tgt ON links(tgt)")
        # 清理历史遗留的无用索引（曾为"按 last_accessed 排序"而建）。
        # 现在热记忆恢复与落后判定全部走 rowid（隐式主键 B 树，O(1)），
        # 这些索引不再被任何查询使用，保留只会拖慢 create_memory 的写入。
        # DROP 不扫描全表，索引不存在时是微秒级 schema 查询。
        _db_conn.execute("DROP INDEX IF EXISTS idx_memories_last_accessed")
        _db_conn.execute("DROP INDEX IF EXISTS idx_links_last_accessed")
        # 注意：启动路径上**不要**再执行 CREATE INDEX。
        # 首次建索引要全表扫描数据表（记忆表含向量，服务端实测约 490s 静默），
        # 在慢盘 VPS 上会把启动拖成分钟级。rowid 方案不需要任何新索引。
    return _db_conn

def _row_to_memory(row) -> dict | None:
    """把 memories 表的一行转成内存字典。行结构见建表语句。"""
    if row is None:
        return None
    try:
        concept_tags = json.loads(row[7]) if row[7] else []
    except (json.JSONDecodeError, TypeError):
        concept_tags = []
    return {
        "id": row[0],
        "content": row[1],
        "vector": np.frombuffer(row[2], dtype=np.float32).tolist(),
        "half_life": row[3],
        "last_accessed": row[4],
        "creation_time": row[5],
        "last_strengthen_time": row[6],
        "concept_tag_ids": concept_tags,
    }


def _load_wordweb_from_db():
    """从 SQLite 恢复字词共现网络到内存（调用方需持有 _data_lock）。

    注意：wordweb 目前**没有**独立的 SQLite 表，权威副本在 JSON 缓存里。
    本函数保留为占位：若将来为其建表，在此实现恢复逻辑即可；
    当前直接返回，字词网络由 JSON 恢复、缺失时从记忆内容重建。
    """
    return


def _load_memory_from_db(mem_id: str) -> dict:
    """从 SQLite 加载一条记忆到内存，并标记为热数据。

    数据库查询在锁外，写内存字典在短锁内：此前整个函数不持锁，
    会与下沉/保存线程并发修改 memories / hot_ids。
    """
    db = _get_db()
    row = db.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
    mem = _row_to_memory(row)
    if mem is None:
        return None
    with _data_lock:
        memories[mem_id] = mem
        hot_ids.add(mem_id)
    _load_links_for_memory(mem_id)
    return mem

def _batch_load_memories(mem_ids: list):
    """批量从 SQLite 加载记忆到内存，避免逐条查询导致 Result too large"""
    if not mem_ids:
        return
    db = _get_db()
    placeholders = ','.join('?' * len(mem_ids))
    sql = f"SELECT * FROM memories WHERE id IN ({placeholders})"
    rows = db.execute(sql, mem_ids).fetchall()
    loaded = []
    with _data_lock:
        for row in rows:
            mem_id = row[0]
            if mem_id in memories:
                continue
            mem = _row_to_memory(row)
            if mem is None:
                continue
            memories[mem_id] = mem
            hot_ids.add(mem_id)
            loaded.append(mem_id)
    for mem_id in mem_ids:
        _load_links_for_memory(mem_id)

def _evict_cold_memories(max_hot=MAX_HOT_SIZE):
    """将最久未访问的热数据移出内存，保留 SQLite 和 faiss。

    只做两件事：在短锁内挑出淘汰名单并从内存移除、把要落库的数据打包；
    SQLite 写入放到锁外执行，避免磁盘抖动把整个认知循环卡住。
    """
    with _data_lock:
        if len(hot_ids) <= max_hot:
            return
        sorted_ids = sorted(
            [mid for mid in hot_ids if mid in memories],
            key=lambda mid: memories[mid]["last_accessed"]
        )
        to_evict = sorted_ids[:len(hot_ids) - max_hot]
        if not to_evict:
            return

        params = []
        for mid in to_evict:
            mem = memories[mid]
            creation = mem.get("creation_time", mem.get("last_accessed", 0.0))
            strengthen = mem.get("last_strengthen_time", creation)
            params.append((
                mem.get("last_accessed", 0.0),
                mem.get("half_life", DEFAULT_HALF_LIFE),
                strengthen,
                mid
            ))
            del memories[mid]
            hot_ids.remove(mid)
            _dirty_memory_ids.discard(mid)
        mem_evicted = len(to_evict)

    # 锁外交给写者落库（唯一 DB 写者）
    if params:
        from core.memory_writer import WRITER
        WRITER.submit("update_times", wait=True, rows=params)
    PROBE.bump("memory.evicted", mem_evicted)

def _load_link_from_db(src_id: str, tgt_id: str):
    """从 SQLite 加载一条链接到内存（变热）。不存在返回 None。"""
    key = (src_id, tgt_id)
    with _data_lock:
        if key in links:
            return links[key]
        db = _get_db()
        row = db.execute(
            "SELECT weight, type, last_accessed, creation_time FROM links WHERE src = ? AND tgt = ?",
            (src_id, tgt_id)
        ).fetchone()
        if row is None:
            return None
        link_data = {
            "weight": row[0],
            "type": row[1],
            "last_accessed": row[2],
            "creation_time": row[3],
        }
        links[key] = link_data
        return link_data

def _load_links_for_memory(mem_id: str, limit: int = 200):
    """记忆从冷变热时，把与该记忆相连的冷链接一并载入内存（变热）。"""
    with _data_lock:
        db = _get_db()
        rows = db.execute(
            "SELECT src, tgt, weight, type, last_accessed, creation_time FROM links "
            "WHERE src = ? OR tgt = ? LIMIT ?",
            (mem_id, mem_id, limit)
        ).fetchall()
        for src, tgt, weight, ltype, last_accessed, creation_time in rows:
            key = (src, tgt)
            if key not in links:
                links[key] = {
                    "weight": weight,
                    "type": ltype,
                    "last_accessed": last_accessed,
                    "creation_time": creation_time,
                }

def _evict_cold_links(max_hot=MAX_HOT_LINKS):
    """将最久未访问的热链接移出内存（下沉到 SQLite）。

    与热记忆一样：短锁内挑选并移出内存，批量写入放到锁外。
    """
    with _data_lock:
        if len(links) <= max_hot:
            return
        sorted_keys = sorted(
            links.keys(),
            key=lambda k: links[k].get("last_accessed", links[k].get("creation_time", 0))
        )
        to_evict = sorted_keys[:len(links) - max_hot]
        if not to_evict:
            return
        params = []
        for (src, tgt) in to_evict:
            d = links[(src, tgt)]
            params.append((
                src, tgt, d["weight"], d["type"],
                d.get("last_accessed", d.get("creation_time", 0)),
                d.get("creation_time", 0),
            ))
            del links[(src, tgt)]
            # 已直接写入 SQLite，无需再算作待同步的脏数据
            _dirty_links.discard((src, tgt))
            _deleted_links.discard((src, tgt))
        link_evicted = len(to_evict)

    if params:
        from core.memory_writer import WRITER
        WRITER.submit("upsert_links", wait=True, rows=params)
    PROBE.bump("links.evicted", link_evicted)

def periodic_cold_eviction(max_mem=MAX_HOT_SIZE, max_link=MAX_HOT_LINKS) -> dict:
    """定时热节点与热链接下沉检查。超出上限的部分下沉到 SQLite，维持内存稳定。"""
    with _data_lock:
        mem_before = len(hot_ids)
        link_before = len(links)
        _evict_cold_memories(max_hot=max_mem)
        _evict_cold_links(max_hot=max_link)
        mem_evicted = mem_before - len(hot_ids)
        link_evicted = link_before - len(links)

    if mem_evicted > 0 or link_evicted > 0:
        append_log(
            f"[定时下沉] 已淘汰热数据: 记忆节点下沉 {mem_evicted} 条 (剩余热节点 {len(hot_ids)}), "
            f"热链接下沉 {link_evicted} 条 (剩余热链接 {len(links)})"
        )
    return {
        "mem_evicted": mem_evicted,
        "mem_hot": len(hot_ids),
        "link_evicted": link_evicted,
        "link_hot": len(links),
    }

def _sync_all_links_to_sqlite(full: bool = False):
    """把内存中发生变化的链接增量同步到 SQLite，并处理被删除的链接。

    默认增量：只写 _dirty_links 标记过的行、删 _deleted_links 标记过的行。
    链接规模可达数万行（实测 9 万行时全量重写需十几秒），而每次保存真正变化的
    通常只有几十行，因此增量写入把这一步从"十几秒"降到"毫秒级"。

    full=True 时退回全量对齐（读取冷链接 + 覆盖写入），仅用于修复性场景。
    返回本次写入的链接数。
    """
    with _data_lock:
        db = _get_db()

        if full:
            existing = {}
            rows = db.execute("SELECT src, tgt, weight, type, last_accessed, creation_time FROM links").fetchall()
            for src, tgt, weight, ltype, last_accessed, creation_time in rows:
                key = (src, tgt)
                if key in links:
                    continue  # 以内存热链接为准
                existing[key] = {
                    "weight": weight,
                    "type": ltype,
                    "last_accessed": last_accessed,
                    "creation_time": creation_time,
                }
            merged = dict(existing)
            for key, d in links.items():
                merged[key] = d
            db.execute("DELETE FROM links")
            db.executemany(
                """INSERT OR REPLACE INTO links (src, tgt, weight, type, last_accessed, creation_time)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    (src, tgt, d["weight"], d["type"],
                     d.get("last_accessed", d.get("creation_time", 0)),
                     d.get("creation_time", 0))
                    for (src, tgt), d in merged.items()
                ]
            )
            db.commit()
            _dirty_links.clear()
            _deleted_links.clear()
            return len(merged)

        # 删除：先处理删除，再写新增，避免同一主键两侧都命中时顺序相反
        if _deleted_links:
            db.executemany(
                "DELETE FROM links WHERE src = ? AND tgt = ?",
                [(src, tgt) for (src, tgt) in _deleted_links],
            )
        written = 0
        if _dirty_links:
            params = []
            for key in _dirty_links:
                d = links.get(key)
                if d is None:
                    continue  # 期间已被移除，交由删除逻辑处理
                src, tgt = key
                params.append((src, tgt, d["weight"], d["type"],
                               d.get("last_accessed", d.get("creation_time", 0)),
                               d.get("creation_time", 0)))
            if params:
                db.executemany(
                    """INSERT OR REPLACE INTO links (src, tgt, weight, type, last_accessed, creation_time)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    params
                )
                written = len(params)
        db.commit()
        _dirty_links.clear()
        _deleted_links.clear()
        return written

def _index_tokens(content: str) -> set:
    """把文本切成倒排索引用的词元（保留原实现：直接 jieba 分词）。"""
    return set(jieba.cut(str(content or "")))


def _build_word_to_memories():
    """从所有记忆的 content 重建词→记忆ID的倒排索引"""
    global word_to_memories
    word_to_memories.clear()
    for mem_id, mem in memories.items():
        words = set(jieba.cut(mem["content"]))
        for word in words:
            if word not in word_to_memories:
                word_to_memories[word] = set()
            word_to_memories[word].add(mem_id)
    print(f"[词网] 倒排索引重建完成，共 {len(word_to_memories)} 个词")


# ========== 模型加载 ==========
def _ensure_embedding_model():
    """确保 Ollama embedding 模型已拉取；OpenAI 兼容网络接口无需拉取。"""
    if EMBEDDING_API_MODE == "openai":
        return
    import requests
    base_name = OLLAMA_EMBED_MODEL.split(":")[0]
    try:
        tags = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=10).json()
        models = [m.get("name", "") for m in tags.get("models", [])]
        if any(m == OLLAMA_EMBED_MODEL or m.startswith(base_name) for m in models):
            return
    except Exception:
        # 列表请求失败（Ollama 未就绪等）则跳过自动拉取，交给后续错误提示
        return

    print(f"[Ollama] 未检测到模型 {OLLAMA_EMBED_MODEL}，正在自动拉取（约400MB，首次可能较慢）...")
    try:
        resp = requests.post(
            f"{OLLAMA_BASE_URL}/api/pull",
            json={"model": OLLAMA_EMBED_MODEL},
            timeout=1800,
        )
        resp.raise_for_status()
        print("[Ollama] 模型拉取完成")
    except Exception as e:
        print(f"[Ollama] 模型拉取失败: {e}")


def get_model():
    print("正在启动语义模型")
    try:
        _ensure_embedding_model()
        text_to_vector("启动")
    except Exception as e:
        print(f"[Ollama] 模型预热失败: {e}")
    print("语义模型启动完成！")

def text_to_vector(text: str) -> list:
    """把文本转换为语义向量。

    embedding_api_mode=ollama：走 Ollama 原生 /api/embed（旧端点自动回退）。
    embedding_api_mode=openai：走任意 OpenAI 兼容 /v1/embeddings 网络接口，
    地址可填 http://.../v1、https://api.openai.com/v1 或完整 /v1/embeddings。
    """
    if EMBEDDING_API_MODE == "openai":
        base = str(OLLAMA_BASE_URL or "").strip().rstrip("/")
        if not base:
            raise ValueError("embedding_api_mode=openai 但未配置 embedding 服务地址")
        if base.endswith("/embeddings"):
            url = base
        elif base.endswith("/v1"):
            url = base + "/embeddings"
        else:
            url = base + "/v1/embeddings"
        headers = {"Content-Type": "application/json"}
        if EMBEDDING_API_KEY:
            headers["Authorization"] = f"Bearer {EMBEDDING_API_KEY}"
        try:
            resp = requests.post(
                url,
                json={"model": OLLAMA_EMBED_MODEL, "input": text},
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("data") if isinstance(data, dict) else None
            if items:
                embedding = items[0].get("embedding")
            else:
                embedding = data.get("embedding") if isinstance(data, dict) else None
            if embedding is None:
                raise ValueError("网络 embedding 返回中未找到向量字段")
            vec = list(embedding)
            if len(vec) != EMBED_DIM:
                raise ValueError(
                    f"embedding 维度不匹配：配置 embedding_dim={EMBED_DIM}，"
                    f"接口返回 {len(vec)}；请修改“向量维度”配置后重启"
                )
            return vec
        except requests.exceptions.ConnectionError:
            print("[Embedding] 网络连接失败，请检查 embedding 服务地址")
            raise
        except requests.exceptions.Timeout:
            print("[Embedding] 网络请求超时")
            raise
        except requests.exceptions.HTTPError as e:
            print(f"[Embedding] HTTP 错误: {e}")
            raise
        except (KeyError, ValueError, TypeError) as e:
            print(f"[Embedding] 解析响应失败: {e}")
            raise

    url_new = f"{OLLAMA_BASE_URL}/api/embed"
    url_old = f"{OLLAMA_BASE_URL}/api/embeddings"
    try:
        # 新版端点 /api/embed
        resp = requests.post(url_new, json={"model": OLLAMA_EMBED_MODEL, "input": text}, timeout=30)
        if resp.status_code == 200:
            data = resp.json()
            embeddings = data.get("embeddings")
            if embeddings:
                vec = list(embeddings[0])
                if len(vec) != EMBED_DIM:
                    raise ValueError(
                        f"embedding 维度不匹配：配置 embedding_dim={EMBED_DIM}，"
                        f"Ollama 返回 {len(vec)}；请修改“向量维度”配置后重启"
                    )
                return vec
        # 旧版端点 /api/embeddings（新版不可用时回退）
        resp = requests.post(url_old, json={"model": OLLAMA_EMBED_MODEL, "prompt": text}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        embedding = data.get("embedding")
        if embedding is None:
            raise ValueError("Ollama 返回的数据中未找到 'embedding' 字段")
        vec = list(embedding)
        if len(vec) != EMBED_DIM:
            raise ValueError(
                f"embedding 维度不匹配：配置 embedding_dim={EMBED_DIM}，"
                f"Ollama 返回 {len(vec)}；请修改“向量维度”配置后重启"
            )
        return vec
    except requests.exceptions.ConnectionError:
        print("[Ollama] 连接失败，请确认 Ollama 服务是否已启动（默认地址：http://localhost:11434）")
        raise
    except requests.exceptions.Timeout:
        print("[Ollama] 请求超时，请检查网络或 Ollama 服务响应")
        raise
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            print(f"[Ollama] 模型不存在或未拉取，请运行: ollama pull {OLLAMA_EMBED_MODEL}")
        else:
            print(f"[Ollama] HTTP 错误: {e}")
        raise
    except (KeyError, ValueError) as e:
        print(f"[Ollama] 解析响应失败: {e}")
        raise

def cosine_similarity(vec_a: list, vec_b: list) -> float:
    a = np.array(vec_a)
    b = np.array(vec_b)
    dot = np.dot(a, b)
    norm_a = np.linalg.norm(a)
    norm_b = np.linalg.norm(b)
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)

def _grow_wordweb(content: str, mem_id: str):
    """从记忆文本中提取字词时序关系，织入字词网络。不做任何认知决策。"""
    words = list(jieba.cut(content))
    for i, word_a in enumerate(words):
        # 滑动窗口：看当前词后面的几个词
        for j in range(i + 1, min(i + 1 + WORDWEB_WINDOW_SIZE, len(words))):
            word_b = words[j]
            key = (word_a, word_b)
            distance = j - i
            now = clock.now()
            if key in wordweb:
                entry = wordweb[key]
                # 增量更新平均距离
                total = entry["forward_count"] * entry["avg_distance"]
                entry["forward_count"] += 1
                entry["avg_distance"] = (total + distance) / entry["forward_count"]
                entry["last_updated"] = now
            else:
                wordweb[key] = {
                    "forward_count": 1,
                    "avg_distance": float(distance),
                    "last_updated": now
                }
                global _count_wordweb_created
                _count_wordweb_created += 1
    for word in set(words):  # 每个词只记录一次
        if word not in word_to_memories:
            word_to_memories[word] = set()
        word_to_memories[word].add(mem_id)

# ========== faiss索引操作 ==========
def _init_faiss_index():
    """初始化或加载 faiss 索引"""
    global _faiss_index, _faiss_to_mem, _mem_to_faiss
    _faiss_index = faiss.IndexFlatIP(EMBED_DIM)  # 内积索引，等价于余弦相似度（需归一化向量）
    _faiss_to_mem = []
    _mem_to_faiss = {}
    print(f"[faiss] 索引初始化完成，维度={EMBED_DIM}")

def _rebuild_faiss_index():
    """从 SQLite 全量重建 faiss 索引和映射表"""
    with _data_lock:
        global _faiss_index, _faiss_to_mem, _mem_to_faiss
        _init_faiss_index()
        db = _get_db()
        rows = db.execute("SELECT id, vector FROM memories").fetchall()
        for mem_id, vec_blob in rows:
            vec = np.frombuffer(vec_blob, dtype=np.float32).reshape(1, -1)
            if vec.shape[1] != EMBED_DIM:
                raise ValueError(
                    f"记忆库向量维度为 {vec.shape[1]}，当前 embedding_dim={EMBED_DIM}。"
                    "更换向量模型后需要重建全部记忆向量，或恢复原向量维度。"
                )
            faiss.normalize_L2(vec)
            _faiss_index.add(vec)
            faiss_id = _faiss_index.ntotal - 1
            _faiss_to_mem.append(mem_id)
            _mem_to_faiss[mem_id] = faiss_id
        print(f"[faiss] 从 SQLite 全量重建完成，共 {_faiss_index.ntotal} 条向量")

# ========== 记忆核心操作 ==========
def generate_memory_id() -> str:
    return str(uuid.uuid4())

def add_link(src_id: str, tgt_id: str, weight: float, link_type: str):
    key = (src_id, tgt_id)
    now = clock.now()
    with _data_lock:
        if key in links:
            old_weight = links[key]["weight"]
            new_weight = min(1.0, old_weight + 0.1 * weight)
            links[key]["weight"] = new_weight
            links[key]["type"] = link_type
            links[key]["last_accessed"] = now
        else:
            links[key] = {"weight": weight, "type": link_type, "last_accessed": now, "creation_time": now}
            global _count_link_created
            _count_link_created += 1
        _dirty_links.add(key)
        _deleted_links.discard(key)

def decay_link(src_id: str, tgt_id: str) -> float:
    key = (src_id, tgt_id)
    with _data_lock:
        if key not in links:
            return 0.0
        now = clock.now()
        delta = now - links[key].get("last_accessed", links[key].get("creation_time", now))
        decay = time_decay(delta, LINK_HALF_LIFE)
        new_weight = links[key]["weight"] * decay
        if new_weight < 0.01:
            del links[key]
            _dirty_links.discard(key)
            _deleted_links.add(key)
            return 0.0
        links[key]["weight"] = new_weight
        links[key]["last_accessed"] = now
        _dirty_links.add(key)
        return new_weight

def build_initial_links(new_mem_id: str):
    new_mem = memories.get(new_mem_id)
    if not new_mem:
        return
    new_vec = np.array(new_mem["vector"], dtype=np.float32).reshape(1, -1)
    faiss.normalize_L2(new_vec)

    # 用 faiss 找最相似的 top-10 个已有节点
    k = min(10, _faiss_index.ntotal)
    if k == 0:
        return
    scores, faiss_ids = _faiss_index.search(new_vec, k)

    for score, faiss_id in zip(scores[0], faiss_ids[0]):
        if faiss_id == -1:
            continue
        other_id = _faiss_to_mem[faiss_id]
        if other_id == new_mem_id:
            continue
        sim = float(score)  # 内积 = 余弦相似度
        if sim >= SIMILARITY_THRESHOLD:
            add_link(new_mem_id, other_id, sim, "semantic")
            add_link(other_id, new_mem_id, sim, "semantic")

def get_random_memory_id() -> str | None:
    """在锁保护下安全随机选取一个记忆 ID，避免并发迭代或下沉删除引发异常。
    依次检查：hot_ids -> memories -> SQLite 数据库兜底。
    """
    with _data_lock:
        if hot_ids:
            return random.choice(tuple(hot_ids))
        if memories:
            return random.choice(tuple(memories.keys()))
        try:
            db = _get_db()
            row = db.execute("SELECT id FROM memories ORDER BY RANDOM() LIMIT 1").fetchone()
            if row:
                return row[0]
        except Exception:
            pass
        return None

def get_memory_content(mem_id: str) -> str | None:
    """在锁保护下安全获取记忆文本。如果已不在内存则从数据库兜底读取。"""
    with _data_lock:
        mem = memories.get(mem_id)
        if mem:
            return mem.get("content")
        loaded = _load_memory_from_db(mem_id)
        if loaded:
            return loaded.get("content")
        return None

def validate_vector(vec) -> np.ndarray:
    """校验并归一化记忆向量。不合法时抛 ValueError。

    为什么必须在写入前校验：原实现先 INSERT 提交、后 faiss.add()，
    一旦维度不符或含 NaN/全零，add() 抛异常但坏向量已经落库，
    之后连全量重建索引都会失败，库被污染且难以自愈。
    """
    if vec is None:
        raise ValueError("向量为空")
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        raise ValueError("向量为空")
    if arr.size != EMBED_DIM:
        raise ValueError(f"向量维度错误：期望 {EMBED_DIM}，实际 {arr.size}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("向量包含 NaN/Inf")
    norm = float(np.linalg.norm(arr))
    if norm <= 0:
        raise ValueError("向量全零")
    return arr


def create_memory(content: str, half_life: float = DEFAULT_HALF_LIFE,
                  occurred_at: float = None, dedup: bool = False,
                  dedup_window: float = 300.0) -> str:
    """写入一条记忆。

    occurred_at: 可选的**真实 Unix 时间戳**（消息发生时间）。聊天记录用它作为
    creation_time，记忆的时间前缀才会显示“当时/几天前”，而不是入库时刻。
    dedup=True 时，在 dedup_window 秒内与已有记忆高度相似则返回已有 ID，
    用于辉夜自己的“我想”念头，避免每轮新建一条近重复节点。
    """
    if dedup:
        try:
            existing = semantic_dedup(content, time_tolerance=float(dedup_window))
            if existing:
                return existing
        except Exception:
            pass
    vec = text_to_vector(content)
    # 先校验（维度/有限值/非零），不合法直接拒绝写入，避免污染数据库与索引
    vec_arr = validate_vector(vec).reshape(1, -1)
    mem_id = generate_memory_id()
    now = clock.now()
    created = now
    if occurred_at is not None:
        try:
            real_ts = float(occurred_at)
            if real_ts > 1e12:
                real_ts /= 1000.0
            if real_ts > 0:
                created = clock.from_real_time(real_ts)
                if created > now:
                    created = now
        except (TypeError, ValueError):
            created = now
    memory_dict = {
        "id": mem_id,
        "content": content,
        "vector": vec,
        "half_life": half_life,
        "last_accessed": now,
        "creation_time": created,
        "last_strengthen_time": now,
        "concept_tag_ids": []
    }

    db = _get_db()
    row = (
        mem_id, content, vec_arr.tobytes(),
        half_life, now, created, now, json.dumps([]),
    )
    # 单写者：写库交给 MemoryWriter（进程/线程），主进程只维护内存与 faiss。
    # 注意**不能在持有 _data_lock 时等待写者**：写者线程自己也要拿 _data_lock
    # 做时间戳同步，持锁等待会形成 AB-BA 死锁。这里先在锁外提交，再短锁改内存。
    from core.memory_writer import WRITER
    result = WRITER.submit("insert_memory", wait=True, rows=[row])
    if result is None:
        # 写者未就绪或超时：退回直接写，绝不让新记忆悬空
        db.execute(
            """INSERT INTO memories (id, content, vector, half_life, last_accessed,
               creation_time, last_strengthen_time, concept_tag_ids)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            row,
        )
        db.commit()

    with _data_lock:
        faiss.normalize_L2(vec_arr)
        _faiss_index.add(vec_arr)
        faiss_id = _faiss_index.ntotal - 1
        _faiss_to_mem.append(mem_id)
        _mem_to_faiss[mem_id] = faiss_id

        memories[mem_id] = memory_dict
        hot_ids.add(mem_id)

        build_initial_links(mem_id)
        _grow_wordweb(content, mem_id)

    # 统一检索存储：分词概念 + 词网共现 + 与上一条记忆的双向时间边。
    # 派生索引失败不能影响记忆本身入库。
    try:
        from core import retrieval_store as RS
        RS.index_memory(mem_id, content, creation_time=created)
    except Exception as e:
        append_log(f"[检索存储] 记忆 {mem_id[:8]} 建索引失败: {e}")

    global _count_mem_created
    _count_mem_created += 1
    return mem_id

def access_memory(mem_id: str):
    with _data_lock:
        mem = memories.get(mem_id)
        if not mem:
            return
        now = clock.now()
        mem["last_accessed"] = now
        delta_t = now - mem["last_strengthen_time"]
        if delta_t < 0:
            delta_t = 0
        discount = delta_t / (INTERVAL_K + delta_t)
        strengthen_amount = STRENGTHEN_BASE * discount
        mem["half_life"] += strengthen_amount
        mem["last_strengthen_time"] = now
        _dirty_memory_ids.add(mem_id)

def time_decay(delta_t: float, half_life: float) -> float:
    if half_life <= 0:
        return 1.0
    return 2 ** (-delta_t / half_life)

def recall_weight(mem: dict, now: float = None) -> float:
    """统一的时间可召回权重：decay × freshness。

    所有检索入口（向量、分词概念、时间邻居等）共用同一套生命周期规则：
    - decay 仍按 last_accessed 与记忆自身 half_life 的艾宾浩斯衰减；
    - freshness 同样以最近一次访问/强化时间与自身 half_life 计。
    """
    if now is None:
        now = clock.now()
    half_life = float(mem.get("half_life") or DEFAULT_HALF_LIFE)
    last_access = float(mem.get("last_accessed") or 0.0)
    delta = max(0.0, now - last_access)
    if half_life > 0:
        decay = min(2 ** (-delta / half_life), 0.95)
    else:
        decay = 1.0
    last_touch = max(
        float(mem.get("last_accessed") or 0.0),
        float(mem.get("last_strengthen_time") or 0.0),
    )
    if last_touch <= 0:
        last_touch = float(mem.get("creation_time") or now)
    time_since_access = max(0.0, now - last_touch)
    if half_life > 0:
        freshness = 1.0 / (1.0 + time_since_access / half_life)
    else:
        freshness = 1.0
    return decay * freshness


def check_and_handle_expired(mem_id: str) -> bool:
    mem = memories.get(mem_id)
    if not mem:
        return False
    now = clock.now()
    delta = now - mem["last_accessed"]
    decay = 2 ** (-delta / mem["half_life"])
    if decay < 0.001:
        pending_deletion.add(mem_id)
        del memories[mem_id]
        return False
    return True

def retrieve_similar(query_text: str, k: int = K_RETRIEVAL) -> list:
    append_log(f"=====搜索关键词：{query_text}=====")
    q_vec = np.array(text_to_vector(query_text), dtype=np.float32).reshape(1, -1)
    faiss.normalize_L2(q_vec)

    # 粗筛：faiss 快速召回 k * 3 个候选
    search_k = k * 5
    scores, faiss_ids = _faiss_index.search(q_vec, search_k)

    # 精确筛选：时间衰减 + 去冗余
    now = clock.now()
    results = []
    seen_ids = set()

    for score, faiss_id in zip(scores[0], faiss_ids[0]):
        if faiss_id == -1:            # faiss 返回 -1 表示无效结果
            continue
        mem_id = _faiss_to_mem[faiss_id]

        mem = memories.get(mem_id)
        if not mem:
            mem = _load_memory_from_db(mem_id)

        if not mem or mem_id in seen_ids:
            continue
        seen_ids.add(mem_id)

        # 统一时间权重：decay × freshness（与其它检索入口共用）
        effective = score * recall_weight(mem, now)  # score 是余弦相似度（内积，因为向量已归一化）

        if effective < RETRIEVAL_MIN_EFFECTIVE:
            continue
        results.append((effective, mem))
        access_memory(mem_id)

    results.sort(key=lambda x: x[0], reverse=True)

    # 去冗余
    deduped = []
    for sim, mem in results:
        content_dup = any(mem["content"] == sel_mem["content"] for _, sel_mem in deduped)
        if content_dup:
            continue
        redundant = False
        for _, sel_mem in deduped:
            if cosine_similarity(mem["vector"], sel_mem["vector"]) > RETRIEVAL_DEDUP_THRESHOLD:
                redundant = True
                break
        if not redundant:
            deduped.append((sim, mem))
            if len(deduped) >= k:
                break

    for sim, mem in deduped:
        content = mem["content"]
        append_log(f"检索到“{content}”,相似度：{sim}")

    return deduped[:k]

def retrieve_by_exact_keywords(keywords: list, k: int = 5) -> list:
    """
    通过词网倒排索引，精确查找包含任意关键词的记忆。
    返回: [(score, memory_dict), ...]
    """
    matched_ids = set()
    MAX_IDS_PER_KEYWORD = 50   # 每个关键词最多取 50 个记忆ID
    for kw in keywords:
        if kw in word_to_memories:
            ids = word_to_memories[kw]
            if len(ids) > MAX_IDS_PER_KEYWORD:
                # 如果太多，随机取一部分（或按最近访问时间排序，这里简单用 set 迭代截断）
                ids = set(list(ids)[:MAX_IDS_PER_KEYWORD])
            matched_ids.update(ids)

    # 限制总数
    MAX_TOTAL_IDS = 100
    if len(matched_ids) > MAX_TOTAL_IDS:
        matched_ids = set(list(matched_ids)[:MAX_TOTAL_IDS])

    # 收集需要从 SQLite 加载的 ID
    cold_ids = [mid for mid in matched_ids if mid not in memories]
    if cold_ids:
        # 批量加载冷记忆
        _batch_load_memories(cold_ids)
    
    results = []
    now = clock.now()
    for mem_id in matched_ids:
        mem = memories.get(mem_id)
        if not mem:
            continue
        delta = now - mem["last_accessed"]
        decay = 2 ** (-delta / mem["half_life"])
        decay = min(decay, 0.95)
        effective = 0.85 * decay
        if effective < RETRIEVAL_MIN_EFFECTIVE:
            continue
        results.append((effective, mem))
        access_memory(mem_id)
    
    results.sort(key=lambda x: x[0], reverse=True)
    return results[:k]

def pathfind_activation(seed_ids: list, max_stamina: float = 3.0, top_k: int = 8, max_steps: int = 2, inhibited_edges: set = None, output_visited_edges: list = None) -> list:
    """
    受限 BFS 激活扩散（双图合并版）
    - 同时使用有向链接（causal/temporal/semantic）和 faiss 弱语义链接（semantic_fast）
    - 边类型感知体力消耗
    - 每条边最多访问一次（全局 visited 边集合）
    - 每个节点最多扩展 MAX_OUT_EDGES 条最强出边（仅对 links 边剪枝，faiss 边不受限）
    - inhibited_edges: 可选的被抑制边集合 (src_id, tgt_id)，扩散时跳过
    - output_visited_edges: 若提供 list，每条遍历过的边 (src, tgt) 会追加至此
    """
    if inhibited_edges is None:
        inhibited_edges = set()
    with _data_lock:
        adj = {}
        for (src, tgt), link_data in list(links.items()):
            if (src, tgt) in inhibited_edges:
                continue
            if src not in adj:
                adj[src] = []
            w = decay_link(src, tgt)
            if w > 0:
                adj[src].append((tgt, w, link_data.get("type", "semantic")))

        for src in adj:
            adj[src].sort(key=lambda x: x[1], reverse=True)
            if len(adj[src]) > MAX_OUT_EDGES:
                adj[src] = adj[src][:MAX_OUT_EDGES]

        for seed in seed_ids:
            if seed not in memories:
                continue
            seed_vec = np.array(memories[seed]["vector"], dtype=np.float32).reshape(1, -1)
            faiss.normalize_L2(seed_vec)
            k_sem = min(5, _faiss_index.ntotal)
            if k_sem == 0:
                continue
            scores, faiss_ids = _faiss_index.search(seed_vec, k_sem + 1)
            for score, fid in zip(scores[0], faiss_ids[0]):
                if fid == -1:
                    continue
                neighbor_id = _faiss_to_mem[fid]
                if neighbor_id == seed:
                    continue
                sim = float(score)
                if sim < SIMILARITY_THRESHOLD:
                    continue
                adj.setdefault(seed, []).append((neighbor_id, sim, "semantic_fast"))
                adj.setdefault(neighbor_id, []).append((seed, sim, "semantic_fast"))

        activation = {}
        visited_edges = set()

        for seed in seed_ids:
            if seed not in memories:
                continue
            q = deque()
            q.append((seed, max_stamina, 0))
            best = {(seed, 0): max_stamina}
            while q:
                if len(q) > MAX_QUEUE_SIZE:
                    break
                cur, stamina, steps = q.popleft()
                if steps >= max_steps:
                    continue
                for tgt, current_weight, edge_type in adj.get(cur, []):
                    if tgt not in memories:
                        loaded = _load_memory_from_db(tgt)
                        if loaded is None:
                            continue
                    edge_key = (cur, tgt)
                    if edge_key in visited_edges:
                        continue
                    visited_edges.add(edge_key)
                    if output_visited_edges is not None:
                        output_visited_edges.append(edge_key)
                    factor = COST_FACTOR.get(edge_type, 1.0)
                    cost = (1.0 / current_weight) * factor
                    new_stamina = stamina - cost
                    if new_stamina < 0:
                        continue
                    new_steps = steps + 1
                    if tgt != seed and (tgt not in activation or new_stamina > activation[tgt]):
                        activation[tgt] = new_stamina
                    state_key = (tgt, new_steps)
                    if new_stamina > best.get(state_key, -1):
                        best[state_key] = new_stamina
                        q.append((tgt, new_stamina, new_steps))

        sorted_items = sorted(activation.items(), key=lambda x: x[1], reverse=True)
        result = []
        for node_id, score in sorted_items[:top_k]:
            access_memory(node_id)
            result.append((memories[node_id], score))
        return result

def semantic_dedup(content: str, time_tolerance: float = 1.0, now: float = None) -> str | None:
    """
    检查 content 是否与已有记忆高度重复。
    若已有记忆的创建时间与基准时间 now 相差超过 time_tolerance 秒（默认1秒），
    视为不同时间的记忆，不去重。只有内容相似且时间相近才返回已有记忆ID并强化。
    now: 比较基准（虚拟时间）。默认取当前时钟；传入消息发送时间时，可按消息实际时间去重。
    返回重复记忆的 ID；否则返回 None。
    """
    vec = text_to_vector(content)
    if now is None:
        now = clock.now()
    best_id = None
    best_sim = 0.0
    for mem_id, mem in memories.items():
        sim = cosine_similarity(vec, mem["vector"])
        if sim < DEDUP_THRESHOLD:
            continue
        time_diff = abs(now - mem.get("creation_time", 0))
        if time_diff > time_tolerance:
            continue
        if sim > best_sim:
            best_sim = sim
            best_id = mem_id
    if best_id:
        access_memory(best_id)  # 强化半衰期
        return best_id
    return None

def provide_for_monitor() -> int:
    return len(memories), len(links), len(wordweb)

# 模块加载时初始化 faiss 索引
_init_faiss_index()

def _flush_hot_memory_timestamps(db):
    """把热记忆中**发生过变化**的时间字段同步到 SQLite（调用方需持有 _data_lock）。

    为什么必须做：access_memory() 只改内存，SQLite 里的 last_accessed/half_life
    仍是旧值。而过期判定读的是 SQLite——若不在判定前同步，刚被召回强化的热记忆
    会按陈旧值被判定过期，随即被物理删除（实测可复现）。

    只同步 _dirty_memory_ids：此前每次保存都 UPDATE 全部热记忆（1500 行），
    绝大多数行其实没变。
    """
    params = []
    for mid in list(_dirty_memory_ids):
        mem = memories.get(mid)
        if not mem:
            _dirty_memory_ids.discard(mid)
            continue
        creation = mem.get("creation_time", mem.get("last_accessed", 0.0))
        params.append((
            mem.get("last_accessed", 0.0),
            mem.get("half_life", DEFAULT_HALF_LIFE),
            mem.get("last_strengthen_time", creation),
            mid,
        ))
    if params:
        db.executemany(
            "UPDATE memories SET last_accessed=?, half_life=?, last_strengthen_time=? WHERE id=?",
            params
        )
        db.commit()
        _dirty_memory_ids.clear()
        PROBE.bump("memory.timestamps_flushed", len(params))


def _purge_expired_memories(expiration_threshold=0.001):
    """
    物理删除衰减到极低水平的记忆。
    返回：被删除的记忆ID列表。

    判定前先把热记忆的强化结果同步入库（见 _flush_hot_memory_timestamps），
    否则刚被召回的旧记忆会被误删。
    """
    db = _get_db()
    now = clock.now()
    # 先把内存里最新的访问/强化结果落库，保证过期判定用的是最新值。
    # 走单写者而不是主进程直接 UPDATE：DB 写只允许一个执行者。
    from core.memory_writer import WRITER
    WRITER.submit("sync_links", wait=True)
    rows = db.execute("SELECT id, last_accessed, half_life FROM memories").fetchall()
    expired_ids = []
    for mem_id, last_accessed, half_life in rows:
        delta = now - last_accessed
        if delta < 0:
            delta = 0
        decay = 2 ** (-delta / half_life)
        if decay < expiration_threshold:
            expired_ids.append(mem_id)

    if not expired_ids:
        return []

    # 删除交给写者（唯一 DB 写者）；同时清理内存与脏标记。
    # 内存改动放在短锁内，等写者 ack 放在锁外（写者同步时自己也要拿 _data_lock）。
    expired_set = set(expired_ids)
    with _data_lock:
        dead_links = [k for k in list(links.keys()) if k[0] in expired_set or k[1] in expired_set]
        for k in dead_links:
            del links[k]
            _dirty_links.discard(k)
            _deleted_links.discard(k)
        for mem_id in expired_ids:
            memories.pop(mem_id, None)
            hot_ids.discard(mem_id)
            _dirty_memory_ids.discard(mem_id)

    # 同步清理统一检索存储中的分词概念、词网与时间边引用
    try:
        from core import retrieval_store as RS
        RS.remove_memories(expired_ids)
    except Exception as e:
        append_log(f"[检索存储] 清理过期记忆索引失败: {e}")

    from core.memory_writer import WRITER
    WRITER.submit("delete_memories", wait=True, ids=expired_ids)

    # 倒排索引同步清理：否则已删记忆仍会通过关键词检索被"召回"（F11）
    global _count_mem_deleted
    _count_mem_deleted += len(expired_ids)

    # faiss 索引无法直接删除，稍后由调用者全量重建
    return expired_ids
