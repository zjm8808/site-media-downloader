from __future__ import annotations

from urllib.parse import urlparse

# --------------------------------------------------------------------------- #
# 平台规则表：按域名识别站点，标注是否需要登录 Cookie、是否优先走 yt-dlp 通道、
# 建议 Referer 与界面备注。规则为配置化，新增平台只需在此追加一条。
# --------------------------------------------------------------------------- #

PLATFORMS: list[dict] = [
    {
        "key": "pdd",
        "label": "拼多多（多多视频 / 商品）",
        "domains": ["yangkeduo.com", "pinduoduo.com", "pddpic.com"],
        "need_cookie": True,
        "ydlp": False,
        "referer": "https://mobile.yangkeduo.com/",
        "note": "进页面需登录 Cookie；视频直链带时效签名（约 3 天），抓取当次下载即可。",
    },
    {
        "key": "weibo",
        "label": "微博",
        "domains": ["weibo.com", "weibo.cn", "sinaimg.cn", "sina.com.cn"],
        "need_cookie": False,
        "ydlp": False,
        "referer": "https://weibo.com",
        "note": "部分视频需带 Referer；登录 Cookie 可选，用于受限内容。",
    },
    {
        "key": "douyin",
        "label": "抖音",
        "domains": ["douyin.com", "douyinvod.com", "snssdk.com", "douyinpic.com"],
        "need_cookie": True,
        "ydlp": True,
        "referer": "https://www.douyin.com/",
        "note": "风控较强；部分视频音视频分离，需 ffmpeg 合并。yt-dlp 失败时回退浏览器抓取。",
    },
    {
        "key": "xiaohongshu",
        "label": "小红书",
        "domains": ["xiaohongshu.com", "xhscdn.com", "xhslink.com"],
        "need_cookie": True,
        "ydlp": True,
        "referer": "https://www.xiaohongshu.com/",
        "note": "链接 xsec_token 有时效；图集图片与笔记视频。yt-dlp 失败时回退浏览器抓取。",
    },
    {
        "key": "bilibili",
        "label": "哔哩哔哩",
        "domains": ["bilibili.com", "bilivideo.com", "b23.tv", "hdslb.com"],
        "need_cookie": False,
        "ydlp": True,
        "referer": "https://www.bilibili.com/",
        "note": "720P 以上清晰度需登录 Cookie；优先走 yt-dlp，失败回退浏览器抓取。",
    },
    {
        "key": "kuaishou",
        "label": "快手",
        "domains": ["kuaishou.com", "kuaishouzt.com", "gifshow.com", "yipaiqq.com"],
        "need_cookie": True,
        "ydlp": True,
        "referer": "https://www.kuaishou.com/",
        "note": "风控较强，直链签名加密，通用解析成功率低；可能需要专用解析。",
    },
    {
        "key": "tiktok",
        "label": "TikTok",
        "domains": ["tiktok.com", "tiktokv.com", "tiktokcdn.com"],
        "need_cookie": False,
        "ydlp": True,
        "referer": "",
        "note": "公开视频优先走 yt-dlp；受限内容需 Cookie。",
    },
    {
        "key": "youtube",
        "label": "YouTube",
        "domains": ["youtube.com", "youtu.be", "ytimg.com", "googlevideo.com"],
        "need_cookie": False,
        "ydlp": True,
        "referer": "",
        "note": "公开视频优先走 yt-dlp。",
    },
]


def _host(url: str) -> str:
    try:
        return urlparse(url).netloc.lower().split(":")[0]
    except Exception:
        return ""


def match_platform(url: str) -> dict | None:
    """按 URL 注册主域匹配平台规则；未命中返回 None（走通用浏览器抓取）。"""
    host = _host(url)
    if not host:
        return None
    for pf in PLATFORMS:
        for dom in pf["domains"]:
            if host == dom or host.endswith("." + dom):
                return pf
    return None


def public_platforms() -> list[dict]:
    """给前端下拉用的平台元数据（不含任何敏感凭证）。"""
    return [
        {"key": pf["key"], "label": pf["label"], "need_cookie": pf["need_cookie"],
         "ydlp": pf["ydlp"], "note": pf["note"]}
        for pf in PLATFORMS
    ]
