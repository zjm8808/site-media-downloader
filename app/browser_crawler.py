from __future__ import annotations

import glob
import os

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from . import config, scraper


def _chromium_executable() -> str | None:
    """定位便携目录里的完整 Chromium chrome.exe。

    便携包通过 PLAYWRIGHT_BROWSERS_PATH 指向包内 browsers 目录，
    该目录只带完整 chromium（不含 headless_shell），需要显式指定 executable_path；
    定位不到时返回 None，交给 Playwright 使用其默认浏览器（Docker 镜像内齐全）。
    """
    base = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if not base:
        return None
    for d in sorted(glob.glob(os.path.join(base, "chromium-*"))):
        exe = os.path.join(d, "chrome-win", "chrome.exe")
        if os.path.isfile(exe):
            return exe
    return None


def crawl_browser(start_url: str, max_depth: int, max_pages: int,
                  on_log=None, on_progress=None, on_media=None,
                  should_stop=None) -> scraper.ScrapeResult:
    """用无头浏览器逐页渲染后抓取媒体链接与同域页面链接。

    相比 requests，能拿到 JS 渲染后 DOM 里出现的资源。
    on_progress(discovered: int) 每页解析后回调当前已发现媒体总数。
    on_media(new_media: dict[str, str], title: str) 每页新媒体即时回调，用于边抓边下。
    should_stop() 返回 True 时尽快中止抓取。
    """
    result = scraper.ScrapeResult()
    visited: set[str] = set()
    queue: list[tuple[str, int]] = [(start_url, 0)]

    def _stopped() -> bool:
        return bool(should_stop and should_stop())

    with sync_playwright() as p:
        launch_kwargs = dict(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        chrome_exe = _chromium_executable()
        if chrome_exe:
            launch_kwargs["executable_path"] = chrome_exe
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(user_agent=config.USER_AGENT)
        page = context.new_page()

        try:
            while queue and len(visited) < max_pages and not _stopped():
                url, depth = queue.pop(0)
                if url in visited:
                    continue
                if _stopped():
                    break
                visited.add(url)

                try:
                    # 不等 networkidle：部分站点有持续异步请求会一直达不到空闲；
                    # DOM 解析完成即继续，再留短暂时间让懒加载 / JS 渲染。
                    try:
                        page.goto(url, wait_until="domcontentloaded",
                                  timeout=config.REQUEST_TIMEOUT * 1000)
                        page.wait_for_timeout(1500)
                        # 分段滚动到底，触发滚动懒加载的图片/视频
                        last_height = page.evaluate("document.body.scrollHeight")
                        for _ in range(3):
                            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                            page.wait_for_timeout(400)
                            new_height = page.evaluate("document.body.scrollHeight")
                            if new_height == last_height:
                                break
                            last_height = new_height
                    except Exception:
                        # 即使导航超时，也尝试取当前已渲染内容继续解析
                        pass
                    html = page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    result.pages.append(url)
                    title = scraper.page_title(soup)
                    found = scraper.extract_media(soup, url)
                    new_media: dict[str, str] = {}
                    for media_url, mtype in found.items():
                        if media_url not in result.media:
                            result.media[media_url] = {"type": mtype, "title": title}
                            new_media[media_url] = mtype
                    if on_media and new_media:
                        on_media(new_media, title, url)

                    if depth < max_depth:
                        for link in scraper.extract_links(soup, url):
                            if scraper.same_domain(link, start_url) and link not in visited:
                                queue.append((link, depth + 1))

                    if on_log:
                        on_log(f"已抓取页面 {len(visited)} 个，发现媒体 {len(result.media)} 个")
                    if on_progress:
                        on_progress(len(result.media))
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{type(exc).__name__}: {url}")
        finally:
            context.close()
            browser.close()

    return result
