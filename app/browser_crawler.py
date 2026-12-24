from __future__ import annotations

import glob
import os

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from . import config, scraper, site_state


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
                  should_stop=None, state_dir: str | None = None,
                  proxy: str = "", cookies: list[dict] | None = None) -> scraper.ScrapeResult:
    """用无头浏览器逐页渲染后抓取媒体链接与同域页面链接。

    相比 requests，能拿到 JS 渲染后 DOM 里出现的资源。
    on_progress(discovered: int) 每页解析后回调当前已发现媒体总数。
    on_media(new_media: dict[str, str], title: str) 每页新媒体即时回调，用于边抓边下。
    should_stop() 返回 True 时尽快中止抓取。
    state_dir 非空时，已访问页面与待抓队列落盘到该目录，崩溃/重启后可断点续抓。
    """
    result = scraper.ScrapeResult()
    # 断点续抓：优先恢复磁盘上的已访问页面与待抓队列；无记录时从起始页新建
    if state_dir:
        visited, restored_queue = site_state.load_state(state_dir)
        if not restored_queue and visited:
            # 待抓队列已空、但已访问记录非空：说明上一次整站已遍历完成（队列耗尽后被清空）。
            # 本次是新发起的任务，应重新从起始页 BFS，以便发现新增页面/新内容；
            # 媒体是否重复下载由下载层清单+文件存在性判重跳过，不会重复落盘。
            # 只有待抓队列仍非空（上次中途中断）时才恢复续抓，接着未访问的页面继续。
            visited = set()
            restored_queue = []
        queue: list[tuple[str, int]] = [(u, d) for u, d in restored_queue]
        if not queue and not visited:
            queue = [(start_url, 0)]
    else:
        visited = set()
        queue = [(start_url, 0)]

    # 每处理 N 页把遍历状态落盘一次，崩溃后最多丢失最近 N 页进度
    STATE_FLUSH = 10
    flushed = 0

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
        context_kwargs: dict = {"user_agent": config.USER_AGENT}
        # 出站代理：任务传入的代理优先；未填则回退 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY 环境变量
        proxy_url = proxy or (os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY")
                              or os.environ.get("ALL_PROXY") or "")
        if proxy_url:
            context_kwargs["proxy"] = {"server": proxy_url}
        context = browser.new_context(**context_kwargs)
        # 注入站点登录 Cookie（拼多多 / 抖音等需登录态才能渲染出视频直链）
        if cookies:
            try:
                context.add_cookies(cookies)
            except Exception:  # noqa: BLE001
                pass
        page = context.new_page()

        try:
            while queue and (max_pages <= 0 or len(visited) < max_pages) and not _stopped():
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
                        # 分段滚动到底，触发懒加载 / 无限滚动；高度连续两轮不再增长即视为加载完成
                        last_height = page.evaluate("document.body.scrollHeight")
                        stable_rounds = 0
                        for _ in range(config.MAX_SCROLL_ROUNDS):
                            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                            page.wait_for_timeout(config.SCROLL_WAIT_MS)
                            new_height = page.evaluate("document.body.scrollHeight")
                            if new_height == last_height:
                                stable_rounds += 1
                                if stable_rounds >= config.SCROLL_STABLE_ROUNDS:
                                    break
                            else:
                                stable_rounds = 0
                            last_height = new_height
                        # 滚回顶部，让首屏 / 懒加载图片进入可视区
                        page.evaluate("window.scrollTo(0, 0)")
                        page.wait_for_timeout(200)
                    except Exception:
                        # 即使导航超时，也尝试取当前已渲染内容继续解析
                        pass
                    html = page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    result.pages.append(url)
                    title = scraper.page_title(soup)
                    # 起始主页（首页）标题作为归档目录名的依据
                    if depth == 0 and not result.home_title and title:
                        result.home_title = title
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

                    if state_dir:
                        flushed += 1
                        if flushed >= STATE_FLUSH:
                            site_state.save_state(state_dir, visited, queue)
                            flushed = 0
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{type(exc).__name__}: {url}")
        finally:
            context.close()
            browser.close()

    # 队列耗尽视为整站遍历完成，清空待抓队列；visited 保留。
    # 手动停止 / 到页数上限 / 异常退出时队列与 visited 都保留，供下次断点续抓。
    if state_dir:
        if not queue:
            site_state.clear_queue(state_dir)
        else:
            site_state.save_state(state_dir, visited, queue)

    return result
