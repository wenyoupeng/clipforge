# ClipForge

ClipForge MVP 是运行在单台 Ubuntu 24.04 服务器上的 Docker 化短视频二创工作台。它把海外产品 16:9 横屏视频加工为 9:16 竖屏成片（抖音/快手）和 3:4 小红书封面。

一期核心链路：入库 → 确定性切镜 → 多模态分镜 → 逐句配音 → 有界节奏自愈 → 人工审片 → FFmpeg 渲染。

## 快速开始（Docker）

```bash
cp .env.example .env
docker compose up --build
```

打开 <http://localhost:8000>。配置 `WEB_AUTH_USER` 与 `WEB_AUTH_PASS` 后会启用 HTTP Basic Auth。Compose 默认只绑定 `127.0.0.1`；远程访问请放在 HTTPS 反向代理之后，或使用 SSH 端口转发，避免 Basic Auth 凭据走明文 HTTP。

## 本地开发（无需外部 API Key）

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
# .env 默认 LLM_PROVIDER=mock、TTS_PROVIDER=mock
pytest
uvicorn clipforge.web.app:create_app --factory --reload
```

## 验证命令

```bash
ruff check .
ruff format --check .
mypy src/
pytest
```

`tests/test_render_e2e.py` 使用真实 FFmpeg 合成测试素材并执行完整 9:16 渲染与 3:4 封面生成，不依赖网络和外部模型。

## 配置

见 `.env.example`。`mock` 模式可完整跑通流水线；正式环境可将 `LLM_PROVIDER` 改为 `openai_compat`，并配置标准 OpenAI 兼容视觉接口。TTS 支持 `edge_tts`、`dashscope_cosyvoice`、`openai_tts` 与 `mock`。

## 数据与状态

任务文件保存在 `data/jobs/<job_id>/`，SQLite 数据库为 `data/clipforge.db`（WAL 模式）。失败任务可在网页中从失败步骤断点重试，已完成的下载、切镜、分镜和配音不会重复执行。
