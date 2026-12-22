from __future__ import annotations

import datetime
import json
import os
import threading
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import requests

from . import config

# RSS 订阅与待跑队列持久化文件（放在持久化下载卷下，容器重启不丢失）
FEEDS_FILE = os.path.join(config.DOWNLOAD_DIR, ".feeds.json")
RSS_QUEUE_FILE = os.path.join(config.DOWNLOAD_DIR, ".rss_queue.json")

_lock = threading.Lock()

ATOM = "{http://www.w3.org/2005/Atom}"


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _load_json(path: str, default):
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, type(default)) else default
    except Exception:  # noqa: BLE001
        pass
    return default


def _save_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# 订阅列表持久化
# --------------------------------------------------------------------------- #

def list_feeds() -> list[dict]:
    with _lock:
        return _load_json(FEEDS_FILE, [])


def _save_feeds(feeds: list[dict]) -> None:
    _save_json(FEEDS_FILE, feeds)


def get_feed(feed_id: str) -> dict | None:
    for f in list_feeds():
        if f.get("id") == feed_id:
            return f
    return None


def upsert_feed(feed: dict) -> None:
    with _lock:
        feeds = _load_json(FEEDS_FILE, [])
        feeds = [f for f in feeds if f.get("id") != feed["id"]]
        feeds.append(feed)
        _save_json(FEEDS_FILE, feeds)


def delete_feed(feed_id: str) -> bool:
    with _lock:
        feeds = _load_json(FEEDS_FILE, [])
        kept = [f for f in feeds if f.get("id") != feed_id]
        if len(kept) == len(feeds):
            return False
        _save_json(FEEDS_FILE, kept)
        return True


def new_feed(url: str, proxy: str = "", enabled: bool = True) -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "url": url.strip(),
        "title": "",
        "enabled": bool(enabled),
        "proxy": config.normalize_proxy(proxy),
        "seen": [],
        "last_check_at": None,
        "last_status": "pending",
        "last_error": "",
        "new_count": 0,
        "created_at": _now(),
    }


# --------------------------------------------------------------------------- #
# 待跑队列持久化（RSS 发现的新条目，等待空闲批次串行抓取下载）
# --------------------------------------------------------------------------- #

def load_queue() -> dict:
    q = _load_json(RSS_QUEUE_FILE, {"entries": []})
    if not isinstance(q, dict) or not isinstance(q.get("entries"), list):
        q = {"entries": []}
    return q


def save_queue(q: dict) -> None:
    _save_json(RSS_QUEUE_FILE, q)


def clear_queue() -> None:
    save_queue({"entries": []})


def enqueue(entries: list[dict]) -> int:
    """新条目入队；按 guid 去重，已在队列内的不重复写入。返回新增条数。"""
    with _lock:
        q = _load_json(RSS_QUEUE_FILE, {"entries": []})
        existing = {e.get("guid") for e in q["entries"] if e.get("guid")}
        added = 0
        for e in entries:
            if not e.get("url") or e.get("guid") in existing:
                continue
            q["entries"].append(e)
            existing.add(e.get("guid"))
            added += 1
        if added:
            _save_json(RSS_QUEUE_FILE, q)
        return added


# --------------------------------------------------------------------------- #
# Feed 拉取与解析（RSS 2.0 / Atom）
# --------------------------------------------------------------------------- #

def _text(el: ET.Element | None, tag: str) -> str:
    if el is None:
        return ""
    child = el.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def parse_feed(content: bytes) -> dict:
    """解析 RSS 2.0 / Atom，返回 {title, items:[{guid,title,link,date}]}。

    解析失败抛出 ValueError。
    """
    root = ET.fromstring(content)

    # RSS 2.0：rss/channel/item
    channel = root.find("channel")
    if channel is not None:
        items: list[dict] = []
        for it in channel.findall("item"):
            link = _text(it, "link")
            guid = _text(it, "guid") or link
            title = _text(it, "title")
            date = _text(it, "pubDate")
            if guid:
                items.append({"guid": guid, "title": title, "link": link, "date": date})
        return {"title": _text(channel, "title"), "items": items}

    # Atom：feed/entry
    if root.tag == ATOM + "feed" or root.tag.endswith("}feed"):
        items = []
        for entry in root.findall(ATOM + "entry"):
            guid = _text(entry, ATOM + "id")
            link = ""
            alt = next((l for l in entry.findall(ATOM + "link")
                        if l.get("rel", "alternate") in ("alternate", "")), None)
            if alt is not None:
                link = alt.get("href", "")
            if not link:
                first = entry.find(ATOM + "link")
                link = first.get("href", "") if first is not None else ""
            title = _text(entry, ATOM + "title")
            date = _text(entry, ATOM + "updated") or _text(entry, ATOM + "published")
            key = guid or link
            if key:
                items.append({"guid": key, "title": title, "link": link, "date": date})
        return {"title": _text(root, ATOM + "title"), "items": items}

    raise ValueError("无法识别的 feed 格式（非 RSS 2.0 / Atom）")


def fetch_feed(url: str, proxy: str = "") -> bytes:
    """拉取 feed 原始内容；代理优先订阅级，未填回退环境变量。"""
    sess = requests.Session()
    if proxy:
        sess.proxies = {"http": proxy, "https": proxy}
    try:
        resp = sess.get(url, headers={
            "User-Agent": config.USER_AGENT, **config.BROWSER_HINTS,
            "Accept": "application/rss+xml, application/atom+xml, "
                      "application/xml, text/xml, */*;q=0.8",
        }, timeout=config.REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.content
    finally:
        sess.close()


def baseline(feed: dict) -> dict:
    """首次订阅：拉取并把现有条目全部记入 seen 作为基线，不回溯下载。"""
    content = fetch_feed(feed["url"], feed.get("proxy", ""))
    parsed = parse_feed(content)
    feed["title"] = parsed.get("title") or urlparse(feed["url"]).netloc
    feed["seen"] = [it["guid"] for it in parsed["items"] if it["guid"]]
    feed["last_check_at"] = _now()
    feed["last_status"] = "ok"
    feed["last_error"] = ""
    feed["new_count"] = 0
    return feed


def check_feed(feed: dict) -> list[dict]:
    """拉取并对比 seen，返回本次新条目；同时回写 feed 状态字段。

    新条目不会自动加入 seen，待成功入队后再标记，避免队列丢失导致漏抓。
    """
    content = fetch_feed(feed["url"], feed.get("proxy", ""))
    parsed = parse_feed(content)
    feed["title"] = feed.get("title") or parsed.get("title") or urlparse(feed["url"]).netloc
    seen = set(feed.get("seen", []))
    new_items: list[dict] = []
    for it in parsed["items"]:
        if it["guid"] and it["guid"] not in seen:
            new_items.append(it)
    feed["last_check_at"] = _now()
    feed["last_status"] = "ok"
    feed["last_error"] = ""
    feed["new_count"] = len(new_items)
    return new_items


def mark_seen(feed_id: str, guids: list[str]) -> None:
    """条目成功入队后，把 guid 记入 seen，避免下轮重复入队。"""
    feed = get_feed(feed_id)
    if not feed:
        return
    seen = set(feed.get("seen", []))
    seen.update(g for g in guids if g)
    feed["seen"] = list(seen)[-config.FEED_SEEN_KEEP:]
    upsert_feed(feed)
