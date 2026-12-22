"""关键词网址采集模块。

可插拔检索源：头条（默认，纯请求）、百度 / 360（无头浏览器穿透反爬）、
百度 / 360 移动端（纯请求，易被风控）、必应网页解析（英文/备选）。

解析统一用 BeautifulSoup（与项目其余模块一致，不引入 lxml）；浏览器源复用
镜像内置的 Playwright Chromium，每次调用在当前线程内独立启动并关闭隔离会话。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import config

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

_TIMEOUT = 12

# 百度站内图片 / 视频 / 笔记等特殊跳转页，不纳入外部文章链接
_BAIDU_INTERNAL = re.compile(
    r"(image\.baidu\.com|baidu\.com/sf/|baidu\.com/s\?[^\"']*pd=)"
)


def _soup(html_text: str) -> BeautifulSoup:
    return BeautifulSoup(html_text, "html.parser")


# --------------------------------------------------------------------------- #
# 结果页解析（纯 HTML，不依赖网络）
# --------------------------------------------------------------------------- #

def _parse_toutiao(html_text: str, source: str = "toutiao") -> list[dict[str, Any]]:
    """头条搜索结果：跳转链 /search/jump?aid=...&url= 内含真实地址；按 url 去重。"""
    soup = _soup(html_text)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for a in soup.select("a[href*='/search/jump?aid=']"):
        href = (a.get("href") or "").strip()
        cls = " ".join(a.get("class") or [])
        # 作者/日期来源锚点不作为结果标题
        if "l-source" in cls:
            continue
        qs = parse_qs(urlparse(href).query)
        target = qs.get("url", [None])[0]
        if not target:
            target = urljoin("https://so.toutiao.com", href)

        title = a.get_text(" ", strip=True)
        if not title or target in seen:
            continue
        seen.add(target)

        card = a.find_parent("div")
        desc = ""
        if card:
            src = card.select_one(".l-source")
            if src:
                desc = src.get_text(" ", strip=True)

        results.append({"title": title, "url": target,
                        "description": desc, "source": source})
    return results


def _parse_baidu(html_text: str, source: str = "baidu") -> list[dict[str, Any]]:
    """百度结果：h3 a；卡片 mu 属性（或 data-tools JSON mu）为真实外链。"""
    soup = _soup(html_text)
    results: list[dict[str, Any]] = []
    for h3 in soup.select("h3 a"):
        title = h3.get_text(strip=True)
        href = (h3.get("href") or "").strip()
        if not title or not href:
            continue
        if href.startswith("/"):
            href = urljoin("https://www.baidu.com", href)

        container = h3.find_parent(
            lambda tag: tag.name == "div" and (
                "result" in (tag.get("class") or [])
                or "c-container" in (tag.get("class") or [])
            )
        )
        desc = ""
        mu = ""
        if container:
            desc = " ".join(
                el.get_text(" ", strip=True)
                for el in container.select(
                    ".c-abstract, .content-right, .general, .res-desc"
                )
            ).strip()
            mu = (container.get("mu") or "").strip()
            if not mu:
                dt = container.get("data-tools") or ""
                if dt:
                    try:
                        mu = (json.loads(dt) or {}).get("mu", "")
                    except Exception:  # noqa: BLE001
                        mu = ""

        # 广告/热点卡片：无 mu 且走 baidu.php 跳转，跳过
        if not mu and "/baidu.php?url=" in href:
            continue
        real_url = mu or href
        if _BAIDU_INTERNAL.search(real_url):
            continue

        results.append({"title": title, "url": real_url,
                        "description": desc, "source": source})
    return results


def _parse_360(html_text: str, source: str = "360") -> list[dict[str, Any]]:
    """360 移动结果：.res-list 块，jump?u= 解码为真实外链。"""
    soup = _soup(html_text)
    exclude = (
        "recommend", "rel-rec", "related", "guide-rel", "feedback", "out-rel",
        "waterflow", "rel-search", "mso-rec", "mso-guide", "rec-nlp",
    )
    results: list[dict[str, Any]] = []
    for block in soup.select("div.res-list, li.res-list"):
        cls = " ".join(block.get("class") or [])
        if any(mark in cls for mark in exclude):
            continue

        anchors = block.select('a[href*="/jump?u="]') or block.select("a[href]")
        if not anchors:
            continue
        a = anchors[0]
        href = (a.get("href") or "").strip()
        title = a.get_text(strip=True)
        if not title or not href:
            continue

        qs = parse_qs(urlparse(href).query)
        if qs.get("u"):
            real_url = qs["u"][0]
        elif href.startswith("http"):
            real_url = href
        else:
            real_url = urljoin("https://m.so.com", href)

        desc = " ".join(
            el.get_text(" ", strip=True)
            for el in block.select(".summary, p.summary, p.g-ellipsis2")
        ).strip()

        results.append({"title": title, "url": real_url,
                        "description": desc, "source": source})
    return results


def _parse_bing_web(html_text: str, source: str = "bing-web") -> list[dict[str, Any]]:
    """必应网页解析：li.b_algo，h2 a 标题链接，p 摘要。"""
    soup = _soup(html_text)
    results: list[dict[str, Any]] = []
    for item in soup.select("li.b_algo"):
        head = item.select_one("h2 a")
        if not head:
            continue
        title = head.get_text(strip=True)
        url = (head.get("href") or "").strip()
        desc_el = item.select_one("p")
        desc = desc_el.get_text(" ", strip=True) if desc_el else ""
        if not url:
            continue
        results.append({"title": title, "url": url,
                        "description": desc, "source": source})
    return results


# --------------------------------------------------------------------------- #
# 纯请求检索源
# --------------------------------------------------------------------------- #

def _session() -> requests.Session:
    sess = requests.Session()
    sess.headers.update({
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    return sess


def _search_toutiao(keyword: str, max_results: int) -> list[dict[str, Any]]:
    resp = _session().get(
        "https://so.toutiao.com/search/",
        params={"keyword": keyword},
        headers={"User-Agent": config.USER_AGENT},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return _parse_toutiao(resp.text, "toutiao")[:max_results]


def _search_baidu(keyword: str, max_results: int) -> list[dict[str, Any]]:
    sess = _session()
    headers = {
        "User-Agent": config.USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": "https://www.baidu.com/",
    }
    # 预热：先访问首页写 Cookie，再进搜索页，降低被风控概率
    sess.get("https://www.baidu.com/", headers=headers, timeout=_TIMEOUT)
    resp = sess.get(
        "https://www.baidu.com/s",
        params={"wd": keyword, "rn": max_results},
        headers=headers,
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return _parse_baidu(resp.text, "baidu")[:max_results]


def _search_360(keyword: str, max_results: int) -> list[dict[str, Any]]:
    resp = _session().get(
        "https://m.so.com/s",
        params={"q": keyword},
        headers={"User-Agent": MOBILE_UA, "Referer": "https://m.so.com/"},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return _parse_360(resp.text, "360")[:max_results]


def _search_bing_web(keyword: str, max_results: int) -> list[dict[str, Any]]:
    resp = _session().get(
        "https://www.bing.com/search",
        params={"q": keyword, "count": max_results, "setlang": "zh-CN"},
        headers={"User-Agent": config.USER_AGENT},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return _parse_bing_web(resp.text, "bing-web")[:max_results]


# --------------------------------------------------------------------------- #
# 无头浏览器检索源（复用镜像内置 Chromium）
# --------------------------------------------------------------------------- #

def _pw_fetch_html(url: str, ua: str, wait_selector: str) -> str:
    """启动隔离 Chromium 访问页面，返回渲染完成后的 HTML。"""
    from playwright.sync_api import sync_playwright

    proxy_url = (
        os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
        or os.environ.get("ALL_PROXY") or ""
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context_kwargs: dict[str, Any] = {"user_agent": ua, "locale": "zh-CN",
                                           "viewport": {"width": 1366, "height": 900}}
        if proxy_url:
            context_kwargs["proxy"] = {"server": proxy_url}
        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=20000)
        try:
            page.wait_for_selector(wait_selector, timeout=6000)
        except Exception:  # noqa: BLE001
            pass
        html_text = page.content()
        context.close()
        browser.close()
    return html_text


def _search_pw_baidu(keyword: str, max_results: int) -> list[dict[str, Any]]:
    query = urlencode({"wd": keyword, "rn": max_results})
    url = f"https://www.baidu.com/s?{query}"
    html_text = _pw_fetch_html(url, config.USER_AGENT, "h3 a")
    return _parse_baidu(html_text, "pw-baidu")[:max_results]


def _search_pw_360(keyword: str, max_results: int) -> list[dict[str, Any]]:
    query = urlencode({"q": keyword})
    url = f"https://m.so.com/s?{query}"
    html_text = _pw_fetch_html(url, MOBILE_UA, ".res-list")
    return _parse_360(html_text, "pw-360")[:max_results]


# --------------------------------------------------------------------------- #
# 注册表与对外入口
# --------------------------------------------------------------------------- #

PROVIDERS: dict[str, Any] = {
    "toutiao": _search_toutiao,
    "pw-baidu": _search_pw_baidu,
    "pw-360": _search_pw_360,
    "baidu": _search_baidu,
    "360": _search_360,
    "bing-web": _search_bing_web,
}

# 前端展示名
PROVIDER_LABELS: dict[str, str] = {
    "toutiao": "头条搜索（默认，中文可用）",
    "pw-baidu": "百度（无头浏览器，穿透验证码，较慢）",
    "pw-360": "360 搜索（浏览器；本机 IP 易被验证页拦截）",
    "baidu": "百度（纯请求预热，易被验证码拦截）",
    "360": "360 移动端（纯请求；易被验证页拦截）",
    "bing-web": "必应网页解析（英文/备选，免密钥）",
}


def _normalize_url(url: str) -> str:
    """去掉跟踪参数与末尾斜杠，便于去重。"""
    if not url:
        return ""
    url = re.sub(r"#.*$", "", url)
    url = re.sub(r"[?&](utm_[^&]+|spm=[^&]+|from=[^&]+)", "", url)
    return url.rstrip("/")


def collect(keyword: str, max_results: int = 20,
            provider: str = "toutiao") -> dict[str, Any]:
    """检索单个关键词，返回去重后的结果。"""
    provider_fn = PROVIDERS.get(provider, _search_toutiao)
    try:
        raw = provider_fn(keyword, max_results)
    except Exception as exc:  # 单源异常不中断整批
        return {"keyword": keyword, "ok": False, "error": f"{type(exc).__name__}: {exc}",
                "results": []}

    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for item in raw:
        norm = _normalize_url(item.get("url", ""))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        item["normalized_url"] = norm
        deduped.append(item)
    return {"keyword": keyword, "ok": True, "error": "", "results": deduped}
