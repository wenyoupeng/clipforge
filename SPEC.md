# ClipForge MVP — 海外好物短视频自动化二创出片系统（一期核心规格书）

## 1. 一期目标与边界（极简聚焦，确保当日跑通）
构建 **ClipForge MVP**：运行在单台 Ubuntu 24.04 服务器（纯 CPU，无独立显卡）上的 Docker 化短视频二创工作台。输入一条海外产品 16:9 横屏视频（链接或本地 MP4），经过确定性切镜、多模态解析、逐句配音、有界节奏自愈和极简网页审片，输出一条节奏丝滑、观众一眼看得懂的 **9:16 竖屏成片（抖音/快手通用）** 和一张 **3:4 高清封面（小红书）**。

- **一期必须完成**：
  1. 单机后端：FastAPI + SQLite（WAL 模式）状态机 + 单线程后台任务队列（不引入 Redis / Celery）。
  2. 视频入库：`yt-dlp` 下载链接（支持代理与 `cookies.txt`）+ 网页上传本地 MP4。
  3. 确定性切镜：`PySceneDetect` 切镜头 + 每镜 3 帧编号拼图 + 低码率静音预览切片。
  4. 可插拔视觉分析：标准 OpenAI 兼容视觉接口（支持阿里云百炼、Magpie 反代等）+ 内置 `mock` 模式（供无 Key 环境完整跑通）。
  5. 逐句配音与切气口：支持 `edge_tts`（免费默认）、`dashscope_cosyvoice`（阿里云百炼）、`openai_tts` 与 `mock`（测试用）四种驱动；FFmpeg 自动切除首尾空白停顿并用 `ffprobe` 测精确时长。
  6. 确定性体检器 + 有界自愈 Agent（最多 2 轮工具调用，全程记录审计日志到 SQLite）。
  7. 极简可视化 Web 审片台（FastAPI + Jinja2 + 原生 HTML/JS，严禁 React/Node 打包链）。
  8. 确定性 9:16 三段式 FFmpeg 渲染器（不裁切 16:9 主画面）+ 3:4 小红书封面生成器。
- **一期明确不做**（留待二期扩展）：不做闲置手机 ADB/uiautomator2 发布、不做定时爬虫选品、不做飞书通知、不做 Demucs 和 WhisperX。

---

## 2. 技术栈与容器约束
- **Python 3.11+**、FastAPI、Uvicorn、Jinja2、Pydantic v2、SQLite（内置 `sqlite3`）
- **核心库**：`openai`、`yt-dlp`、`scenedetect[opencv]`、`Pillow`、`edge-tts`、`httpx`（`dashscope` 作为可选依赖延迟导入，未配置百炼时不报错）
- **Docker 编排**：
  - `Dockerfile` 必须安装系统级 `ffmpeg` 和中文字体 `fonts-noto-cjk`，确保标题、拼图编号和字幕绝不出现中文乱码方块。
  - `docker-compose.yml` 挂载 `./data`（SQLite 与任务目录）和 `./assets`（可选 BGM 与自定义字体）。

---

## 3. 仓库目录结构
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
│   ├── bgm/                 # 可选无版权 BGM（目录为空也能正常渲染）
│   └── fonts/               # 可选自定义中文字体（无则自动回退 Noto Sans CJK）
├── src/clipforge/
│   ├── __init__.py
│   ├── config.py            # Pydantic BaseSettings 读取 .env
│   ├── db.py                # SQLite 表结构（jobs, agent_logs）、原子状态流转与断点重试
│   ├── schemas.py           # Pydantic v2 强校验分镜协议与体检模型
│   ├── worker.py            # 轻量级单线程后台 Worker
│   ├── pipeline/
│   │   ├── __init__.py
│   │   ├── ingest.py        # yt-dlp 代理下载 + 本地 MP4 拷贝 + ffprobe 校验
│   │   ├── scene.py         # PySceneDetect 切镜 + 每镜 3 帧编号拼图 + 预览片
│   │   ├── analyze.py       # OpenAI 兼容多模态看图出分镜 + mock 驱动 + 校验失败重试
│   │   ├── tts.py           # edge_tts / dashscope_cosyvoice / openai_tts / mock + FFmpeg 切气口
│   │   ├── validator.py     # 确定性音画倍速与字卡体检器
│   │   ├── heal_agent.py    # 有界节奏自愈 Agent（限 2 轮，写审计日志）
│   │   └── render.py        # FFmpeg 9:16 三段式渲染 + Pillow 钩子图 + ASS 字幕 + 3:4 封面
│   └── web/
│       ├── __init__.py
│       ├── app.py           # FastAPI 路由、可选 Basic Auth、任务文件静态服务
│       └── templates/
│           ├── index.html   # 任务列表 + 贴链接/传 MP4 提交 + 报错详情 + 断点重试
│           └── review.html  # 三列分镜审片台 + 一键换镜弹窗 + Agent 日志 + 成片预览下载
└── tests/
    ├── test_db.py
    ├── test_validator.py
    ├── test_heal_agent.py
    ├── test_render_e2e.py
    └── test_web_api.py
```

---

## 4. 状态机与落盘规则（`db.py`）
每个任务在 `data/jobs/<job_id>/` 拥有独立目录，SQLite `jobs` 表严格按顺序流转：
1. `QUEUED`：提交 URL 或上传 MP4 后入队。
2. `INGESTED`：`raw.mp4`、`meta.json` 下载并经 `ffprobe` 校验通过。
3. `SHOTS_READY`：`shots.json`、`sheets/sheet_*.jpg`、`thumbs/S*.jpg`、`previews/S*.mp4` 生成完成。
4. `SCRIPT_READY`：`storyboard.json` 生成且通过结构与镜头存在性校验。
5. `TTS_READY`：每句 `audio/L01.mp3...` 生成、切气口并写入毫秒级时长。
6. `WAIT_REVIEW`：自愈 Agent 完成（0–2 轮），**暂停等待人工审片，严禁自动渲染**。
7. `RENDERING` -> `RENDERED`：`output/video_9x16.mp4` 和 `output/cover_3x4.jpg` 渲染完成。
8. `FAILED`：记录 `failed_step`、`error_message`、`traceback`，网页点「从失败步骤重试」直接断点续跑，不重复消耗已完成的步骤。

`agent_logs` 表记录每次自愈工具调用：`(id, job_id, round_num, tool_name, args_json, result_summary, created_at)`。

---

## 5. 各模块核心规范

### 5.1 入库（`pipeline/ingest.py`）
- **链接模式**：调用 `yt-dlp` 下载 1080p 以内 MP4、英文自动/人工字幕及 `info.json`；`.env` 配置了 `INGEST_PROXY` 时自动传入 `--proxy`，存在 `YTDLP_COOKIES_PATH` 时自动传入 `--cookies`。
- **本地上传模式**：接收网页上传的 MP4 与标题备注保存到 `raw.mp4`。
- 用 `ffprobe` 校验含有效视频轨且时长在合法范围内（默认 10 秒到 900 秒，测试可调）。

### 5.2 智能切镜与 3 帧拼图（`pipeline/scene.py`）
- `PySceneDetect`（`ContentDetector`）切出原子镜头 `S01, S02...`，过滤掉短于 1.0 秒的碎镜头；若切出镜头少于 4 个，自动兜底按每 3.0 秒均匀切片。
- 每镜头抽 `20% / 50% / 80%` 三帧，生成单帧缩略图 `thumbs/S01.jpg` 和宽 360px 的静音低码率预览片 `previews/S01.mp4`。
- 用 Pillow 每 8 个镜头拼成一张网格大图 `sheets/sheet_01.jpg`（8 行 3 列），每行左侧印清晰编号与时长（如 `S01 [2.4s]`）。

### 5.3 多模态视觉解析（`pipeline/analyze.py`）
- 通过 `LLM_PROVIDER` 切换：`openai_compat`（正式环境，使用 `LLM_BASE_URL` + `LLM_API_KEY` + `LLM_MODEL` 调用标准 OpenAI 视觉接口）或 `mock`（测试环境，基于真实 `shots.json` 自动生成合法中文分镜 JSON，确保无 Key 也能全链路跑通）。
- 强制返回符合 Pydantic `Storyboard` 模型的 JSON：
  - `hook_title_line1` / `hook_title_line2`（每行最多 10 个汉字）
  - `douyin_caption` + `hashtags`（3–5 个标签）
  - `xhs_title`、`xhs_body`、`cover_shot_id`
  - `shot_annotations`：标注每个镜头的动作描述与 `is_text_card: bool`（是否为纯英文字卡）
  - `lines`（有序口播列表）：总字数控制在 180–250 字，纯口语化禁用书面连接词，第 1 句为 3 秒钩子；每句指定 `highlight_keywords`（0–2 个标黄关键词）和 `shot_ids`（绑定 1–2 个有效且非字卡的镜头）。
- JSON 解析失败或引用无效 `shot_id` 时，自动带报错信息重试最多 2 次。

### 5.4 逐句配音与切气口（`pipeline/tts.py`）
- 通过 `TTS_PROVIDER` 切换：
  - `edge_tts`（默认零成本，默认声线 `zh-CN-YunxiNeural`，语速 `+12%`）
  - `dashscope_cosyvoice`（延迟导入 `dashscope`，读取 `DASHSCOPE_API_KEY` 与 `TTS_VOICE`）
  - `openai_tts`（调用 `{TTS_BASE_URL}/audio/speech`）
  - `mock`（仅用 FFmpeg 按字数比例生成干净合成音频，保证无网沙箱测试 100% 稳定）
- 每句生成后用 FFmpeg `silenceremove` 自动裁除首尾多余空白停顿（留约 0.06 秒自然气口），并用 `ffprobe` 测精确秒数写入 `storyboard.json`。
- 提供 `regenerate_single_line_tts(job_id, line_id, new_text)` 供审片台单句重配。

### 5.5 确定性体检器与有界自愈 Agent（`validator.py` & `heal_agent.py`）
- **体检规则**：`speed_ratio = visual_dur / audio_dur`。
  - **绿灯**：`0.85 <= speed_ratio <= 1.25`，每行绑定 1–2 个有效非字卡镜头，音频时长至少 1.2 秒。
  - **红灯**：返回明确原因与调整建议（例如音频超长建议删减字数或追加 1 个镜头）。
- **自愈 Agent**：仅在存在红灯行时触发，**硬上限最多 2 轮**。开放 3 个受控工具：`rewrite_line(line_id, new_text)`、`update_line_shots(line_id, shot_ids)`、`list_available_shots()`；所有调用记录入 `agent_logs`。在 `LLM_PROVIDER=mock` 模式下跳过外部调用或走可测的 Mock 回调。全绿或满 2 轮后转 `WAIT_REVIEW`。

### 5.6 9:16 三段式渲染与 3:4 封面（`pipeline/render.py`）
- **视频规格**：`1080x1920`、`30fps`、`libx264 -preset veryfast -crf 20`、`yuv420p`、AAC `44100Hz 128k`。
- **防裁切三段布局**：
  - 深色简约背景底板。
  - **顶部钩子区（`y: 120–360`）**：用 Pillow 将两行钩子标题绘成透明 `1080x1920` PNG 叠入画面（避免 FFmpeg `drawtext` 中文换行坑）。
  - **中部主画面区（`y: 420–1140`）**：完整保留 16:9 横屏产品画面（缩放到宽 1080 居中放置，严禁裁切左右画面），按每句精确时长通过 `setpts` 平滑微变速对齐，原声静音。
  - **底部安全区字幕（`y: 1220–1420`）**：生成 `.ass` 字幕，避开抖音底部文案栏（`y < 1460`）与右侧点赞栏（右边距 `>= 180px`）；单行最多 12 字（超长按字数比例自动切分时间段），白字黑描边，`highlight_keywords` 用亮黄色高亮。
- **混音**：每句音频以 `0.08s` 紧凑间隔拼接，人声响度归一化（`-14 LUFS`）；`assets/bgm/` 非空时循环铺底压低至 `-20dB`，为空时直接出纯净人声不报错。
- **小红书 3:4 封面（`output/cover_3x4.jpg`）**：截取 `cover_shot_id` 清晰画面，用 Pillow 渲染 `1080x1440` 高对比度带标题封面。

### 5.7 极简 Web 审片台（`web/`）
- `.env` 配置了 `WEB_AUTH_USER` 和 `WEB_AUTH_PASS` 时开启 HTTP Basic Auth。
- **首页 `/`**：顶部表单支持贴链接或上传 MP4 新建任务；下方任务列表展示状态徽章、耗时、报错详情弹窗和「从失败步重试」。
- **审片页