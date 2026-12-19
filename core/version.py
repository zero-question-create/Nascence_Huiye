# core/version.py
# 宿主版本与插件 API 版本。放在 core 包内，避免 Docker 挂载的旧 config/constants.py 覆盖后无法导入。

NHY_VERSION = "0.9.17"
PLUGIN_API_VERSION = 1
