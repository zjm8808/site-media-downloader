from __future__ import annotations

import os
import re
from urllib.parse import urljoin, urlparse, urldefrag, parse_qs

import requests
from bs4 import BeautifulSoup

from . import config

# 脚本 / 样式文本里出现的媒体链接（绝对、协议相对、相对路径均可）
_MEDIA_RE = re.compile(
    r'(?:https?:)?//[^\s"\'<>\\)(]+|'
    r'[\w./-]+\.(?:jpe?g|png|gif|webp|bmp|svg|avif|ico|jfif|mp4|webm|mov|mkv|avi|m4v|ts|flv|wmv|mpeg|mpg)',
    re.I,
)
_URL_IN_CSS = re.compile(r'url\(\s*["\']?([^"\')]+)["\']?\s*\)')

# 原图 / 真实图属性：懒加载站点里这些属性存放真实大图，src 往往只是占位灰图
_ORIGIN_ATTRS = (
    "data-src", "data-original", "data-lazy", "data-lazy-src",
    "data-echo", "data-url", "data-image", "data-href",
    "data-original-src", "data-actual", "data-lazy-img",
    "data-image-url", "data-pin", "data-src-lazy",
    "data-cover", "data-poster", "data-bg",
)

# 属于 srcset / data-srcset 的属性，只取其中宽度最大的候选
_SRCSET_ATTRS = ("srcset", "data-srcset", "data-lazy-srcset")


def _parse_srcset_best(text: str) -> str | None:
    """从 srcset 中挑选宽度（400w 描述符）最大的候选 URL；无宽度描述符时取首项。"""
    if not text:
        return None
    best_url: str | None = None
    best_w = -1
    for part in text.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        u = tokens[0]
        w = 0
        for desc in tokens[1:]:
            m = re.fullmatch(r"(\d+)w", desc)
            if m:
                w = int(m.group(1))
                break
        if w > best_w:
            best_url, best_w = u, w
    return best_url


def _norm(url: str) -> str:
    if not url:
        return ""
    url, _ = urldefrag(url)
    return url.strip()


# 新浪图床尺寸段：small/bmiddle/mw690/mw1024/mw2000 均为压缩档，large 为原图档
_SINA_SIZE_SEG = re.compile(r"^(https?://[^/]+/)(?:small|bmiddle|mw690|mw1024|mw2000)/")


def _upgrade_to_original(url: str) -> str:
    """已知图床：把缩略 / 中等尺寸段升级为原图段。目前覆盖新浪 sinaimg。"""
    if "sinaimg.cn" in urlparse(url).netloc:
        return _SINA_SIZE_SEG.sub(r"\1large/", url)
    return url


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().split(":")[0]


def _registered(host: str) -> str:
    """取注册主域（最后两段），用于把 www/img/list 等兄弟子域归为同域。"""
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def same_domain(a: str, b: str) -> bool:
    """同主域即放行：允许 www / img / list 等子域之间互相递归，避免漏掉子域页面。"""
    ha, hb = _host(a), _host(b)
    if not ha or not hb:
        return False
    if ha == hb:
        return True
    return _registered(ha) == _registered(hb)


# 已知视频 CDN 主机（无扩展名直链时兜底判为视频）
_VIDEO_HOST_KEYS = (
    "snssdk.com", "douyinvod.com", "kuaishou.com", "gifshow.com",
    "xhscdn.com", "bilivideo.com", "googlevideo.com", "tiktokv.com", "tiktokcdn.com",
)
# 已知图片 CDN 主机（直链常无路径扩展名，格式在查询参数或路径段里，兜底判为图片）
_IMAGE_HOST_KEYS = (
    "qpic.cn",  # 微信 mmbiz / mmecoa / mpcdn 等图床
)
# 视频播放接口路径关键词（playwm=水印播放、play=播放、aweme=抖音作品等）
_VIDEO_PATH_KEYS = (
    "/playwm", "/play/", "/aweme/", "/video/", "/media/", "/dv/", "/media/video",
)


def _query_format(url: str) -> str:
    """从查询参数 wx_fmt / fmt / format 取媒体格式后缀（小写），无则返回空串。"""
    q = parse_qs(urlparse(url).query)
    for key in ("wx_fmt", "fmt", "format"):
        val = (q.get(key) or [""])[0].lower().lstrip(".")
        if val:
            return val
    return ""


def guess_type(url: str) -> str | None:
    ext = os.path.splitext(urlparse(url).path.lower())[1].lstrip(".")
    if ext in config.IMAGE_EXT:
        return "image"
    if ext in config.VIDEO_EXT:
        return "video"
    # 查询参数携带格式（微信 wx_fmt=jpg 等），路径无扩展名时据此判断
    fmt = _query_format(url)
    if fmt in config.IMAGE_EXT:
        return "image"
    if fmt in config.VIDEO_EXT:
        return "video"
    # 无扩展名的视频播放接口 / 已知视频 CDN：按路径关键词兜底判为视频
    parsed = urlparse(url)
    path = parsed.path.lower()
    if any(k in path for k in _VIDEO_PATH_KEYS):
        return "video"
    host = parsed.netloc.lower()
    if any(host == h or host.endswith("." + h) for h in _VIDEO_HOST_KEYS):
        return "video"
    # 已知图片 CDN 兜底：直链无扩展名也按图片处理
    if any(host == h or host.endswith("." + h) for h in _IMAGE_HOST_KEYS):
        return "image"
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


def _is_orphan_root(url: str) -> bool:
    """裸主机根路径碎片：无路径、无查询参数（脚本误提取的域名，非真实媒体直链）。"""
    parsed = urlparse(url)
    return parsed.path in ("", "/") and not parsed.query


def _add_media(found: dict[str, str], base_url: str, raw: str | None) -> None:
    if not raw:
        return
    raw = _upgrade_to_original(raw)
    url = _norm(urljoin(base_url, raw))
    if not url.startswith("http"):
        return
    if _is_orphan_root(url):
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

    # 图片标签：优先原图属性；懒加载站点 src 常是占位灰图，有原图属性时不再采用 src
    for img in soup.find_all("img"):
        origin_attr_hit = False
        for attr in _ORIGIN_ATTRS:
            if img.get(attr):
                _add_media(found, base_url, img.get(attr))
                origin_attr_hit = True
        # srcset 各尺寸候选只保留宽度最大那张
        for attr in _SRCSET_ATTRS:
            best = _parse_srcset_best(img.get(attr))
            if best:
                _add_media(found, base_url, best)
        if not origin_attr_hit:
            # 无原图属性：回退 src（srcset 是其高清候选，不影响 src 保留）
            _add_media(found, base_url, img.get("src"))

    # <picture> 内的 <source srcset>
    for source in soup.find_all("source"):
        _add_media(found, base_url, source.get("src"))
        _add_media(found, base_url, source.get("data-src"))
        best = _parse_srcset_best(source.get("srcset"))
        if best:
            _add_media(found, base_url, best)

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


_JS_LINK_RE = re.compile(r'(?:https?:)?//[^\s"\'<>\\)(]+|/[\w./?=&%#-]+')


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
        # 起始主页（首页）标题：用于把同一博主/主页的全部资源归档到同一目录
        self.home_title: str = ""


def crawl(start_url: str, max_depth: int, max_pages: int,
          on_log=None) -> ScrapeResult:
    """BFS 递归抓取同域页面，收集页面内出现的图片/视频直链及其页面标题。"""
    result = ScrapeResult()
    visited: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]
    session = requests.Session()
    headers = config.page_headers()

    while queue:
        if max_pages > 0 and len(visited) >= max_pages:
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
