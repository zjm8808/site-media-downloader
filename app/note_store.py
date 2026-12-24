from __future__ import annotations

import json
import os
import threading

from . import config

# 记事本内容持久化：存放在下载卷下，容器重启、多设备访问都读取同一份，
# 不再依赖各浏览器本地存储。结构 {"text": "<记事本正文>"}。

NOTE_FILE = os.path.join(config.DOWNLOAD_DIR, ".note.json")

_lock = threading.Lock()
_cache: str | None = None


def _load() -> str:
    global _cache
    if _cache is not None:
        return _cache
    data = ""
    try:
        if os.path.isfile(NOTE_FILE):
            with open(NOTE_FILE, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                data = str(raw.get("text", ""))
    except Exception:  # noqa: BLE001
        data = ""
    _cache = data
    return data


def _save(text: str) -> None:
    global _cache
    try:
        os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
        tmp = NOTE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"text": text}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, NOTE_FILE)
    except Exception:  # noqa: BLE001
        pass
    _cache = text


def get() -> str:
    with _lock:
        return _load()


def save(text: str) -> None:
    with _lock:
        _save(text or "")
