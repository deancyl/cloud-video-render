# 更新日志（Changelog）

> 用大白话讲清楚每个版本「用起来顺在哪」，同时附上对应的底层技术细节，方便排查与二次开发。

---

## v2.0.2（防 GPU 空转止费、防永久卡死、彻底去硬编码与架构瘦身）

这一版基于全系列只读自查复核，把最容易“悄悄烧额度”或“云端卡死不退出”的底层暗伤一次性补齐，并把核心大文件拆成更清爽的模块，后续维护和二次开发都更省心。

### 1. 不再白烧 Pro 额度，云端命令不再永久卡死
- **提交中途失败自动回收新开的云端 GPU，绝不空转扣费**：
  - *人话*：以前如果刚抢到一张 Pro 显卡，结果后面 Google Drive 没开权限、本地素材缺文件或上传断网报错了，这张卡可能还傻傻挂在云端继续计费。现在只要是本次新开的卡，中途任何一步失败都会自动立刻关停释放；如果是复用原本就在跑的卡，则绝不会误杀。
  - *技术细节*：`main.py:submit_job_detached()` 将 `allocate_runtime_with_fallback()` 之后的 Drive 预检、打包、上传与 `launch_detached_worker()` 全部纳入 `try ... except Exception` 保护；捕获异常且 `not alloc["runtime_reused"]` 时自动调用 `launcher.stop_runtime()` 回收并记录告警日志。
- **所有 FFmpeg 与依赖安装子进程加上硬超时兜底**：
  - *人话*：不管是云端装包还是 FFmpeg 音频转码、主视频编码、最终混音，都不会因为异常素材或网络抖动无限期挂死。
  - *技术细节*：`worker/audio_viseme.py`（音频重采样 `timeout=300`）、`worker/cloud_engine.py`（`proc.wait(timeout=max(600, int(total_dur * 20)))` 超时强杀、混音 `timeout=max(300, int(total_dur * 10))`）与 `worker/worker_bootstrap.py`（`pip install` `timeout=300`）全部补齐超时保护，同时将静默 `except Exception: pass` 改为可读的 `logger.debug()` 日志。

### 2. 零硬编码残留与隐私防线加固
- **彻底清掉个人路径与默认账号硬编码**：
  - *人话*：新机器或分享给别人用时，不会再莫名其妙去读作者本机的某个音频文件或个人账号名，缺少路径时会直接给出清晰提示。
  - *技术细节*：移除 `packager.py` 的硬编码个人音频路径（改为支持 `--master-audio`、`CVR_MASTER_AUDIO` 环境变量或工作区约定 `master_vo.wav`）、移除 `main.py` / `gui_server.py` / `config.example.json` 中的本机路径与个人账号回退；补齐 `.gitignore` 对 `data/cvr-profile/`、`data/edge-profile/`、`config/config.json`、`*.mp4`、`*.wav` 的覆盖。

### 3. 核心模块拆分解耦与测试加码
- **桌面服务与渲染引擎按职责拆分，对外接口 100% 兼容**：
  - *人话*：把原来塞在一个文件里的几百行路由和音频嘴型算法拆分成独立清晰的小模块，改功能不容易互相牵连，云端打包上传也已自动带上新模块。
  - *技术细节*：
    - `gui_server.py:create_app()` 拆出 `routes_accounts.py`（OAuth/停卡/Drive 体检）与 `routes_jobs.py`（Manifest/任务提交/状态/拉片/停机/打开目录）两个 FastAPI `APIRouter`，主工厂函数大幅瘦身；
    - `worker/cloud_engine.py` 抽离 `worker/audio_viseme.py`（音频重采样、嘴型包络分析与 2.5D 嘴部合成）并保持符号重导出，同步更新 `main.py:upload_worker_files()` 远端上传清单；
    - 清理全仓未使用顶层导入，新增 3 个 TDD 回归单测（GPU 失败回滚、无硬编码音频校验、拆分模块上传清单校验），全套单测扩充至 **23/23** 全通过。

---

## v2.0.1（桌面端体验闭环、并发解耦与安全加固）

这一版基于全仓库 `/ponytail-audit` 深度审计，把桌面端从“能跑起来”彻底打磨成“怎么点都顺手、不乱码、不卡死、不误拦”。

### 1. 桌面端操作顺滑度大幅提升
- **中文路径选文件不再乱码，选择框不再藏到窗口后面**：
  - *人话*：在中文目录下点「浏览…」选 `manifest.json`，文件框会直接弹在最前面，选完后中文路径完好无损。
  - *技术细节*：`POST /api/manifests/pick` 在 PowerShell 中显式设置 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8`，用 `TopMost = $true` 隐藏 WinForms `Form` 做父窗体，Python 端改用 `utf-8 -> gbk -> cp936` 多编码容错解码。
- **端口 18815 被占时自动换端口，双击快捷方式也能精准唤醒**：
  - *人话*：就算默认端口 18815 被别的软件占了，双击桌面图标依然能正常启动，再点一次也会直接把原窗口置顶，不会静默闪退。
  - *技术细节*：`desktop_shell.py` 新增 `data/gui_runtime.json` 原子读写与退出清理；`run-gui.vbs`（纯 ASCII 无 BOM）移除硬编码 `--port 18815`，启动前优先读取动态端口并探测 `/api/health`，单实例互斥唤醒同步适配。
- **选高清超分 / 数字人排卡 5 分钟，不再卡死账号体检和紧急停卡**：
  - *人话*：点击「高清 AI 增强成片」或「数字人口型成片」遇到无卡排队（默认 300s 0-CCU 排卡）时，界面照样可以点账号体检、查任务或点托盘释放其他 GPU。
  - *技术细节*：`ColabLauncher._call_bridge(..., isolated=True)` 为 `wait_timeout_sec > 0` 的 `create_runtime` 启用独立临时 worker 并在 `finally` 回收，不再长时间占用共享 `RLock`；同时补全 `_PersistentBridgeWorker.close()` 的 `stdout` 管道关闭，彻底消除句柄泄漏。
- **关机回来离线任务自动同步进度，告别“假 409 冲突”和灰按钮**：
  - *人话*：离线渲染在云端跑完后，重新打开软件会自动把进度刷到 100% 并点亮「拉回本地 MP4」，再提新任务也不会被早就跑完的旧任务误拦。
  - *技术细节*：`GET /api/jobs?sync_running=true` 增加 12 秒冷却与单飞锁自动核验本地 `running` 任务；`POST /api/jobs/submit` 在触发 `409 ACTIVE_JOB_CONFLICT` 前先强制向 Drive 核验一次远端 `status.json`，已完结任务自动落盘放行；同时解除 `formDirty` 对右侧任务刷新的误冻结。
- **账号弹窗内直接看到 Drive 体检结果，所有失败都有明确提示**：
  - *人话*：在「账号与网盘体检」弹窗里点「Drive 体检」，通过或需要去开 Drive API 的按钮直接显示在弹窗里（不再被遮罩挡在后面）；登录、拉片、生成清单、停卡失败时顶部红条和弹窗都会明明白白告诉你原因，按钮点击期间带防连点加载态。
  - *技术细节*：`#accountsModal` 新增 `#modalDriveFeedback`，主界面新增可关闭 `#errorBanner`；`gui_server.py` 所有异常分支统一 `logs.append(..., level="error")`；前端按钮统一接入 `withButtonBusy()` 与 `extractErrorMessage()`。

### 2. 安全防线与代码瘦身
- **拦截本地接口路径穿越**：`main.py` 新增 `validate_job_id()`（强正则 `^cvr-[A-Za-z0-9_-]{4,80}$`）+ `is_relative_to()` 边界守卫，阻断 `/api/jobs/{job_id}/*` 越界读写。
- **消除前端 XSS 风险**：`app.js` 新增 `escapeHtml()` 与 `safeHttpsUrl()`，对所有渲染入 `innerHTML` 的动态文本转义，并校验外链必须以 `https://` 开头。
- **零目录污染临时文件**：`DriveClient.upload_bytes_resumable()` 改用系统临时目录 `tempfile.NamedTemporaryFile`，不再在 `Path.cwd()` 留临时文件或因只读目录报错。
- **清理冗余死代码**：删除已由 `allocate_runtime_with_fallback()` 替代的 `select_account_cost_aware()`、零调用的 `get_preset_by_id()`、`GET /api/accounts` 以及未使用的 `drive_preflight` RPC 转发桩。
- **测试加固**：新增真实子进程 `bridge_worker_cli.py --serve` 崩溃自愈测试、路径穿越 400 拦截、`gui_runtime.json` 读写、409 冲突拦截、`isolated` 排卡与零 `cwd` 污染测试，全套单测扩充至 **20/20** 通过。

---

## v2.0.0（独立桌面 Studio、右下角托盘与常驻桥接池）

- **零门槛独立桌面端 + 3 张傻瓜预设卡**：新增 FastAPI 桌面服务（默认 `127.0.0.1:18815`）、Edge/Chrome `--app` 私有 Profile 独立窗口、多尺寸图标与桌面快捷方式（`create-shortcut.ps1 -AlsoDesktop`）；首页内置 **⚡ 零成本快速出片 / 🎬 高清 AI 增强成片 / 🗣️ 数字人口型成片** 3 张场景卡。
- **离线语义安全的系统托盘**：`pystray` 托盘显式区分「退出桌面端（保留离线云渲染）」与「释放云端 GPU（停止全部算力）」。
- **常驻 NDJSON 桥接池与 3 态 Drive 引导**：`bridge_worker_cli.py --serve` 消除每次调用的 Python 冷启动；接通 `google-colab-cli >= 0.8.1` 零子进程版本门禁、`--wait-for-gpu` 0-CCU 排卡、`wav2lip` 禁止 CPU 降级守卫，以及 `CREATE_GCP_PROJECT` / `ACCEPT_GCP_TOS` / `ENABLE_DRIVE_API` 3 态浏览器直达引导。

---

## v1.2.0（三级算力弹性降级与动态 ETA）

- 支持 `NONE`/`NULL`/`CPU` 硬件入参归一化与 `Free T4 -> 健康 Pro T4 -> Free CPU (cvr-cpu + libx264)` 三级弹性降级；开启 `--upscale realesrgan` 时强制禁止降级 CPU。
- 远端引擎新增分段/帧数统计、`fps_effective` 与动态 `eta_sec`，静默第三方 HTTP/PIL 冗余日志。

---

## v1.1.0（多账号路由、防误杀与 Pro 无头自毁）

- 新增多账号 `cost_aware` 调度与账号级 `drive_quota_projects` 自动启用。
- 新增 `RUNTIME_CONFLICT` 防误杀保护（仅复用 `cvr-*` 会话，不经 `--force-replace` 绝不终止异构任务）与 Pro 完片自动云端无头自毁（`remote_self_unassign`）。

---

## v1.0.0（初始版本）

- 发布独立跨平台离线视频渲染引擎（`h264_nvenc` / `h264_mf` / `libx264`）、Google Drive 断点续传、Colab `nohup` 离线托管、可选 `RealESRGAN_x4plus_anime_6B` 超分与 `Wav2Lip` 人脸阈值回退，以及 Antigravity 独立插件包。
