# cloud-video-render (v1.2.0)

结合 `/gemini-web`（AI 净图与 I2V 动态镜头补齐）、`/colab`（线上 GPU/CPU 三级弹性渲染）与 **Google Drive API v3**（多账号隔离持久化与成片回传）的线上离线视频渲染工具，并打包为独立 Antigravity 插件 `/cloud-video-render`。

## 作为 Antigravity 独立插件安装与升级

本工具源码保留在工作区 `tools/cloud-video-render/`，与 `colab`、`gemini-web` 插件完全解耦。日常安装或升级热更新只需运行：

```powershell
# 一键初始化 .venv、同步插件包到 ~/.gemini/config/plugins/cloud-video-render/ 并执行 doctor 体检
.\install.ps1
```

安装后可在 Antigravity 的 Customizations 页面中随时开启、关闭或卸载，无需手动编辑 `~/.gemini/config/config.json`。

## v1.2.0 核心特性

1. **真正线上离线托管 + Pro 云端自毁**：本地打包并上传素材包到 Google Drive 后，Colab 通过 `nohup` 脱离 Jupyter Kernel 在后台渲染，本机可随时断开/休眠；Pro 账号默认开启 `--self-destruct`，成品与日志确认落盘 Google Drive 后由云端无头自毁 VM 避免空转扣费。
2. **多账号 `cost_aware` 调度 + 三级 CPU 弹性兜底**：
   - 未传 `--account` 时自动按 `cost_aware` 调度（`CPU`/`T4` 优先 Free 账号，`L4`/`A100`/`H100` 自动走高 CCU Pro 账号并支持低水位保护）。
   - `--upscale none` 时若遇 Free `T4` `HTTP 503`/`429`/冷却，支持 `Free T4 -> 健康 Pro T4 -> Free CPU (cvr-cpu + libx264)` 自动无缝降级；日常无超分或 `--mini` 冒烟也支持直接 `--gpu CPU`（兼容 `NONE`/`NULL` 归一化）。
   - `drive_quota_projects` 按账号隔离并自动启用各自 GCP 项目的 `drive.googleapis.com`；可通过 `locked_drive_prefixes` 将指定账号网盘读写强制隔离在 `colab/cloud-video-render/<job_id>/`。
3. **动态 `eta_sec` 进度追踪与日志降噪**：Drive `status.json` 实时更新 `completed_segments`/`total_segments`、`completed_frames`/`total_frames`、`fps_effective` 与动态 `eta_sec`；云端自动静默 `urllib3`/`requests`/`PIL` 噪声日志与 tqdm/ANSI。
4. **防误杀并行会话保护**：仅复用 `cvr-*` 命名且硬件匹配的托管会话；同账号运行 `asr-task`/`video-task` 等其他任务时默认拒杀并提示冲突（仅显式传 `--force-replace` 才替换）。
5. **1:1 复刻 V14 Beta2 渲染管线 + 可选 CUDA AI 增强**：
   - `--upscale realesrgan`：纯 PyTorch `RealESRGAN_x4plus_anime_6B` FP16 GPU 超分（720p -> 1080p，开启时禁止降级 CPU）。
   - `--lipsync wav2lip`：人脸检出率阈值守卫（低于 60% 时平滑回退至 V14 2D 锚点口型引擎）。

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
