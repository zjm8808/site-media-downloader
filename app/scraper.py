from __future__ import annotations

import os
import re
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup

from . import config

# 脚本 / 样式文本里出现的媒体链接（绝对、协议相对、相对路径均可）
_MEDIA_RE = re.compile(
    r'(?:https?:)?//[^\s"'<>\\)(]+|'
    r'[\w./-]+\.(?:jpe?g|png|gif|webp|bmp|svg|avif|ico|jfif|mp4|webm|mov|mkv|avi|m4v|ts|flv|wmv|mpeg|mpg)',
    re.I,
)
_URL_IN_CSS = re.compile(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)')

# 常见懒加载 / 数据属性
_LAZY_ATTRS = (
    "src", "data-src", "data-original", "data-lazy", "data-lazy-src",
    "data-echo", "data-url", "data-image", "data-href", "data-lazy-srcset",
    "data-srcset", "srcset", "data", "data-original-src", "data-actual",
    "data-lazy-img", "data-image-url", "data-pin", "data-src-lazy",
    "data-cover", "data-thumb", "data-poster", "data-bg",
)

# 属于 srcset / data-srcset 的属性，需要按逗号拆分候选 URL
_SRCSET_ATTRS = {"srcset", "data-srcset", "data-lazy-srcset"}


def _parse_srcset(text: str) -> list[str]:
    """拆分 srcset：逗号分隔，每项取首个 token（去掉 1x/2x/400w 等描述符）。"""
    if not text:
        return []
    urls: list[str] = []
    for part in text.split(","):
        tokens = part.strip().split()
        if tokens:
            urls.append(tokens[0])
    return urls


def _norm(url: str) -> str:
    if not url:
        return ""
    url, _ = urldefrag(url)
    return url.strip()


def same_domain(a: str, b: str) -> bool:
    return urlparse(a).netloc.lower() == urlparse(b).netloc.lower()


def guess_type(url: str) -> str | None:
    ext = os.path.splitext(urlparse(url).path.lower())[1].lstrip(".")
    if ext in config.IMAGE_EXT:
        return "image"
    if ext in config.VIDEO_EXT:
        return "video"
    return None


def _is_blocked(url: str) -> bool:
    """命中广告 / 统计 / 追踪外链域名或路径关键词则跳过，避免死链与被墙域名计入失败。"""
    p = urlparse(url)
    host = p.netloc.lower()
    for blocked in config.BLOCKED_HOSTS:
        if host == blocked or host.endswith("." + blocked):
            return True
    path = p.path.lower()
    if any(keyword in path for keyword in config.BLOCKED_PATH_KEYWORDS):
        return True
    return False


def _add_media(found: dict[str, str], base_url: str, raw: str | None) -> None:
    if not raw:
        return
    url = _norm(urljoin(base_url, raw))
    if not url.startswith("http"):
        return
    if _is_blocked(url):
        return
    mtype = guess_type(url)
    if mtype:
        found[url] = mtype


def _add_text_urls(found: dict[str, str], base_url: str, text: str) -> None:
    """从脚本 / 样式 / 纯文本中正则提取媒体链接。"""
    if not text:
        return
    for match in _MEDIA_RE.findall(text):
        _add_media(found, base_url, match)
    for match in _URL_IN_CSS.findall(text):
        _add_media(found, base_url, match)


def extract_media(soup: BeautifulSoup, base_url: str) -> dict[str, str]:
    found: dict[str, str] = {}

    # 图片标签：覆盖多种懒加载属性与 srcset
    for img in soup.find_all("img"):
        for attr in _LAZY_ATTRS:
            val = img.get(attr)
            if attr in _SRCSET_ATTRS:
                for u in _parse_srcset(val):
                    _add_media(found, base_url, u)
            else:
                _add_media(found, base_url, val)

    # <picture> 内的 <source srcset>
    for source in soup.find_all("source"):
        for attr in ("src", "data-src", "data-srcset"):
            _add_media(found, base_url, source.get(attr))
        for u in _parse_srcset(source.get("srcset")):
            _add_media(found, base_url, u)

    # meta 开放图谱
    for meta in soup.find_all("meta"):
        prop = (meta.get("property") or meta.get("name") or "").lower()
        if prop in ("og:image", "og:image:url", "twitter:image",
                    "og:video", "og:video:url", "og:video:secure_url"):
            _add_media(found, base_url, meta.get("content"))

    # video / audio / source 与封面
    for tag in soup.find_all(["video", "audio", "source"]):
        _add_media(found, base_url, tag.get("src"))
        if tag.get("poster"):
            _add_media(found, base_url, tag.get("poster"))

    # embed / object / iframe 内嵌资源
    for tag in soup.find_all(["embed", "object", "iframe"]):
        _add_media(found, base_url, tag.get("src"))
        _add_media(found, base_url, tag.get("data"))
        _add_media(found, base_url, tag.get("href"))

    # a / area 直链
    for a in soup.find_all(["a", "area"]):
        _add_media(found, base_url, a.get("href"))

    # link 预加载 / 图标 / 图片资源
    for link in soup.find_all("link"):
        _add_media(found, base_url, link.get("href"))

    # 内联 style 里的 background-image
    for tag in soup.find_all(style=True):
        _add_text_urls(found, base_url, tag.get("style"))

    # <script> 文本中藏的媒体链接
    for script in soup.find_all("script"):
        _add_text_urls(found, base_url, script.string or script.get_text())

    # <style> 文本中的背景图
    for style in soup.find_all("style"):
        _add_text_urls(found, base_url, style.string or style.get_text())

    return found


def _id_attribute_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    """从元素的 albumId/modelId/data-id 等属性中提取数字 ID，按常见模板拼详情链接。

    覆盖部分站点用 onclick + 自定义属性、由 JS 拼接详情 URL、静态 HTML 无 <a> 的情况。
    """
    links: list[str] = []
    # 属性名关键词 -> 候选相对路径模板（{id} 为数字占位）
    templates = {
        "album": ["/albums/album-{id}.html", "/album-{id}.html"],
        "model": ["/models/model-{id}.html", "/model-{id}.html"],
        "video": ["/videos/video-{id}.html", "/video-{id}.html"],
        "post": ["/post-{id}.html", "/article/{id}.html"],
    }
    for tag in soup.find_all(True):
        for attr, val in tag.attrs.items():
            if not isinstance(val, str) or not val.isdigit():
                continue
            key = attr.lower()
            for prefix, tmpls in templates.items():
                if prefix in key:
                    for tmpl in tmpls:
                        url = _norm(urljoin(base_url, tmpl.format(id=val)))
                        if url.startswith("http"):
                            links.append(url)
                    break
    return links


_JS_LINK_RE = re.compile(r'(?:https?:)?//[^\s"'<>\\)(]+|/[\w./?=&%#-]+')


def _js_handler_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    """从 onclick/onload/onerror 等事件脚本属性中提取页面跳转链接。"""
    links: list[str] = []
    for tag in soup.find_all(True):
        for attr in ("onclick", "onload", "onerror"):
            val = tag.get(attr)
            if not isinstance(val, str):
                continue
            for match in _JS_LINK_RE.findall(val):
                url = _norm(urljoin(base_url, match))
                if url.startswith("http"):
                    links.append(url)
    return links


def extract_links(soup: BeautifulSoup, base_url: str) -> list[str]:
    links: list[str] = []
    for tag in soup.find_all(["a", "area", "iframe"]):
        href = tag.get("href") or tag.get("src")
        if href:
            url = _norm(urljoin(base_url, href))
            if url.startswith("http"):
                links.append(url)
    # onclick / 属性中拼出的详情链接
    links.extend(_id_attribute_links(soup, base_url))
    links.extend(_js_handler_links(soup, base_url))
    return links


def page_title(soup: BeautifulSoup) -> str:
    """提取页面标题，优先 <title>，其次 og:title。"""
    if soup.title and soup.title.string:
        t = soup.title.string.strip()
        if t:
            return t
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        return og["content"].strip()
    return ""


class ScrapeResult:
    def __init__(self) -> None:
        self.pages: list[str] = []
        # url -> {"type": "image"|"video", "title": 所属页面标题}
        self.media: dict[str, dict] = {}
        self.errors: list[str] = []


def crawl(start_url: str, max_depth: int, max_pages: int,
          on_log=None) -> ScrapeResult:
    """BFS 递归抓取同域页面，收集页面内出现的图片/视频直链及其页面标题。"""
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

            # 修复部分站点编码识别不准导致的乱码 / 链接丢失
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding or resp.encoding

            soup = BeautifulSoup(resp.text, "html.parser")
            result.pages.append(url)
            title = page_title(soup)
            found = extract_media(soup, url)
            for media_url, mtype in found.items():
                if media_url not in result.media:
                    result.media[media_url] = {"type": mtype, "title": title}

            if depth < max_depth:
                for link in extract_links(soup, url):
                    if same_domain(link, start_url) and link not in visited:
                        queue.append((link, depth + 1))

            if on_log:
                on_log(f"已抓取页面 {len(visited)} 个，发现媒体 {len(result.media)} 个")
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"{type(exc).__name__}: {url}")

    return result
