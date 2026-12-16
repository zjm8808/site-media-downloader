import os

APP_VERSION = "1.5.0"
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "/data/downloads")

DEFAULT_MAX_DEPTH = int(os.environ.get("MAX_DEPTH", "3"))
DEFAULT_MAX_PAGES = int(os.environ.get("MAX_PAGES", "200"))
DEFAULT_CONCURRENCY = int(os.environ.get("CONCURRENCY", "4"))
REQUEST_TIMEOUT = int(os.environ.get("REQUEST_TIMEOUT", "15"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

IMAGE_EXT = {
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "avif", "ico", "jfif",
}
VIDEO_EXT = {
    "mp4", "webm", "mov", "mkv", "avi", "m4v", "ts", "flv", "wmv", "mpeg", "mpg",
}
