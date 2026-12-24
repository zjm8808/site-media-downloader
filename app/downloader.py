from __future__ import annotations

import datetime
import hashlib
import json
import mimetypes
import os
import re
import threading
import time
from urllib.parse import urlparse, quote, urlunparse

import requests
from PIL import Image

from . import config

_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n]+')
_SAFE_HOST = re.compile(r"[^\w.-]+")
_WS = re.compile(r"\s+")

# 线程局部会话：同一下载线程内复用 keep-alive 连接，避免每张小图重做 TCP/TLS 握手；
# Session 不跨线程共享，规避连接池竞争。代理变更时重建会话。
_thread_local = threading.local()


def _get_session(proxy: str) -> requests.Session:
    cached = getattr(_thread_local, "session", None)
    if cached is not None and getattr(_thread_local, "proxy", None) == proxy:
        return cached
    if cached is not None:
        try:
            cached.close()
        except Exception:  # noqa: BLE001
            pass
    sess = requests.Session()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    _thread_local.session = sess
    _thread_local.proxy = proxy
    return sess

# 已下载资源清单（URL 级持久化日志）：按站点分目录存放，每个站点根目录一份；
# 二次任务自动比对本站清单，跳过已下载项目。
_registry_lock = threading.Lock()
_registry_cache: dict[str, dict] = {}
# 批量落盘：dirty 为有待写回清单的站点；unsaved 为各站点距上次落盘新增条数
_dirty: set[str] = set()
_unsaved: dict[str, int] = {}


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
        json.dump(reg, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, _registry_path(domain))


def is_downloaded(domain: str, url: str) -> bool:
    with _registry_lock:
        return url in _load_registry(domain).get("urls", {})


def _persist(domain: str) -> None:
    """把某站点清单写回磁盘（调用方须持有 _registry_lock）。"""
    reg = _registry_cache.get(domain)
    if reg is None:
        return
    _save_registry(domain, reg)
    _unsaved[domain] = 0
    _dirty.discard(domain)


def mark_downloaded(domain: str, url: str, rel: str, size: int, title: str) -> None:
    with _registry_lock:
        reg = _load_registry(domain)
        reg.setdefault("urls", {})[url] = {
            "rel": rel,
            "size": size,
            "title": title,
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        _dirty.add(domain)
        _unsaved[domain] = _unsaved.get(domain, 0) + 1
        # 累积到阈值立即落盘一次；其余由后台定时线程与任务结束 flush 兜底
        if _unsaved[domain] >= config.REGISTRY_FLUSH_THRESHOLD:
            _persist(domain)


def flush_registry(domain: str | None = None) -> None:
    """把待写回清单落盘；domain 为空刷全部。任务结束 / 停止时调用以防丢失。"""
    with _registry_lock:
        targets = [domain] if domain else list(_dirty)
        for d in targets:
            try:
                _persist(d)
            except Exception:  # noqa: BLE001
                pass


def clear_registry(domain: str) -> None:
    """删除站点后清空其内存清单缓存，避免下次下载误跳过。"""
    with _registry_lock:
        _registry_cache.pop(domain, None)
        _dirty.discard(domain)
        _unsaved.pop(domain, None)


def _registry_flush_loop() -> None:
    while True:
        time.sleep(config.REGISTRY_FLUSH_INTERVAL)
        try:
            flush_registry()
        except Exception:  # noqa: BLE001
            pass


threading.Thread(target=_registry_flush_loop, daemon=True).start()


def _cleanup_empty_dirs(host_dir: str) -> None:
    """文件被丢弃后回退清理空的标题目录与站点目录（不递归、不删除已有历史文件）。"""
    for d in (host_dir, os.path.dirname(host_dir)):
        try:
            if d and os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except OSError:
            pass


def _safe_header_value(value: str) -> str:
    """请求头值须 latin-1 可编码；未编码的中文页面 URL 按 URL 规则百分号编码，
    避免 requests 准备请求头时报 UnicodeEncodeError。"""
    if not value:
        return ""
    try:
        value.encode("latin-1")
        return value
    except UnicodeEncodeError:
        return quote(value, safe="/:?&=%#.,;+@!~$()*'")


def _safe_url(url: str) -> str:
    """规范化直链：把路径/查询里未百分号编码的非 ASCII 字符编码进 URL。"""
    if not url:
        return url
    try:
        url.encode("latin-1")
        return url
    except UnicodeEncodeError:
        p = urlparse(url)
        return urlunparse((
            p.scheme, p.netloc,
            quote(p.path, safe="/%"),
            quote(p.params, safe=";"),
            quote(p.query, safe="=&%"),
            p.fragment,
        ))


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


def _safe_name(url: str, index: int, content_type: str | None, *,
               title: str = "", name_prefix: str = "",
               name_template: str = "original", index_start: int = 1) -> str:
    path = urlparse(url).path
    base = os.path.basename(path) or "file"
    base = _INVALID_CHARS.sub("_", base)
    if len(base) > 120:
        base = base[-120:]

    stem, ext = os.path.splitext(base)
    if not ext and content_type:
        ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
    host = _SAFE_HOST.sub("_", urlparse(url).netloc)[:40]
    seq = index + index_start - 1

    prefix = _INVALID_CHARS.sub("_", name_prefix or "").strip(" ._")
    title_part = _INVALID_CHARS.sub("_", (title or "").strip()).strip(" ._")[:40]

    if name_template == "title" and title_part:
        return f"{seq:05d}_{title_part}_{stem}{ext}"
    if name_template == "prefix" and prefix:
        return f"{prefix}_{seq:05d}_{stem}{ext}"
    return f"{seq:05d}_{host}_{stem}{ext}"

# 连接类偶发错误：握手被重置、断流、超时、TLS 异常，可重试
_RETRYABLE_NET = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.SSLError,
    requests.exceptions.ProxyError,
)

# 响应被识别为网页 / 文本（而非媒体）的 Content-Type
_NON_MEDIA_CT = ("text/html", "application/xhtml+xml", "text/plain")


def _fetch_with_retry(session: requests.Session, url: str,
                      headers: dict) -> tuple[requests.Response, str | None]:
    """带有限重试的流式 GET。

    返回 (resp, fatal_error)：fatal_error 为 None 表示可继续处理；
    非空表示不可恢复失败原因（resp 仍需调用方 close）。
    连接重置 / 超时 / 5xx / 429 / 403 按退避重试；404 / 410 直接判定不存在。
    """
    last_exc: Exception | None = None
    for attempt in range(config.RETRY_TIMES + 1):
        try:
            resp = session.get(url, headers=headers,
                                timeout=config.REQUEST_TIMEOUT, stream=True)
            status = resp.status_code
            if status in (404, 410):
                return resp, f"资源不存在（HTTP {status}）"
            if status == 403:
                if attempt < config.RETRY_TIMES:
                    resp.close()
                    time.sleep(config.RETRY_BACKOFF * (attempt + 1))
                    continue
                return resp, "禁止访问（HTTP 403，可能有防盗链或登录限制）"
            if status == 429 or 500 <= status < 600:
                last_exc = requests.HTTPError(f"HTTP {status}")
                resp.close()
                if attempt < config.RETRY_TIMES:
                    time.sleep(config.RETRY_BACKOFF * (attempt + 1))
                    continue
                return resp, f"服务端暂时不可用（HTTP {status}）"
            return resp, None
        except _RETRYABLE_NET as exc:  # noqa: PERF203
            last_exc = exc
            if attempt < config.RETRY_TIMES:
                time.sleep(config.RETRY_BACKOFF * (attempt + 1))
                continue
            raise
    if last_exc:
        raise last_exc
    return None, "下载失败"  # pragma: no cover


def _ext_of(url: str, content_type: str | None) -> str:
    path = urlparse(url).path
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if not ext and content_type:
        guess = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
        ext = guess.lower().lstrip(".")
    return ext


def download_one(url: str, dest_dir: str, index: int,
                 session: requests.Session, on_item, *,
                 domain: str, title: str, mtype: str,
                 min_width: int = 0, min_height: int = 0,
                 min_image_bytes: int = 0, min_video_bytes: int = 0,
                 max_image_bytes: int = 0, max_video_bytes: int = 0,
                 exclude_exts: list[str] | None = None,
                 name_prefix: str = "", name_template: str = "original",
                 index_start: int = 1,
                 overwrite: bool = False, referer: str | None = None,
                 proxy: str = "", folder: str = "",
                 dir_mode: str = "title") -> None:
    """下载单个媒体文件；不满足尺寸/大小/类型阈值则丢弃并回调 filtered。

    dir_mode 决定二级目录：
      - title：按页面标题建二级目录（默认，同页面/影集归一个文件夹）
      - bucket：按文件名 MD5 前两位 hex 分 256 个桶（单桶文件少、不卡）
      - flat：完全平铺，文件直接落在域名一层，不建二级文件夹
      - home：归入域名下统一归档目录（folder 为主页 slug）
    on_item(url, path, size, status, error, width, height, title)
    """
    # 规范化直链：未编码的中文等非 ASCII 字符先百分号编码，避免请求/编码报错
    url = _safe_url(url)
    if dir_mode == "flat":
        folder_name = ""
    elif dir_mode == "home":
        folder_name = safe_folder(folder, url)
    elif dir_mode == "bucket":
        folder_name = None  # 文件名生成后按 MD5 前两位定桶
    else:
        folder_name = safe_folder(title, url)
    if folder_name:
        host_dir = os.path.join(dest_dir, domain, folder_name)
    else:
        host_dir = os.path.join(dest_dir, domain)
    # Referer 优先用来源页面地址；缺失时回退资源直链本身，兼容校验域名的防盗链站点
    safe_referer = _safe_header_value(referer or "")
    headers = config.media_headers(safe_referer)
    headers["Referer"] = safe_referer or url

    exclude = {e.lower().lstrip(".") for e in (exclude_exts or [])}
    url_ext = _ext_of(url, None)
    if url_ext and url_ext in exclude:
        on_item(url, None, 0, "filtered", f"排除类型 .{url_ext}", None, None, title)
        return

    # 增量模式：先按本站已下载清单比对，已下载过的直接跳过，不重复请求
    if not overwrite and is_downloaded(domain, url):
        on_item(url, None, 0, "skip", "已下载过（清单记录），跳过",
                None, None, title)
        return

    # 线程局部会话复用 keep-alive 连接；代理变更时由 _get_session 重建
    session = _get_session(proxy)
    resp = None
    try:
        resp, fatal = _fetch_with_retry(session, url, headers)
        if fatal:
            on_item(url, None, 0, "error", fatal, None, None, title)
            return

        content_type = resp.headers.get("Content-Type", "")
        ctype_main = content_type.split(";")[0].strip().lower()
        if ctype_main in _NON_MEDIA_CT:
            resp.close()
            on_item(url, None, 0, "error", "返回网页/登录墙，非媒体资源",
                    None, None, title)
            return

        resp_ext = _ext_of(url, content_type)
        if resp_ext and resp_ext in exclude:
            resp.close()
            on_item(url, None, 0, "filtered", f"排除类型 .{resp_ext}",
                    None, None, title)
            return

        name = _safe_name(url, index, content_type, title=title,
                          name_prefix=name_prefix, name_template=name_template,
                          index_start=index_start)
        if dir_mode == "bucket":
            folder_name = hashlib.md5(name.encode("utf-8")).hexdigest()[:2]
            host_dir = os.path.join(dest_dir, domain, folder_name)
        path = os.path.join(host_dir, name)

        if os.path.exists(path) and os.path.getsize(path) > 0 and not overwrite:
            on_item(url, path, os.path.getsize(path), "skip", None,
                    None, None, title)
            return

        # 先用 Content-Length 做大小预过滤（若响应头提供）
        declared = resp.headers.get("Content-Length")
        size_limit = min_image_bytes if mtype == "image" else min_video_bytes
        size_max = max_image_bytes if mtype == "image" else max_video_bytes
        if declared:
            try:
                dlen = int(declared)
                if size_limit > 0 and dlen < size_limit:
                    on_item(url, None, dlen, "filtered",
                            "小于最小文件大小", None, None, title)
                    return
                if size_max > 0 and dlen > size_max:
                    on_item(url, None, dlen, "filtered",
                            "超过最大文件大小", None, None, title)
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
        resp.close()

        if total == 0:
            os.remove(path)
            _cleanup_empty_dirs(host_dir)
            on_item(url, None, 0, "error", "响应为空（0 字节）", None, None, title)
            return

        # 文件大小过滤（下限 / 上限）
        if size_limit > 0 and total < size_limit:
            os.remove(path)
            _cleanup_empty_dirs(host_dir)
            on_item(url, None, total, "filtered", "小于最小文件大小",
                    None, None, title)
            return
        if size_max > 0 and total > size_max:
            os.remove(path)
            _cleanup_empty_dirs(host_dir)
            on_item(url, None, total, "filtered", "超过最大文件大小",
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

            # 宽/高任一达标即保留：仅当宽、高都低于阈值才过滤（避免竖图宽小高大被误杀）
            width_below = min_width > 0 and width < min_width
            height_below = min_height > 0 and height < min_height
            if width_below and height_below:
                os.remove(path)
                _cleanup_empty_dirs(host_dir)
                on_item(url, None, total, "filtered",
                        f"尺寸 {width}x{height} 宽高均低于阈值", width, height, title)
                return

        on_item(url, path, total, "ok", None, width, height, title)
        rel = os.path.relpath(path, dest_dir).replace(os.sep, "/")
        mark_downloaded(domain, url, rel, total, title)
    except requests.exceptions.RequestException as exc:
        _cleanup_empty_dirs(host_dir)
        reason = "连接被重置/网络错误" if isinstance(exc, requests.exceptions.ConnectionError) else type(exc).__name__
        on_item(url, None, 0, "error", f"{reason}: {exc}",
                None, None, title)
    except Exception as exc:  # noqa: BLE001
        _cleanup_empty_dirs(host_dir)
        on_item(url, None, 0, "error", f"{type(exc).__name__}: {exc}",
                None, None, title)
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
