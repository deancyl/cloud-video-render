# Iteration Log — cloud-video-render

## v2.0.2
- **防 GPU 空转止费与子进程全链路超时**：
  - `main.py:submit_job_detached()` 增加新开 GPU 节点异常自动回滚释放（`launcher.stop_runtime()`），复用的已有节点不误杀。
  - `worker/audio_viseme.py`、`worker/cloud_engine.py`、`worker/worker_bootstrap.py` 所有 FFmpeg 与 `pip install` 调用补齐显式超时保护，关键 `except Exception: pass` 改为可读 `logger.debug()` 日志。
- **去硬编码与 `.gitignore` 加固**：
  - 移除 `packager.py` 个人音频路径及 `main.py`/`gui_server.py`/`config.example.json` 本机路径与账号硬编码；`.gitignore` 增补 `data/cvr-profile/`、`data/edge-profile/`、`config/config.json`、`*.mp4`、`*.wav`。
- **模块化拆分与测试加固**：
  - `gui_server.py` 拆分出 `routes_accounts.py` 与 `routes_jobs.py`；`worker/cloud_engine.py` 抽离 `worker/audio_viseme.py` 并同步纳入 `upload_worker_files()` 清单。
  - 清理全部未使用顶层导入，新增 3 组 TDD 回归测试（`23/23` 全通过）。

## v2.0.1
- 桌面端体验闭环（中文文件框 UTF-8 + `TopMost`、`gui_runtime.json` 动态端口、300s 排卡独立 worker、Drive 同步防假 409、弹窗内 3 态反馈、路径穿越与 XSS 防护、`CHANGELOG.md`）。

## v2.0.0
- 独立桌面 Studio（FastAPI + 3 张傻瓜预设卡 + 系统托盘 + 桌面快捷方式）与常驻 NDJSON 桥接池。

## v1.2.0 / v1.1.0 / v1.0.0
- 三级算力弹性降级、动态 ETA、多账号路由、Pro 无头自毁与跨平台 V14 Beta2 离线渲染引擎。
