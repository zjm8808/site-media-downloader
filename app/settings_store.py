from __future__ import annotations

import json
import os
import threading

from . import config

# 表单偏好设置持久化：存放在下载卷下，容器重启、多设备访问都读取同一份。
# 结构为扁平 dict：{字段名: 值}，与前端 FORM_TEXT_IDS / types / mode / dir_mode 对应。

SETTINGS_FILE = os.path.join(config.DOWNLOAD_DIR, ".settings.json")

_lock = threading.Lock()
_cache: dict | None = None


def _load() -> dict:
    global _cache
    if _cache is not None:
        return _cache
    data: dict = {}
    try:
        if os.path.isfile(SETTINGS_FILE):
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                loaded = raw.get("settings", raw)
                if isinstance(loaded, dict):
                    data = {str(k): v for k, v in loaded.items()}
    except Exception:  # noqa: BLE001
        data = {}
    _cache = data
    return data


def _save(data: dict) -> None:
    global _cache
    try:
        os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"settings": data}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except Exception:  # noqa: BLE001
        pass
    _cache = data


def get_all() -> dict:
    with _lock:
        return dict(_load())


def save(data: dict) -> None:
    with _lock:
        _save(dict(data or {}))
