from __future__ import annotations

import os
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

from . import config


def _norm(url: str) -> str:
    if not url:
        return ""
    url, _ = urldefrag(url)
    return url.strip()


def _same_domain(a: str, b: str) -> bool:
    return urlparse(a).netloc.lower() == urlparse(b).netloc.lower()


def guess_type(url: str) -> str | None:
    ext = os.path.splitext(urlparse(url).path.lower())[1].lstrip(".")
    if ext in config.IMAGE_EXT:
        return "image"
    if ext in config.VIDEO_EXT:
        return "video"
    return None


def _add_media(found: dict[str, str], base_url: str, raw: str | None) -> None:
    if not raw:
        return
    url = _norm(urljoin(base_url, raw))
    if not url.startswith("http"):
        return
    mtype = guess_type(url)
    if mtype:
        found[url] = mtype


def extract_media(soup: BeautifulSoup, base_url: str) -> dict[str, str]:
    found: dict[str, str] = {}

    for img in soup.find_all("img"):
        for attr in ("src", "data-src", "data-original", "data-lazy-src"):
            _add_media(found, base_url, img.get(attr))
        srcset = img.get("srcset")
        if srcset:
            for part in srcset.split(","):
                candidate = part.strip().split(" ")[0]
                if candidate:
                    _add_media(found, base_url, candidate)

    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:image", "og:image:url", "twitter:image",
                    "og:video", "og:video:url", "og:video:secure_url"):
            _add_media(found, base_url, meta.get("content"))

    for tag in soup.find_all(["video", "source", "audio"]):
        _add_media(found, base_url, tag.get("src"))
        if tag.get("poster"):
            _add_media(found, base_url, tag.get("poster"))

    for a in soup.find_all("a"):
        _add_media(found, base_url, a.get("href"))

    return found


def extract_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    links: list[str] = []
    for a in soup.find_all("a", href=True):
        url = _norm(urljoin(base_url, a["href"]))
        if url.startswith("http"):
            links.append(url)
    return links


class ScrapeResult:
    def __init__(self) -> None:
        self.pages: list[str] = []
        self.media: dict[str, str] = {}
        self.errors: list[str] = []


def crawl(start_url: str, max_depth: int, max_pages: int,
          on_log=None) -> ScrapeResult:
    """BFS 递归抓取同域页面，收集页面内出现的图片/视频直链。"""
    result = ScrapeResult()
    visited: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]
    session = requests.Session()
    headers = {"User-Agent": config.USER_AGENT}

    while queue:
        if len(visited) >= max_pages:
            break
        url, depth = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)

        try:
            resp = session.get(url, headers=headers, timeout=config.REQUEST_TIMEOUT)
            if resp.status_code >= 400:
                result.errors.append(f"HTTP {resp.status_code} {url}")
                continue

            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype and "text" not in ctype:
                continue

            soup = BeautifulSoup(resp.text, "html.parser")
            result.pages.append(url)
            result.media.update(extract_media(soup, url))

            if depth < max_depth:
                for link in extract_links(soup, url):
                    if _same_domain(link, start_url) and link not in visited:
                        queue.append((link, depth + 1))

            if on_log:
                on_log(f"已抓取页面 {len(visited)} 个，发现媒体 {len(result.media)} 个")
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"{type(exc).__name__}: {url}")

    return result
