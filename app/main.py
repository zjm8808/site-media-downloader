from __future__ import annotations

import io
import os
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, downloader, scraper

app = FastAPI(title="Site Media Downloader", version="1.0.0")

os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)

tasks: dict[str, dict] = {}
tasks_lock = threading.Lock()


class TaskCreate(BaseModel):
    url: str
    max_depth: int | None = None
    max_pages: int | None = None
    concurrency: int | None = None
    types: list[str] = ["image", "video"]


def _new_task(url: str, body: TaskCreate) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "status": "pending",
        "url": url,
        "max_depth": body.max_depth or config.DEFAULT_MAX_DEPTH,
        "max_pages": body.max_pages or config.DEFAULT_MAX_PAGES,
        "concurrency": body.concurrency or config.DEFAULT_CONCURRENCY,
        "types": body.types,
        "logs": [],
        "items": [],
        "errors": [],
        "pages": [],
        "media_total": 0,
        "ok": 0,
        "skipped": 0,
        "failed": 0,
        "dest_dir": None,
    }


def _run_task(task_id: str) -> None:
    task = tasks[task_id]
    try:
        task["status"] = "scraping"
        result = scraper.crawl(
            task["url"],
            task["max_depth"],
            task["max_pages"],
            on_log=lambda m: task["logs"].append(m),
        )
        task["pages"] = result.pages
        task["errors"] = result.errors

        media = {u: t for u, t in result.media.items() if t in task["types"]}
        task["media_total"] = len(media)
        task["status"] = "downloading"

        dest_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
        os.makedirs(dest_dir, exist_ok=True)
        task["dest_dir"] = dest_dir

        session = requests.Session()

        def on_item(url: str, path, size: int, status: str, error) -> None:
            rel = None
            if path:
                rel = os.path.relpath(path, config.DOWNLOAD_DIR).replace(os.sep, "/")
            with tasks_lock:
                task["items"].append(
                    {"url": url, "rel": rel, "path": path, "size": size,
                     "status": status, "error": error}
                )
                if status == "ok":
                    task["ok"] += 1
                elif status == "skip":
                    task["skipped"] += 1
                else:
                    task["failed"] += 1

        with ThreadPoolExecutor(max_workers=task["concurrency"]) as pool:
            futures = [
                pool.submit(downloader.download_one, url, dest_dir, i, session, on_item)
                for i, url in enumerate(media.keys(), start=1)
            ]
            for fut in as_completed(futures):
                fut.result()

        task["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        task["status"] = "error"
        task["logs"].append(f"{type(exc).__name__}: {exc}")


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
        "media_total", "ok", "skipped", "failed", "dest_dir",
    )}


@app.get("/api/tasks")
def list_tasks():
    return [_summary(t) for t in reversed(list(tasks.values()))]


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse({"error": "任务不存在"}, status_code=404)
    return task


@app.get("/api/tasks/{task_id}/zip")
def download_zip(task_id: str):
    task = tasks.get(task_id)
    if not task or not task["dest_dir"]:
        return JSONResponse({"error": "任务不存在或尚无文件"}, status_code=404)

    dest_dir = task["dest_dir"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(dest_dir):
            for name in files:
                full = os.path.join(root, name)
                arc = os.path.relpath(full, dest_dir)
                zf.write(full, arc)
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
