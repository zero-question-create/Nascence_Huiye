#!/usr/bin/env python3
"""把现有记忆/概念/词网迁移到统一检索存储（新表）。

示例（在项目根目录运行）：
    venv\\Scripts\\python.exe tools\\migrate_retrieval_store.py
    venv\\Scripts\\python.exe tools\\migrate_retrieval_store.py --rebuild-wordweb
    venv\\Scripts\\python.exe tools\\migrate_retrieval_store.py --stats

说明：
- 只写 retrieval_* 新表与 memory_time_edges，不删除旧 concepts/concept_events/
  concept_aliases，也不改 memories 表；
- 默认若 wordweb.json 存在则导入旧词网；否则从 memories.content 重建；
- 加 --rebuild-wordweb 时忽略旧 JSON，按 memories 重新构建词网。
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _progress(n):
    print(f"[迁移] 已处理记忆 {n} 条", flush=True)


def main():
    parser = argparse.ArgumentParser(description="迁移旧概念/词网到统一检索存储")
    parser.add_argument("--db", default=os.path.join("data", "test", "memory.db"),
                        help="memory.db 路径（默认 data/test/memory.db）")
    parser.add_argument("--wordweb", default=os.path.join("data", "test", "wordweb.json"),
                        help="旧 wordweb.json 路径；不存在则从记忆重建")
    parser.add_argument("--rebuild-wordweb", action="store_true",
                        help="忽略旧 wordweb.json，从 memories 重新构建词网")
    parser.add_argument("--stats", action="store_true",
                        help="只输出当前统一存储统计，不执行迁移")
    args = parser.parse_args()

    db_path = os.path.abspath(args.db)
    wordweb_path = os.path.abspath(args.wordweb)
    if not os.path.exists(db_path):
        print(f"[迁移] 找不到数据库：{db_path}", file=sys.stderr)
        return 2

    from core import retrieval_store as RS
    if args.stats:
        print(json.dumps(RS.stats(db_path=db_path), ensure_ascii=False, indent=2))
        return 0

    result = RS.migrate_legacy(
        db_path=db_path,
        wordweb_path=wordweb_path,
        rebuild_wordweb=args.rebuild_wordweb,
        clear=True,
        progress=_progress,
    )
    print("[迁移] 完成：")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
