# Agent Notes

- 本项目是单服务器全闭环系统：单进程 FastAPI、SQLite WAL、单线程后台 Worker/Scheduler，不引入 Redis/Celery。
- 无外部 Key 的开发与测试必须使用 `LLM_PROVIDER=mock`、`TTS_PROVIDER=mock`、`PUBLISHER_TYPE=mock`。
- 每次结束任务前必须执行：`ruff check . --fix && ruff format . && ruff check . && ruff format --check .`。
- 提交前必须确保 `ruff check .`、`ruff format --check .`、`mypy src/`、`pytest` 全部通过。
- 禁止 `git commit --no-verify`，严禁滥用 `# noqa` 或放宽质量规则。
- Web 管理台只使用 FastAPI + Jinja2 + 原生 HTML/JS，不引入 React/Node 打包链。
- 渲染必须保留 16:9 主画面完整宽度，严禁为了填满 9:16 裁切左右画面。
- `ffmpeg`、`yt-dlp`、`adb` 子进程一律传参数列表且不使用 shell。
- 安卓真机只连国内家庭 Wi-Fi，严禁给手机流量挂代理；中文输入必须使用 uiautomator2/剪贴板，严禁 `adb shell input text`。
