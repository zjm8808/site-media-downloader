# Site Media Downloader（站点媒体批量下载器）

当前版本：**v1.8.0**

一个可在群晖 Docker 中运行的轻量 Web 服务：输入站点首页，无头浏览器自动递归抓取**同域**页面中的图片、视频直链，并并发批量下载到群晖挂载目录，网页内可预览、可打包 ZIP 下载。

- 后端：Python 3.11 + FastAPI + Playwright（无头 Chromium）
- 前端：单页面 HTML（无构建步骤）
- 打包：Docker / docker-compose，群晖 Container Manager 可直接导入

> **免责声明**：本工具仅用于下载你**有权获取**的资源。使用前请遵守目标站点的 `robots.txt`、服务条款及相关版权法律，因违规下载造成的责任由使用者自行承担。

## 功能

- 输入首页 URL，无头浏览器渲染后 BFS 同域递归抓取（深度、页面数可限）
- 识别 `<img>`、`srcset`、`<video>/<source>`、`og:image/og:video`、媒体直链 `<a>`、懒加载属性、CSS 背景图、脚本内媒体链接
- 图片最小宽/高、图片最小大小、视频最小大小阈值过滤，不满足自动剔除并标注「已过滤」
- 图片/视频最大大小上限过滤，可排除指定扩展名（gif/svg/ico 等）
- URL 关键词包含/排除黑白名单，按链接特征收排资源
- 批量重命名：前缀、命名模板（序号_主机_原名 / 序号_标题_原名 / 前缀_序号_原名）、序号起始值
- 下载目录：`站点域名/页面标题/文件`；标题为空时用域名兜底
- 图片 / 视频类型可勾选过滤
- 线程池并发下载，已存在文件自动跳过，失败记录原因
- 网页实时查看进度、日志、文件预览，一键打包 ZIP

## 目录结构

```
site-media-downloader/
├── app/
│   ├── main.py            # FastAPI 路由与任务管理
│   ├── scraper.py         # 页面解析、媒体/链接提取
│   ├── browser_crawler.py # Playwright 无头浏览器 BFS 抓取
│   ├── downloader.py       # 并发下载、尺寸/大小过滤与命名
│   ├── config.py          # 版本号、环境变量与扩展名配置
│   └── static/index.html
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

## 群晖部署（推荐 docker-compose）

### 方式一：SSH + compose

1. 把本仓库文件上传到群晖，例如 `/volume1/docker/site-media-downloader`。
2. 编辑 `docker-compose.yml`，把 `./downloads` 左侧改成你希望保存媒体的目录，例如：

   ```yaml
   volumes:
     - /volume1/media/downloads:/data/downloads
   ```

3. SSH 登录群晖，进入目录后启动：

   ```bash
   cd /volume1/docker/site-media-downloader
   docker compose up -d --build
   ```

4. 浏览器访问：`http://群晖IP:8090`。compose 使用 `network_mode: host`，服务直接监听宿主机 8090；如需改端口，改 Dockerfile `CMD` 里的 `--port`。

### 方式二：Container Manager（图形界面）

1. 上传源码目录到群晖。
2. 打开 Container Manager → 项目 → 新增，选择该目录，使用自带的 `docker-compose.yml`。
3. 确认挂载目录与端口后构建启动。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MAX_DEPTH` | `3` | 递归抓取深度，`1` 表示只抓首页 |
| `MAX_PAGES` | `200` | 最多抓取页面数，避免整站过大 |
| `CONCURRENCY` | `4` | 下载并发线程数 |
| `REQUEST_TIMEOUT` | `15` | 单个请求超时（秒） |
| `RETRY_TIMES` | `2` | 连接重置 / 超时 / 5xx / 429 / 403 的额外重试次数 |
| `RETRY_BACKOFF` | `0.6` | 重试退避基数（秒），按次数线性递增 |

## 接口说明

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/me` | 返回 `initialized`（是否已设置密码）与 `auth_required` |
| `POST` | `/api/setup` | 首次初始化：`password`、`confirm`，成功返回会话 `token` |
| `POST` | `/api/auth` | 登录：`password`，成功返回会话 `token` |
| `POST` | `/api/change-password` | 登录态修改密码：`old_password`、`new_password`、`confirm`；改密后清空所有会话需重新登录 |
| `POST` | `/api/tasks` | 创建下载任务，JSON：`url`、`max_depth`、`max_pages`、`concurrency`、`types`、`min_width`、`min_height`、`min_image_kb`、`min_video_mb`、`max_image_kb`、`max_video_mb`、`exclude_exts`、`include_keywords`、`exclude_keywords`、`name_prefix`、`name_template`、`index_start`、`mode`（`incremental` 仅增量跳过已存在 / `overwrite` 全部重下覆盖，默认 `incremental`） |
| `GET` | `/api/batch` | 当前批次状态：`active`、`total`、`cursor`、`current_task_id`、`current_url`、`entries`、聚合计数；无运行批次返回 `{"active":false}` |
| `POST` | `/api/batch` | 创建持久化批次，JSON：`urls`（站点 URL 列表）、`settings`（同任务字段）；后端串行调度，关闭网页 / 重启容器后自动续跑；已有运行批次返回 409 |
| `POST` | `/api/batch/stop` | 停止整批：中止当前任务，剩余待跑站点不再排队；已下载文件保留 |
| `GET` | `/api/tasks` | 任务列表（摘要） |
| `GET` | `/api/tasks/{id}` | 任务详情（进度、日志、文件列表） |
| `GET` | `/api/tasks/{id}/zip` | 将任务下载结果打包 ZIP |
| `POST` | `/api/tasks/{id}/stop` | 请求停止正在运行的任务：置停止标志，爬虫与下载提交循环据此中止；已下载文件保留 |
| `GET` | `/api/history` | 持久化的历史下载站点记录（最新在前） |
| `GET` | `/api/history/{id}` | 单条历史记录及其文件摘要 |
| `DELETE` | `/api/history/{id}` | 删除指定的单条历史记录（同站点其他记录、已下载文件与清单均保留在磁盘上） |
| 静态 | `/files/...` | 已下载文件的在线预览/访问 |

## 本地开发（可选）

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux:   source .venv/bin/activate
pip install -r requirements.txt
DOWNLOAD_DIR=./downloads uvicorn app.main:app --reload --port 8090
```

## 已知限制

- 无头浏览器可渲染多数 JS 页面，但对需要登录、滑块验证、强反爬的站点仍可能抓不全。
- 不解析 B站/抖音等需要登录或签名的视频站点；如需这类能力需另行集成 `yt-dlp`。
- 站点有反爬、防盗链（Referer / Cookie）时，部分资源可能下载失败，错误原因会在任务列表中标注。

## 变更记录

| 版本 | 说明 |
| --- | --- |
| v1.8.0 | 批量队列下沉后端并持久化，关闭网页 / 重启容器后整批自动续跑：① 多站点批次由后端串行调度，不再依赖浏览器页面，关掉标签页或整个浏览器当前站点照常下载、后续站点照常排队；② 批次清单落盘到下载卷 `.batch_queue.json`，容器重启后自动恢复未完成条目，上次中断站点按 `.pending.json` 增量清单补传；③ 新增 `/api/batch` 状态接口与整批停止接口，前端改为查询后端批次进度；④ 同一时刻只允许一个运行批次，重复提交返回 409；单任务失败不阻断整批，自动进入下一个 |
| v1.7.3 | 前端批量与历史优化：① 高级选项内新增多站点批量下载（一行一个网址、自动去重计数、可清空），前端串行逐个提交、跑完一个再下一个，避免多爬虫线程同时抢网络/内存；② 历史记录每条新增「重下」按钮，回填网址并以增量模式重新抓取；③ 「历史下载站点」整块并入「下载方式」分组（可折叠，默认收起），减少主界面卡片；④ 批量中途点停止即中止整批，不再排队后续站点 |
| v1.7.2 | 页面回显修复：① 新开/刷新页面后若无运行中任务，自动回显最近一条任务的结果视图（完成/失败/已停止），容器重启内存清空时回退持久化历史第一条；② 任务明细对 logs/errors/items 缺失字段兜底，历史摘要回显不再报错 |
| v1.7.1 | ① 跨子域识别：同主域 www/img/list 兄弟子域互相递归；② 关键词搜索：非网址输入自动拼 Bing 图片结果页；③ 待下载直链持久化 `.pending.json`，崩溃/网页域中断后续传已解析直链、失败项保留；④ 出站代理支持（读取 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY）；⑤ 内置看图器（大图弹窗、左右切换、视频可播放）；⑥ 前端高级选项折叠、历史按域名去重 |
| v1.7.0 | 批量过滤与命名增强：① 图片/视频最大大小上限过滤，支持排除指定扩展名；② URL 关键词包含/排除黑白名单；③ 批量重命名规则（前缀、三种命名模板、序号起始值）。待续：图片关键词搜索抓图、内置看图器、站点专属适配器 |
| v1.6.8 | 优先下载原图：① 已知图床（新浪 sinaimg.cn）缩略/中等段 URL 自动升级原图档（small/bmiddle/mw690/mw1024/mw2000 → large）；② srcset 各尺寸候选只保留宽度最大那张，不再全收各档缩略；③ 图片属性优先真实原图属性（data-src/data-original/data-lazy 等），命中原图属性时跳过占位 src；④ 图片最小宽/高默认阈值改为 300×300，可在表单手动改 0 关闭过滤 |
| v1.6.7 | 修复容器出站到部分 Cloudflare 图库被 Connection reset：Docker bridge 默认不启用 IPv6，容器无 v6 地址、只能走被干扰的 IPv4 路径，TLS 握手被重置；compose 改为 `network_mode: host`，容器复用宿主机网络栈与 IPv6 路由，uvicorn 直接监听宿主机 8090；实测出站成功率由 bridge 模式的 0% 提升到约 80%，偶发重置由既有重试兜底 |
| v1.6.6 | 提升下载成功率并细化失败原因：① 连接重置 / 超时 / 5xx / 429 / 403 按退避自动重试（可配次数）；② 下载线程使用独立会话，避免多线程共享非线程安全 Session 引发连接竞争与空体；③ 防盗链 Referer 改用来源页面地址（回退资源直链）；④ 识别返回网页/登录墙（HTML/文本）而非媒体的响应并单独标注；⑤ 抓取阶段过滤广告 / 统计 / 追踪外链域名与广告路径关键词，减少死链与被墙域名计入失败；⑥ 修复历史记录漏存失败原因，任务列表与历史可查看具体错误 |
| v1.6.5 | 修复刷新页面后掉登录：会话令牌由 sessionStorage 改为 localStorage，刷新/重开浏览器保持登录，仅登出或改密清除；刷新后自动恢复运行中任务的进度轮询（后端下载线程不受页面刷新影响）；增强跨站资源识别：正确拆分 srcset 多候选、补充更多懒加载数据属性、页面分段滚动触发懒加载、从 onclick 等事件属性提取站内链接、覆盖 embed/object/iframe 内嵌资源；下载目录改为成功落盘后才创建，跳过/过滤/失败不留空站点与标题目录 |
| v1.6.4 | 任务运行中新增「停止任务」按钮：后端停止标志 + `POST /api/tasks/{id}/stop` 接口，爬虫 BFS 循环与下载提交循环检查中止；停止后状态标记「已停止」，已下载文件保留，未抓取/未下载资源中止 |
| v1.6.3 | 修正历史记录删除逻辑：只移除选中的那一条记录，不再按站点域名整站清除；同站点其他历史记录、已下载媒体文件与本站清单均保留 |
| v1.6.2 | 历史站点列表支持删除记录：删除前弹窗二次确认，已下载的媒体文件和本站清单保留在磁盘上 |
| v1.6.1 | 新增已下载资源清单 `.downloaded.json`（URL 级持久化日志，按站点分目录存放在各站点根目录下，重启不丢）：增量模式下载前自动比对本站清单，已下载过的资源直接跳过、不再重复请求；下载成功后回写清单；覆盖模式下载后更新清单 |
| v1.6.0 | 二次下载同一站点可选下载方式：`incremental` 仅下载更新（跳过已存在文件，默认）/ `overwrite` 全部重下并覆盖已有；任务详情与历史记录标注本次模式 |
| v1.5.1 | 修复未初始化窗口期接口裸奔：鉴权中间件始终生效，未初始化时除登录/初始化/页面外一律 401；锁定为仅首次可设置一次密码，禁止二次注册；登录会话仅保留最近 5 个 |
| v1.5.0 | 鉴权改为自带账号体系：首次进入引导设置初始密码（PBKDF2 哈希存 `.auth.json`），之后凭密码登录；主界面可修改密码，改密后清空会话强制重新登录；API 与文件访问携带 Bearer Token 校验 |
| v1.4.0 | 增加可选访问口令（AUTH_TOKEN）鉴权：启用后页面需输口令，API 与文件访问携带 Bearer Token；下载文件统一收纳到专属根目录 `media-downloads`，不再堆在 video 根目录；改为边抓取边下载，每页媒体即时进入下载线程池，不再等整站爬完再统一下载，避免媒体列表堆积卡死；目录层级精简为 `域名/标题/文件`，去掉重复的网站 host 层 |
| v1.3.1 | 修复抓取阶段媒体总数一直显示 0 的问题：爬虫每抓完一页即把已发现媒体数实时回写任务，页面统计随抓取实时增长（成功/失败等下载统计仍在下载阶段更新） |
| v1.3.0 | 新增历史下载站点记录：任务结束后把站点统计与文件摘要持久化到下载卷下的 `.history.json`，容器重启不丢失，页面可回看历史站点与成功/失败统计 |
| v1.2.1 | 修复浏览器等待 networkidle 导致持续异步请求站点超时、抓不到资源的问题：改为 DOM 加载完成即解析并短暂等待渲染，导航超时也容错取当前内容 |
| v1.2.0 | 接入 Playwright 无头浏览器渲染抓取；下载目录改为 `站点域名/页面标题/`；新增图片最小宽高、图片/视频最小大小阈值过滤；补充懒加载、CSS 背景图、脚本内媒体链接提取；补充 ID 属性拼接详情链接的启发式规则 |
| v1.1.0 | 任务线程化、BFS 递归抓取、线程池并发下载、ZIP 打包、单页前端 |
| v1.0.0 | 初版 FastAPI 后端与基础下载能力 |
