# main.py
# ========================================================================
# 本地聊天室入口。
#
# `python main.py` 启动终端聊天：辉夜的全局认知循环在后台运行，
# 终端只显示双方消息，不打印运行日志。具体实现在 core/cli_chat.py。
#
# 这里保留 cold_start_batch_injection：控制面板初始化时仍从这里导入它。
# ========================================================================

import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
# 项目内大量相对路径（data/...、run/logs/...）以项目根为基准；
# 从快捷方式/其它目录启动时也保持一致。
os.chdir(PROJECT_DIR)


def cold_start_batch_injection():
    """批量注入冷启动记忆，用于初始化记忆库。

    冷启动语料默认关闭（data/cold_start_prompts.py 中的语料未导出为变量）。
    需要种子记忆时，由使用者自行填充该文件；这里不自动注入任何身份/来历内容。
    """
    try:
        from data import cold_start_prompts
    except ImportError:
        print("[冷启动] 未找到 data/cold_start_prompts.py，跳过冷启动")
        return
    dialogs = getattr(cold_start_prompts, "COLD_START_DIALOGS", None)
    if not dialogs:
        print("[冷启动] 语料未启用（需要时在 data/cold_start_prompts.py 中填充 COLD_START_DIALOGS）")
        return
    from config.constants import BOT_NAME
    from core.memory_engine import create_memory, add_link
    from utils.dialogue_state import set_state, get_state

    for user_text, bot_text in dialogs:
        user_mem_id = create_memory(user_text, half_life=7 * 24 * 3600)
        bot_mem_id = create_memory(f"我说：{bot_text}", half_life=7 * 24 * 3600)
        add_link(user_mem_id, bot_mem_id, 0.8, "causal")

    state = get_state()
    state["参与者"] = [BOT_NAME]
    set_state(state)
    print(f"[冷启动] 已注入 {len(dialogs)} 条基础记忆")


def main() -> int:
    from core.cli_chat import run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
