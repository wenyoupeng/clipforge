# Agent Notes

- 本项目是一期 MVP：单进程 FastAPI、SQLite WAL、单线程后台 Worker，不引入 Redis/Celery。
- 无外部 Key 的开发与测试必须使用 `LLM_PROVIDER=mock` 和 `TTS_PROVIDER=mock`。
- 修改后至少运行：`ruff check .`、`ruff format --check .`、`mypy src/`、`pytest`。
- Web 审片台只使用 FastAPI + Jinja2 + 原生 HTML/JS，不引入 React/Node 打包链。
- 渲染必须保留 16:9 主画面完整宽度，严禁为了填满 9:16 裁切左右画面。
