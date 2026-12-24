# ClipForge

ClipForge 是运行在单台 Ubuntu 24.04 纯 CPU 服务器上的自动化海外好物短视频系统：自动发现海外新品视频、下载并智能二创剪辑、节奏自愈/可选免审，再把成片推送到一台闲置安卓真机，按安全策略发布到抖音、快手、小红书。

v2 全链路：`discover 自动抓源 → AI 选品 → 切镜/分镜/配音 → 有界自愈 → 人工审片或全绿灯免审 → FFmpeg 9:16 渲染 → 三平台独立发布 → 飞书通知与磁盘清理`。

## 架构约束

- Python 3.11+、FastAPI、Jinja2 + 原生 HTML/JS；没有 React/Node 构建链。
- SQLite WAL 单文件持久化；单线程后台 Worker/Scheduler；没有 Redis/Celery。
- 所有 LLM 请求统一走 OpenAI 兼容 `new-api` 网关，并按任务记录 `llm_usage`，超过 `MAX_LLM_CALLS_PER_JOB` 立即熔断。
- 容器不设置全局代理；只有海外 RSS/yt-dlp 抓取和下载显式使用 `INGEST_PROXY`。
- 安卓真机只连接国内家庭 Wi-Fi，不要给手机挂代理；中文输入使用 uiautomator2/剪贴板，不使用 `adb shell input text`。

## 快速开始（Docker）

先创建 compose 默认接入的外部网络（如果服务器已有 `devpilot` 可跳过）：

```bash
docker network create devpilot
cp .env.example .env
docker compose up --build -d
```

打开 <http://localhost:8000>。Compose 只绑定 `127.0.0.1:8000`；远程访问请放在 HTTPS 反向代理/frpc 之后。配置 `WEB_AUTH_USER` 与 `WEB_AUTH_PASS` 可启用 Basic Auth。

如需浏览器接管手机，按需启动远控服务：

```bash
docker compose --profile phone up -d ws-scrcpy
docker compose exec ws-scrcpy adb connect 192.168.1.23:5555
```

然后配置 `.env` 中的 `WS_SCRCPY_URL` 指向实际暴露的 ws-scrcpy 页面。

## 关键配置

完整注释见 `.env.example`。

### new-api 网关

```env
LLM_PROVIDER=openai_compat
LLM_BASE_URL=http://new-api:3000/v1
LLM_API_KEY=<ClipForge 独立限额 Token>
LLM_MODEL=qwen-vl-plus
```

临时使用 `https://api.aipilot.wiki/v1` 联调时，`.env.example` 默认选用该网关已验证支持图片输入的 `devin/claude-opus-5-6-fast`，文本模型拆分为 `devin/claude-fable-5-2-fast`。

云端验收和无 Key 本地开发使用：

```env
LLM_PROVIDER=mock
TTS_PROVIDER=mock
PUBLISHER_TYPE=mock
```

### 海外抓取代理

```env
INGEST_PROXY=http://squid:3128
```

仅海外发现与下载走这个代理；`new-api`、飞书和国内请求不走代理。

### 无线 ADB 真机

手机与服务器在同一家庭局域网，开启开发者模式和无线调试后：

```bash
adb connect 192.168.1.23:5555
```

`.env`：

```env
PUBLISHER_TYPE=adb
ADB_SERIAL=192.168.1.23:5555
PUBLISH_MODE=draft
```

建议冷启动先用 `draft`：自动选片、填文案/标签/封面，最后只点「存草稿」。稳定后再切换 `direct`。`direct` 受作息窗口、平台随机冷却和每平台每日上限保护。

USB 设备可在 `docker-compose.yml` 中按服务器实际情况补充 `/dev/bus/usb` 设备挂载；无线 ADB 不需要 USB 挂载。

## 自动发现与发布安全开关

```env
DISCOVER_AUTO_ENQUEUE=false  # true 后高分候选自动制作,仍受 DAILY_AUTO_JOB_LIMIT 限制
AUTO_APPROVE_GREEN=false     # true 后自愈全绿灯免审,红灯仍强制人工审片
PUBLISH_MODE=draft           # draft 存草稿;direct 自动发布
PUBLISH_DRAFT_IGNORE_WINDOW=true  # false 后 draft 也严格受作息窗口限制
PUBLISH_COOLDOWN_MIN_SEC=900
PUBLISH_COOLDOWN_MAX_SEC=1800
DAILY_PUBLISH_LIMIT_PER_PLATFORM=2
TZ=Asia/Shanghai              # 发布作息窗口按此时区解释
PUBLIC_BASE_URL=https://clipforge.example.com  # 飞书卡片里的审片台链接
```

发布记录按平台和任务独立保存；抖音成功、小红书失败时，只重试小红书，不会重复发布抖音。

## 本地开发与验收

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
pytest
uvicorn clipforge.web.app:create_app --factory --reload
```

质量门禁：

```bash
ruff check . --fix
ruff format .
ruff check .
ruff format --check .
mypy src/
pytest
```

`tests/test_render_e2e.py` 使用真实 FFmpeg 合成素材并执行完整渲染，校验 `1080x1920` 视频和 `1080x1440` 封面；发布测试使用 `MockPublisher` 与 Mock ADB，不需要真实 API Key 或实体手机。

## 数据与状态

- 数据库：`data/clipforge.db`（WAL）。
- 任务目录：`data/jobs/<job_id>/`。
- 成片：`output/video_9x16.mp4`；小红书封面：`output/cover_3x4.jpg`。
- 主状态：`QUEUED → INGESTED → SHOTS_READY → SCRIPT_READY → TTS_READY → WAIT_REVIEW/RENDERING → RENDERED → PUBLISHING → COMPLETED/PARTIAL_PUBLISHED/FAILED`。
- 已完结超过 `RETENTION_DAYS` 的任务只清理 `raw.mp4`、`previews/`、`audio/`、`segments/`，保留成品与 `storyboard.json`。
