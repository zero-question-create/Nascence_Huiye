# core/retrieval_store.py
# ========================================================================
# 初步统一的检索存储（新体系，独立表，不破坏旧表）：
#
#   retrieval_concepts      统一概念节点：kind='term'（分词概念）/ 'event'（事件概念）
#   retrieval_members       概念 → 记忆成员（term 带词频/首位置；event 带事件成员）
#   retrieval_aliases       事件概念别名（兼容旧 concept_aliases）
#   retrieval_events        事件概念事件段（兼容旧 concept_events）
#   retrieval_cooccurrence  词网共现边（替代原 wordweb.json 的 SQLite 权威表）
#   memory_time_edges       记忆间双向时间边；gap_seconds=原始时间间隔，仅用于
#                           召回同段相邻记忆，不参与相似度/评分排序
#   retrieval_memory_index  已建索引的记忆与内容哈希（幂等重建）
#
# 旧表 concepts/concept_events/concept_aliases 保持原样以兼容现有代码；
# migrate_legacy() 会把旧概念/词网/记忆重建进新表，新写入由 memory_engine
# 与 concept_store 增量镜像到新表。
# ========================================================================

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import deque

import jieba

DB_FILE = None          # 测试可覆写；None 表示跟随 core.memory_engine.DB_FILE
SCHEMA_VERSION = "1"
TERM_WINDOW_SIZE = 5    # 与原 wordweb 的滑动窗口一致

# 查询侧过滤的高频泛词（索引仍保留全部有效分词，避免"全部存为概念"丢数据）
QUERY_STOPWORDS = {
    "的", "了", "着", "过", "和", "与", "及", "或", "而", "但", "也", "都",
    "就", "还", "又", "很", "太", "更", "最", "是", "在", "有", "没", "不",
    "我", "你", "他", "她", "它", "我们", "你们", "他们", "她们", "它们",
    "这", "那", "这个", "那个", "这里", "那里", "这样", "那样", "什么",
    "怎么", "怎样", "为什么", "哪", "哪个", "哪里", "谁", "吗", "呢", "啊",
    "吧", "呀", "哦", "嗯", "一个", "一下", "一点", "一些", "可以", "可能",
    "应该", "已经", "还是", "只是", "就是", "然后", "因为", "所以", "如果",
    "但是", "而且", "或者", "以及", "对于", "关于", "关于", "今天", "昨天",
    "明天", "现在", "刚才", "时候", "记得", "知道", "觉得", "说", "想", "看",
    "去", "来", "要", "会", "能", "把", "被", "让", "给", "对", "从", "到",
    "上", "下", "里", "中", "外", "前", "后", "左", "右", "个", "些", "吗",
}

_TOKEN_RE = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")
_lock = threading.RLock()


def _db_path() -> str:
    if DB_FILE:
        return DB_FILE
    from core import memory_engine as me
    return me.DB_FILE


def _connect(path: str = None) -> sqlite3.Connection:
    p = path or _db_path()
    abs_dir = os.path.dirname(os.path.abspath(p))
    if abs_dir:
        os.makedirs(abs_dir, exist_ok=True)
    conn = sqlite3.connect(p, timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _connect_readonly(path: str) -> sqlite3.Connection:
    """只读连接：不写 WAL/头信息，未迁移数据库上做检索探测时不触碰原库。"""
    from urllib.parse import quote
    p = os.path.abspath(path).replace("\\", "/")
    conn = sqlite3.connect("file:" + quote(p, safe="/:") + "?mode=ro",
                           uri=True, timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _has_schema(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retrieval_concepts'"
    ).fetchone()
    return row is not None


def _ensure_schema(conn: sqlite3.Connection):
    if _has_schema(conn):
        return
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS retrieval_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS retrieval_concepts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'term',
            vector BLOB,
            occurrences TEXT NOT NULL DEFAULT '[]',
            total_count INTEGER NOT NULL DEFAULT 0,
            member_count INTEGER NOT NULL DEFAULT 0,
            creation_time REAL NOT NULL,
            last_accessed REAL NOT NULL,
            last_recalled REAL DEFAULT 0,
            meta TEXT NOT NULL DEFAULT '{}'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_retrieval_concepts_kind_name
            ON retrieval_concepts(kind, name);
        CREATE TABLE IF NOT EXISTS retrieval_members (
            concept_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            hits INTEGER NOT NULL DEFAULT 1,
            position INTEGER,
            created_time REAL,
            PRIMARY KEY (concept_id, memory_id)
        );
        CREATE INDEX IF NOT EXISTS idx_retrieval_members_memory
            ON retrieval_members(memory_id);
        CREATE INDEX IF NOT EXISTS idx_retrieval_members_concept
            ON retrieval_members(concept_id);
        CREATE TABLE IF NOT EXISTS retrieval_events (
            id TEXT PRIMARY KEY,
            concept_id TEXT NOT NULL,
            member_ids TEXT NOT NULL DEFAULT '[]',
            start_time REAL NOT NULL,
            end_time REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_retrieval_events_concept
            ON retrieval_events(concept_id);
        CREATE TABLE IF NOT EXISTS retrieval_aliases (
            concept_id TEXT NOT NULL,
            alias TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (concept_id, alias)
        );
        CREATE TABLE IF NOT EXISTS retrieval_cooccurrence (
            src_concept_id TEXT NOT NULL,
            tgt_concept_id TEXT NOT NULL,
            forward_count INTEGER NOT NULL DEFAULT 1,
            avg_distance REAL NOT NULL DEFAULT 1.0,
            last_updated REAL NOT NULL,
            PRIMARY KEY (src_concept_id, tgt_concept_id)
        );
        CREATE TABLE IF NOT EXISTS memory_time_edges (
            src_memory_id TEXT NOT NULL,
            tgt_memory_id TEXT NOT NULL,
            gap_seconds REAL NOT NULL,
            creation_time REAL NOT NULL,
            PRIMARY KEY (src_memory_id, tgt_memory_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_time_edges_src
            ON memory_time_edges(src_memory_id);
        CREATE TABLE IF NOT EXISTS retrieval_memory_index (
            memory_id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            indexed_at REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO retrieval_meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )
    conn.commit()


class _Open:
    """短连接上下文：每次操作开/关连接，避免 Windows 测试临时库被句柄占用。"""

    def __init__(self, path: str = None, create: bool = True):
        self.path = path
        self.create = create
        self.conn = None

    def __enter__(self):
        p = self.path or _db_path()
        if not self.create and not os.path.exists(p):
            return None
        conn = _connect(p) if self.create else _connect_readonly(p)
        if self.create:
            _ensure_schema(conn)
        elif not _has_schema(conn):
            conn.close()
            return None
        self.conn = conn
        return conn

    def __exit__(self, exc_type, exc, tb):
        conn = self.conn
        if conn is None:
            return False
        try:
            if exc_type is None:
                conn.commit()
            else:
                conn.rollback()
        finally:
            conn.close()
        return False


# ---------- 分词与概念节点 ----------

def tokenize(text) -> list:
    """jieba 分词；保留所有非空白、含字词/数字的有效 token（统一小写英文）。"""
    out = []
    for tok in jieba.cut(str(text or "")):
        t = tok.strip().lower()
        if t and _TOKEN_RE.search(t):
            out.append(t)
    return out


def query_terms(query_text, keywords=None) -> list:
    """检索侧词项：过滤高频泛词，保留出现顺序并去重。"""
    terms = []
    seen = set()
    sources = [query_text] + list(keywords or [])
    for src in sources:
        for t in tokenize(src):
            if t in QUERY_STOPWORDS or t in seen:
                continue
            seen.add(t)
            terms.append(t)
    return terms


def term_concept_id(name: str) -> str:
    """分词概念 ID 由词本身确定性生成，迁移/重建可幂等。"""
    return "term_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:24]


def _term_window_pairs(tokens: list):
    for i, a in enumerate(tokens):
        end = min(i + 1 + TERM_WINDOW_SIZE, len(tokens))
        for j in range(i + 1, end):
            yield a, tokens[j], float(j - i)


def _upsert_term_posting(conn, memory_id: str, tokens: list, created_time: float):
    counts = {}
    first_pos = {}
    for i, term in enumerate(tokens):
        counts[term] = counts.get(term, 0) + 1
        if term not in first_pos:
            first_pos[term] = i
    for term, cnt in counts.items():
        cid = term_concept_id(term)
        conn.execute(
            """INSERT OR IGNORE INTO retrieval_concepts
               (id, name, kind, creation_time, last_accessed, total_count, member_count)
               VALUES (?, ?, 'term', ?, ?, ?, 0)""",
            (cid, term, created_time, created_time, cnt),
        )
        conn.execute(
            """UPDATE retrieval_concepts
               SET total_count = total_count + ?, member_count = member_count + 1,
                   last_accessed = MAX(last_accessed, ?)
               WHERE id = ?""",
            (cnt, created_time, cid),
        )
        conn.execute(
            """INSERT OR REPLACE INTO retrieval_members
               (concept_id, memory_id, hits, position, created_time)
               VALUES (?, ?, ?, ?, ?)""",
            (cid, memory_id, cnt, first_pos[term], created_time),
        )


def _add_cooccurrence(conn, tokens: list, updated_time: float):
    if not tokens:
        return
    for a, b, distance in _term_window_pairs(tokens):
        aid, bid = term_concept_id(a), term_concept_id(b)
        conn.execute(
            """INSERT INTO retrieval_cooccurrence
               (src_concept_id, tgt_concept_id, forward_count, avg_distance, last_updated)
               VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(src_concept_id, tgt_concept_id) DO UPDATE SET
                 avg_distance = (avg_distance * forward_count + excluded.avg_distance)
                                / (forward_count + 1),
                 forward_count = forward_count + 1,
                 last_updated = excluded.last_updated""",
            (aid, bid, distance, updated_time),
        )


# ---------- 时间边（仅同段召回，不参与评分） ----------

def _memory_rowid(conn, memory_id: str):
    try:
        row = conn.execute("SELECT rowid FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None


def _splice_time_edges(conn, memory_id: str, created_time: float):
    """让 memory_id 接入按 creation_time,rowid 排序的时间链（双向边）。"""
    conn.execute(
        "DELETE FROM memory_time_edges WHERE src_memory_id = ? OR tgt_memory_id = ?",
        (memory_id, memory_id),
    )
    my_rowid = _memory_rowid(conn, memory_id)
    if my_rowid is None:
        return
    prev_row = next_row = None
    try:
        prev_row = conn.execute(
            """SELECT id, creation_time FROM memories
               WHERE id != ? AND (creation_time < ? OR (creation_time = ? AND rowid < ?))
               ORDER BY creation_time DESC, rowid DESC LIMIT 1""",
            (memory_id, created_time, created_time, my_rowid),
        ).fetchone()
        next_row = conn.execute(
            """SELECT id, creation_time FROM memories
               WHERE id != ? AND (creation_time > ? OR (creation_time = ? AND rowid > ?))
               ORDER BY creation_time ASC, rowid ASC LIMIT 1""",
            (memory_id, created_time, created_time, my_rowid),
        ).fetchone()
    except sqlite3.OperationalError:
        # 仅含极简列（例如部分单测）的 memories 表：跳过时间链，不影响分词索引
        return
    if prev_row and next_row:
        conn.execute(
            """DELETE FROM memory_time_edges
               WHERE (src_memory_id = ? AND tgt_memory_id = ?)
                  OR (src_memory_id = ? AND tgt_memory_id = ?)""",
            (prev_row[0], next_row[0], next_row[0], prev_row[0]),
        )
    ts_now = time.time()
    for other_row in (prev_row, next_row):
        if not other_row:
            continue
        other_id = other_row[0]
        gap = abs(float(created_time) - float(other_row[1] or 0.0))
        conn.execute(
            "INSERT OR REPLACE INTO memory_time_edges "
            "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) VALUES (?, ?, ?, ?)",
            (memory_id, other_id, gap, ts_now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO memory_time_edges "
            "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) VALUES (?, ?, ?, ?)",
            (other_id, memory_id, gap, ts_now),
        )


# ---------- 记忆索引写入/删除 ----------

def _remove_index_rows(conn, memory_id: str, reconnect_edges: bool = False):
    rows = conn.execute(
        """SELECT m.concept_id, m.hits, c.kind
           FROM retrieval_members m
           LEFT JOIN retrieval_concepts c ON c.id = m.concept_id
           WHERE m.memory_id = ?""",
        (memory_id,),
    ).fetchall()
    affected_terms = []
    for cid, hits, kind in rows:
        if kind == "term":
            conn.execute(
                """UPDATE retrieval_concepts
                   SET total_count = MAX(total_count - ?, 0),
                       member_count = MAX(member_count - 1, 0)
                   WHERE id = ?""",
                (int(hits or 0), cid),
            )
            affected_terms.append(cid)
    if rows:
        conn.execute("DELETE FROM retrieval_members WHERE memory_id = ?", (memory_id,))
    for cid in affected_terms:
        conn.execute(
            "DELETE FROM retrieval_concepts WHERE id = ? AND kind = 'term' AND member_count <= 0",
            (cid,),
        )

    neighbors = []
    if reconnect_edges:
        edges = conn.execute(
            """SELECT src_memory_id, tgt_memory_id FROM memory_time_edges
               WHERE src_memory_id = ? OR tgt_memory_id = ?""",
            (memory_id, memory_id),
        ).fetchall()
        for a, b in edges:
            other = b if a == memory_id else a
            if other != memory_id and other not in neighbors:
                neighbors.append(other)
    conn.execute(
        "DELETE FROM memory_time_edges WHERE src_memory_id = ? OR tgt_memory_id = ?",
        (memory_id, memory_id),
    )
    conn.execute("DELETE FROM retrieval_memory_index WHERE memory_id = ?", (memory_id,))

    if reconnect_edges and len(neighbors) == 2:
        rows_ts = []
        for nid in neighbors:
            try:
                r = conn.execute(
                    "SELECT creation_time FROM memories WHERE id = ?", (nid,)
                ).fetchone()
            except sqlite3.OperationalError:
                r = None
            rows_ts.append((nid, float(r[0]) if r else 0.0))
        (a, ta), (b, tb) = rows_ts
        gap = abs(ta - tb)
        ts_now = time.time()
        conn.execute(
            "INSERT OR REPLACE INTO memory_time_edges "
            "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) VALUES (?, ?, ?, ?)",
            (a, b, gap, ts_now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO memory_time_edges "
            "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) VALUES (?, ?, ?, ?)",
            (b, a, gap, ts_now),
        )


def index_memory(memory_id: str, content: str, creation_time: float = None,
                 db_path: str = None, rebuild_cooccurrence: bool = True) -> dict:
    """把一条记忆写入统一检索存储：分词概念 + 词网共现 + 时间邻接边。"""
    if not memory_id:
        return {"indexed": False}
    now_wall = time.time()
    content = str(content or "")
    content_hash = hashlib.sha1(content.encode("utf-8")).hexdigest()
    with _lock:
        with _Open(db_path, create=True) as conn:
            ts = creation_time
            if ts is None:
                try:
                    row = conn.execute(
                        "SELECT creation_time FROM memories WHERE id = ?", (memory_id,)
                    ).fetchone()
                    ts = float(row[0]) if row else now_wall
                except sqlite3.OperationalError:
                    ts = now_wall
            ts = float(ts or 0.0)

            row = conn.execute(
                "SELECT content_hash FROM retrieval_memory_index WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            if row and row[0] == content_hash:
                _splice_time_edges(conn, memory_id, ts)
                return {"indexed": False, "reason": "unchanged"}

            _remove_index_rows(conn, memory_id, reconnect_edges=False)
            tokens = tokenize(content)
            _upsert_term_posting(conn, memory_id, tokens, ts)
            if rebuild_cooccurrence:
                _add_cooccurrence(conn, tokens, ts)
            _splice_time_edges(conn, memory_id, ts)
            conn.execute(
                "INSERT OR REPLACE INTO retrieval_memory_index "
                "(memory_id, content_hash, indexed_at) VALUES (?, ?, ?)",
                (memory_id, content_hash, now_wall),
            )
            return {"indexed": True, "terms": len(set(tokens))}


def remove_memories(memory_ids) -> int:
    ids = [str(mid) for mid in (memory_ids or []) if mid]
    if not ids:
        return 0
    with _lock:
        with _Open(create=True) as conn:
            for mid in ids:
                _remove_index_rows(conn, mid, reconnect_edges=True)
            return len(ids)


def remove_memory(memory_id: str) -> int:
    return remove_memories([memory_id])


# ---------- 事件概念镜像 ----------

def _mirror_event_concept_conn(conn, concept_id: str) -> bool:
    try:
        row = conn.execute(
            """SELECT id, name, vector, occurrences, total_count, member_count,
                      creation_time, last_accessed, COALESCE(last_recalled, 0), event_ids
               FROM concepts WHERE id = ?""",
            (concept_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None:
        return False
    cid, name, vector, occurrences, total_count, member_count, ctime, laccess, lrecall, event_ids = row
    conn.execute(
        """INSERT OR REPLACE INTO retrieval_concepts
           (id, name, kind, vector, occurrences, total_count, member_count,
            creation_time, last_accessed, last_recalled, meta)
           VALUES (?, ?, 'event', ?, ?, ?, ?, ?, ?, ?, '{"source":"concepts"}')""",
        (cid, name, vector, occurrences, total_count, member_count,
         ctime, laccess, lrecall),
    )
    conn.execute("DELETE FROM retrieval_aliases WHERE concept_id = ?", (cid,))
    try:
        aliases = conn.execute(
            "SELECT alias, created_at FROM concept_aliases WHERE concept_id = ?", (cid,)
        ).fetchall()
    except sqlite3.OperationalError:
        aliases = []
    for alias, created_at in aliases:
        conn.execute(
            "INSERT OR REPLACE INTO retrieval_aliases (concept_id, alias, created_at) "
            "VALUES (?, ?, ?)",
            (cid, alias, created_at),
        )
    conn.execute("DELETE FROM retrieval_events WHERE concept_id = ?", (cid,))
    try:
        events = conn.execute(
            """SELECT id, member_ids, start_time, end_time
               FROM concept_events WHERE concept_id = ?""",
            (cid,),
        ).fetchall()
    except sqlite3.OperationalError:
        events = []
    members = []
    seen = set()
    conn.execute("DELETE FROM retrieval_members WHERE concept_id = ?", (cid,))
    for eid, member_ids_json, start_time, end_time in events:
        conn.execute(
            "INSERT OR REPLACE INTO retrieval_events "
            "(id, concept_id, member_ids, start_time, end_time) VALUES (?, ?, ?, ?, ?)",
            (eid, cid, member_ids_json, start_time, end_time),
        )
        try:
            mids = json.loads(member_ids_json) if member_ids_json else []
        except (json.JSONDecodeError, TypeError):
            mids = []
        for mid in mids:
            if mid and mid not in seen:
                seen.add(mid)
                members.append(mid)
    for idx, mid in enumerate(members):
        conn.execute(
            """INSERT OR REPLACE INTO retrieval_members
               (concept_id, memory_id, hits, position, created_time)
               VALUES (?, ?, 1, ?, NULL)""",
            (cid, mid, idx),
        )
    if members:
        conn.execute(
            "UPDATE retrieval_concepts SET member_count = ? WHERE id = ?",
            (len(members), cid),
        )
    return True


def mirror_event_concept(concept_id: str, db_path: str = None) -> bool:
    """把旧 concepts 表中的一条事件概念同步到统一表（兼容旧写入路径）。"""
    if not concept_id:
        return False
    with _lock:
        with _Open(db_path, create=True) as conn:
            return _mirror_event_concept_conn(conn, concept_id)


# ---------- 检索侧（概念命中后置；时间邻接仅找同段记忆） ----------

def concept_hits(query_text, keywords=None, min_hits: int = 1,
                 limit: int = 50) -> list:
    """分词概念命中：返回 hit_count >= min_hits 的记忆列表。

    只读；若新表尚未迁移则返回空（不会在只读路径创建表）。
    """
    terms = query_terms(query_text, keywords)
    if not terms:
        return []
    with _lock:
        with _Open(create=False) as conn:
            if conn is None:
                return []
            placeholders = ",".join("?" * len(terms))
            rows = conn.execute(
                f"""SELECT m.memory_id, c.name, m.hits
                    FROM retrieval_members m
                    JOIN retrieval_concepts c ON c.id = m.concept_id
                    WHERE c.kind = 'term' AND c.name IN ({placeholders})""",
                terms,
            ).fetchall()
    agg = {}
    for mid, name, hits in rows:
        entry = agg.get(mid)
        if entry is None:
            entry = {"memory_id": mid, "matched": set(), "total_hits": 0}
            agg[mid] = entry
        entry["matched"].add(name)
        entry["total_hits"] += int(hits or 0)
    out = []
    for mid, entry in agg.items():
        hit_count = len(entry["matched"])
        if hit_count < max(1, int(min_hits)):
            continue
        out.append({
            "memory_id": mid,
            "hit_count": hit_count,
            "total_hits": entry["total_hits"],
            "matched_terms": sorted(entry["matched"]),
        })
    out.sort(key=lambda x: (-x["hit_count"], -x["total_hits"], x["memory_id"]))
    return out[:max(1, int(limit))]


def expand_time_neighbors(seed_ids, max_gap_seconds: float = 300.0,
                          max_span_seconds: float = 900.0,
                          max_hops: int = 3, max_neighbors: int = 8) -> list:
    """沿双向时间边扩展同段相邻记忆；返回按 (depth, gap) 排序的邻居。

    边权 gap_seconds 只用于窗口筛选/邻居排序，不参与记忆评分。
    """
    seeds = []
    for sid in seed_ids or []:
        if sid and sid not in seeds:
            seeds.append(sid)
    if not seeds:
        return []
    results = []
    seen = set(seeds)
    with _lock:
        with _Open(create=False) as conn:
            if conn is None:
                return []
            for seed in seeds[:8]:
                q = deque([(seed, 0.0, 0)])
                local_visited = {seed}
                while q:
                    cur, span, depth = q.popleft()
                    if depth >= int(max_hops):
                        continue
                    try:
                        rows = conn.execute(
                            """SELECT tgt_memory_id, gap_seconds
                               FROM memory_time_edges WHERE src_memory_id = ?
                               ORDER BY gap_seconds ASC, tgt_memory_id ASC""",
                            (cur,),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    for nxt, gap in rows:
                        gap = float(gap or 0.0)
                        if gap > float(max_gap_seconds):
                            continue
                        if nxt in local_visited:
                            continue
                        new_span = span + gap
                        if new_span > float(max_span_seconds):
                            continue
                        local_visited.add(nxt)
                        if nxt not in seen:
                            seen.add(nxt)
                            results.append({
                                "memory_id": nxt,
                                "gap_seconds": gap,
                                "span_seconds": new_span,
                                "depth": depth + 1,
                                "seed_id": seed,
                            })
                            if len(results) >= max(1, int(max_neighbors)):
                                results.sort(key=lambda x: (x["depth"], x["gap_seconds"], x["memory_id"]))
                                return results
                        q.append((nxt, new_span, depth + 1))
    results.sort(key=lambda x: (x["depth"], x["gap_seconds"], x["memory_id"]))
    return results


# ---------- 迁移 / 统计 ----------

def _import_wordweb_conn(conn, path: str) -> int:
    if not path or not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f) or {}
    except Exception:
        return 0
    count = 0
    now_ts = time.time()
    for key_str, val in raw.items():
        if not isinstance(key_str, str) or "||" not in key_str:
            continue
        a, b = key_str.split("||", 1)
        a, b = str(a).strip().lower(), str(b).strip().lower()
        if not a or not b:
            continue
        aid, bid = term_concept_id(a), term_concept_id(b)
        for cid, name in ((aid, a), (bid, b)):
            conn.execute(
                """INSERT OR IGNORE INTO retrieval_concepts
                   (id, name, kind, creation_time, last_accessed, total_count, member_count)
                   VALUES (?, ?, 'term', ?, ?, 0, 0)""",
                (cid, name, now_ts, now_ts),
            )
        if isinstance(val, dict):
            fc = int(val.get("forward_count", 1) or 1)
            ad = float(val.get("avg_distance", 1.0) or 1.0)
            lu = float(val.get("last_updated", now_ts) or now_ts)
        else:
            fc, ad, lu = 1, 1.0, now_ts
        conn.execute(
            """INSERT OR REPLACE INTO retrieval_cooccurrence
               (src_concept_id, tgt_concept_id, forward_count, avg_distance, last_updated)
               VALUES (?, ?, ?, ?, ?)""",
            (aid, bid, fc, ad, lu),
        )
        count += 1
    return count


def migrate_legacy(db_path: str = None, wordweb_path: str = None,
                   rebuild_wordweb: bool = False, clear: bool = True,
                   progress=None) -> dict:
    """把旧 concepts/concept_events/concept_aliases + wordweb.json + memories
    迁移进统一新表（非破坏式：不删除旧表，原记忆不改）。

    - 事件概念/别名/事件段：从旧 concepts 系列表复制；
    - 分词概念/成员：从 memories.content 重建；
    - 词网：默认若 wordweb_path 存在则导入；否则/指定时从 memories 重建；
    - 时间边：按 (creation_time, rowid) 重建双向相邻链。
    """
    path = db_path or _db_path()
    conn = _connect(path)
    try:
        _ensure_schema(conn)
        if clear:
            for tbl in (
                "retrieval_members", "retrieval_events", "retrieval_aliases",
                "retrieval_cooccurrence", "memory_time_edges",
                "retrieval_memory_index", "retrieval_concepts",
            ):
                conn.execute(f"DELETE FROM {tbl}")

        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        event_concepts = 0
        if "concepts" in tables:
            for (cid,) in conn.execute("SELECT id FROM concepts").fetchall():
                if _mirror_event_concept_conn(conn, cid):
                    event_concepts += 1

        cooccurrence_source = "memories"
        imported_wordweb = 0
        if not rebuild_wordweb and wordweb_path and os.path.exists(wordweb_path):
            imported_wordweb = _import_wordweb_conn(conn, wordweb_path)
            if imported_wordweb > 0:
                cooccurrence_source = "wordweb"

        memories_count = 0
        time_edge_count = 0
        prev = None
        has_memories = "memories" in tables
        if has_memories:
            cols = {
                r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            has_content = "content" in cols
            has_ctime = "creation_time" in cols
            if not has_ctime:
                select_sql = "SELECT id, NULL FROM memories ORDER BY rowid ASC"
            elif has_content:
                select_sql = (
                    "SELECT id, content, creation_time FROM memories "
                    "ORDER BY creation_time ASC, rowid ASC"
                )
            else:
                select_sql = (
                    "SELECT id, NULL, creation_time FROM memories "
                    "ORDER BY creation_time ASC, rowid ASC"
                )
            now_wall = time.time()
            for row in conn.execute(select_sql):
                if len(row) == 3:
                    mid, content, ctime = row
                else:
                    mid, content, ctime = row[0], None, None
                try:
                    ts = float(ctime) if ctime is not None else 0.0
                except (TypeError, ValueError):
                    ts = 0.0
                tokens = tokenize(content) if content else []
                if tokens:
                    _upsert_term_posting(conn, mid, tokens, ts)
                    if cooccurrence_source == "memories":
                        _add_cooccurrence(conn, tokens, ts)
                conn.execute(
                    "INSERT OR REPLACE INTO retrieval_memory_index "
                    "(memory_id, content_hash, indexed_at) VALUES (?, ?, ?)",
                    (mid, hashlib.sha1(str(content or "").encode("utf-8")).hexdigest(), now_wall),
                )
                if prev is not None:
                    p_id, p_ts = prev
                    gap = abs(ts - p_ts)
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_time_edges "
                        "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) "
                        "VALUES (?, ?, ?, ?)",
                        (p_id, mid, gap, now_wall),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_time_edges "
                        "(src_memory_id, tgt_memory_id, gap_seconds, creation_time) "
                        "VALUES (?, ?, ?, ?)",
                        (mid, p_id, gap, now_wall),
                    )
                    time_edge_count += 2
                prev = (mid, ts)
                memories_count += 1
                if progress and memories_count % 1000 == 0:
                    progress(memories_count)

        conn.execute(
            "INSERT OR REPLACE INTO retrieval_meta (key, value) VALUES ('migrated_at', ?)",
            (str(time.time()),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO retrieval_meta (key, value) VALUES ('cooccurrence_source', ?)",
            (cooccurrence_source,),
        )
        conn.commit()
        stats_now = _stats_conn(conn)
        stats_now.update({
            "memories_scanned": memories_count,
            "event_concepts_migrated": event_concepts,
            "legacy_wordweb_imported": imported_wordweb,
            "cooccurrence_source": cooccurrence_source,
            "time_edges_created": time_edge_count,
            "db_path": path,
        })
        return stats_now
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _stats_conn(conn) -> dict:
    def _count(table):
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        except sqlite3.OperationalError:
            return 0
    has = _has_schema(conn)
    term_members = event_members = 0
    if has:
        term_members = int(conn.execute(
            """SELECT COUNT(*) FROM retrieval_members m
               JOIN retrieval_concepts c ON c.id = m.concept_id
               WHERE c.kind = 'term'"""
        ).fetchone()[0])
        event_members = int(conn.execute(
            """SELECT COUNT(*) FROM retrieval_members m
               JOIN retrieval_concepts c ON c.id = m.concept_id
               WHERE c.kind = 'event'"""
        ).fetchone()[0])
    return {
        "concepts_total": _count("retrieval_concepts"),
        "term_concepts": int(conn.execute(
            "SELECT COUNT(*) FROM retrieval_concepts WHERE kind='term'"
        ).fetchone()[0]) if has else 0,
        "event_concepts": int(conn.execute(
            "SELECT COUNT(*) FROM retrieval_concepts WHERE kind='event'"
        ).fetchone()[0]) if has else 0,
        "term_members": term_members,
        "event_members": event_members,
        "events": _count("retrieval_events"),
        "aliases": _count("retrieval_aliases"),
        "cooccurrence_edges": _count("retrieval_cooccurrence"),
        "time_edges": _count("memory_time_edges"),
        "indexed_memories": _count("retrieval_memory_index"),
    }


def stats(db_path: str = None) -> dict:
    with _lock:
        with _Open(db_path, create=False) as conn:
            if conn is None:
                return {
                    "concepts_total": 0, "term_concepts": 0, "event_concepts": 0,
                    "term_members": 0, "event_members": 0, "events": 0, "aliases": 0,
                    "cooccurrence_edges": 0, "time_edges": 0, "indexed_memories": 0,
                }
            return _stats_conn(conn)
