# cloud-video-render (v2.0.1)

> 完整更新记录（大白话 + 技术细节）请查看 [CHANGELOG.md](./CHANGELOG.md)。

结合 `/gemini-web`（可选 AI 净图与 I2V 动态镜头补齐）、`/colab`（常驻 NDJSON 桥接池 + GPU/CPU 三级弹性渲染 + 0-CCU 排卡）、**Google Drive API v3**（多账号隔离持久化 + 3 态授权引导）与 **独立桌面 Studio（GUI + 右下角托盘 + 3 张傻瓜渲染预设卡）** 的线上离线视频渲染工具，并打包为独立 Antigravity 插件 `/cloud-video-render`。

## 快速启动独立桌面端（零黑框 + 右下角托盘）

```powershell
# 1. 一键初始化 .venv、安装依赖、同步插件并体检
.\install.ps1

# 2. 双击或运行纯 ASCII 脱钩引导器启动独立桌面窗口（默认 http://127.0.0.1:18815）
wscript.exe .\run-gui.vbs
```

## v2.0.x 核心特性

1. **独立桌面 Studio + 右下角托盘 + 3 张傻瓜预设卡**：
   - 首页仅呈现 **⚡ 零成本快速出片 / 🎬 高清 AI 增强成片 / 🗣️ 数字人口型成片** 3 张场景卡，底部实时摘要条联动展示，专业参数折叠收纳；
   - 托盘明确区分 **「退出桌面端（保留离线云渲染）」** 与 **「释放云端 GPU（停止全部算力）」**；内置脏表单守卫、增量防打断日志与旧后台热更新提醒（`buildStale`）。
2. **P0 内核层全面加固**：
   - 升级 `--serve` 常驻 NDJSON 桥接池 + `CREATE_NO_WINDOW` + 传输层断连自动淘汰重建，消除每次 RPC 冷启与黑框闪烁；
   - 接通 `colab-bridge` 的 `wait_timeout_sec`（`--wait-for-gpu` 0-CCU 排卡）、`adopt_runtime`、`ErrorInfo` 精准错误码（`NO_RUNTIMES`/`ACCOUNT_DENYLISTED`）与 404 会话轮换；
   - 修复 `--lipsync wav2lip` 禁止降级 CPU 的守卫；Drive API 自动启用失败时提供 3 态浏览器直达引导（`CREATE_GCP_PROJECT` / `ACCEPT_GCP_TOS` / `ENABLE_DRIVE_API`）；`doctor` 内置零子进程 `google-colab-cli >= 0.8.1` 版本门禁。
3. **真正线上离线托管 + Pro 云端自毁 + 多账号硬隔离**：
   - 提交后即可关闭本地窗口或关机；Pro 账号默认 `--self-destruct` 完片落盘 Drive 即云端无头自毁止费；支持通过 `locked_drive_prefixes` 将指定账号网盘严格隔离在 `colab/cloud-video-render/<job_id>/`。

## 快速使用

```powershell
# 1. 环境体检（可指定 --account 并可选 --init-drive-folder）
.\run.ps1 doctor --account <account_alias> --init-drive-folder

# 2. 生成 V14 Beta2 渲染清单（或 --mini 生成 2 段测试清单）
.\run.ps1 init-v14-manifest

# 3. (可选) 调用 gemini-web-bridge 补齐缺失素材
.\run.ps1 prepare-assets --manifest data\v14_beta2_manifest.json

# 4. 提交线上离线渲染（省略 --account 走 cost_aware 自动路由）
.\run.ps1 submit --manifest data\v14_beta2_manifest.json --gpu T4

# 5. 随时查询进度（直接读取 Google Drive）
.\run.ps1 status --job <job_id>

# 6. 从 Google Drive 拉取成品 MP4 与日志
.\run.ps1 pull --job <job_id>

# 7. 手动释放 Colab 运行时（Pro 开启 --self-destruct 时完成后自动释放）
.\stop.ps1 --job <job_id>
```

## 创建桌面快捷方式

```powershell
# 同时在工具目录与 Windows 桌面生成零黑框快捷方式（带专属多尺寸图标）
.\create-shortcut.ps1 -AlsoDesktop
```
