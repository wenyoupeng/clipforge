# ClipForge — 全自动海外好物短视频「抓·剪·发」完整技术规格书（v2 全闭环版）

## 1. 系统目标与全链路架构
构建 **ClipForge** 完整自动化系统：在单台 Ubuntu 24.04 轻薄本服务器（纯 CPU，Docker Compose 部署）与一台闲置安卓真机上 24 小时运行，实现**「自动发现海外新品视频 → 自动下载与智能二创剪辑 → 节奏自愈与可选免审 → 自动推送真机发布至抖音、快手、小红书」**的全流程闭环。

### 核心运行模式开关（全由 `.env` 控制，随时可切）
1. **自动发现开关（`DISCOVER_AUTO_ENQUEUE`）**：
   - `false`（默认）：定时抓回候选视频并完成 AI 选品打分，停在网页候选池由人工点「一键制作」。
   - `true`：达到分数阈值（默认 `>= 7` 分）的候选视频自动入队制作，受 `DAILY_AUTO_JOB_LIMIT`（默认每天最多 2 条）硬上限约束。
2. **全绿灯免审开关（`AUTO_APPROVE_GREEN`）**：
   - `false`（默认）：自愈 Agent 跑完后停在 `WAIT_REVIEW`，推飞书卡片等人工确认。
   - `true`：若自愈后所有分镜体检均为 `GREEN`，自动跳过人工等待直接进入渲染与发布；若仍有任意 `RED` 行，依然强制停在 `WAIT_REVIEW` 推飞书告警。
3. **发布安全模式（`PUBLISH_MODE`）**：
   - `draft`（默认，冷启动推荐）：真机自动选片、填标题/正文/标签/封面，最终只点**「存草稿」**。
   - `direct`（全自动发布）：受作息时间窗、平台间随机冷却间隔和每日发布上限保护，自动点击**「发布」**。

---

## 2. 基础设施与网络边界（零污染宿主机）
- **开发语言与底座**：Python 3.11+、FastAPI、Uvicorn、Jinja2 + 原生 HTML/JS（严禁引入 React / Node 构建链）、SQLite（WAL 模式，单文件持久化，不引入 Redis / Celery）。
- **Docker 网络与代理隔离**：
  - `clipforge` 容器接入宿主机已有的外部 Docker 网络（默认配置 `DOCKER_EXTERNAL_NETWORK=devpilot`），通过内网直连本地 **`new-api`** 网关（如 `http://new-api:3000/v1`），使用 ClipForge 独立限额 Token，**容器本身不设全局代理环境变量**。
  - 仅海外选品抓取与 `yt-dlp` 下载在请求层显式传入 `INGEST_PROXY`（指向现有 `squid` 出口代理），避免国内接口或本地网关流量绕路。
  - **闲置安卓真机**只连国内家庭普通 Wi-Fi，严禁挂代理，防止抖音/快手/小红书触发异地风控。
- **容器编排（`docker-compose.yml`）**：
  - `clipforge` 主服务：镜像预装 `ffmpeg`、`adb`（android-tools）、`fonts-noto-cjk`；端口仅绑定 `127.0.0.1:8000:8000` 供 `frpc` 转发；挂载 `./data` 与 `./assets`；通过 USB 设备挂载或局域网无线 ADB（`ADB_SERIAL=192.168.x.x:5555`）连真机。
  - `ws-scrcpy` 远控救场服务（通过 Docker Compose `profiles: ["phone"]` 按需启用）：绑定本地端口供 `frpc` 挂子域名，手机遇验证码或登录失效时浏览器直接接管屏幕。

---

## 3. 完整仓库目录结构（基于 MVP 演进）
```text
clipforge/
├── SPEC.md
├── AGENTS.md
├── README.md
├── pyproject.toml
├── .pre-commit-config.yaml
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── assets/
│   ├── bgm/                     # 可选无版权节奏 BGM（空目录可正常运行）
│   ├── sfx/                     # 可选轻量转场音效
│   └── fonts/                   # 可选自定义中文字体（回退 Noto Sans CJK）
├── src/clipforge/
│   ├── __init__.py
│   ├── config.py                # Pydantic BaseSettings（网关、代理、配额、发布与飞书配置）
│   ├── db.py                    # SQLite 全量表结构、WAL、状态机、配额统计与断点重试
│   ├── schemas.py               # Pydantic v2 强校验模型（候选、分镜、体检、发布、弹窗动作）
│   ├── llm_client.py            # 统一 OpenAI 兼容网关客户端 + 单任务调用次数熔断 + Token/耗时记账
│   ├── scheduler.py             # 统一后台调度（顺序消费剪辑任务 + 定时选品抓源 + 定时发布 + 磁盘清理）
│   ├── notify.py                # 飞书 Webhook 卡片通知（待审、发布成功、验证码/异常告警）
│   ├── pipeline/
│   │   ├── __init__.py
│   │   ├── discover.py          # 自动抓：YouTube RSS / 播放列表 / 通用 RSS 抓源 + 去重 + 选品打分
│   │   ├── ingest.py            # yt-dlp 代理下载（支持 cookies.txt）+ 本地 MP4 上传 + ffprobe 校验
│   │   ├── scene.py             # PySceneDetect 切镜 + 每镜 3 帧编号拼图 + 预览片
│   │   ├── analyze.py           # 经网关多模态解析 -> 三平台文案 + 结构化分镜表
│   │   ├── tts.py               # 逐句配音（edge_tts / dashscope_cosyvoice / openai_tts / mock）+ 切气口
│   │   ├── validator.py         # 确定性节奏体检器
│   │   ├── heal_agent.py        # 有界节奏自愈 Agent（限 2 轮，全过程落审计日志）
│   │   └── render.py            # 9:16 三段式视频合成 + 3:4 小红书封面生成
│   ├── publish/
│   │   ├── __init__.py
│   │   ├── base.py              # 发布器抽象基类、平台枚举与结果模型
│   │   ├── mock.py              # MockPublisher（供云端测试与无真机空跑）
│   │   ├── device.py            # ADB 探活、唤醒、电量检测、推片、双命令刷新媒体库、清理 3 天前旧片
│   │   ├── popup_agent.py       # 有界视觉弹窗救火 GUI Agent（仅异常触发，限 2 轮，见验证码即停）
│   │   ├── platforms/
│   │   │   ├── __init__.py
│   │   │   ├── douyin.py        # 抖音 App 选片、填标题/标签、存草稿/发布流程与元素断言
│   │   │   ├── kuaishou.py      # 快手 App 选片、填标题/标签、存草稿/发布流程与元素断言
│   │   │   └── xiaohongshu.py   # 小红书 App 选片、设 3:4 封面、填标题/正文/标签、存草稿/发布流程
│   │   └── adb_publisher.py     # 真机发布总调度（时间窗校验 + 随机冷却 + 三平台逐个执行）
│   └── web/
│       ├── __init__.py
│       ├── app.py               # FastAPI 全部路由、Basic Auth、静态产物挂载
│       └── templates/
│           ├── index.html       # 任务看板 + 手动提交 + 三平台发布状态徽章 + 系统健康概览
│           ├── discover.html    # 自动抓源配置 + 候选池打分展示 + 一键制作/忽略
│           └── review.html      # 三列分镜审片台 + 一键换镜 + Agent 日志 + 三平台推送与失败截图查看
└── tests/
    ├── test_db.py
    ├── test_discover.py
    ├── test_llm_guard.py
    ├── test_validator.py
    ├── test_heal_agent.py
    ├── test_render_e2e.py
    ├── test_publisher.py
    └── test_web_api.py
```

---

## 4. 数据库与全链路状态机（`db.py`）
所有状态落本地 `data/clipforge.db`（开启 `PRAGMA journal_mode=WAL`），单任务目录为 `data/jobs/<job_id>/`：

1. **`watch_sources`（监控源表）**：`(id, name, source_type[youtube_rss|ytdlp_playlist|rss], url, category_tag, enabled, last_fetched_at, last_error)`。
2. **`candidates`（候选视频池）**：`(id, source_id, source_url[UNIQUE], title, description, thumbnail_url, duration_sec, published_at, ai_score, ai_reason, status[NEW|QUEUED|IGNORED|FILTERED], job_id, created_at)`。
3. **`jobs`（剪辑任务表）**：
   - 状态严格流转：`QUEUED` → `INGESTED` → `SHOTS_READY` → `SCRIPT_READY` → `TTS_READY` → `WAIT_REVIEW`（若 `AUTO_APPROVE_GREEN=true` 且全绿灯则直通 `RENDERING`）→ `RENDERING` → `RENDERED` → `PUBLISHING` → `COMPLETED`（全部目标平台成功）或 `PARTIAL_PUBLISHED`（部分平台成功）或 `FAILED`。
   - 失败时记录 `failed_step`、`error_message`、`traceback`，支持从失败步骤断点重试，不重复花钱。
4. **`publish_records`（三平台发布记录表）**：
   - 每个任务针对启用的目标平台（`douyin` / `kuaishou` / `xiaohongshu`）各自独立一行：`(id, job_id, platform, mode[draft|direct], status[PENDING|RUNNING|DRAFT_SAVED|PUBLISHED|FAILED|ABORTED_RISK], attempts, screenshot_path, error_message, scheduled_after, updated_at)`。
   - 支持**单平台独立重试**（例如抖音成功、小红书因弹窗失败，只重跑小红书，不重复发抖音）。
5. **`agent_logs`（Agent 审计日志表）**：记录自愈 Agent 和弹窗 Agent 的每一轮决策、工具入参、执行结果与关联截图。
6. **`llm_usage`（网关调用与预算账本表）**：记录 `(id, job_id, stage, model, prompt_tokens, completion_tokens, latency_ms, success, created_at)`，支撑熔断保护与成本核对。

---

## 5. 第一环：自动抓（`pipeline/discover.py`）
- **多源定时抓取**：
  - `youtube_rss`：通过 `httpx`（显式走 `INGEST_PROXY`）拉取 YouTube 频道 Atom RSS，零封号风险、极轻。
  - `ytdlp_playlist`：通过 `yt-dlp --flat-playlist --dump-json --playlist-end 15` 抓指定海外测评榜单/播放列表或众筹视频合集。
  - `rss`：兼容通用 RSS/Atom 源（如新品科技资讯/众筹聚合 Feed），提取含视频链接的条目。
- **确定性初筛与去重**：
  - 按规范化 URL 去重，跳过已入池或已制作的条目。
  - 过滤时长异常（小于 30 秒或大于 900 秒）及命中黑名单关键词（如 `podcast`、`livestream`、`live`、`full stream`）的条目。
- **轻量 AI 选品打分**：
  - 批量将新候选的标题、简介（可选缩略图）发给 `new-api` 网关，输出结构化 `ai_score`（1–10 分）与一句话 `ai_reason`（重点评估：产品功能是否直观、视觉演示是否丰富、是否有国内种草/带货转化潜质）。
  - 分数低于阈值（默认 `DISCOVER_MIN_SCORE=7`）标记为 `FILTERED`；达标且开启 `DISCOVER_AUTO_ENQUEUE=true` 时，按当天剩余 `DAILY_AUTO_JOB_LIMIT` 配额自动创建 `jobs` 任务。

---

## 6. 第二环：自动剪（`pipeline/` 核心升级）
在保留 MVP 确定性切镜、3 帧拼图、逐句 TTS 切气口与 9:16 三段式渲染的基础上，做以下统一增强：
- **统一网关客户端与调用熔断（`llm_client.py`）**：
  - 全部 LLM 请求统一走 `LLM_BASE_URL`（指向 `new-api` `/v1`）+ `LLM_API_KEY` + `LLM_MODEL`（支持区分 `LLM_VISION_MODEL` 与 `LLM_TEXT_MODEL`，默认同值）；保留 `LLM_PROVIDER=mock` 供无网关云端测试。
  - 单任务硬熔断：`MAX_LLM_CALLS_PER_JOB`（默认 12 次），超限立即报错中止，防止任何异常循环把网关额度烧干。
- **三平台文案一次生成（`analyze.py`）**：
  - `Storyboard` 协议同时产出：两行顶部钩子标题（各不超过 10 字）、`douyin_caption`、`kuaishou_caption`、`xhs_title`、`xhs_body`（带清晰分段）、`hashtags`（3–5 个）、`cover_shot_id`、`shot_annotations`（标注 `is_text_card`）及 180–250 字强口语分镜台词。
- **逐句配音与切气口（`tts.py`）**：
  - 支持 `edge_tts`（默认零成本）、`openai_tts`（可直接复用 `new-api` `/v1/audio/speech`）、`dashscope_cosyvoice` 和 `mock`。每句 FFmpeg 自动切除首尾多余静音并测毫秒级时长。
- **有界自愈 + 全绿灯自动放行（`validator.py` & `heal_agent.py`）**：
  - 绿灯标准：`0.85 <= speed_ratio <= 1.25`，每行绑定 1–2 个有效非字卡镜头，音频至少 1.2 秒。
  - 有红灯时触发自愈 Agent（硬上限 2 轮，仅开放 `rewrite_line`、`update_line_shots`、`list_available_shots` 三个受控工具）。
  - 自愈结束后：若全绿灯且 `AUTO_APPROVE_GREEN=true`，直接转入 `RENDERING`；否则停在 `WAIT_REVIEW` 并推送飞书审核卡片。
- **9:16 竖屏成片 + 3:4 封面渲染（`render.py`）**：
  - `1080x1920` H.264 30fps：顶部 Pillow 透明钩子标题图层（`y: 120–360`）+ 中部完整 16:9 原画不裁切（`y: 420–1140`，按 `setpts` 平滑对齐每句音频）+ 底部安全区 ASS 高亮字幕（`y: 1220–1420`，右边距 `>= 180px` 避开抖音/快手右侧栏，单行不超过 12 字）+ `-14 LUFS` 人声归一化与可选 `-20dB` 循环 BGM。
  - 输出 `output/video_9x16.mp4`（抖音/快手/小红书共用视频）与 `output/cover_3x4.jpg`（`1080x1440` 小红书高对比度封面）。

---

## 7. 第三环：自动发（`publish/` 三平台真机闭环）
- **发布器切换**：通过 `PUBLISHER_TYPE` 选择 `mock`（测试/无手机默认）或 `adb`（真机发布）；通过 `PUBLISH_PLATFORMS` 配置启用列表（如 `douyin,kuaishou,xiaohongshu`）。
- **防风控调度约束（`adb_publisher.py`）**：
  - **人类作息时间窗**：`PUBLISH_WINDOW_START=09:00`、`PUBLISH_WINDOW_END=22:30`（`PUBLISH_MODE=direct` 时严格生效，窗外任务自动延后到次日窗口内；`draft` 模式可配置放宽）。
  - **错峰随机冷却**：同一真机在两个平台操作之间、或两条视频发布之间，自动等待随机冷却时长（默认 `PUBLISH_COOLDOWN_MIN_SEC=900` 到 `PUBLISH_COOLDOWN_MAX_SEC=1800`，测试可设为 0），且每平台受 `DAILY_PUBLISH_LIMIT_PER_PLATFORM`（默认 2 条）限制。
- **真机硬件管理（`device.py`）**：
  - 执行前校验 `adb -s <ADB_SERIAL> get-state == device`，自动点亮/解锁屏幕，读取电池电量（低于 20% 推飞书提醒）。
  - 推片到 `/sdcard/DCIM/Camera/clipforge_<job_id>.mp4`（小红书同步推封面 `clipforge_<job_id>_cover.jpg`），同时执行旧版 `MEDIA_SCANNER_SCAN_FILE` 广播与 Android 11+ `content call --method scan_file` 双重刷新。
  - 每次执行结束后自动清理手机上超过 3 天的 `clipforge_*` 历史文件并再次刷新媒体库，防止撑爆手机存储。
  - 所有中文标题/正文/`#话题` 统一通过 `uiautomator2` 快速输入法或系统剪贴板粘贴，严禁使用乱码的 `adb shell input text`。
- **三平台流程模块（`publish/platforms/`）**：
  - **抖音（`douyin.py`）**：启动包名 `com.ss.android.ugc.aweme` → 点击底部 `+` → 相册选最新视频 → 下一步 → 填写 `douyin_caption` 与 `#hashtags` → 按 `PUBLISH_MODE` 点击「存草稿」或「发布」。
  - **快手（`kuaishou.py`）**：启动包名 `com.smile.gifmaker` → 点击底部 `+` → 相册选最新视频 → 下一步 → 填写 `kuaishou_caption` 与 `#hashtags` → 按 `PUBLISH_MODE` 点击「存草稿」或「发布」。
  - **小红书（`xiaohongshu.py`）**：启动包名 `com.xingin.xhs` → 点击底部 `+` → 相册选最新视频 → 进入发布页点击「编辑封面」替换为刚推入的 `cover_3x4.jpg`（找不到封面入口时降级保留视频首帧并记日志）→ 填 `xhs_title`、`xhs_body` 与 `#hashtags` → 按 `PUBLISH_MODE` 点击「存草稿」或「发布」。
  - **确定性前置断言**：每个关键点击前均校验目标控件存在，控件选择器集中定义在各平台文件顶部配置常量中，方便 App 升级后 1 分钟调整。
- **有界弹窗救火 GUI Agent（`popup_agent.py`）**：
  - 平时 0 调用；仅当某一步 UI 控件断言超时失败时自动触发。
  - 截屏保存并发送给 `new-api` 视觉模型，强制返回结构化 JSON：`action`（`CLOSE_POPUP` | `ABORT_RISK` | `RETRY_WAIT` | `UNKNOWN`）、`tap_x`/`tap_y`（相对屏幕分辨率 `0.0–1.0` 归一化坐标，代码换算像素后点击）、`reason`。
  - **硬护栏**：单平台单次发布最多救火 **2 轮**；只要模型识别到**滑块验证码、图形验证、登录过期、账号限流/封禁弹窗**，返回 `ABORT_RISK`，代码立刻终止本次发布（标记 `ABORTED_RISK`）、保存现场截图并发送飞书紧急卡片（附带 `.env` 配置的 `WS_SCRCPY_URL` 直达链接，点击即可在浏览器接管手机）。

---

## 8. 飞书通知、后台调度与运维防爆（`notify.py` & `scheduler.py`）
- **飞书卡片推送**：在 `WAIT_REVIEW`（附审片台链接）、`COMPLETED`（汇总三平台状态）、`ABORTED_RISK`（附 `ws-scrcpy` 链接与截图说明）、`FAILED`（附失败阶段与原因）及手机低电量时触发；未配置 `FEISHU_WEBHOOK_URL` 时静默跳过。
- **自动磁盘清理**：后台调度器每日定时清理已完结超过 `RETENTION_DAYS`（默认 7 天）任务目录下的 `raw.mp4`、`previews/` 和 `audio/` 临时文件，保留 `output/` 成品与 `storyboard.json`。
- **Web 管理台升级（`web/`）**：
  - `/` 任务看板：顶部展示系统状态条（网关连通灯、ADB 设备在线与电量、今日制作/发布配额进度、磁盘占用），列表展示三平台独立发布徽章。
  - `/discover` 选品候选池：管理监控源、手动立即抓取、查看 AI 评分与理由、一键制作或忽略。
  - `/jobs/{job_id}` 审片与发布台：支持三列分镜审片、Agent 审计日志查看、成片预览，底部增加**抖音 / 快手 / 小红书三平台独立发布控制区**（展示各平台状态、单平台点击推送/重试、点击查看失败现场截图）。

---

## 9. 强制代码质量门禁（严格保持一致）
1. **`pyproject.toml`** 必须保留并严格执行以下 `[tool.ruff]` 配置：
   ```toml
   [tool.ruff]
   target-version = "py311"
   line-length = 100
   exclude = [".venv", "build", "dist", "__pycache__"]

   [tool.ruff.lint]
   select = ["E", "W", "F", "I", "B", "UP", "SIM", "S", "C90", "RUF"]
   ignore = ["E501"]

   [tool.ruff.lint.mccabe]
   max-complexity = 12

   [tool.ruff.lint.per-file-ignores]
   "tests/**/*.py" = ["S101"]

   [tool.ruff.format]
   quote-style = "double"
   indent-style = "space"
   line-ending = "auto"
   ```
   （所有 `ffmpeg`/`yt-dlp`/`adb` 子进程调用一律传列表且 `shell=False`，严禁滥用 `# noqa` 或放宽规则。）
2. **`.pre-commit-config.yaml`**：`pre-commit-hooks` `v5.0.0` + `ruff-pre-commit` `v0.8.4`。
3. **`AGENTS.md`**：强制每次结束任务前执行 `ruff check . --fix && ruff format . && ruff check . && ruff format --check .`，禁止 `git commit --no-verify`。

---

## 10. 云端全链路验收标准（Devin 交付前必须全部跑通）
Devin 在无真实外部 Key、无物理安卓手机的云端环境下，必须完成以下全部验收：
1. **静态门禁全绿**：`ruff check .`、`ruff format --check .`、`mypy src/` 返回 0。
2. **完整单元测试与端到端测试全绿（`pytest`）**：
   - `test_db.py`：验证全量 6 张表状态流转、失败断点续跑、三平台独立 `publish_records` 状态更新与每日配额统计。
   - `test_discover.py`：Mock YouTube RSS 与 `yt-dlp` 列表返回，验证 URL 去重、黑名单与时长过滤、选品打分与 `DAILY_AUTO_JOB_LIMIT` 自动入队截断。
   - `test_llm_guard.py`：验证统一网关客户端的 `llm_usage` 记账及超过 `MAX_LLM_CALLS_PER_JOB` 时的硬熔断。
   - `test_validator.py` & `test_heal_agent.py`：验证节奏边界、2 轮自愈上限、审计日志及 `AUTO_APPROVE_GREEN=true` 时全绿灯自动放行与红灯强制拦截逻辑。
   - `test_render_e2e.py`：**真实 FFmpeg 端到端测试**——合成 15 秒 16:9 测试片，跑通切镜 → Mock 分镜 → Mock 配音 → 渲染，并用 `ffprobe` 校验 `video_9x16.mp4`（`1080x1920` H.264 含音视频轨）与 `cover_3x4.jpg`（`1080x1440`）。
   - `test_publisher.py`：验证 `MockPublisher`，以及完整 Mock ADB + UI 下的三平台发布流程（抖音/快手/小红书各自流程、双命令刷新媒体库、3 天旧片清理、时间窗与配额拦截、弹窗 Agent 2 轮关闭成功、遇 `ABORT_RISK` 验证码立刻中止并触发飞书通知）。
   - `test_web_api.py`：验证首页状态条、`/discover` 选品页 CRUD、审片页修改与单平台发布触发、Basic Auth 校验。
3. **部署模板完整**：`.env.example` 提供清晰的中文分组注释（重点写明接入本地 `new-api` 网关内网地址、`squid` 代理、无线 ADB 和飞书 Webhook 的填法），更新 `docker-compose.yml` 与中文 `README.md`。
