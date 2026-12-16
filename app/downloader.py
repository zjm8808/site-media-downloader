from __future__ import annotations

import mimetypes
import os
import re
from urllib.parse import urlparse

import requests
from PIL import Image

from . import config

_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')
_SAFE_HOST = re.compile(r"[^\w.-]+")
_WS = re.compile(r"\s+")


def _safe_host(url: str) -> str:
    return _SAFE_HOST.sub("_", urlparse(url).netloc)[:60]


def safe_folder(title: str, url: str) -> str:
    """以页面标题作为文件夹名；标题为空时用域名兜底。"""
    netloc = _SAFE_HOST.sub("_", urlparse(url).netloc)[:60]
    name = _INVALID_CHARS.sub("_", (title or "").strip())
    name = _WS.sub(" ", name).strip(" ._")
    if not name:
        return netloc
    return name[:60]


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
                 session: requests.Session, on_item, *,
                 domain: str, title: str, mtype: str,
                 min_width: int = 0, min_height: int = 0,
                 min_image_bytes: int = 0, min_video_bytes: int = 0) -> None:
    """下载单个媒体文件；不满足尺寸/大小阈值则丢弃并回调 filtered。

    on_item(url, path, size, status, error, width, height, title)
    """
    folder = safe_folder(title, url)
    host_dir = os.path.join(dest_dir, domain, folder, _safe_host(url))
    os.makedirs(host_dir, exist_ok=True)
    headers = {"User-Agent": config.USER_AGENT, "Referer": url}

    try:
        resp = session.get(url, headers=headers, timeout=config.REQUEST_TIMEOUT, stream=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        name = _safe_name(url, index, content_type)
        path = os.path.join(host_dir, name)

        if os.path.exists(path) and os.path.getsize(path) > 0:
            on_item(url, path, os.path.getsize(path), "skip", None,
                    None, None, title)
            return

        # 先用 Content-Length 做大小预过滤（若响应头提供）
        declared = resp.headers.get("Content-Length")
        size_limit = min_image_bytes if mtype == "image" else min_video_bytes
        if declared and size_limit > 0:
            try:
                if int(declared) < size_limit:
                    on_item(url, None, int(declared), "filtered",
                            f"小于最小文件大小", None, None, title)
                    return
            except ValueError:
                pass

        total = 0
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(1 << 16):
                if chunk:
                    fh.write(chunk)
                    total += len(chunk)

        if total == 0:
            os.remove(path)
            on_item(url, None, 0, "error", "empty file", None, None, title)
            return

        # 文件大小过滤
        if size_limit > 0 and total < size_limit:
            os.remove(path)
            on_item(url, None, total, "filtered", "小于最小文件大小",
                    None, None, title)
            return

        width = height = None
        if mtype == "image":
            try:
                with Image.open(path) as im:
                    width, height = im.size
            except Exception as exc:  # noqa: BLE001
                os.remove(path)
                on_item(url, None, total, "error",
                        f"无法读取图片尺寸: {type(exc).__name__}", None, None, title)
                return

            if (min_width > 0 and width < min_width) or (min_height > 0 and height < min_height):
                os.remove(path)
                on_item(url, None, total, "filtered",
                        f"尺寸 {width}x{height} 低于阈值", width, height, title)
                return

        on_item(url, path, total, "ok", None, width, height, title)
    except Exception as exc:  # noqa: BLE001
        on_item(url, None, 0, "error", f"{type(exc).__name__}: {exc}",
                None, None, title)
