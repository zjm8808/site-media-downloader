from __future__ import annotations

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from . import config, scraper


def crawl_browser(start_url: str, max_depth: int, max_pages: int,
                  on_log=None) -> scraper.ScrapeResult:
    """用无头浏览器逐页渲染后抓取媒体链接与同域页面链接。

    相比 requests，能拿到 JS 渲染后 DOM 里出现的资源。
    """
    result = scraper.ScrapeResult()
    visited: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(user_agent=config.USER_AGENT)
        page = context.new_page()

        try:
            while queue and len(visited) < max_pages:
                url, depth = queue.pop(0)
                if url in visited:
                    continue
                visited.add(url)

                try:
                    page.goto(url, wait_until="networkidle", timeout=config.REQUEST_TIMEOUT * 1000)
                    html = page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    result.pages.append(url)
                    title = scraper.page_title(soup)
                    found = scraper.extract_media(soup, url)
                    for media_url, mtype in found.items():
                        if media_url not in result.media:
                            result.media[media_url] = {"type": mtype, "title": title}

                    if depth < max_depth:
                        for link in scraper.extract_links(soup, url):
                            if scraper.same_domain(link, start_url) and link not in visited:
                                queue.append((link, depth + 1))

                    if on_log:
                        on_log(f"已抓取页面 {len(visited)} 个，发现媒体 {len(result.media)} 个")
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{type(exc).__name__}: {url}")
        finally:
            context.close()
            browser.close()

    return result
