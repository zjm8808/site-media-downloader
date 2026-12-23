# 自带 Chromium 与系统依赖的 Playwright 官方 Python 镜像
FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# ffmpeg：yt-dlp 合并音视频分离流所需；yt-dlp 由 requirements 安装
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# 使用清华源加速 pip 安装
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY app ./app

ENV DOWNLOAD_DIR=/data/downloads \
    MAX_DEPTH=3 \
    MAX_PAGES=200 \
    CONCURRENCY=4 \
    REQUEST_TIMEOUT=15

EXPOSE 8090

# host 网络模式：容器共享宿主机网络栈，可走宿主机 IPv6 出站（bridge 默认无 IPv6，
# 到部分 Cloudflare 图库的 IPv4 路径在 TLS 层被重置）。端口直接监听宿主机 8090。
# 双栈在 main.py 的 __main__ 入口建 IPv4 + IPv6 两个 socket（uvicorn --host 单值不支持双绑）。
CMD ["python", "-m", "app.main"]
