from __future__ import annotations

import mimetypes
import os
import re
from urllib.parse import urlparse

import requests

from . import config

_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')
_SAFE_HOST = re.compile(r"[^\w.-]+")


def _safe_host(url: str) -> str:
    return _SAFE_HOST.sub("_", urlparse(url).netloc)[:60]


def _safe_name(url: str, index: int, content_type: str | None) -> str:
    path = urlparse(url).path
    base = os.path.basename(path) or "file"
    base = _INVALID_CHARS.sub("_", base)
    if len(base) > 120:
        base = base[-120:]

    stem, ext = os.path.splitext(base)
    if not ext and content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
    host = _SAFE_HOST.sub("_", urlparse(url).netloc)[:40]
    return f"{index:05d}_{host}_{stem}{ext}"


def download_one(url: str, dest_dir: str, index: int,
                 session: requests.Session, on_item) -> None:
    """下载单个媒体文件；on_item(url, path, size, status, error) 回调。"""
    host_dir = os.path.join(dest_dir, _safe_host(url))
    os.makedirs(host_dir, exist_ok=True)
    headers = {"User-Agent": config.USER_AGENT, "Referer": url}

    try:
        resp = session.get(url, headers=headers, timeout=config.REQUEST_TIMEOUT, stream=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        name = _safe_name(url, index, content_type)
        path = os.path.join(host_dir, name)

        if os.path.exists(path) and os.path.getsize(path) > 0:
            on_item(url, path, os.path.getsize(path), "skip", None)
            return

        total = 0
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(1 << 16):
                if chunk:
                    fh.write(chunk)
                    total += len(chunk)

        if total == 0:
            on_item(url, path, 0, "error", "empty file")
        else:
            on_item(url, path, total, "ok", None)
    except Exception as exc:  # noqa: BLE001
        on_item(url, None, 0, "error", f"{type(exc).__name__}: {exc}")
