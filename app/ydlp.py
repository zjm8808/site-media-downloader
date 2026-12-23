from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from urllib.parse import urlparse

from . import config, cookie_store

# yt-dlp 子进程通道：B站 / TikTok / YouTube 等提取器成熟的平台优先走这里；
# 失败或 0 产出时由上层回退到 Playwright 浏览器抓取。分离流合并依赖 ffmpeg。


def available() -> tuple[bool, str]:
    """检查 yt-dlp 与 ffmpeg 是否就位。返回 (是否可用, 描述)。"""
    ydlp = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if not ydlp:
        return False, "容器内未安装 yt-dlp"
    ffmpeg = shutil.which("ffmpeg")
    note = "ffmpeg 已就位" if ffmpeg else "未检测到 ffmpeg，音视频分离流可能无法合并"
    return True, f"yt-dlp 可用（{note}）"


def _ext_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    if ext in config.IMAGE_EXT:
        return "image"
    if ext in config.VIDEO_EXT:
        return "video"
    return "video"


def download(url: str, dest_dir: str, proxy: str = "", cookie_str: str = "",
             domain: str = "", log=None, timeout: int | None = None) -> list[dict]:
    """用 yt-dlp 下载单个作品页/视频，返回新增文件清单。

    产出归入 dest_dir/<domain>/；失败抛 RuntimeError（带 stderr 摘要），由上层回退。
    """
    ydlp = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if not ydlp:
        raise RuntimeError("容器内未安装 yt-dlp，无法走该通道")

    host = domain or urlparse(url).netloc or "ydlp"
    site_dir = os.path.join(dest_dir, host)
    os.makedirs(site_dir, exist_ok=True)
    before = set(os.listdir(site_dir))

    cmd = [
        ydlp, "--no-playlist", "--ignore-errors", "--no-overwrites",
        "--no-progress", "--quiet", "--no-warnings", "--retries", "2",
    ]
    if proxy:
        cmd += ["--proxy", proxy]

    cookie_file = None
    if cookie_str:
        cookie_file = tempfile.NamedTemporaryFile(
            "w", suffix=".txt", delete=False, encoding="utf-8")
        cookie_file.write(cookie_store.to_netscape(cookie_str, host))
        cookie_file.close()
        cmd += ["--cookies", cookie_file.name]

    out_tmpl = os.path.join(site_dir, "%(autonumber)05d_%(id).20B.%(ext)s")
    cmd += ["-o", out_tmpl, url]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout or config.YDLP_TIMEOUT)
    finally:
        if cookie_file and os.path.exists(cookie_file.name):
            try:
                os.remove(cookie_file.name)
            except OSError:
                pass

    if proc.returncode != 0:
        err_lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = " | ".join(err_lines[-3:])
        raise RuntimeError(f"yt-dlp 失败：{tail or '退出码 ' + str(proc.returncode)}")

    after = set(os.listdir(site_dir))
    items: list[dict] = []
    for fn in sorted(after - before):
        fp = os.path.join(site_dir, fn)
        if os.path.isfile(fp):
            items.append({"url": url, "path": fp, "size": os.path.getsize(fp),
                          "type": _ext_type(fn), "title": ""})
    return items
