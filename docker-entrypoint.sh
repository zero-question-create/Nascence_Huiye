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
if [ -d /app/_config_backup ]; then
    echo "[*] Syncing code-owned config files from image..."
    for name in constants.py api_config.py plugin_bootstrap.json; do
        if [ -f "/app/_config_backup/$name" ]; then
            cp -f "/app/_config_backup/$name" "/app/config/$name"
        fi
    done
    for src in /app/_config_backup/*.example.json; do
        [ -f "$src" ] || continue
        cp -f "$src" "/app/config/$(basename "$src")"
    done
fi

# 若缺少 QQ 白名单配置文件，自动从 example 复制生成
if [ ! -f /app/config/qq_manifest.json ] && [ -f /app/config/qq_manifest.example.json ]; then
    echo "[*] Creating default qq_manifest.json from example..."
    cp /app/config/qq_manifest.example.json /app/config/qq_manifest.json
fi

# 若缺少插件配置（含行为 LLM），自动从 example 复制生成
if [ ! -f /app/config/plugins.json ] && [ -f /app/config/plugins.example.json ]; then
    echo "[*] Creating default plugins.json from example..."
    cp /app/config/plugins.example.json /app/config/plugins.json
fi

# 微信清单 / Bilibili 凭据：没有则从示例创建空模板
if [ ! -f /app/config/wechat_manifest.json ] && [ -f /app/config/wechat_manifest.example.json ]; then
    echo "[*] Creating default wechat_manifest.json from example..."
    cp /app/config/wechat_manifest.example.json /app/config/wechat_manifest.json
fi
if [ ! -f /app/config/bilibili_credentials.json ] && [ -f /app/config/bilibili.example.json ]; then
    echo "[*] Creating default bilibili_credentials.json from example..."
    cp /app/config/bilibili.example.json /app/config/bilibili_credentials.json
fi

exec "$@"
