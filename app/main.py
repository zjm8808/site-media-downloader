from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import secrets
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.requests import Request

from . import browser_crawler, collector, config, cookie_store, downloader, feeds, note_store, platforms, scraper, settings_store, site_state, ydlp

app = FastAPI(title="Site Media Downloader", version=config.APP_VERSION)

os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
os.makedirs(config.STATE_DIR, exist_ok=True)

tasks: dict[str, dict] = {}
tasks_lock = threading.Lock()

# 内存减负：任务明细只保留最近 N 条用于界面展示，其余只靠计数统计，避免百万级资源撑爆内存
ITEMS_KEEP = 500
# 历史记录里保留的文件摘要条数（历史表只展示统计，不全量落盘明细）
HISTORY_ITEMS_KEEP = 100
# 运行中任务的历史记录定时落盘间隔（秒）：不等任务结束就写，容器崩溃 / 被重建时最多丢这段时间的统计
HISTORY_AUTOSAVE_SEC = 30
# 运行中任务的关键计数（总数/成功/跳过/过滤/失败）每隔几秒写进一个很小的实时文件，
# 容器被杀 / 断电最多只丢这几秒；完整历史（含文件明细，文件较大）仍按 HISTORY_AUTOSAVE_SEC 落盘
HISTORY_LIVE_SEC = 2
HISTORY_LIVE_FILE = os.path.join(config.STATE_DIR, ".history_live.json")
HISTORY_LIVE_KEYS = ("id", "url", "domain", "created_at", "max_depth", "max_pages", "mode",
                     "status", "media_total", "ok", "skipped", "filtered", "failed")
HISTORY_STAT_KEYS = ("media_total", "ok", "skipped", "filtered", "failed")

# 账号体系持久化文件（密码哈希 + 已登录会话，存放在程序级记录目录）
AUTH_FILE = os.path.join(config.STATE_DIR, ".auth.json")


def _load_auth() -> dict:
    try:
        if os.path.isfile(AUTH_FILE):
            with open(AUTH_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_auth(auth: dict) -> None:
    tmp = AUTH_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(auth, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, AUTH_FILE)


def _initialized() -> bool:
    auth = _load_auth()
    return bool(auth.get("hash") and auth.get("salt"))


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000
    ).hex()


def _verify_password(password: str) -> bool:
    auth = _load_auth()
    salt, stored = auth.get("salt"), auth.get("hash")
    if not salt or not stored:
        return False
    return secrets.compare_digest(_hash_password(password, salt), stored)


def _extract_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return request.query_params.get("token", "").strip()


def _token_valid(token: str) -> bool:
    return bool(token) and token in _load_auth().get("sessions", [])


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    public_exact = ("/api/setup", "/api/auth", "/api/me", "/")
    public_prefixes = ("/static/",)
    is_public = path in public_exact or any(path.startswith(p) for p in public_prefixes)

    protected = path.startswith("/api/") or path.startswith("/files/")
    if protected and not is_public:
        # 未初始化时除最小公开面外一律拦截，禁止匿名使用；已初始化后须凭有效会话访问
        if not _initialized():
            return JSONResponse({"error": "尚未初始化，请先设置访问密码"}, status_code=401)
        if not _token_valid(_extract_token(request)):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)

# 历史站点记录持久化文件（放在程序级记录目录，容器重启不丢失）
HISTORY_FILE = os.path.join(config.STATE_DIR, ".history.json")


def _load_history() -> list[dict]:
    try:
        if os.path.isfile(HISTORY_FILE):
            with open(HISTORY_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        pass
    return []


def _save_history(records: list[dict]) -> None:
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, HISTORY_FILE)


def _accumulate_stats(record: dict, history: list[dict]) -> None:
    """同站点链式累计：取该域名最近一条历史（不含本条），把其累计值叠加到本条上。
    只沿最近一条累加，避免把多条旧记录重复相加造成二次膨胀。"""
    prior = next((r for r in reversed(history)
                  if r.get("domain") == record["domain"] and r.get("id") != record["id"]), None)
    if prior:
        for k in HISTORY_STAT_KEYS:
            record[k] = int(record.get(k, 0) or 0) + int(prior.get(k, 0) or 0)


def _load_history_live() -> dict | None:
    try:
        if os.path.isfile(HISTORY_LIVE_FILE):
            with open(HISTORY_LIVE_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and data.get("id"):
                return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_history_live(task: dict) -> None:
    """运行中任务只写关键计数字段（不含文件明细），文件很小，可高频覆盖写。"""
    live = {k: task.get(k) for k in HISTORY_LIVE_KEYS}
    live["domain"] = urlparse(task["url"]).netloc
    live["saved_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    tmp = HISTORY_LIVE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(live, fh, ensure_ascii=False)
    os.replace(tmp, HISTORY_LIVE_FILE)


def _clear_history_live(task_id: str | None = None) -> None:
    """任务结束落盘或容器启动合并后删除实时文件，避免旧计数覆盖最终记录。"""
    live = _load_history_live()
    if live and (task_id is None or live.get("id") == task_id):
        try:
            os.remove(HISTORY_LIVE_FILE)
        except OSError:
            pass


def _apply_history_live(history: list[dict]) -> bool:
    """把实时文件的计数合并进历史列表（内存操作，不落盘）：
    已有同任务 id 的记录则用实时值覆盖其计数；还没有则新建一条。返回是否有改动。"""
    live = _load_history_live()
    if not live:
        return False
    record = next((r for r in history if r.get("id") == live["id"]), None)
    if record is None:
        record = {k: live.get(k) for k in HISTORY_LIVE_KEYS if k != "domain"}
        record["domain"] = live.get("domain") or urlparse(live.get("url", "")).netloc
        record["items"] = []
        history.append(record)
    for k in HISTORY_STAT_KEYS:
        record[k] = int(live.get(k, 0) or 0)
    if live.get("status"):
        record["status"] = live["status"]
    if live.get("saved_at"):
        record["finished_at"] = live["saved_at"]
    _accumulate_stats(record, history)
    return True


def _record_history(task: dict) -> None:
    """任务结束后，把站点级统计与文件摘要写入持久化历史记录。"""
    items = [
        {"url": it["url"], "rel": it["rel"], "title": it.get("title"),
         "size": it.get("size"), "status": it.get("status"),
         "error": it.get("error"),
         "width": it.get("width"), "height": it.get("height"),
         "page": it.get("page", "")}
        for it in task["items"][-HISTORY_ITEMS_KEEP:]
    ]
    record = {
        "id": task["id"],
        "url": task["url"],
        "domain": urlparse(task["url"]).netloc,
        "created_at": task.get("created_at"),
        "finished_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "status": task["status"],
        "max_depth": task["max_depth"],
        "max_pages": task["max_pages"],
        "mode": task["mode"],
        "media_total": task["media_total"],
        "ok": task["ok"],
        "skipped": task["skipped"],
        "filtered": task["filtered"],
        "failed": task["failed"],
        "items": items,
    }
    with tasks_lock:
        history = [r for r in _load_history() if r.get("id") != task["id"]]
        _accumulate_stats(record, history)
        history.append(record)
        _save_history(history)
    _clear_history_live(task["id"])


# 批量站点队列持久化文件（关闭网页 / 重启容器后仍能按清单自动续跑）
BATCH_FILE = os.path.join(config.STATE_DIR, ".batch_queue.json")
# 内存中的当前批次；磁盘为权威状态，重启后从磁盘恢复
batch: dict | None = None


def _load_batch() -> dict | None:
    try:
        if os.path.isfile(BATCH_FILE):
            with open(BATCH_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("entries"), list) and data["entries"]:
                return data
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_batch(b: dict | None) -> None:
    if b is None:
        try:
            if os.path.isfile(BATCH_FILE):
                os.remove(BATCH_FILE)
        except OSError:  # noqa: BLE001
            pass
        return
    tmp = BATCH_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(b, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, BATCH_FILE)


class TaskCreate(BaseModel):
    url: str = ""
    max_depth: int | None = None
    max_pages: int | None = None
    concurrency: int | None = None
    types: list[str] = ["image", "video"]
    min_width: int = 300        # 图片最小宽度 px
    min_height: int = 300       # 图片最小高度 px
    min_image_kb: float = 0     # 图片最小大小 KB
    min_video_mb: float = 0     # 视频最小大小 MB
    max_image_kb: float = 0     # 图片最大大小 KB，0 不限制
    max_video_mb: float = 0     # 视频最大大小 MB，0 不限制
    exclude_exts: list[str] = []  # 排除的扩展名（jpg/png/mp4 等）
    include_keywords: list[str] = []  # 媒体 URL 需包含任一关键词才下载（空=不限）
    exclude_keywords: list[str] = []  # 媒体 URL 含任一关键词则排除（空=不限）
    name_prefix: str = ""        # 文件名前缀
    name_template: str = "original"  # original=序号_主机_原名；title=序号_标题_原名；prefix=前缀_序号_原名
    index_start: int = 1         # 序号起始值
    # incremental=仅下载更新（跳过已存在）；overwrite=全部重下（覆盖已有）
    mode: str = "incremental"
    # 任务级出站代理（http://host:port 或 socks5://host:port）；空串直连，其次读环境变量
    proxy: str = ""
    # 目录层级：title=按页面标题分目录(默认)；bucket=哈希分桶；home=统一归档到主页目录；flat=完全平铺
    dir_mode: str | None = None
    # 兼容旧字段：archive_home=True 等价于 dir_mode=home
    archive_home: bool = False


def _new_task(url: str, body: TaskCreate) -> dict:
    mode = body.mode if body.mode in ("incremental", "overwrite") else "incremental"
    if body.dir_mode in ("bucket", "title", "home", "flat"):
        dir_mode = body.dir_mode
    elif body.archive_home:
        dir_mode = "home"
    else:
        dir_mode = "title"
    return {
        "id": uuid.uuid4().hex[:12],
        "status": "pending",
        "url": url,
        "max_depth": body.max_depth or config.DEFAULT_MAX_DEPTH,
        "max_pages": body.max_pages if body.max_pages is not None else config.DEFAULT_MAX_PAGES,
        "concurrency": body.concurrency or config.DEFAULT_CONCURRENCY,
        "types": body.types,
        "mode": mode,
        "overwrite": mode == "overwrite",
        "min_width": body.min_width or 0,
        "min_height": body.min_height or 0,
        "min_image_bytes": int((body.min_image_kb or 0) * 1024),
        "min_video_bytes": int((body.min_video_mb or 0) * 1024 * 1024),
        "max_image_bytes": int((body.max_image_kb or 0) * 1024),
        "max_video_bytes": int((body.max_video_mb or 0) * 1024 * 1024),
        "exclude_exts": [e.lower().strip().lstrip(".") for e in (body.exclude_exts or []) if e.strip()],
        "include_keywords": [k.strip() for k in (body.include_keywords or []) if k.strip()],
        "exclude_keywords": [k.strip() for k in (body.exclude_keywords or []) if k.strip()],
        "name_prefix": (body.name_prefix or "").strip(),
        "name_template": body.name_template or "original",
        "index_start": max(1, body.index_start or 1),
        "proxy": config.normalize_proxy(body.proxy),
        "dir_mode": dir_mode,
        "archive_home": dir_mode == "home",
        "home_folder": "",
        "logs": [],
        "items": [],
        "errors": [],
        "pages": [],
        "stop": False,
        "media_total": 0,
        "ok": 0,
        "skipped": 0,
        "filtered": 0,
        "failed": 0,
        "dest_dir": None,
        "batch_id": None,
        "entry_index": None,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }


def _make_batch(urls: list[str], body: TaskCreate) -> dict:
    """把去重、规范化后的站点清单组织成一个持久化批次。"""
    body.proxy = config.normalize_proxy(body.proxy)
    entries: list[dict] = []
    seen: set[str] = set()
    for raw in urls:
        u = _normalize_start(raw)
        if not u.startswith(("http://", "https://")):
            continue
        if u in seen:
            continue
        seen.add(u)
        entries.append({
            "url": u, "status": "pending", "task_id": None,
            "media_total": 0, "ok": 0, "skipped": 0, "filtered": 0, "failed": 0,
        })
    return {
        "id": uuid.uuid4().hex[:12],
        "status": "running",
        "settings": body.model_dump(),
        "entries": entries,
        "cursor": 0,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "finished_at": None,
    }


def _start_next_entry() -> None:
    """串行调度：找到下一个待跑条目并起线程；全部完成则收尾批次。"""
    global batch
    if not batch or batch["status"] != "running":
        return
    entries = batch["entries"]
    for i, e in enumerate(entries):
        if e["status"] != "pending":
            continue
        body = TaskCreate(**batch["settings"])
        task = _new_task(e["url"], body)
        task["batch_id"] = batch["id"]
        task["entry_index"] = i
        tasks[task["id"]] = task
        e["status"] = "running"
        e["task_id"] = task["id"]
        batch["cursor"] = i
        _save_batch(batch)
        threading.Thread(target=_run_task, args=(task["id"],), daemon=True).start()
        return
    # 没有待跑条目：批次收尾
    if batch["status"] == "running":
        batch["status"] = "done"
        batch["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        _save_batch(batch)


def _after_task(task: dict) -> None:
    """单任务结束后回写批次条目；若批次仍在运行则排队下一个。"""
    global batch
    bid = task.get("batch_id")
    if not bid:
        return
    if not batch or batch["id"] != bid:
        return
    idx = task.get("entry_index")
    if idx is None:
        return
    e = batch["entries"][idx]
    e["status"] = task["status"]
    e["media_total"] = task["media_total"]
    e["ok"] = task["ok"]
    e["skipped"] = task["skipped"]
    e["filtered"] = task["filtered"]
    e["failed"] = task["failed"]
    if batch["status"] == "running":
        _save_batch(batch)
        _start_next_entry()
    else:
        _save_batch(batch)


def _restore_batch() -> None:
    """容器启动：从持久化清单恢复未完成批次；上次中断站点按增量清单续传。"""
    global batch
    b = _load_batch()
    if not b:
        return
    if b["status"] != "running":
        batch = b
        return
    # 重启后旧内存线程已消失：running 条目回退 pending，准备重跑（pending 清单仍在磁盘）
    for e in b["entries"]:
        if e["status"] == "running":
            e["status"] = "pending"
            e["task_id"] = None
    batch = b
    _save_batch(batch)
    _start_next_entry()


def _batch_summary() -> dict:
    """对外返回的批次状态（含当前条目、聚合计数与进度）。"""
    global batch
    if not batch:
        return {"active": False}
    entries = batch["entries"]
    running_idx = next((i for i, e in enumerate(entries) if e["status"] == "running"), None)
    agg = {"media_total": 0, "ok": 0, "skipped": 0, "filtered": 0, "failed": 0}
    for e in entries:
        for k in agg:
            agg[k] += e.get(k, 0)
    current = entries[running_idx] if running_idx is not None else None
    return {
        "active": batch["status"] in ("running",),
        "id": batch["id"],
        "status": batch["status"],
        "total": len(entries),
        "cursor": (running_idx + 1) if running_idx is not None else batch["cursor"],
        "current_task_id": current["task_id"] if current else None,
        "current_url": current["url"] if current else None,
        "entries": entries,
        "agg": agg,
        "created_at": batch["created_at"],
        "finished_at": batch["finished_at"],
    }


def _abort_batch(reason: str) -> None:
    """停止整批：置 stopped，剩余待跑条目不再排队；reason 仅备注。"""
    global batch
    if not batch:
        return
    batch["status"] = "stopped"
    batch["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    batch["note"] = reason
    for e in batch["entries"]:
        if e["status"] == "pending":
            e["status"] = "stopped"
    _save_batch(batch)


# --------------------------------------------------------------------------- #
# RSS 订阅：定时拉取 feed，发现新条目入队；空闲时串行组批次抓取下载
# --------------------------------------------------------------------------- #

def _rss_settings() -> TaskCreate:
    """RSS 触发任务的默认抓取设置：增量模式、浅抓单篇文章页。"""
    settings = TaskCreate()
    settings.max_depth = 1
    settings.max_pages = 20
    settings.mode = "incremental"
    return settings


def _enqueue_feed_items(feed: dict, new_items: list[dict]) -> None:
    """把 feed 新条目入队，并把 guid 记入订阅 seen，避免下轮重复入队。"""
    queued = [
        {
            "guid": it["guid"], "url": it.get("link", ""), "title": it.get("title", ""),
            "feed_id": feed["id"], "feed_title": feed.get("title", ""),
            "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        for it in new_items if it.get("link")
    ]
    if not queued:
        return
    feeds.enqueue(queued)
    seen = set(feed.get("seen", []))
    seen.update(e["guid"] for e in queued)
    feed["seen"] = list(seen)[-config.FEED_SEEN_KEEP:]


def _check_one_feed(feed_id: str) -> None:
    """检查单个订阅：拉取对比新条目并入队；失败回写错误状态。"""
    feed = feeds.get_feed(feed_id)
    if not feed:
        return
    try:
        new_items = feeds.check_feed(feed)
        _enqueue_feed_items(feed, new_items)
        feeds.upsert_feed(feed)
    except Exception as exc:  # noqa: BLE001
        feed["last_status"] = "error"
        feed["last_error"] = f"{type(exc).__name__}: {exc}"
        feed["last_check_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        feeds.upsert_feed(feed)
    _drain_rss_queue()


def _rss_check_feeds() -> None:
    for feed in feeds.list_feeds():
        if not feed.get("enabled", True):
            continue
        _check_one_feed(feed["id"])


def _drain_rss_queue() -> None:
    """无运行批次时，把 RSS 待跑队列组一个持久化批次串行抓取下载。"""
    global batch
    if batch and batch["status"] == "running":
        return
    entries = feeds.load_queue().get("entries", [])
    if not entries:
        return
    urls = [e["url"] for e in entries if e.get("url")]
    b = _make_batch(urls, _rss_settings())
    if not b["entries"]:
        feeds.clear_queue()
        return
    batch = b
    _save_batch(batch)
    feeds.clear_queue()
    _start_next_entry()


def _rss_scheduler_loop() -> None:
    interval = max(1, config.FEED_POLL_INTERVAL_MIN) * 60
    while True:
        time.sleep(interval)
        try:
            _rss_check_feeds()
            _drain_rss_queue()
        except Exception:  # noqa: BLE001
            pass


def _run_task(task_id: str) -> None:
    task = tasks[task_id]
    # 历史记录落盘：关键计数每 HISTORY_LIVE_SEC 秒写一次实时小文件（接口读取时叠加显示），
    # 完整记录（含文件明细）每 HISTORY_AUTOSAVE_SEC 秒写一次；容器被杀 / 重建最多丢几秒计数
    autosave_stop = threading.Event()

    def _autosave_loop() -> None:
        full_every = max(1, HISTORY_AUTOSAVE_SEC // HISTORY_LIVE_SEC)
        ticks = 0
        while not autosave_stop.wait(HISTORY_LIVE_SEC):
            ticks += 1
            try:
                _write_history_live(task)
                if ticks % full_every == 0:
                    _record_history(task)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_autosave_loop, daemon=True).start()
    try:
        task["status"] = "scraping"

        dest_dir = config.DOWNLOAD_DIR
        os.makedirs(dest_dir, exist_ok=True)
        task["dest_dir"] = dest_dir
        domain = urlparse(task["url"]).netloc
        state_dir = os.path.join(dest_dir, domain)
        # 目录层级：title 按页面标题分目录(默认)；bucket 哈希分桶；home 归入主页统一目录；flat 完全平铺
        dir_mode = task.get("dir_mode", "title")
        home_folder = _home_slug(task["url"]) if dir_mode == "home" else ""
        task["home_folder"] = home_folder

        # 平台识别：取对应登录 Cookie，供浏览器上下文注入 / yt-dlp 使用
        pf = platforms.match_platform(task["url"])
        cookie_str = cookie_store.get(pf["key"]) if pf else ""
        browser_cookies = cookie_store.to_playwright(cookie_str, pf["domains"]) if pf else []
        if pf:
            task["logs"].append(f"识别平台：{pf['label']}（{'需登录 Cookie' if pf['need_cookie'] else '免登录'}"
                                f"{'；优先 yt-dlp' if pf['ydlp'] else '；浏览器抓取'}）")

        pool = ThreadPoolExecutor(max_workers=task["concurrency"])
        futures: list = []
        counter = {"i": 0}

        def on_progress(n: int) -> None:
            with tasks_lock:
                task["media_total"] = n

        def on_item(url: str, path, size: int, status: str, error,
                    width, height, title, referer: str | None = None) -> None:
            rel = None
            if path:
                rel = os.path.relpath(path, config.DOWNLOAD_DIR).replace(os.sep, "/")
            with tasks_lock:
                task["items"].append(
                    {"url": url, "rel": rel, "path": path, "size": size,
                     "status": status, "error": error,
                     "width": width, "height": height, "title": title,
                     "page": referer or ""}
                )
                if len(task["items"]) > ITEMS_KEEP:
                    del task["items"][: len(task["items"]) - ITEMS_KEEP]
                if status == "ok":
                    task["ok"] += 1
                elif status == "skip":
                    task["skipped"] += 1
                elif status == "filtered":
                    task["filtered"] += 1
                else:
                    task["failed"] += 1
                # 成功 / 跳过 / 过滤出清待下载清单；失败项保留在 pending 供下次续传
                if status in ("ok", "skip", "filtered"):
                    site_state.remove_pending(state_dir, [url])

        def _submit(media_url: str, mtype: str, title: str, referer: str | None) -> None:
            # 先把待下载直链落盘，崩溃 / 网页域中断后可凭清单续传；再提交下载线程池
            site_state.add_pending(state_dir, {
                media_url: {"type": mtype, "title": title, "referer": referer}
            })
            with tasks_lock:
                counter["i"] += 1
                idx = counter["i"]

            def _item_cb(_url, _path, _size, _status, _error, _w, _h, _title):
                on_item(_url, _path, _size, _status, _error, _w, _h, _title, referer)

            futures.append(pool.submit(
                downloader.download_one,
                media_url, dest_dir, idx, None, _item_cb,
                domain=domain, title=title, mtype=mtype,
                min_width=task["min_width"], min_height=task["min_height"],
                min_image_bytes=task["min_image_bytes"],
                min_video_bytes=task["min_video_bytes"],
                max_image_bytes=task["max_image_bytes"],
                max_video_bytes=task["max_video_bytes"],
                exclude_exts=task["exclude_exts"],
                name_prefix=task["name_prefix"],
                name_template=task["name_template"],
                index_start=task["index_start"],
                overwrite=task["overwrite"],
                referer=referer,
                proxy=task.get("proxy", ""),
                folder=home_folder,
                dir_mode=dir_mode,
            ))

        def on_media(page_media: dict[str, str], title: str, page_url: str) -> None:
            # 每解析完一页，把该页新媒体直接提交下载线程池，边抓边下
            inc = task["include_keywords"]
            exc = task["exclude_keywords"]
            for media_url, mtype in page_media.items():
                if mtype not in task["types"]:
                    continue
                url_l = media_url.lower()
                if inc and not any(k.lower() in url_l for k in inc):
                    continue
                if exc and any(k.lower() in url_l for k in exc):
                    continue
                if task["stop"]:
                    return
                _submit(media_url, mtype, title, page_url)

        # 续传上次崩溃 / 中断遗留、尚未下载的直链；已在下载清单内的直接清出 pending
        for p_url, p_meta in site_state.load_pending(state_dir).items():
            if task["stop"]:
                break
            if downloader.is_downloaded(domain, p_url):
                site_state.remove_pending(state_dir, [p_url])
                continue
            # 旧遗留队列复核：黑名单 / 裸域名碎片 / 类型已无法识别的条目直接清出，不计入失败
            if scraper._is_blocked(p_url) or scraper._is_orphan_root(p_url) or scraper.guess_type(p_url) is None:
                site_state.remove_pending(state_dir, [p_url])
                continue
            _submit(p_url, p_meta.get("type", "image"),
                    p_meta.get("title", ""), p_meta.get("referer"))

        # yt-dlp 优先：提取器成熟的平台先走子进程；无产出或失败再回退浏览器抓取
        ydlp_items: list[dict] = []
        if pf and pf.get("ydlp"):
            ok, msg = ydlp.available()
            if ok:
                task["logs"].append(f"yt-dlp 通道：{msg}，尝试下载")
                try:
                    ydlp_items = ydlp.download(
                        task["url"], dest_dir, proxy=task.get("proxy", ""),
                        cookie_str=cookie_str, domain=domain)
                    for it in ydlp_items:
                        rel = os.path.relpath(it["path"], config.DOWNLOAD_DIR).replace(os.sep, "/")
                        on_item(it["url"], it["path"], it["size"], "ok", None,
                                None, None, pf["label"], None)
                        downloader.mark_downloaded(domain, it["url"], rel, it["size"], pf["label"])
                    if ydlp_items:
                        task["logs"].append(f"yt-dlp 已产出 {len(ydlp_items)} 个文件，跳过浏览器抓取")
                except Exception as exc:  # noqa: BLE001
                    task["logs"].append(f"yt-dlp 未成功，回退浏览器抓取：{type(exc).__name__}: {exc}")
                    ydlp_items = []
            else:
                task["logs"].append(f"yt-dlp 通道不可用：{msg}，改用浏览器抓取")

        if not ydlp_items:
            result = browser_crawler.crawl_browser(
                task["url"],
                task["max_depth"],
                task["max_pages"],
                on_log=lambda m: task["logs"].append(m),
                on_progress=on_progress,
                on_media=on_media,
                should_stop=lambda: task["stop"],
                state_dir=state_dir,
                proxy=task.get("proxy", ""),
                cookies=browser_cookies,
            )
        else:
            result = scraper.ScrapeResult()
        task["pages"] = result.pages
        task["errors"] = result.errors
        task["home_title"] = result.home_title

        if task["stop"]:
            # 收到停止：不再等待未提交项，已在下载的项尽量写完
            task["status"] = "stopped"
            task["logs"].append("任务已被手动停止")
            pool.shutdown(wait=False)
            return

        # 爬虫结束，等待已提交的下载全部完成
        task["status"] = "downloading"
        for fut in as_completed(futures):
            fut.result()
        pool.shutdown(wait=True)

        task["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        task["status"] = "error"
        task["logs"].append(f"{type(exc).__name__}: {exc}")
    finally:
        autosave_stop.set()
        try:
            _record_history(task)
        except Exception as exc:  # noqa: BLE001
            task["logs"].append(f"history save failed: {type(exc).__name__}")
        sd = locals().get("state_dir")
        if sd:
            try:
                site_state.clear_pending_cache(sd)
            except Exception:  # noqa: BLE001
                pass
        try:
            downloader.flush_registry()
        except Exception:  # noqa: BLE001
            pass
        try:
            _after_task(task)
        except Exception as exc:  # noqa: BLE001
            task["logs"].append(f"batch after-task failed: {type(exc).__name__}")


class SetupIn(BaseModel):
    password: str
    confirm: str


class LoginIn(BaseModel):
    password: str


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str
    confirm: str


@app.get("/api/me")
def me():
    # version 供页面标题显示，避免前端写死版本号与后端不一致
    return {"initialized": _initialized(), "auth_required": _initialized(),
            "version": config.APP_VERSION}


class CookieIn(BaseModel):
    cookie: str = ""


@app.get("/api/cookies")
def list_cookies():
    """返回可配置 Cookie 的平台元数据与各平台是否已填（不回显敏感值）。"""
    filled = cookie_store.status()
    return {"platforms": [{**p, "filled": filled.get(p["key"], False)}
                          for p in platforms.public_platforms()]}


@app.put("/api/cookies/{key}")
def upsert_cookie(key: str, body: CookieIn):
    if not any(p["key"] == key for p in platforms.PLATFORMS):
        return JSONResponse({"error": "未知平台"}, status_code=404)
    cookie_store.save(key, body.cookie)
    return {"ok": True, "filled": bool(body.cookie.strip())}


@app.delete("/api/cookies/{key}")
def remove_cookie(key: str):
    if not any(p["key"] == key for p in platforms.PLATFORMS):
        return JSONResponse({"error": "未知平台"}, status_code=404)
    cookie_store.delete(key)
    return {"ok": True}


class NoteIn(BaseModel):
    text: str = ""


@app.get("/api/note")
def get_note():
    """返回记事本正文（存于服务器记录目录，多设备共享同一份）。"""
    return {"text": note_store.get()}


@app.put("/api/note")
def save_note(body: NoteIn):
    note_store.save(body.text)
    return {"ok": True}


class SettingsIn(BaseModel):
    settings: dict = {}


@app.get("/api/settings")
def get_settings():
    """返回表单偏好设置（存于服务器记录目录，多设备共享同一份）。"""
    return {"settings": settings_store.get_all()}


@app.put("/api/settings")
def save_settings(body: SettingsIn):
    settings_store.save(body.settings)
    return {"ok": True}


@app.post("/api/setup")
def setup(body: SetupIn):
    if _initialized():
        return JSONResponse({"error": "已设置过密码，请登录后在页面内修改"}, status_code=400)
    if len(body.password) < 6:
        return JSONResponse({"error": "密码至少 6 位"}, status_code=400)
    if body.password != body.confirm:
        return JSONResponse({"error": "两次输入的密码不一致"}, status_code=400)
    salt = secrets.token_hex(16)
    token = secrets.token_hex(24)
    _save_auth({"salt": salt, "hash": _hash_password(body.password, salt), "sessions": [token]})
    return {"ok": True, "token": token}


@app.post("/api/auth")
def login(body: LoginIn):
    if not _initialized():
        return JSONResponse({"error": "尚未设置密码，请先初始化"}, status_code=400)
    if not _verify_password(body.password):
        return JSONResponse({"error": "密码错误"}, status_code=401)
    token = secrets.token_hex(24)
    auth = _load_auth()
    sessions = auth.setdefault("sessions", [])
    sessions.append(token)
    # 仅保留最近 5 个有效会话，避免长期累积
    del sessions[:-5]
    _save_auth(auth)
    return {"ok": True, "token": token}


@app.post("/api/change-password")
def change_password(body: ChangePasswordIn, request: Request):
    if not _initialized():
        return JSONResponse({"error": "尚未设置密码"}, status_code=400)
    if not _token_valid(_extract_token(request)):
        return JSONResponse({"error": "未登录或登录已过期"}, status_code=401)
    if not _verify_password(body.old_password):
        return JSONResponse({"error": "原密码错误"}, status_code=400)
    if len(body.new_password) < 6:
        return JSONResponse({"error": "新密码至少 6 位"}, status_code=400)
    if body.new_password != body.confirm:
        return JSONResponse({"error": "两次输入的新密码不一致"}, status_code=400)
    salt = secrets.token_hex(16)
    # 改密后清空所有会话，强制重新登录
    _save_auth({"salt": salt, "hash": _hash_password(body.new_password, salt), "sessions": []})
    return {"ok": True}


def _home_slug(url: str) -> str:
    """从起始主页 URL 取稳定的归档目录名：路径最后一段，无路径用域名兜底。"""
    p = urlparse(url)
    parts = [x for x in p.path.strip("/").split("/") if x]
    slug = parts[-1] if parts else p.netloc
    slug = re.sub(r'[\\/:*?"<>|\s]+', "_", slug).strip("._")
    return slug[:40] or p.netloc


def _normalize_start(raw: str) -> str:
    """输入为网址则原样返回；否则按关键词拼成 Bing 图片搜索结果页作为抓取入口。"""
    raw = (raw or "").strip()
    if raw.startswith(("http://", "https://")):
        return raw
    from urllib.parse import quote
    return f"https://www.bing.com/images/search?q={quote(raw)}"


@app.post("/api/tasks")
def create_task(body: TaskCreate):
    start_url = _normalize_start(body.url)
    if not start_url.startswith(("http://", "https://")):
        return JSONResponse({"error": "请输入有效网址或搜索关键词"}, status_code=400)
    body.url = start_url
    task = _new_task(body.url, body)
    tasks[task["id"]] = task
    threading.Thread(target=_run_task, args=(task["id"],), daemon=True).start()
    return {"id": task["id"]}


class BatchCreate(BaseModel):
    urls: list[str]
    settings: TaskCreate = TaskCreate()


@app.get("/api/batch")
def get_batch():
    """当前批次状态；无运行批次时返回 active=false。"""
    return _batch_summary()


@app.post("/api/batch")
def create_batch(body: BatchCreate):
    """创建一个持久化批次，后端串行调度；关网页 / 重启容器后自动续跑。"""
    global batch
    if batch and batch["status"] == "running":
        return JSONResponse({"error": "已有批次正在运行，请先停止后再提交"}, status_code=409)
    if not body.urls:
        return JSONResponse({"error": "请至少填写一个站点网址"}, status_code=400)
    b = _make_batch(body.urls, body.settings)
    if not b["entries"]:
        return JSONResponse({"error": "没有可识别的有效网址"}, status_code=400)
    batch = b
    _save_batch(batch)
    _start_next_entry()
    return _batch_summary()


@app.post("/api/batch/stop")
def abort_batch():
    """停止整批：中止当前任务，剩余待跑站点不再排队。"""
    if not batch or batch["status"] != "running":
        return JSONResponse({"error": "当前没有运行中的批次"}, status_code=400)
    for e in batch["entries"]:
        if e["status"] == "running" and e["task_id"]:
            t = tasks.get(e["task_id"])
            if t:
                t["stop"] = True
    _abort_batch("用户手动停止")
    return {"ok": True}


def _summary(task: dict) -> dict:
    return {k: task[k] for k in (
        "id", "status", "url", "max_depth", "max_pages", "concurrency", "mode",
        "media_total", "ok", "skipped", "filtered", "failed", "dest_dir",
    )}


@app.get("/api/tasks")
def list_tasks():
    return [_summary(t) for t in reversed(list(tasks.values()))]


@app.get("/api/history")
def list_history():
    """返回持久化的历史下载站点记录（最新在前）。运行中任务的计数用实时文件覆盖；
    列表不带文件明细（体积大），单条明细走 /api/history/{id}。"""
    history = _load_history()
    _apply_history_live(history)
    return [{k: v for k, v in r.items() if k != "items"} for r in reversed(history)]


@app.get("/api/history/{record_id}")
def get_history(record_id: str):
    for record in _load_history():
        if record.get("id") == record_id:
            return record
    return JSONResponse({"error": "记录不存在"}, status_code=404)


@app.delete("/api/history/{record_id}")
def delete_history(record_id: str):
    """删除指定的单条历史记录；同站点其他记录、已下载文件与本站清单均保留。"""
    history = _load_history()
    record = next((r for r in history if r.get("id") == record_id), None)
    if not record:
        return JSONResponse({"error": "记录不存在"}, status_code=404)
    history = [r for r in history if r.get("id") != record_id]
    _save_history(history)
    return {"ok": True, "deleted": record_id}


# --------------------------------------------------------------------------- #
# RSS 订阅管理接口
# --------------------------------------------------------------------------- #

class FeedIn(BaseModel):
    url: str
    proxy: str = ""
    enabled: bool = True


class FeedUpdate(BaseModel):
    enabled: bool | None = None
    proxy: str | None = None


@app.get("/api/feeds")
def list_feeds():
    """返回订阅列表与 RSS 待跑队列。"""
    return {"feeds": feeds.list_feeds(),
            "queue": feeds.load_queue().get("entries", [])}


@app.post("/api/feeds")
def add_feed(body: FeedIn):
    """新增订阅：先拉取校验 feed 可解析，现有条目作为基线（不回溯下载）。"""
    url = (body.url or "").strip()
    if not url.startswith(("http://", "https://")):
        return JSONResponse({"error": "请输入有效的 RSS / Atom 订阅地址（http/https）"}, status_code=400)
    if any(f.get("url") == url for f in feeds.list_feeds()):
        return JSONResponse({"error": "该订阅地址已存在"}, status_code=400)
    feed = feeds.new_feed(url, body.proxy, body.enabled)
    try:
        feeds.baseline(feed)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            {"error": f"拉取/解析失败：{type(exc).__name__}: {exc}"}, status_code=400)
    feeds.upsert_feed(feed)
    return feed


@app.put("/api/feeds/{feed_id}")
def update_feed(feed_id: str, body: FeedUpdate):
    feed = feeds.get_feed(feed_id)
    if not feed:
        return JSONResponse({"error": "订阅不存在"}, status_code=404)
    if body.enabled is not None:
        feed["enabled"] = bool(body.enabled)
    if body.proxy is not None:
        feed["proxy"] = config.normalize_proxy(body.proxy)
    feeds.upsert_feed(feed)
    return feed


@app.delete("/api/feeds/{feed_id}")
def remove_feed(feed_id: str):
    if not feeds.delete_feed(feed_id):
        return JSONResponse({"error": "订阅不存在"}, status_code=404)
    return {"ok": True, "deleted": feed_id}


@app.post("/api/feeds/{feed_id}/check")
def check_feed_now(feed_id: str):
    """立即手动检查一次该订阅（异步后台执行）。"""
    if not feeds.get_feed(feed_id):
        return JSONResponse({"error": "订阅不存在"}, status_code=404)
    threading.Thread(target=_check_one_feed, args=(feed_id,), daemon=True).start()
    return {"ok": True}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    return task


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str):
    """请求停止正在运行的任务：置停止标志，爬虫与下载提交循环据此中止。
    若该任务属于某批次，整批一并中止，后续待跑站点不再排队。"""
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    if task["status"] in ("done", "error", "stopped"):
        return JSONResponse({"error": "任务已结束，无需停止"}, status_code=400)
    task["stop"] = True
    if task.get("batch_id"):
        _abort_batch("用户手动停止")
    return {"ok": True, "stopped": task_id}


@app.get("/api/tasks/{task_id}/zip")
def download_zip(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in task["items"]:
            if item["status"] != "ok" or not item["rel"]:
                continue
            full = os.path.join(config.DOWNLOAD_DIR, item["rel"].replace("/", os.sep))
            if os.path.isfile(full):
                zf.write(full, item["rel"])
    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={task_id}.zip"},
    )


# --------------------------------------------------------------------------- #
# 关键词网址采集
# --------------------------------------------------------------------------- #

class CollectIn(BaseModel):
    keywords: list[str]
    max_results: int = 20
    provider: str = "toutiao"
    delay: float = 0.8


@app.get("/api/collect/providers")
def collect_providers():
    """返回可选采集数据源（id 与展示名）。"""
    return {"providers": [
        {"id": pid, "label": collector.PROVIDER_LABELS[pid]}
        for pid in collector.PROVIDERS
    ]}


@app.post("/api/collect")
def collect_urls(body: CollectIn):
    """批量关键词采集：去空去重后串行检索，词间限速；单源失败不中断整批。"""
    keywords: list[str] = []
    seen_kw: set[str] = set()
    for raw in body.keywords:
        kw = (raw or "").strip()
        if kw and kw not in seen_kw:
            seen_kw.add(kw)
            keywords.append(kw)
    if not keywords:
        return JSONResponse({"error": "请至少输入一个关键词"}, status_code=400)
    if len(keywords) > 50:
        return JSONResponse({"error": "单次最多 50 个关键词"}, status_code=400)

    provider = body.provider if body.provider in collector.PROVIDERS else "toutiao"
    outputs: list[dict] = []
    for idx, kw in enumerate(keywords):
        outputs.append(collector.collect(kw, body.max_results, provider))
        if idx < len(keywords) - 1 and body.delay > 0:
            time.sleep(body.delay)

    total = sum(len(r["results"]) for r in outputs)
    return {"total": total, "items": outputs}


@app.get("/", response_class=HTMLResponse)
def index():
    index_path = os.path.join(os.path.dirname(__file__), "static", "index.html")
    with open(index_path, encoding="utf-8") as fh:
        return HTMLResponse(
            fh.read(),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )


def _mark_interrupted_history() -> None:
    """容器启动：上次被杀时仍在运行的任务线程已不存在，把其历史记录标为「已中断」，保留中断前的统计。
    先把实时文件里的最后计数合并进去，再落盘并删除实时文件。"""
    history = _load_history()
    changed = _apply_history_live(history)
    for r in history:
        if r.get("status") in ("pending", "scraping", "downloading"):
            r["status"] = "interrupted"
            changed = True
    if changed:
        _save_history(history)
    _clear_history_live()


@app.on_event("startup")
def _on_startup():
    # 容器重启后，先把上次未跑完任务的历史记录标为已中断，再恢复批次续跑
    _mark_interrupted_history()
    # 容器重启后，从持久化清单恢复未完成批次并自动续跑
    _restore_batch()
    # 后台定时轮询 RSS 订阅，发现新条目自动排队下载
    threading.Thread(target=_rss_scheduler_loop, daemon=True).start()


app.mount("/files", StaticFiles(directory=config.DOWNLOAD_DIR), name="files")
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")


if __name__ == "__main__":
    import socket
    import uvicorn

    _PORT = 8090

    def _make_sock(family: int, addr: str, v6only: int) -> socket.socket:
        s = socket.socket(family, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            # IPv6 套接字 V6ONLY=1，与 IPv4 套接字各绑各的，避免争抢 8090 端口
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, v6only)
        s.bind((addr, _PORT))
        s.listen(2048)
        s.setblocking(False)
        return s

    # 双栈监听：IPv4 绑 0.0.0.0（内网/IPv4），IPv6 绑 ::（外网 IPv6 直连）。
    # uvicorn Config 不接收 sockets，需自建套接字后交给 Server.run(sockets=...)。
    _sockets = [
        _make_sock(socket.AF_INET, "0.0.0.0", 0),
        _make_sock(socket.AF_INET6, "::", 1),
    ]
    _config = uvicorn.Config(app, host="0.0.0.0", port=_PORT)
    uvicorn.Server(_config).run(sockets=_sockets)
