from __future__ import annotations

import datetime
import json
import mimetypes
import os
import re
import threading
from urllib.parse import urlparse

import requests
from PIL import Image

from . import config

_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')
_SAFE_HOST = re.compile(r"[^\w.-]+")
_WS = re.compile(r"\s+")

# 已下载资源清单（URL 级持久化日志）：按站点分目录存放，每个站点根目录一份；
# 二次任务自动比对本站清单，跳过已下载项目。
_registry_lock = threading.Lock()
_registry_cache: dict[str, dict] = {}


def _registry_path(domain: str) -> str:
    return os.path.join(config.DOWNLOAD_DIR, domain, ".downloaded.json")


def _load_registry(domain: str) -> dict:
    if domain in _registry_cache:
        return _registry_cache[domain]
    try:
        if os.path.isfile(_registry_path(domain)):
            with open(_registry_path(domain), encoding="utf-8") as fh:
                data = json.load(fh)
            reg = data if isinstance(data, dict) and isinstance(data.get("urls"), dict) else {"urls": {}}
        else:
            reg = {"urls": {}}
    except Exception:  # noqa: BLE001
        reg = {"urls": {}}
    _registry_cache[domain] = reg
    return reg


def _save_registry(domain: str, reg: dict) -> None:
    os.makedirs(os.path.dirname(_registry_path(domain)), exist_ok=True)
    tmp = _registry_path(domain) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(reg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _registry_path(domain))


def is_downloaded(domain: str, url: str) -> bool:
    with _registry_lock:
        return url in _load_registry(domain).get("urls", {})


def mark_downloaded(domain: str, url: str, rel: str, size: int, title: str) -> None:
    with _registry_lock:
        reg = _load_registry(domain)
        reg.setdefault("urls", {})[url] = {
            "rel": rel,
            "size": size,
            "title": title,
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        _save_registry(domain, reg)


def clear_registry(domain: str) -> None:
    """删除站点后清空其内存清单缓存，避免下次下载误跳过。"""
    with _registry_lock:
        _registry_cache.pop(domain, None)


def _cleanup_empty_dirs(host_dir: str) -> None:
    """文件被丢弃后回退清理空的标题目录与站点目录（不递归、不删除已有历史文件）。"""
    for d in (host_dir, os.path.dirname(host_dir)):
        try:
            if d and os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except OSError:
            pass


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
                 min_image_bytes: int = 0, min_video_bytes: int = 0,
                 overwrite: bool = False) -> None:
    """下载单个媒体文件；不满足尺寸/大小阈值则丢弃并回调 filtered。

    on_item(url, path, size, status, error, width, height, title)
    """
    folder = safe_folder(title, url)
    host_dir = os.path.join(dest_dir, domain, folder)
    headers = {"User-Agent": config.USER_AGENT, "Referer": url}

    # 增量模式：先按本站已下载清单比对，已下载过的直接跳过，不重复请求
    if not overwrite and is_downloaded(domain, url):
        on_item(url, None, 0, "skip", "已下载过（清单记录），跳过",
                None, None, title)
        return

    try:
        resp = session.get(url, headers=headers, timeout=config.REQUEST_TIMEOUT, stream=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        name = _safe_name(url, index, content_type)
        path = os.path.join(host_dir, name)

        if os.path.exists(path) and os.path.getsize(path) > 0 and not overwrite:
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

        # 确定要落盘时才创建目录；未下载成功不留空目录
        os.makedirs(host_dir, exist_ok=True)
        total = 0
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(1 << 16):
                if chunk:
                    fh.write(chunk)
                    total += len(chunk)

        if total == 0:
            os.remove(path)
            _cleanup_empty_dirs(host_dir)
            on_item(url, None, 0, "error", "empty file", None, None, title)
            return

        # 文件大小过滤
        if size_limit > 0 and total < size_limit:
            os.remove(path)
            _cleanup_empty_dirs(host_dir)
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
                _cleanup_empty_dirs(host_dir)
                on_item(url, None, total, "error",
                        f"无法读取图片尺寸: {type(exc).__name__}", None, None, title)
                return

            if (min_width > 0 and width < min_width) or (min_height > 0 and height < min_height):
                os.remove(path)
                _cleanup_empty_dirs(host_dir)
                on_item(url, None, total, "filtered",
                        f"尺寸 {width}x{height} 低于阈值", width, height, title)
                return

        on_item(url, path, total, "ok", None, width, height, title)
        rel = os.path.relpath(path, dest_dir).replace(os.sep, "/")
        mark_downloaded(domain, url, rel, total, title)
    except Exception as exc:  # noqa: BLE001
        _cleanup_empty_dirs(host_dir)
        on_item(url, None, 0, "error", f"{type(exc).__name__}: {exc}",
                None, None, title)
