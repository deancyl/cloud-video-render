# 更新日志（Changelog）

> 用大白话讲清楚每个版本「用起来顺在哪」，同时附上对应的底层技术细节，方便排查与二次开发。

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
