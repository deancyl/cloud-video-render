# Iteration Log — cloud-video-render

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
