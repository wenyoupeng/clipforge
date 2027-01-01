# ClipForge

ClipForge 是运行在单台 Ubuntu 24.04 纯 CPU 服务器上的自动化视频系统。当前主推低版权风险的「世界怪事原创图解」：围绕地理 bug、荒诞发明和奇怪规则，用自制地图/图形/动画生成长视频，再把成片推送到一台闲置安卓真机，按安全策略发布到抖音、快手、小红书；原有海外素材二剪和剧集长解说能力仍保留为高级/停用路线。

v2 全链路：`discover 自动抓源 → AI 选题 → 切镜/分镜/配音 → 有界自愈 → 人工审片或全绿灯免审 → FFmpeg 9:16 渲染 → 三平台独立发布 → 飞书通知与磁盘清理`。在方向未验证前可设置 `AUTOMATION_PAUSED=true` 暂停定时抓源和普通后台发布扫描，只用 `/ab` 页手工生成少量 A/B 样片；连续剧小时发布是独立显式排期，不受该开关暂停。

## 架构约束

- Python 3.11+、FastAPI、Jinja2 + 原生 HTML/JS；没有 React/Node 构建链。
- SQLite WAL 单文件持久化；单线程后台 Worker/Scheduler；没有 Redis/Celery。
- 所有 LLM 请求统一走 OpenAI 兼容 `new-api` 网关，并按任务记录 `llm_usage`，超过 `MAX_LLM_CALLS_PER_JOB` 立即熔断；字幕翻译与真机弹窗救火分别使用独立预算，避免阶段互相挤占。
- 容器不设置全局代理；只有海外 RSS/yt-dlp 抓取和下载显式使用 `INGEST_PROXY`。
- 安卓真机只连接国内家庭 Wi-Fi，不要给手机挂代理；中文输入使用 uiautomator2/剪贴板，不使用 `adb shell input text`。

## 快速开始（Docker）

先创建 compose 默认接入的外部网络（如果服务器已有 `devpilot_default` 可跳过）：

```bash
docker network create devpilot_default
cp .env.example .env
docker compose up --build -d
```

打开 <http://localhost:8000>。Compose 只绑定 `127.0.0.1:8000`；远程访问请放在 HTTPS 反向代理/frpc 之后。配置 `WEB_AUTH_USER` 与 `WEB_AUTH_PASS` 可启用 Basic Auth。

如需浏览器实时查看/接管手机，按需启动 `bilbospocketses/ws-scrcpy-web` 远控服务。该容器只使用无线 ADB，不挂载 `/dev/bus/usb`，不会与 `clipforge` 主容器争抢 USB：

```bash
docker compose --profile phone up -d ws-scrcpy
```

compose 启动器会每 15 秒自动补连 `adb connect "$ADB_SERIAL"`；主容器与 ws-scrcpy-web 共享 `ADB_KEYS_DIR` 中的 ADB 授权密钥，重建容器后不需要重新授权手机。本地嵌入时配置：

```env
PHONE_SCREEN_URL=http://127.0.0.1:8001
```

ws-scrcpy-web 自带账号登录。首次创建管理员时在宿主机临时运行 `WS_SCRCPY_ALLOW_REMOTE_ADMIN=1 docker compose --profile phone up -d ws-scrcpy`，立即打开 `http://127.0.0.1:8001` 创建首个管理员，然后执行 `docker compose --profile phone up -d --force-recreate ws-scrcpy` 关闭这个未认证管理窗口。不要把未启用登录的 8001 直接公开。若要公网接管，先在 `data/ws-scrcpy-web/config.json` 配置：

```json
{"allowedHosts":["phone.example.com"],"frameAncestors":["https://clip.example.com"]}
```

重启 ws-scrcpy 后用 `home-site add phone 8001` 或其他 HTTPS 反代挂载域名，再把 `https://phone.example.com` 写入 `PHONE_SCREEN_URL`。`frameAncestors` 必须填写 ClipForge 管理台域名，否则浏览器会拦截 iframe。

## 关键配置

完整注释见 `.env.example`。

### new-api 网关

```env
LLM_PROVIDER=openai_compat
LLM_BASE_URL=http://new-api:3000/v1
LLM_API_KEY=<ClipForge 独立限额 Token>
LLM_MODEL=codex/gpt-6.1-sol
LLM_TEXT_MODEL=codex/gpt-6.1-sol
```

临时使用 `https://api.aipilot.wiki/v1` 联调时，`.env.example` 默认选用该网关已验证支持图片输入和 JSON 输出的 `codex/gpt-6.1-sol`。如需更换模型，可在管理台「集成中心 → 模型平台配置」直接保存文本、视觉、验收和兜底模型；网页配置优先于 `.env`，留空则回退到 `LLM_MODEL` / `LLM_VISION_MODEL` / `LLM_TEXT_MODEL`。所有 OpenAI 兼容调用失败时会自动重试兜底模型，默认 `devin/swe-2-1`。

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

### 无线 ADB 真机（小米/红米示例）

手机与服务器在同一家庭局域网，手机不挂代理。先用 USB 插入服务器，开启开发者模式和 USB 调试，然后在宿主机执行：

```bash
./scripts/setup_wireless_adb.sh
```

脚本会自动检测已授权 USB 设备、执行 `adb tcpip 5555`、读取手机 Wi-Fi IP、测试 `adb connect`，并打印可直接复制的 `.env` 配置段。手机重启后无线 ADB 可能失效，需要重新插 USB 执行一次。

脚本打印的 `.env` 示例：

```env
PUBLISHER_TYPE=adb
ADB_SERIAL=192.168.1.23:5555
ADB_KEYS_DIR=/opt/apps/clipforge/data/adb-keys
PUBLISH_MODE=draft
PHONE_SCREEN_URL=http://127.0.0.1:8001
```

建议冷启动先用 `draft`：自动选片、填文案/标签/封面，最后只点「存草稿」。稳定后再切换 `direct`。为防止未审内容被公开发布，`direct` 渲染后默认停在“成片可发布”，需要人工检查后手动点击发布；只有明确设置 `ALLOW_UNREVIEWED_DIRECT_PUBLISH=true` 才会恢复渲染后自动公开发布。`direct` 受作息窗口、平台随机冷却和每平台每日上限保护。发布前必须先在手机上人工登录抖音/快手/小红书；抖音登录缺失时任务会以明确错误中止，可通过「手机实时屏幕」网页远控完成登录和验证码。

USB 设备可在 `docker-compose.yml` 中按服务器实际情况补充 `/dev/bus/usb` 设备挂载；无线 ADB 不需要 USB 挂载。

## 自动发现与发布安全开关

推荐源默认使用 Dailymotion 公开 API 订阅 Courtroom Reality、CourtCaseUSA、Policecam Justice、Legal Oddities 等海外法庭、执法调解和法律奇闻频道，在服务器仅配置 `INGEST_PROXY` 时即可抓取和下载；YouTube 源仍可手动添加，但当前 YouTube 风控通常还需要 `YTDLP_COOKIES_PATH` 与可用 JavaScript runtime。

```env
DISCOVER_AUTO_ENQUEUE=false  # true 后高分候选自动制作,仍受 DAILY_AUTO_JOB_LIMIT 限制
AUTO_APPROVE_GREEN=false     # true 后自愈全绿灯免审,红灯仍强制人工审片
PUBLISH_MODE=draft           # draft 存草稿;direct 公开发布(默认仍需人工点发布)
ALLOW_UNREVIEWED_DIRECT_PUBLISH=false # true 才允许未人工审阅直接公开发布
PUBLISH_DRAFT_IGNORE_WINDOW=true  # false 后 draft 也严格受作息窗口限制
PUBLISH_COOLDOWN_MIN_SEC=900
PUBLISH_COOLDOWN_MAX_SEC=1800
DAILY_PUBLISH_LIMIT_PER_PLATFORM=2
TZ=Asia/Shanghai              # 发布作息窗口按此时区解释
PUBLIC_BASE_URL=https://clipforge.example.com  # 飞书卡片里的审片台链接
```

发布记录按平台和任务独立保存；抖音成功、小红书失败时，只重试小红书，不会重复发布抖音。

## 集成中心与飞书通知

管理台顶部导航新增「集成中心」。在飞书群「设置 → 群机器人」创建自定义机器人后，直接把 Webhook 粘贴到 `/integrations` 并保存，无需登录服务器修改 `.env`；保存后只在页面显示脱敏地址，可一键发送测试消息，也可清除网页配置。网页配置优先于 `FEISHU_WEBHOOK_URL` 环境变量，文件保存在 `data/integration_settings.json` 并使用 `0600` 权限。

飞书通知覆盖：等待人工审片、成片渲染完成、发布流程结束、风控/异常。`PUBLIC_BASE_URL` 会用于生成可点击的任务链接。

顶部「闲鱼助手」是后续自动回复、采货、订单/售后提醒的预留功能区；当前仅展示规划，不会读取或操作闲鱼账号。

## A/B 内容方向测试

管理台顶部新增「A/B 测试」。每组测试固定创建 A、B 两个方向样片：分别粘贴一个海外素材链接并选择方向，系统会为两条任务写入不同的创作提示词，随后并排展示生成状态、钩子、封面和成片；人工看完后可把其中一组标记为胜者。当前内置方向包括：

| Key | 方向 | 主要用途 |
| --- | --- | --- |
| `curiosity` | 世界怪事/原创图解 | 地理 bug、荒诞发明、奇怪规则和反直觉现实 |
| `court` | 法庭/执法纪实 | 冲突、证据、裁决和结果争议 |
| `drama` | 短剧/剧情反转 | 身份误会、复仇、背叛、强反转 |
| `reality` | 真人秀/冲突观察 | 规则、反应、结果反差和站队评论 |
| `satisfying` | 解压修复/工厂爽感 | 前后反差、关键过程、最终效果 |
| `animal` | 动物/自然奇闻 | 反常行为、救助介入、结果 |

A/B 页面只生成样片，不改变线上自动发布策略。若处于内容方向试验期，推荐设置：

```env
AUTOMATION_PAUSED=true
DISCOVER_AUTO_ENQUEUE=false
PUBLISH_PLATFORMS=
```

这样定时抓源和后台自动发布都会暂停；手工提交的任务仍会进入队列并完成制作，便于在 `/ab` 验收。


## 世界怪事原创图解

管理台主导航「世界怪事」是当前的低侵权主线。它不下载影视片段、不搬运他人视频，而是从人工核对的事实题库生成原创图解视频：

- 首个内置选题是「被国界切碎的小镇」（Baarle-Hertog / Baarle-Nassau），关键事实受官方旅游资料和欧盟地区资料约束，页面会展示来源链接。
- 文本模型只能基于事实约束写 8-10 个中文场景：第一段直接给视觉谜题，中段解释历史因果和现实影响，至少两段显式输出独立观点且覆盖后半段。
- 独立验收检查可靠来源数量、观点数量和观点分布；红灯会在进入配音前阻断，避免只做冷知识复述。
- 渲染层使用 Pillow 自制深色视觉体系：地图嵌套、穿屋国界、历史时间线、日常生活碎片和观点图形，再用 FFmpeg 做轻微横移动态；输出 1920x1080 `output/video_16x9.mp4`。
- 同时生成横屏母版 `cover_16x9.jpg`、抖音/快手竖版 `cover_9x16.jpg`、小红书 `cover_3x4.jpg` 和可编辑发布文案，复用现有审片、真机发布、发布后锁屏链路。

开发与验收仍然使用 `LLM_PROVIDER=mock`、`TTS_PROVIDER=mock`、`PUBLISHER_TYPE=mock`；mock 文本模型会回退到内置人工事实脚本，真实 FFmpeg 端到端测试会验证横屏视频、音频和三尺寸封面。

## 剧集精剪长解说

剧集下载完成后，在「剧集下载」队列点击「导入并精剪长解说」即可创建长视频任务。长解说流水线与短视频分镜分离：

- 输入使用云端下载的 16:9 单集和英文 `.srt` 字幕，任务类型为 `pipeline_type=longform`；电影下载完成后自动切成「上/中/下」三段并分别建立长解说任务，每段字幕会重新对齐到本段零点。
- 文本模型根据精确剧情时间线生成连续编辑计划：第一段是 4-10 秒不泄底的原声冷开场，正片再按时间线完整讲清因果；`original` 片段保留原片真实音频，`narration` 片段用 `TTS_VOICE=zh-CN-YunxiNeural` 压缩过渡情节，并要求观点型解说显式标记 `viewpoint`，至少两段输出基于剧情的独立判断且覆盖中后段，而不是只复述剧情。重要角色会生成并跨集复用中文代称，避免观众反复记英文长名。
- 切点会自动吸附到邻近字幕起止边界，避免原声从半句中间开始或结束。
- 视觉模型对分段抽样画面做 `keep/censor/skip` 安全审核；可见血腥、裸露或露骨性内容会删除或马赛克，普通争吵、武器或枪声不会被过度遮挡。
- 编辑计划生成后会先经过「剧情独立验收」：确定性规则检查冷开场、全片时间覆盖、结尾缺失、连续解说过长、空泛解说和独立观点不足或全部堆在开头，再由独立验收模型核对因果链、人物代称、关键原声留白、重点剪辑、观点输出、跳脱感和过度压缩。长剧集按 60 秒窗口压缩完整字幕时间线，避免只验收前半集。红灯会阻止自动配音渲染、手动渲染和发布，可在审片页重新验收或按验收意见重新规划。
- 输出 `output/video_16x9.mp4`、横屏母版 `output/cover_16x9.jpg`，以及平台竖版封面 `output/cover_9x16.jpg`（抖音/快手）和 `output/cover_3x4.jpg`（小红书）；「验收中心」汇总所有长解说红灯/绿灯，审片页可查看每段原声/解说计划、下载各尺寸封面并直接播放横屏成片。
- 原声字幕会分批译成中文并使用独立 LLM 调用预算；渲染前发现任何原声字幕缺翻译会直接停止，避免成片前半中文、后半英文。
- 长视频任务可在审片页手动触发真机发布：系统使用 `video_16x9.mp4`，抖音/快手优先使用 `cover_9x16.jpg`，小红书使用 `cover_3x4.jpg`；抖音长视频发布会自动上传竖版封面、填写标题/正文并补充 AI 生成声明。快手真机链路已按实际界面适配相册选片、竖版封面导入、中文文案粘贴和公开发布；小红书和微信视频号仍依赖对应 App 已安装登录及平台长视频权限。
- 整季连续剧小时发布：设置 `SERIES_HOURLY_PUBLISH_EPISODE_COUNT=8` 后，系统会等同一季第 1-8 集全部完成剪辑才排期；电影固定按上/中/下三集作为一组排期。默认 `SERIES_HOURLY_PUBLISH_PLATFORMS=douyin,kuaishou`，每个平台按集数顺序一小时一集，同小时平台之间按 `SERIES_HOURLY_PUBLISH_PLATFORM_GAP_MINUTES` 错开；已成功平台记录会跳过，不会重复发布。

## 剧集云端下载

管理台顶部新增「候选下载」。配置 `TMDB_API_TOKEN`（TMDB API 读取令牌，Bearer 方式）后可按中文/英文名称并行搜索 TMDB，并带 6 小时内存缓存减少重复查询等待；电视剧可一键整部入队，电影（例如「泥面人」）可作为单文件候选入队。也可以手动填写 TMDB ID、季和集数。下载任务进入独立后台队列，不阻塞短视频 Worker，页面会显示解析、视频流、英文音轨、字幕、合并和校验状态。

```env
TMDB_API_TOKEN=<TMDB API 读取令牌>
TMDB_PROXY=http://squid:3128
STREAM_INGEST_PROXY=http://squid:3128
SERIES_DOWNLOAD_DIR=./data/series
SERIES_AUTO_IMPORT=true
SERIES_DOWNLOAD_START_TIME=21:00
SERIES_DOWNLOAD_END_TIME=09:00
SERIES_DOWNLOAD_CONCURRENT_FRAGMENTS=8
```

剧集下载优先直接解析 Vidrift 播放页注入的 `embedMeta`，并使用 `curl-cffi` 模拟 Chrome TLS/HTTP 指纹绕过 Cloudflare 对普通 HTTP 客户端的拦截，避免在轻量服务器运行完整浏览器。视频流和英文音轨会分开下载再由 FFmpeg 合并，防止只保存无声视频流；HLS 分片按 `SERIES_DOWNLOAD_CONCURRENT_FRAGMENTS` 并发下载（默认 8），英文字幕会统一转成 `.srt`。产物保存在 `data/series/<series-slug>/Sxx/`，网页可直接打开校验。候选下载只在 `SERIES_DOWNLOAD_START_TIME`-`SERIES_DOWNLOAD_END_TIME`（默认 21:00-次日 09:00，按服务器 `TZ`，生产为 Asia/Shanghai）执行；白天可以搜索并把电视剧/电影加入候选，但不会启动新下载。到达 09:00 后正在下载的任务会暂停回队列，下一个夜间时段自动续下。搜索结果的电视剧可一键下载 TMDB 正式季的全部集数，电影作为单文件候选入队；队列按点击下载顺序执行，可在页面将整个候选插队优先。`SERIES_AUTO_IMPORT=true` 时，同一部剧/电影的全部文件下载完成后才按点击顺序批量创建长解说精剪任务并进入主 Worker；设为 `false` 时，手动导入按钮也会等整部下载完成且不违反剪辑顺序后才开放。若直连源站失败，生产服务器建议保持 `STREAM_INGEST_PROXY=http://squid:3128`；若 TMDB 元数据/海报直连失败，可设置 `TMDB_PROXY=http://squid:3128`，系统会先直连、失败后再走该显式代理。

## 戴尔 Ubuntu 服务器部署/更新

服务器新站规范要求项目位于 `/opt/apps/clipforge`，公开 HTTP 只绑定 `127.0.0.1`，并用 `home-site` 自动挂载通配 DNS 与 HTTPS。一次性部署或更新：

```bash
sudo mkdir -p /opt/apps/clipforge
sudo chown ops:ops /opt/apps/clipforge
cd /opt/apps/clipforge
git pull --ff-only
cp .env.example .env  # 首次部署才执行；已有 .env 不要覆盖密钥
# 按服务器实际网络设置:DOCKER_EXTERNAL_NETWORK=devpilot_default 或 devpilot
# 生产 .env 中设置 CLIPFORGE_HOST_PORT=18081,避免 compose 文件更新后端口回退
sudo docker compose up -d --build
curl -I http://127.0.0.1:18081/
sudo home-site add clip 18081
curl -I https://clip.aipilot.wiki/
```

如果端口或域名已在 `home-site list` 中存在，用 `sudo home-site update clip <端口>` 切换。不要将数据库、代理或未加 Basic Auth 的管理台直接公开。

真机闭环一步到位：

```bash
cd /opt/apps/clipforge
./scripts/setup_wireless_adb.sh
# 把脚本输出的 PUBLISHER_TYPE/ADB_SERIAL/ADB_KEYS_DIR/PHONE_SCREEN_URL 写入 .env
sudo docker compose --profile phone up -d
# 8001 默认仅本机;如需公网接管,先创建 ws-scrcpy-web 管理员并配置 allowedHosts/frameAncestors,再挂载 HTTPS 域名
```

容器不设置全局代理，仍然通过 Docker 外部网络直连 `http://new-api:3000/v1`；只有抓源/下载使用 `INGEST_PROXY=http://squid:3128`。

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
