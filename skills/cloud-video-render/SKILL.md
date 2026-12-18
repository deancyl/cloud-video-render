---
name: cloud-video-render
description: >-
  Orchestrate offline multi-segment cloud video rendering from a manifest using /gemini-web
  (optional asset fill), Google Colab GPU (detached nohup + h264_nvenc + Pro headless self-destruct
  + optional Real-ESRGAN/Wav2Lip), and Google Drive persistence. Use when the user invokes
  /cloud-video-render or asks to render a storyboard/manifest on Colab, run offline cloud rendering,
  check Drive render status, or pull finished MP4s. Do NOT use for single-video post-processing
  (denoise/4K upscale/60fps interpolation); use /colab-video for that.
---

# `cloud-video-render` — 线上离线视频合成渲染工作流

本技能驱动独立隔离工具 [cloud-video-render](../../README.md)，负责把多轨分镜 `manifest.json` 打包并在 Google Colab GPU 上**离线脱钩渲染**，成品自动回传 Google Drive。

## 职责边界与插件分工

| 插件 / 技能 | 核心职责 | 典型输入与产出 |
| :--- | :--- | :--- |
| `/gemini-web` | 可选 AI 素材生成与修图 | 文生/垫图生成净图关键帧或单段 I2V 视频 |
| **`/cloud-video-render`** | **多轨合成 + 线上离线托管 + Drive 持久化** | `manifest.json` -> `1080P MP4` + `render.log` |
| `/colab` | 底层多账号与 CPU/GPU 运行时管理 | 账号绑定、配额查看、通用计算 |
| `/colab-video` | 已有单视频画质后处理（非分镜合成） | 单支 MP4 -> 降噪 / 4K 超分 / 60fps 补帧 |

## 核心原则（含多账号与防误杀保护）

1. **默认离线脱钩提交**：不带 `--wait` 提交后立刻返回 `job_id` 与 Google Drive 链接；本地可随时关机或断网，后续用 `status` / `pull` 直接读取 Google Drive。
2. **`cost_aware` 三级算力降级（不写死账号）**：
   - 未传 `--account` 时自动按 **`cost_aware`** 路由：标准 `T4` 优先 Free 账号，`L4`/`A100`/`H100` 优先高 CCU 的 Pro 账号（`A100`/`H100` 受低 CCU 水位保护）。**凡使用 Pro 账号执行 GPU 渲染时默认统一传 `--gpu L4`**（未经确认禁升 `A100`/`H100`/`G4`，也不默认开 `T4`）。
   - **三级弹性兜底**：当 `--upscale none`（标准 2D 合成 / `--mini` 冒烟验证）且 Free `T4` 遭遇 `HTTP 503`/`429`/冷却时，按 `Free T4 -> 健康 Pro L4 (自动自毁) -> Free CPU (cvr-cpu + libx264)` 自动降级，**0 成本且不触发 GPU 限流**；日常 `--mini` 冒烟或无超分渲染也可直接传 `--gpu CPU`（兼容 `NONE`/`NULL` 归一化）。
   - 若开启 `--upscale realesrgan` 或 `--lipsync wav2lip`，**禁止降级 CPU**，可传 `--wait-for-gpu <秒数>`（如 `300`）走 0-CCU 低频排卡，无可用 GPU 时快速失败；需禁 CPU 兜底可传 `--no-cpu-fallback`。
3. **Pro 离线自动自毁（`--self-destruct`）**：
   - Pro 账号默认开启云端自毁：成片与日志确认落盘 Google Drive 后，Worker 在云端自动执行无头 `unassign` 销毁 VM，绝不空转烧 CCU；Free 账号默认保留实例（可用 `--no-self-destruct` / `--self-destruct` 覆盖）。
4. **防误杀并行会话保护**：
   - 仅复用 `cvr-*` 命名且硬件匹配的托管会话；若同账号正运行 `asr-task` / `video-task` 等其他任务，默认抛出 `RUNTIME_CONFLICT` 中止并上报，**未经用户明确同意严禁擅自加 `--force-replace`**。
5. **存储与多账号目录硬隔离**：
   - 存储跟随算力账号；可通过 `drive_root_paths` / `locked_drive_prefixes` 将指定账号网盘读写强制隔离在 `colab/cloud-video-render/<job_id>/` 内，绝不触碰存量目录。
6. **AI 增强与日志静默**：`--upscale realesrgan` 仅建议精修短片/特写（全片默认 `none`）；`--lipsync wav2lip` 在卡通角色人脸 `< 0.60` 时自动平滑回退 2D 锚点口型；云端已默认关闭 tqdm、静默 HTTP/PIL 噪声并清理 ANSI。
7. **动态进度与 `eta_sec` 精准轮询**：`status.json` 实时提供 `completed_segments` / `total_segments`、`completed_frames` / `total_frames`、`fps_effective` 与 `eta_sec`。若用户选择跟进等待，**首次查询 `status` 后应直接按 `eta_sec` 配合 `schedule` 定时复查**，避免高频盲询浪费上下文 Token。

## 独立桌面 Studio（GUI + 右下角托盘）

双击或运行纯 ASCII 脱钩引导器即可无黑框启动独立桌面端（默认 `127.0.0.1:18815`，含 3 张傻瓜渲染预设卡、账号绑定/解绑、3 态 Drive 授权直达引导与托盘「退出桌面端（保留离线云渲染）」/「释放云端 GPU」）：
```powershell
wscript.exe ".\run-gui.vbs"
```

## 标准作业流程 (SOP)

所有命令均通过绝对路径入口调用（跨工作区可直接执行）：
- `$CVR_RUN = ".\run.ps1"`
- `$CVR_STOP = ".\stop.ps1"`

### Step 0 — 环境体检（支持按账号探测与建隔离目录）
```powershell
& ".\run.ps1" doctor [--account "<alias>"] [--init-drive-folder]
```

### Step 1 — 准备 `manifest.json`
```powershell
& ".\run.ps1" init-v14-manifest [--mini]
```
新项目按 `width`、`height`、`fps`、`trans_frames`、`master_audio`、`bgm`、`font_bold`、`assets`、`segments`（及可选 `gemini_assets`）编写清单。

### Step 2 —（可选）联动 `/gemini-web` 补齐缺失素材
```powershell
& ".\run.ps1" prepare-assets --manifest "<manifest_path>"
```
遇 `NEED_AUTH` / `RATE_LIMITED` / `CIRCUIT_BREAKER_OPEN` 立即停下提示用户处理。

### Step 3 — 提交线上离线渲染
```powershell
& ".\run.ps1" submit `
  --manifest "<manifest_path>" `
  --gpu <T4|L4|CPU> `
  [--account "<alias>"] [--upscale none|realesrgan] [--lipsync 2d|wav2lip] [--wait-for-gpu 300] [--reuse-bundle "<drive_file_id>"] [--no-cpu-fallback]
```
返回 `job_id`、`drive_folder_url` 与 `self_destruct` 状态；若需全程等待可追加 `--wait`。

### Step 4 — 查询进度、拉片与释放算力
```powershell
& ".\run.ps1" status --job "<job_id>"
& ".\run.ps1" pull --job "<job_id>" [--out "<dir>"]
& ".\stop.ps1" --job "<job_id>"
```
若需对成片做 4K/60fps 进一步画质增强，可转交 `/colab-video`。
