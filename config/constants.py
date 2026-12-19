# core/constants.py
# 全局常量：角色名等硬编码值统一集中于此，避免散落各处。

BOT_NAME = "辉夜"   # 机器人的名字

# 宿主版本与插件 API 版本统一由 core/version.py 管理；
# 这里保留导出，兼容旧调用方和插件。
from core.version import NHY_VERSION, PLUGIN_API_VERSION
