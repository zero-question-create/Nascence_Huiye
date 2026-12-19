#!/bin/bash
set -e

# ==============================================================================
# Nascence Huiye - Docker Entrypoint Script
# 容器启动预检与自动初始化
# ==============================================================================

# 确保运行时数据与日志目录存在
mkdir -p /app/data/test /app/run/logs /app/config

# 宿主机挂载的 config 卷可能保留旧版代码配置文件（例如没有 NHY_VERSION 的 constants.py）。
# 每次启动都用镜像内置备份覆盖代码负责的配置；用户 JSON 配置不覆盖。
# 插件专属配置（QQ/微信/B站/桌面等）由插件安装/更新/卸载生命周期管理，不在此预建。
if [ -d /app/_config_backup ]; then
    echo "[*] Syncing code-owned config files from image..."
    for name in constants.py api_config.py plugin_bootstrap.json; do
        if [ -f "/app/_config_backup/$name" ]; then
            cp -f "/app/_config_backup/$name" "/app/config/$name"
        fi
    done
fi

exec "$@"
