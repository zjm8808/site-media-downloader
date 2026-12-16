from __future__ import annotations

import datetime
import io
import json
import os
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

from . import browser_crawler, config, downloader, scraper

app = FastAPI(title="Site Media Downloader", version=config.APP_VERSION)

os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)

tasks: dict[str, dict] = {}
tasks_lock = threading.Lock()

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


def _new_task(url: str, body: TaskCreate) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "status": "pending",
        "url": url,
        "max_depth": body.max_depth or config.DEFAULT_MAX_DEPTH,
        "max_pages": body.max_pages or config.DEFAULT_MAX_PAGES,
        "concurrency": body.concurrency or config.DEFAULT_CONCURRENCY,
        "types": body.types,
        "min_width": body.min_width or 0,
        "min_height": body.min_height or 0,
        "min_image_bytes": int((body.min_image_kb or 0) * 1024),
        "min_video_bytes": int((body.min_video_mb or 0) * 1024 * 1024),
        "logs": [],
        "items": [],
        "errors": [],
        "pages": [],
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

        def on_progress(n: int) -> None:
            with tasks_lock:
                task["media_total"] = n

        result = browser_crawler.crawl_browser(
            task["url"],
            task["max_depth"],
            task["max_pages"],
            on_log=lambda m: task["logs"].append(m),
            on_progress=on_progress,
        )
        task["pages"] = result.pages
        task["errors"] = result.errors

        media = {u: info for u, info in result.media.items()
                 if info["type"] in task["types"]}
        task["media_total"] = len(media)
        task["status"] = "downloading"

        dest_dir = config.DOWNLOAD_DIR
        os.makedirs(dest_dir, exist_ok=True)
        task["dest_dir"] = dest_dir
        domain = urlparse(task["url"]).netloc

        session = requests.Session()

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

        with ThreadPoolExecutor(max_workers=task["concurrency"]) as pool:
            futures = []
            for i, (media_url, info) in enumerate(media.items(), start=1):
                futures.append(pool.submit(
                    downloader.download_one,
                    media_url, dest_dir, i, session, on_item,
                    domain=domain, title=info["title"], mtype=info["type"],
                    min_width=task["min_width"], min_height=task["min_height"],
                    min_image_bytes=task["min_image_bytes"],
                    min_video_bytes=task["min_video_bytes"],
                ))
            for fut in as_completed(futures):
                fut.result()

        task["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        task["status"] = "error"
        task["logs"].append(f"{type(exc).__name__}: {exc}")
    finally:
        try:
            _record_history(task)
        except Exception as exc:  # noqa: BLE001
            task["logs"].append(f"history save failed: {type(exc).__name__}")


@app.post("/api/tasks")
def create_task(body: TaskCreate):
    if not body.url.startswith(("http://", "https://")):
        return JSONResponse({"error": "URL 必须以 http:// 或 https:// 开头"}, status_code=400)
    task = _new_task(body.url, body)
    tasks[task["id"]] = task
    threading.Thread(target=_run_task, args=(task["id"],), daemon=True).start()
    return {"id": task["id"]}


def _summary(task: dict) -> dict:
    return {k: task[k] for k in (
        "id", "status", "url", "max_depth", "max_pages", "concurrency",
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


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    return task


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
