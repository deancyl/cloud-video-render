"""Manifest and job lifecycle routes for Cloud Video Render Studio."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

import main as cli_main
from colab_launcher import CREATE_NO_WINDOW, ColabLauncher, ColabLauncherError, _decode_bytes
from drive_client import DriveClient, DriveClientError, atomic_write_json
from packager import generate_v14_beta2_manifest


def build_jobs_router(
    *,
    gui_mod: Any,
    tool_root: Path,
    get_launcher: Callable[[], ColabLauncher],
    sync_running_jobs: Callable[..., None],
    logs: Any,
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/manifests/init-v14")
    def api_init_v14(req: Dict[str, Any] = Body(default_factory=dict)) -> Dict[str, Any]:
        payload = gui_mod.InitManifestReq.model_validate(req)
        cur_cfg = cli_main.load_tool_config()
        raw_ai_dir = str(cur_cfg.get("ai_video_workspace_dir") or os.environ.get("CVR_AI_VIDEO_DIR") or "").strip()
        if not raw_ai_dir:
            raise HTTPException(
                status_code=400,
                detail={"code": "MANIFEST_INIT_FAILED", "message": "未配置 ai_video_workspace_dir（请在 config/config.json 或环境变量 CVR_AI_VIDEO_DIR 中指定素材目录）"},
            )
        ai_dir = Path(raw_ai_dir).resolve()
        name = "v14_beta2_mini_manifest.json" if payload.mini else "v14_beta2_manifest.json"
        dest = tool_root / "data" / name
        try:
            out = generate_v14_beta2_manifest(ai_dir, dest, mini=payload.mini)
            logs.append(f"已生成分镜清单：{out.name}", str(out))
            return {"ok": True, "manifest_path": str(out), "mini": payload.mini}
        except Exception as exc:
            logs.append(f"生成分镜清单失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "MANIFEST_INIT_FAILED", "message": str(exc)}) from exc

    @router.post("/api/manifests/pick")
    def api_pick_manifest() -> Dict[str, Any]:
        if os.name != "nt":
            raise HTTPException(status_code=400, detail={"code": "UNSUPPORTED_OS", "message": "Native file picker requires Windows."})
        ps_cmd = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$owner = New-Object System.Windows.Forms.Form; "
            "$owner.TopMost = $true; $owner.StartPosition = 'Manual'; $owner.Location = New-Object System.Drawing.Point(-32000, -32000); "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            "$dlg.Filter = 'Manifest JSON (*.json)|*.json|All Files (*.*)|*.*'; "
            "$dlg.Title = 'Select manifest.json'; "
            "try { if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($dlg.FileName) } } "
            "finally { $owner.Dispose() }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_cmd],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=120,
            )
            selected = _decode_bytes(proc.stdout).strip()
            return {"ok": True, "manifest_path": selected}
        except Exception as exc:
            logs.append(f"打开文件选择框失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "FILE_PICK_FAILED", "message": str(exc)}) from exc

    @router.get("/api/jobs")
    def api_jobs(sync_running: bool = False) -> Dict[str, Any]:
        if sync_running:
            sync_running_jobs(cli_main.load_tool_config(), max_jobs=3, force=False)
        return {"ok": True, "jobs": gui_mod._list_local_jobs()[:40]}

    @router.post("/api/jobs/submit")
    def api_submit_job(req: Dict[str, Any] = Body(...)) -> JSONResponse:
        payload = gui_mod.SubmitJobReq.model_validate(req)
        cur_cfg = cli_main.load_tool_config()
        if not payload.allow_concurrent:
            running_jobs = [j for j in gui_mod._list_local_jobs() if j.get("status") == "running"]
            if running_jobs:
                sync_running_jobs(cur_cfg, max_jobs=3, force=True)
                running_jobs = [j for j in gui_mod._list_local_jobs() if j.get("status") == "running"]
            if running_jobs:
                return JSONResponse(
                    status_code=409,
                    content={
                        "ok": False,
                        "code": "ACTIVE_JOB_CONFLICT",
                        "message": f"当前已有 {len(running_jobs)} 个渲染任务处于运行中（{running_jobs[0].get('job_id')}），确认要并发提交新任务吗？",
                        "active_jobs": [j.get("job_id") for j in running_jobs[:5]],
                    },
                )
        try:
            rec, _drive, _launcher = cli_main.submit_job_detached(
                cur_cfg,
                manifest=payload.manifest,
                explicit_account=(payload.account or None),
                gpu=payload.gpu,
                upscale=payload.upscale,
                lipsync=payload.lipsync,
                reuse_bundle=(payload.reuse_bundle or None),
                preferred_encoder=(payload.encoder or None),
                force_replace=payload.force_replace,
                explicit_self_destruct=payload.self_destruct,
                allow_cpu_fallback=payload.allow_cpu_fallback,
                wait_for_gpu_sec=payload.wait_for_gpu_sec,
                launcher_override=get_launcher(),
            )
            logs.append(
                f"任务 {rec['job_id']} 已脱钩提交至 {rec['account']} ({rec['gpu']})，可随时关闭本地窗口。",
                json.dumps(rec, ensure_ascii=False),
            )
            return JSONResponse(status_code=200, content={"ok": True, "job": rec})
        except ColabLauncherError as exc:
            status_code = 409 if exc.code == "RUNTIME_CONFLICT" else 400
            logs.append(f"提交失败（{exc.code}）：{exc}", str(exc), level="error")
            return JSONResponse(
                status_code=status_code,
                content={"ok": False, "code": exc.code, "message": str(exc), "details": exc.details},
            )
        except DriveClientError as exc:
            logs.append(f"Google Drive 异常（{exc.code}）：{exc}", str(exc), level="error")
            return JSONResponse(
                status_code=400,
                content={
                    "ok": False,
                    "code": exc.code,
                    "message": str(exc),
                    "action_required": exc.action_required,
                },
            )
        except Exception as exc:
            logs.append(f"提交异常：{exc}", str(exc), level="error")
            return JSONResponse(status_code=400, content={"ok": False, "code": "SUBMIT_ERROR", "message": str(exc)})

    @router.get("/api/jobs/{job_id}/status")
    def api_job_status(job_id: str) -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        try:
            safe_id = cli_main.validate_job_id(job_id)
            rec = cli_main._load_job(safe_id)
            rec = gui_mod._sync_single_job_from_drive(cur_cfg, rec, timeout=30.0)
            st = rec.get("remote_status") or {}
            logs.append(f"任务 {safe_id} 进度已同步：{rec.get('status')} ({st.get('progress_pct', 0)}%)", json.dumps(st, ensure_ascii=False))
            return {"ok": True, "job": rec, "remote_status": st}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        except Exception as exc:
            logs.append(f"查询任务 {job_id} 进度失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "STATUS_ERROR", "message": str(exc)}) from exc

    @router.post("/api/jobs/{job_id}/pull")
    def api_job_pull(job_id: str) -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        try:
            safe_id = cli_main.validate_job_id(job_id)
            rec = cli_main._load_job(safe_id)
            creds = gui_mod.load_credentials_from_file(cli_main._token_path_for_account(cur_cfg, rec["account"]), persist=False)
            quota_pid = rec.get("quota_project_id") or cli_main.resolve_quota_project_for_account(cur_cfg, rec["account"])
            drive = DriveClient(creds, quota_project_id=quota_pid, timeout=120.0)
            st = drive.read_json(rec["status_file_id"])
            if st.get("status") != "completed" or not st.get("output_file_id"):
                raise HTTPException(status_code=400, detail={"code": "NOT_COMPLETED", "message": "任务尚未完成，暂时无法拉片。"})
            dest_root = tool_root / "data" / "outputs" / safe_id
            dest_root.mkdir(parents=True, exist_ok=True)
            out_name = Path(str(st.get("output_filename") or f"{safe_id}_1080p.mp4")).name
            mp4_dest = drive.download_file(st["output_file_id"], dest_root / out_name)
            if st.get("log_file_id"):
                drive.download_file(st["log_file_id"], dest_root / "render.log")
            rec["status"] = "completed"
            rec["local_output_path"] = str(mp4_dest)
            rec["remote_status"] = st
            rec["updated_at"] = cli_main.utc_now_iso()
            atomic_write_json(cli_main._job_file(safe_id), rec)
            logs.append(f"成片已拉回本地：{mp4_dest.name}", str(mp4_dest))
            return {"ok": True, "output_path": str(mp4_dest), "job": rec}
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        except Exception as exc:
            logs.append(f"拉回任务 {job_id} 成片失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "PULL_ERROR", "message": str(exc)}) from exc

    @router.post("/api/jobs/{job_id}/stop")
    def api_job_stop(job_id: str) -> Dict[str, Any]:
        try:
            safe_id = cli_main.validate_job_id(job_id)
            rec = cli_main._load_job(safe_id)
            res = get_launcher().stop_runtime(account=rec["account"], session_name=rec.get("session_name"))
            logs.append(f"已请求停止任务 {safe_id} 对应的云端实例。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, "result": res}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        except Exception as exc:
            logs.append(f"停止任务 {job_id} 实例失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "STOP_ERROR", "message": str(exc)}) from exc

    @router.post("/api/jobs/{job_id}/open-output")
    def api_job_open_output(job_id: str) -> Dict[str, Any]:
        try:
            safe_id = cli_main.validate_job_id(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        outputs_root = (tool_root / "data" / "outputs").resolve()
        out_dir = (outputs_root / safe_id).resolve()
        if not out_dir.is_relative_to(outputs_root):
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": "Output path escape blocked."})
        target = out_dir if out_dir.exists() else outputs_root
        target.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            subprocess.Popen(["explorer.exe", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": str(target)}

    return router
