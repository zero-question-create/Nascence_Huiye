# core/plugin_config.py
# ========================================================================
# 插件框架配置（config/plugins.json）的生命周期管理。
#
# 与插件安装/更新/卸载统一：安装时补条目、更新时保留用户设置并补齐字段、
# 卸载时移除条目。插件自带的默认配置文件由 core/plugin_install.py 按
# plugin.json 的 config_templates 映射在安装/更新时补建。
# ========================================================================

from __future__ import annotations

import copy
import json
from pathlib import Path

from utils.atomic_io import atomic_write_json

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_DIR / "config"
PLUGINS_CONFIG_FILE = CONFIG_DIR / "plugins.json"

DEFAULT_LLM = {
    "base_url": "",
    "api_key": "",
    "model": "",
    "temperature": None,
    "max_tokens": None,
    "timeout": None,
}

DEFAULT_PLUGIN_ENTRY = {
    "enabled": False,
    "autostart": False,
    "llm": dict(DEFAULT_LLM),
    "follow_global_behavior": True,
    "action_llm": dict(DEFAULT_LLM),
    "action_include_reasoning": False,
}


def _load_raw() -> dict:
    try:
        if PLUGINS_CONFIG_FILE.is_file():
            with PLUGINS_CONFIG_FILE.open("r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"active": "", "plugins": {}}


def _save_raw(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(str(PLUGINS_CONFIG_FILE), data)


def _fill_defaults(entry: dict) -> bool:
    changed = False
    if not isinstance(entry, dict):
        return False
    for key, default in DEFAULT_PLUGIN_ENTRY.items():
        if key not in entry:
            entry[key] = copy.deepcopy(default)
            changed = True
    for field in ("llm", "action_llm"):
        value = entry.get(field)
        if not isinstance(value, dict):
            value = {}
            entry[field] = value
            changed = True
        for key, default in DEFAULT_LLM.items():
            if key not in value:
                value[key] = default
                changed = True
    return changed


def ensure_plugin_entry(plugin_id: str) -> bool:
    """插件安装/更新后确保 plugins.json 存在其条目（保留既有用户配置）。"""
    plugin_id = str(plugin_id or "").strip()
    if not plugin_id:
        return False
    data = _load_raw()
    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        data["plugins"] = plugins
        changed = True
    else:
        changed = False
    entry = plugins.get(plugin_id)
    if not isinstance(entry, dict):
        plugins[plugin_id] = copy.deepcopy(DEFAULT_PLUGIN_ENTRY)
        changed = True
    elif _fill_defaults(entry):
        changed = True
    if not isinstance(data.get("active"), str) or "active" not in data:
        data["active"] = ""
        changed = True
    if changed:
        _save_raw(data)
    return changed


def remove_plugin_entry(plugin_id: str) -> bool:
    """插件卸载后从 plugins.json 移除条目，并修正 active 指向。"""
    plugin_id = str(plugin_id or "").strip()
    if not plugin_id:
        return False
    data = _load_raw()
    plugins = data.get("plugins")
    if not isinstance(plugins, dict) or plugin_id not in plugins:
        return False
    plugins = dict(plugins)
    plugins.pop(plugin_id, None)
    data["plugins"] = plugins
    if str(data.get("active") or "") == plugin_id:
        data["active"] = next(iter(plugins), "")
    _save_raw(data)
    return True
