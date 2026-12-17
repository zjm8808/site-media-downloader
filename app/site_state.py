from __future__ import annotations

import json
import os
import threading

# 遍历状态落盘到站点目录，崩溃 / 重启后从文件夹恢复续传，避免全量重来。
#  - .visited.json  已访问页面 URL（判重，二次任务跳过已抓页面）
#  - .queue.json    尚未访问的待抓队列 [[url, depth], ...]
#  - .pending.json  已解析、待下载的媒体直链清单（崩溃/网页域断后可续传）

_pending_lock = threading.Lock()
_pending_cache: dict[str, dict] = {}


def _visited_path(state_dir: str) -> str:
    return os.path.join(state_dir, ".visited.json")


def _queue_path(state_dir: str) -> str:
    return os.path.join(state_dir, ".queue.json")


def load_state(state_dir: str) -> tuple[set[str], list[list]]:
    """读取已访问页面集合与待抓队列；文件缺失时返回空状态。"""
    visited: set[str] = set()
    queue: list[list] = []
    try:
        if os.path.isfile(_visited_path(state_dir)):
            with open(_visited_path(state_dir), encoding="utf-8") as fh:
                data = json.load(fh)
            visited = set(data.get("urls", []))
    except Exception:  # noqa: BLE001
        visited = set()
    try:
        if os.path.isfile(_queue_path(state_dir)):
            with open(_queue_path(state_dir), encoding="utf-8") as fh:
                data = json.load(fh)
            queue = [[q[0], q[1]] for q in data.get("queue", []) if len(q) >= 2]
    except Exception:  # noqa: BLE001
        queue = []
    return visited, queue


def save_state(state_dir: str, visited: set[str], queue: list[list]) -> None:
    """把已访问页面与待抓队列原子落盘。visited 全量写入，队列只存待抓部分。"""
    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp_v = _visited_path(state_dir) + ".tmp"
        with open(tmp_v, "w", encoding="utf-8") as fh:
            json.dump({"urls": sorted(visited)}, fh, ensure_ascii=False)
        os.replace(tmp_v, _visited_path(state_dir))

        tmp_q = _queue_path(state_dir) + ".tmp"
        with open(tmp_q, "w", encoding="utf-8") as fh:
            json.dump({"queue": queue}, fh, ensure_ascii=False)
        os.replace(tmp_q, _queue_path(state_dir))
    except Exception:  # noqa: BLE001
        # 落盘失败不打断抓取，仅损失本次断点
        pass


def clear_queue(state_dir: str) -> None:
    """整站遍历完成后清空待抓队列；visited 保留，供二次任务跳过已抓页面。"""
    try:
        q = _queue_path(state_dir)
        if os.path.isfile(q):
            os.remove(q)
    except OSError:
        pass


def _pending_path(state_dir: str) -> str:
    return os.path.join(state_dir, ".pending.json")


def _load_pending(state_dir: str) -> dict:
    if state_dir in _pending_cache:
        return _pending_cache[state_dir]
    try:
        if os.path.isfile(_pending_path(state_dir)):
            with open(_pending_path(state_dir), encoding="utf-8") as fh:
                data = json.load(fh)
            items = data.get("items", {})
            pend = items if isinstance(items, dict) else {}
        else:
            pend = {}
    except Exception:  # noqa: BLE001
        pend = {}
    _pending_cache[state_dir] = pend
    return pend


def _save_pending(state_dir: str, pend: dict) -> None:
    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp = _pending_path(state_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"items": pend}, fh, ensure_ascii=False)
        os.replace(tmp, _pending_path(state_dir))
    except Exception:  # noqa: BLE001
        pass


def add_pending(state_dir: str, items: dict[str, dict]) -> None:
    """把新解析出的待下载媒体合并落盘；已在清单内的不重复写入。"""
    if not items:
        return
    with _pending_lock:
        pend = _load_pending(state_dir)
        changed = False
        for url, meta in items.items():
            if url not in pend:
                pend[url] = meta
                changed = True
        if changed:
            _save_pending(state_dir, pend)


def load_pending(state_dir: str) -> dict[str, dict]:
    """读取待下载媒体清单（url -> {type,title,referer}）。"""
    with _pending_lock:
        return dict(_load_pending(state_dir))


def remove_pending(state_dir: str, urls) -> None:
    """下载成功 / 跳过 / 过滤后从待下载清单移除；失败项保留供下次续传。"""
    urls = set(urls)
    if not urls:
        return
    with _pending_lock:
        pend = _load_pending(state_dir)
        changed = False
        for u in urls:
            if u in pend:
                pend.pop(u)
                changed = True
        if changed:
            _save_pending(state_dir, pend)


def clear_pending_cache(state_dir: str) -> None:
    """任务结束后清内存缓存；磁盘清单由 remove_pending 维护。"""
    with _pending_lock:
        _pending_cache.pop(state_dir, None)
