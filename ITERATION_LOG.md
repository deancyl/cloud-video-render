# Iteration Log — cloud-video-render

## v2.0.1
- **桌面端体验闭环与高危断点修复**：
  - `POST /api/manifests/pick` 强制 PowerShell UTF-8 输出编码 + `TopMost = $true` 父窗体 + 多编码安全解码，修复中文路径选择乱码与选择框被遮挡。
  - `desktop_shell.py` 与 `run-gui.vbs` 新增 `data/gui_runtime.json` 动态端口持久化与读取，`run-gui.vbs` 移除硬编码 `--port 18815`，端口冲突自动换绑后双击快捷方式仍可精准唤醒。
  - `ColabLauncher._call_bridge(..., isolated=True)` 为 `wait_timeout_sec > 0` 的 0-CCU 排卡启用独立临时 worker，消除 300 秒排卡对共享 `RLock` 的阻塞，并补全 `stdout` 句柄释放。
  - `GET /api/jobs?sync_running=true`（12s 冷却 + 单飞锁）与 `POST /api/jobs/submit` 409 拦截前远端 Drive 核验，解决已完成离线任务触发假 409 冲突和无法自动点亮拉片按钮的问题。
  - `#accountsModal` 内新增 `#modalDriveFeedback` 直接呈现 Drive 体检通过摘要与 3 态授权按钮；主界面新增 `#errorBanner`，后端所有异常分支统一写日志，前端按钮统一 loading 态防连点。
- **安全加固、精简与测试覆盖**：
  - 新增 `validate_job_id()` 正则与 `is_relative_to()` 边界守卫阻断 `/api/jobs/{job_id}/*` 目录穿越；前端新增 `escapeHtml()` 与 `safeHttpsUrl()` 消除 `innerHTML` XSS 风险；`DriveClient.upload_bytes_resumable()` 改用系统临时目录 `tempfile.NamedTemporaryFile`。
  - 清理废弃的 `select_account_cost_aware()`、`get_preset_by_id()`、`GET /api/accounts` 与未使用的 `drive_preflight` RPC 转发桩。
  - 新增 4 组高风险集成与回归单测（`20/20` 全通过），并补齐 `CHANGELOG.md`。

## v2.0.0
- **P1 独立桌面 Studio + 右下角托盘 + 3 张傻瓜渲染预设卡**：
  - 新增 `desktop_shell.py`、`gui_server.py`、`presets.py` 及 `src/static/{index.html,styles.css,app.js}`，默认监听 `127.0.0.1:18815`（`SO_EXCLUSIVEADDRUSE` + Win32 单实例 Mutex + Edge/Chrome `--app` 私有 Profile）。
  - 首页提供 **⚡ 零成本快速出片 / 🎬 高清 AI 增强成片 / 🗣️ 数字人口型成片** 3 张傻瓜预设卡 + 实时摘要条 + `<details>` 专业折叠区 + 脏表单守卫 + 增量大白话/原始双模日志 + `buildStale` 热更新提醒 + HTTP 409 防冲突二次确认弹窗。
  - 新增纯 ASCII 无 BOM 脱钩引导器 `run-gui.vbs`、桌面快捷方式脚本 `create-shortcut.ps1` 与多尺寸图标 `assets/logo.ico`；托盘显式分流「退出桌面端（保留离线云渲染）」与「释放云端 GPU（停止全部算力）」。
- **P0 内核层全面加固**：
  - 新增 `bridge_worker_cli.py`，将 `colab_launcher.py` 升级为 `--serve` 常驻 NDJSON 桥接池 + `os.dup(1)` 隔离 + `CREATE_NO_WINDOW` + `is_transport_error()` 断连重建。
  - 接通 `colab-bridge` 的 `wait_timeout_sec`（`--wait-for-gpu` 0-CCU 排卡）、`adopt_existing`、`ErrorInfo` 错误码（`NO_RUNTIMES`/`ACCOUNT_DENYLISTED`）与 404 会话轮换；修复 `--lipsync wav2lip` 禁止降级 CPU 的守卫。
  - 升级 `drive_client.py` 补齐 3 态浏览器直达引导（`CREATE_GCP_PROJECT`/`ACCEPT_GCP_TOS`/`ENABLE_DRIVE_API`）与网络断连重建；`doctor` 纳入零子进程 `google-colab-cli >= 0.8.1` 版本门禁。

## v1.2.0
- 新增硬件入参归一化（`NONE`/`NULL`/`CPU` -> `CPU`）与三级算力弹性降级（`Free T4 -> 健康 Pro T4 -> Free CPU (cvr-cpu + libx264)`），支持 `--no-cpu-fallback`；开启 `--upscale realesrgan` 时禁止降级 CPU 并返回 `GPU_UNAVAILABLE_FOR_UPSCALE`。
- `cloud_engine.py` 与 `worker_bootstrap.py` 新增实时分段/帧数统计、`fps_effective`、`elapsed_sec` 与动态 `eta_sec` 输出。
- 静默远端 `urllib3`/`requests`/`PIL`/`googleapiclient` 冗余日志；清理源码 UTF-8 BOM 并同步独立插件包至 `1.2.0`。

## v1.1.0
- 新增多账号 `cost_aware` 调度与 `drive_quota_projects` 账号级 GCP Drive 配额自动启用。
- 新增 `RUNTIME_CONFLICT` 并行会话防误杀保护（仅复用 `cvr-*` 会话，未传 `--force-replace` 绝不终止其他任务）。
- 新增 Pro 账号默认云端无头自毁（`--self-destruct` -> `remote_self_unassign`）及 `oauth_cred.json` 覆写销毁。

## v1.0.0
- 初始发布独立跨平台 V14 Beta2 渲染引擎（`h264_nvenc` / `h264_mf` / `libx264`）、Google Drive 断点续传、Colab `nohup` 离线托管、可选 `RealESRGAN_x4plus_anime_6B`（纯 PyTorch）与 `Wav2Lip` 人脸阈值平滑回退，并打包为 Antigravity 独立插件。
