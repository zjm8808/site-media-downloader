from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import secrets
import threading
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

from . import browser_crawler, config, downloader, scraper

app = FastAPI(title="Site Media Downloader", version=config.APP_VERSION)

os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)

tasks: dict[str, dict] = {}
tasks_lock = threading.Lock()

# 账号体系持久化文件（密码哈希 + 已登录会话，存放在持久化下载卷下）
AUTH_FILE = os.path.join(config.DOWNLOAD_DIR, ".auth.json")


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

# 历史站点记录持久化文件（放在持久化下载卷下，容器重启不丢失）
HISTORY_FILE = os.path.join(config.DOWNLOAD_DIR, ".history.json")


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


def _record_history(task: dict) -> None:
    """任务结束后，把站点级统计与文件摘要写入持久化历史记录。"""
    items = [
        {"url": it["url"], "rel": it["rel"], "title": it.get("title"),
         "size": it.get("size"), "status": it.get("status"),
         "error": it.get("error"),
         "width": it.get("width"), "height": it.get("height")}
        for it in task["items"]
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
        history = _load_history()
        history = [r for r in history if r.get("id") != task["id"]]
        history.append(record)
        _save_history(history)


class TaskCreate(BaseModel):
    url: str
    max_depth: int | None = None
    max_pages: int | None = None
    concurrency: int | None = None
    types: list[str] = ["image", "video"]
    min_width: int = 0          # 图片最小宽度 px
    min_height: int = 0         # 图片最小高度 px
    min_image_kb: float = 0     # 图片最小大小 KB
    min_video_mb: float = 0     # 视频最小大小 MB
    # incremental=仅下载更新（跳过已存在）；overwrite=全部重下（覆盖已有）
    mode: str = "incremental"


def _new_task(url: str, body: TaskCreate) -> dict:
    mode = body.mode if body.mode in ("incremental", "overwrite") else "incremental"
    return {
        "id": uuid.uuid4().hex[:12],
        "status": "pending",
        "url": url,
        "max_depth": body.max_depth or config.DEFAULT_MAX_DEPTH,
        "max_pages": body.max_pages or config.DEFAULT_MAX_PAGES,
        "concurrency": body.concurrency or config.DEFAULT_CONCURRENCY,
        "types": body.types,
        "mode": mode,
        "overwrite": mode == "overwrite",
        "min_width": body.min_width or 0,
        "min_height": body.min_height or 0,
        "min_image_bytes": int((body.min_image_kb or 0) * 1024),
        "min_video_bytes": int((body.min_video_mb or 0) * 1024 * 1024),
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
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }


def _run_task(task_id: str) -> None:
    task = tasks[task_id]
    try:
        task["status"] = "scraping"

        dest_dir = config.DOWNLOAD_DIR
        os.makedirs(dest_dir, exist_ok=True)
        task["dest_dir"] = dest_dir
        domain = urlparse(task["url"]).netloc

        pool = ThreadPoolExecutor(max_workers=task["concurrency"])
        futures: list = []
        counter = {"i": 0}

        def on_progress(n: int) -> None:
            with tasks_lock:
                task["media_total"] = n

        def on_item(url: str, path, size: int, status: str, error,
                    width, height, title) -> None:
            rel = None
            if path:
                rel = os.path.relpath(path, config.DOWNLOAD_DIR).replace(os.sep, "/")
            with tasks_lock:
                task["items"].append(
                    {"url": url, "rel": rel, "path": path, "size": size,
                     "status": status, "error": error,
                     "width": width, "height": height, "title": title}
                )
                if status == "ok":
                    task["ok"] += 1
                elif status == "skip":
                    task["skipped"] += 1
                elif status == "filtered":
                    task["filtered"] += 1
                else:
                    task["failed"] += 1

        def on_media(page_media: dict[str, str], title: str, page_url: str) -> None:
            # 每解析完一页，把该页新媒体直接提交下载线程池，边抓边下
            for media_url, mtype in page_media.items():
                if mtype not in task["types"]:
                    continue
                if task["stop"]:
                    return
                with tasks_lock:
                    counter["i"] += 1
                    idx = counter["i"]
                futures.append(pool.submit(
                    downloader.download_one,
                    media_url, dest_dir, idx, None, on_item,
                    domain=domain, title=title, mtype=mtype,
                    min_width=task["min_width"], min_height=task["min_height"],
                    min_image_bytes=task["min_image_bytes"],
                    min_video_bytes=task["min_video_bytes"],
                    overwrite=task["overwrite"],
                    referer=page_url,
                ))

        result = browser_crawler.crawl_browser(
            task["url"],
            task["max_depth"],
            task["max_pages"],
            on_log=lambda m: task["logs"].append(m),
            on_progress=on_progress,
            on_media=on_media,
            should_stop=lambda: task["stop"],
        )
        task["pages"] = result.pages
        task["errors"] = result.errors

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
        try:
            _record_history(task)
        except Exception as exc:  # noqa: BLE001
            task["logs"].append(f"history save failed: {type(exc).__name__}")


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
    return {"initialized": _initialized(), "auth_required": _initialized()}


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


@app.post("/api/tasks")
def create_task(body: TaskCreate):
    if not body.url.startswith(("http://", "https://")):
        return JSONResponse({"error": "URL 必须以 http:// 或 https:// 开头"}, status_code=400)
    task = _new_task(body.url, body)
    tasks[task["id"]] = task
    threading.Thread(target=_run_task, args=(task["id",]), daemon=True).start()
    return {"id": task["id"]}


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
    """返回持久化的历史下载站点记录（最新在前）。"""
    return list(reversed(_load_history()))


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


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    return task


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str):
    """请求停止正在运行的任务：置停止标志，爬虫与下载提交循环据此中止。"""
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    if task["status"] in ("done", "error", "stopped"):
        return JSONResponse({"error": "任务已结束，无需停止"}, status_code=400)
    task["stop"] = True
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


@app.get("/", response_class=HTMLResponse)
def index():
    index_path = os.path.join(os.path.dirname(__file__), "static", "index.html")
    with open(index_path, encoding="utf-8") as fh:
        return HTMLResponse(fh.read())


app.mount("/files", StaticFiles(directory=config.DOWNLOAD_DIR), name="files")
app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")
