# 自带 Chromium 与系统依赖的 Playwright 官方 Python 镜像
FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
# 国内网络如安装慢，可把下一行换成清华源：
# RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
RUN pip install -r requirements.txt

COPY app ./app

ENV DOWNLOAD_DIR=/data/downloads \
    MAX_DEPTH=3 \
    MAX_PAGES=200 \
    CONCURRENCY=4 \
    REQUEST_TIMEOUT=15

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
