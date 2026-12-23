import os

APP_VERSION = "1.10.3"
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "/data/downloads")

DEFAULT_MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "3"))
DEFAULT_MAX_PAGES = int(os.environ.get("MAX_PAGES", "200"))
DEFAULT_CONCURRENCY = int(os.environ.get("CONCURRENCY", "8"))
REQUEST_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "15"))

# 下载清单批量落盘：单域累积 N 条立即刷盘一次；后台线程每 interval 秒刷一次脏数据
REGISTRY_FLUSH_THRESHOLD = int(os.environ.get("REGISTRY_FLUSH_THRESHOLD", "50"))
REGISTRY_FLUSH_INTERVAL = int(os.environ.get("REGISTRY_FLUSH_INTERVAL", "10"))

# 浏览器滚动到底：最大轮数、每轮等待毫秒、高度连续稳定的轮数（达到即停止滚动）
MAX_SCROLL_ROUNDS = int(os.environ.get("MAX_SCROLL_ROUNDS", "12"))
SCROLL_WAIT_MS = int(os.environ.get("SCROLL_WAIT_MS", "500"))
SCROLL_STABLE_ROUNDS = int(os.environ.get("SCROLL_STABLE_ROUNDS", "2"))

# yt-dlp 子进程通道：单作品下载超时（秒）
YDLP_TIMEOUT = int(os.environ.get("YDLP_TIMEOUT", "300"))

# RSS 订阅：轮询间隔（分钟）与单订阅保留的已处理条目上限
FEED_POLL_INTERVAL_MIN = int(os.environ.get("FEED_POLL_INTERVAL_MIN", "30"))
FEED_SEEN_KEEP = int(os.environ.get("FEED_SEEN_KEEP", "500"))

# 下载失败重试：连接重置 / 超时 / 5xx / 429 时限流重试次数与退避基数（秒）
RETRY_TIMES = int(os.environ.get("RETRY_TIMES", "2"))
RETRY_BACKOFF = float(os.environ.get("RETRY_BACKOFF", "0.6"))

# 明显的广告 / 统计 / 追踪外链域名（命中即不纳入下载），避免死链与被墙域名计入失败
BLOCKED_HOSTS = {
    "google-analytics.com", "www.google-analytics.com", "googletagmanager.com",
    "doubleclick.net", "adservice.google.com", "adservice.google", "cnzz.com",
    "hm.baidu.com", "alimama.com", "tanx.com", "adsafeprotected.com",
    "imasdk.googleapis.com", "sda1.dev", "8de2g67d.com", "px.ads",
    "stats.wp.com", "pixel.wp.com", "connect.facebook.net",
    # 微信公众号界面 UI 资源域（SVG 图标 / 脚本），正文配图均在 qpic.cn
    "res.wx.qq.com",
    # 微信文章页域：提取到的媒体链接均为编辑器表情 / 分享卡片素材，正文配图在 qpic.cn
    "mp.weixin.qq.com",
}

# 路径关键词命中视为广告位资源
BLOCKED_PATH_KEYWORDS = (
    "/ads/", "/ad/", "/banner", "/advert", "taojianghu_pic_upload",
    "/track", "/statistics", "/analytics", "guanggao",
    "newemoji",  # 微信编辑器表情包资源
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 浏览器客户端提示头（Ch-Ua 系列 + 语言）。部分图床前置 WAF（如阿里昆仑）
# 仅带 UA 或缺这些头会按 ua-forbidden 直接返回 403，需补齐真实浏览器指纹。
BROWSER_HINTS = {
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Ch-Ua": "\"Not_A Brand\";v=8, \"Chromium\";v=120, \"Google Chrome\";v=120",
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": "\"Windows\"",
}


def media_headers(referer: str | None) -> dict:
    """媒体（图片/视频）下载请求头，按真实浏览器跨图床访问构造。"""
    headers = {"User-Agent": USER_AGENT, **BROWSER_HINTS}
    headers["Accept"] = "image/avif,image/webp,image/*,*/*;q=0.8"
    headers["Sec-Fetch-Dest"] = "image"
    headers["Sec-Fetch-Mode"] = "no-cors"
    headers["Sec-Fetch-Site"] = "cross-site"
    if referer:
        headers["Referer"] = referer
    return headers


def page_headers() -> dict:
    """网页抓取请求头，按浏览器导航访问构造。"""
    headers = {"User-Agent": USER_AGENT, **BROWSER_HINTS}
    headers["Accept"] = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                         "image/avif,image/webp,*/*;q=0.8")
    headers["Sec-Fetch-Dest"] = "document"
    headers["Sec-Fetch-Mode"] = "navigate"
    headers["Sec-Fetch-Site"] = "none"
    headers["Sec-Fetch-User"] = "?1"
    headers["Upgrade-Insecure-Requests"] = "1"
    return headers


def normalize_proxy(raw: str) -> str:
    """规范化代理地址：去空格；未带协议时默认补 http://；空串返回空（直连）。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "http://" + raw
    return raw

IMAGE_EXT = {
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "avif", "ico", "jfif",
}
VIDEO_EXT = {
    "mp4", "webm", "mov", "mkv", "avi", "m4v", "ts", "flv", "wmv", "mpeg", "mpg",
}
