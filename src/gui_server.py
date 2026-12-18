"""FastAPI desktop studio server for Cloud Video Render v2.0.0."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

SRC_DIR = Path(__file__).resolve().parent
TOOL_ROOT = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import main as cli_main
from colab_launcher import CREATE_NO_WINDOW, ColabLauncher, ColabLauncherError, _decode_bytes, detect_colab_cli_info
from desktop_shell import (
    APP_ID,
    APP_TITLE,
    DEFAULT_PORT,
    ShellConfig,
    acquire_single_instance_mutex,
    append_bounded_log,
    clear_gui_runtime_info,
    compute_disk_build_id,
    ensure_valid_stdio,
    find_available_port,
    install_excepthooks,
    launch_app_window,
    read_gui_runtime_info,
    run_tray_main_loop,
    wait_for_server_ready,
    write_gui_runtime_info,
)
from drive_client import (
    DriveClient,
    DriveClientError,
    atomic_write_json,
    load_credentials_from_file,
    read_json_safe,
    resolve_and_enable_drive_quota_project,
)
from packager import generate_v14_beta2_manifest
from presets import RENDER_PRESETS


class LoginStartReq(BaseModel):
    account_hint: Optional[str] = None
    label: Optional[str] = None
    open_browser: bool = True


class LoginFinishReq(BaseModel):
    flow_id: str
    code: str
    account: Optional[str] = None
    label: Optional[str] = None


class AccountRemoveReq(BaseModel):
    account: str


class DrivePreflightReq(BaseModel):
    account: str
    auto_enable: bool = True
    init_drive_folder: bool = False


class InitManifestReq(BaseModel):
    mini: bool = False


class SubmitJobReq(BaseModel):
    manifest: str
    account: Optional[str] = None
    gpu: str = "T4"
    upscale: str = "none"
    lipsync: str = "2d"
    allow_cpu_fallback: bool = True
    wait_for_gpu_sec: int = 0
    reuse_bundle: Optional[str] = None
    encoder: Optional[str] = None
    self_destruct: Optional[bool] = None
    force_replace: bool = False
    allow_concurrent: bool = False


class LogBuffer:
    """Thread-safe bounded incremental log store with human-friendly + raw dual entries."""

    def __init__(self, max_entries: int = 800, file_log_fn: Optional[Callable[[str], None]] = None) -> None:
        self._lock = threading.Lock()
        self._entries: List[Dict[str, Any]] = []
        self._seq = 0
        self._max = max_entries
        self._file_log_fn = file_log_fn

    def append(self, human: str, raw: str = "", level: str = "info") -> Dict[str, Any]:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": ts,
                "level": level,
                "human": human,
                "raw": raw or human,
            }
            self._entries.append(entry)
            if len(self._entries) > self._max:
                self._entries = self._entries[-self._max:]
        if self._file_log_fn:
            self._file_log_fn(f"[{level.upper()}] {human}")
        return entry

    def since(self, after_seq: int = 0) -> Dict[str, Any]:
        with self._lock:
            items = [e for e in self._entries if e["seq"] > after_seq]
            return {"items": items, "last_seq": self._seq}


def _list_local_jobs() -> List[Dict[str, Any]]:
    jobs_dir = TOOL_ROOT / "data" / "jobs"
    items: List[Dict[str, Any]] = []
    if not jobs_dir.exists():
        return items
    for p in sorted(jobs_dir.glob("cvr-*.json"), reverse=True):
        try:
            d = read_json_safe(p)
            if isinstance(d, dict):
                items.append(d)
        except Exception:
            continue
    return items


def _sync_single_job_from_drive(cur_cfg: Dict[str, Any], rec: Dict[str, Any], *, timeout: float = 15.0) -> Dict[str, Any]:
    job_id = cli_main.validate_job_id(str(rec.get("job_id") or ""))
    creds = load_credentials_from_file(cli_main._token_path_for_account(cur_cfg, rec["account"]), persist=False)
    quota_pid = rec.get("quota_project_id") or cli_main.resolve_quota_project_for_account(cur_cfg, rec["account"])
    drive = DriveClient(creds, quota_project_id=quota_pid, timeout=timeout)
    st = drive.read_json(rec["status_file_id"])
    rec["status"] = st.get("status", rec.get("status"))
    rec["remote_status"] = st
    rec["updated_at"] = cli_main.utc_now_iso()
    atomic_write_json(cli_main._job_file(job_id), rec)
    return rec


def create_app(
    *,
    runtime_state: Optional[Dict[str, Any]] = None,
    launcher_override: Optional[ColabLauncher] = None,
    file_log_fn: Optional[Callable[[str], None]] = None,
) -> FastAPI:
    app = FastAPI(title=APP_TITLE, version="2.0.1")
    started_build_id = compute_disk_build_id(SRC_DIR)
    started_at = datetime.now(timezone.utc).isoformat()
    state = runtime_state if runtime_state is not None else {"port": DEFAULT_PORT, "url": f"http://127.0.0.1:{DEFAULT_PORT}"}
    logs = LogBuffer(file_log_fn=file_log_fn)
    logs.append("Cloud Video Render Studio v2.0.1 已启动，可随时离线提交渲染任务。", f"boot build_id={started_build_id}")

    cfg = cli_main.load_tool_config()
    bridge_dir = Path(cfg.get("colab_bridge_dir") or (TOOL_ROOT.parent / "colab-bridge")).resolve()
    launcher_box: Dict[str, Optional[ColabLauncher]] = {"inst": launcher_override}
    launcher_lock = threading.Lock()
    sync_lock = threading.Lock()
    last_drive_sync_mono = {"ts": 0.0}

    def sync_running_jobs_from_drive(cur_cfg: Dict[str, Any], *, max_jobs: int = 3, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - last_drive_sync_mono["ts"]) < 12.0:
            return
        if not sync_lock.acquire(blocking=force):
            return
        try:
            now = time.monotonic()
            if not force and (now - last_drive_sync_mono["ts"]) < 12.0:
                return
            last_drive_sync_mono["ts"] = now
            running = [j for j in _list_local_jobs() if j.get("status") == "running" and j.get("status_file_id") and j.get("account")]
            for rec in running[:max_jobs]:
                with contextlib.suppress(Exception):
                    _sync_single_job_from_drive(cur_cfg, rec, timeout=15.0)
        finally:
            sync_lock.release()

    def get_launcher() -> ColabLauncher:
        with launcher_lock:
            if launcher_box["inst"] is None:
                launcher_box["inst"] = ColabLauncher(bridge_dir)
            return launcher_box["inst"]

    app.state.get_launcher = get_launcher
    app.state.logs = logs
    app.state.runtime_state = state

    static_dir = SRC_DIR / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/")
    def index_page():
        return FileResponse(str(static_dir / "index.html"))

    @app.get("/api/health")
    def api_health() -> Dict[str, Any]:
        disk_build = compute_disk_build_id(SRC_DIR)
        stale = disk_build != started_build_id
        return {
            "ok": True,
            "app": APP_ID,
            "version": "2.0.1",
            "build_id": started_build_id,
            "disk_build_id": disk_build,
            "buildStale": stale,
            "started_at": started_at,
            "port": state.get("port", DEFAULT_PORT),
        }

    @app.post("/api/system/open-gui")
    def api_open_gui() -> Dict[str, Any]:
        url = str(state.get("url") or f"http://127.0.0.1:{state.get('port', DEFAULT_PORT)}")
        threading.Thread(
            target=launch_app_window,
            args=(url,),
            kwargs={"app_title": APP_TITLE, "data_dir": TOOL_ROOT / "data"},
            daemon=True,
        ).start()
        return {"ok": True, "url": url}

    @app.get("/api/logs")
    def api_logs(since: int = 0) -> Dict[str, Any]:
        return {"ok": True, **logs.since(after_seq=since)}

    @app.get("/api/bootstrap")
    def api_bootstrap() -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        cli_info = detect_colab_cli_info(bridge_dir)
        accounts: List[Dict[str, Any]] = []
        runtimes: List[Dict[str, Any]] = []
        bridge_error = ""
        try:
            launcher = get_launcher()
            accounts = (launcher.list_accounts(refresh_usage=False) or {}).get("accounts") or []
            runtimes = (launcher.list_runtimes(sync_remote=False) or {}).get("runtimes") or []
        except Exception as exc:
            bridge_error = str(exc)

        for acc in accounts:
            aname = str(acc.get("account") or "")
            if aname:
                acc["drive_root_path"] = "/".join(cli_main.resolve_drive_root_path(cur_cfg, aname))

        return {
            "ok": True,
            "app": APP_ID,
            "version": "2.0.1",
            "presets": RENDER_PRESETS,
            "accounts": accounts,
            "runtimes": runtimes,
            "bridge_error": bridge_error,
            "colab_cli": cli_info,
            "jobs": _list_local_jobs()[:30],
            "default_account": cur_cfg.get("default_colab_account") or "",
        }

    @app.post("/api/accounts/login/start")
    def api_login_start(req: LoginStartReq) -> Dict[str, Any]:
        try:
            res = get_launcher().login_start(
                account_hint=req.account_hint,
                label=req.label,
                open_browser=req.open_browser,
            )
            logs.append("已发起 Google 账号 OAuth 授权，请在浏览器完成后粘贴授权码。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"发起 OAuth 授权失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/accounts/login/finish")
    def api_login_finish(req: LoginFinishReq) -> Dict[str, Any]:
        try:
            res = get_launcher().login_finish(
                flow_id=req.flow_id,
                code=req.code,
                account=req.account,
                label=req.label,
            )
            logs.append(f"账号 {res.get('account', '')} 绑定成功。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"完成账号绑定失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/accounts/remove")
    def api_account_remove(req: AccountRemoveReq) -> Dict[str, Any]:
        try:
            res = get_launcher().remove_account(req.account)
            logs.append(f"已解绑 Google 账号：{req.account}", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"解绑账号 {req.account} 失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/runtimes/stop-all")
    def api_stop_all_runtimes() -> Dict[str, Any]:
        try:
            res = get_launcher().stop_all_runtimes()
            logs.append("已发送释放全部云端 GPU/CPU 算力指令。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, "result": res}
        except ColabLauncherError as exc:
            logs.append(f"释放全部云端算力失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=500, detail={"code": exc.code, "message": str(exc)}) from exc

    @app.post("/api/drive/preflight")
    def api_drive_preflight(req: DrivePreflightReq) -> JSONResponse:
        cur_cfg = cli_main.load_tool_config()
        token_path = cli_main._token_path_for_account(cur_cfg, req.account)
        try:
            creds = load_credentials_from_file(token_path, persist=False)
            preferred_pid = cli_main.resolve_quota_project_for_account(cur_cfg, req.account)
            pid = resolve_and_enable_drive_quota_project(
                creds,
                preferred_project_id=preferred_pid,
                account=req.account,
                auto_enable=req.auto_enable,
            )
            cli_main._persist_quota_project(req.account, pid)
            drive = DriveClient(creds, quota_project_id=pid, timeout=20.0)
            about = drive.about()
            root_parts = cli_main.resolve_drive_root_path(cur_cfg, req.account)
            detail: Dict[str, Any] = {
                "ok": True,
                "account": req.account,
                "user": (about.get("user") or {}).get("emailAddress"),
                "quota_project": pid,
                "drive_root_path": "/".join(root_parts),
                "action_required": None,
            }
            if req.init_drive_folder:
                fid = drive.ensure_folder_path(root_parts)
                detail["drive_folder_id"] = fid
                detail["drive_folder_url"] = drive.web_view_url(fid, is_folder=True)
            logs.append(f"账号 {req.account} Google Drive 体检通过（目录：{'/'.join(root_parts)}）。", json.dumps(detail, ensure_ascii=False))
            return JSONResponse(status_code=200, content=detail)
        except DriveClientError as exc:
            payload = {
                "ok": False,
                "account": req.account,
                "code": exc.code,
                "message": str(exc),
                "action_required": exc.action_required,
            }
            logs.append(f"账号 {req.account} Google Drive 需要处理：{exc}", json.dumps(payload, ensure_ascii=False), level="warn")
            return JSONResponse(status_code=200, content=payload)
        except Exception as exc:
            logs.append(f"账号 {req.account} Google Drive 体检异常：{exc}", str(exc), level="error")
            return JSONResponse(status_code=200, content={"ok": False, "account": req.account, "code": "DRIVE_PREFLIGHT_ERROR", "message": str(exc), "action_required": None})

    @app.post("/api/manifests/init-v14")
    def api_init_v14(req: InitManifestReq) -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        ai_dir = Path(cur_cfg.get("ai_video_workspace_dir") or ".").resolve()
        name = "v14_beta2_mini_manifest.json" if req.mini else "v14_beta2_manifest.json"
        dest = TOOL_ROOT / "data" / name
        try:
            out = generate_v14_beta2_manifest(ai_dir, dest, mini=req.mini)
            logs.append(f"已生成分镜清单：{out.name}", str(out))
            return {"ok": True, "manifest_path": str(out), "mini": req.mini}
        except Exception as exc:
            logs.append(f"生成分镜清单失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "MANIFEST_INIT_FAILED", "message": str(exc)}) from exc

    @app.post("/api/manifests/pick")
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

    @app.get("/api/jobs")
    def api_jobs(sync_running: bool = False) -> Dict[str, Any]:
        if sync_running:
            sync_running_jobs_from_drive(cli_main.load_tool_config(), max_jobs=3, force=False)
        return {"ok": True, "jobs": _list_local_jobs()[:40]}

    @app.post("/api/jobs/submit")
    def api_submit_job(req: SubmitJobReq) -> JSONResponse:
        cur_cfg = cli_main.load_tool_config()
        # Verify running jobs against Drive before blocking with 409 so completed offline jobs never cause false alarms
        if not req.allow_concurrent:
            running_jobs = [j for j in _list_local_jobs() if j.get("status") == "running"]
            if running_jobs:
                sync_running_jobs_from_drive(cur_cfg, max_jobs=3, force=True)
                running_jobs = [j for j in _list_local_jobs() if j.get("status") == "running"]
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
                manifest=req.manifest,
                explicit_account=(req.account or None),
                gpu=req.gpu,
                upscale=req.upscale,
                lipsync=req.lipsync,
                reuse_bundle=(req.reuse_bundle or None),
                preferred_encoder=(req.encoder or None),
                force_replace=req.force_replace,
                explicit_self_destruct=req.self_destruct,
                allow_cpu_fallback=req.allow_cpu_fallback,
                wait_for_gpu_sec=req.wait_for_gpu_sec,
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

    @app.get("/api/jobs/{job_id}/status")
    def api_job_status(job_id: str) -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        try:
            safe_id = cli_main.validate_job_id(job_id)
            rec = cli_main._load_job(safe_id)
            rec = _sync_single_job_from_drive(cur_cfg, rec, timeout=30.0)
            st = rec.get("remote_status") or {}
            logs.append(f"任务 {safe_id} 进度已同步：{rec.get('status')} ({st.get('progress_pct', 0)}%)", json.dumps(st, ensure_ascii=False))
            return {"ok": True, "job": rec, "remote_status": st}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        except Exception as exc:
            logs.append(f"查询任务 {job_id} 进度失败：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": "STATUS_ERROR", "message": str(exc)}) from exc

    @app.post("/api/jobs/{job_id}/pull")
    def api_job_pull(job_id: str) -> Dict[str, Any]:
        cur_cfg = cli_main.load_tool_config()
        try:
            safe_id = cli_main.validate_job_id(job_id)
            rec = cli_main._load_job(safe_id)
            creds = load_credentials_from_file(cli_main._token_path_for_account(cur_cfg, rec["account"]), persist=False)
            quota_pid = rec.get("quota_project_id") or cli_main.resolve_quota_project_for_account(cur_cfg, rec["account"])
            drive = DriveClient(creds, quota_project_id=quota_pid, timeout=120.0)
            st = drive.read_json(rec["status_file_id"])
            if st.get("status") != "completed" or not st.get("output_file_id"):
                raise HTTPException(status_code=400, detail={"code": "NOT_COMPLETED", "message": "任务尚未完成，暂时无法拉片。"})
            dest_root = TOOL_ROOT / "data" / "outputs" / safe_id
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

    @app.post("/api/jobs/{job_id}/stop")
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

    @app.post("/api/jobs/{job_id}/open-output")
    def api_job_open_output(job_id: str) -> Dict[str, Any]:
        try:
            safe_id = cli_main.validate_job_id(job_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": str(exc)}) from exc
        outputs_root = (TOOL_ROOT / "data" / "outputs").resolve()
        out_dir = (outputs_root / safe_id).resolve()
        if not out_dir.is_relative_to(outputs_root):
            raise HTTPException(status_code=400, detail={"code": "INVALID_JOB_ID", "message": "Output path escape blocked."})
        target = out_dir if out_dir.exists() else outputs_root
        target.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            subprocess.Popen(["explorer.exe", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": str(target)}

    return app


def run_gui_entry(*, port: int = 0, no_browser: bool = False, no_tray: bool = False) -> int:
    import uvicorn

    logs_dir = TOOL_ROOT / "logs"
    data_dir = TOOL_ROOT / "data"
    assets_dir = TOOL_ROOT / "assets"
    outputs_dir = data_dir / "outputs"
    ensure_valid_stdio(logs_dir)

    def file_log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        with contextlib.suppress(Exception):
            append_bounded_log(logs_dir / "gui.log", line)

    install_excepthooks(file_log)
    shell_cfg = ShellConfig()
    _mutex, already_running = acquire_single_instance_mutex(shell_cfg.mutex_name)
    if already_running and not no_browser:
        rt_info = read_gui_runtime_info(data_dir)
        active_port = int(rt_info.get("port") or port or shell_cfg.default_port)
        url_existing = str(rt_info.get("url") or f"http://127.0.0.1:{active_port}")
        launch_app_window(url_existing, app_title=shell_cfg.app_title, data_dir=data_dir, log_fn=file_log)
        return 0

    chosen_port = int(port) if port and port > 0 else find_available_port(shell_cfg.default_port)
    url = f"http://127.0.0.1:{chosen_port}"
    stop_event = threading.Event()
    runtime_state: Dict[str, Any] = {"port": chosen_port, "url": url, "stop_event": stop_event}

    app = create_app(runtime_state=runtime_state, file_log_fn=file_log)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=chosen_port, log_level="warning", access_log=False)
    server = uvicorn.Server(uv_cfg)

    srv_thread = threading.Thread(target=server.run, name="cvr-uvicorn", daemon=True)
    srv_thread.start()

    if wait_for_server_ready(chosen_port, app_id=shell_cfg.app_id, timeout_sec=12.0):
        write_gui_runtime_info(data_dir, port=chosen_port, url=url, app_id=shell_cfg.app_id)
        file_log(f"GUI 服务就绪：{url}")
        if not no_browser:
            launch_app_window(url, app_title=shell_cfg.app_title, data_dir=data_dir, log_fn=file_log)
    else:
        file_log(f"等待服务就绪超时：{url}")

    def on_release_gpu() -> None:
        try:
            res = app.state.get_launcher().stop_all_runtimes()
            app.state.logs.append("托盘已触发释放全部云端算力。", json.dumps(res, ensure_ascii=False))
        except Exception as exc:
            app.state.logs.append(f"托盘释放云端算力失败：{exc}", str(exc), level="error")

    def on_exit_cleanup() -> None:
        server.should_exit = True
        with contextlib.suppress(Exception):
            clear_gui_runtime_info(data_dir, only_pid=os.getpid())
        with contextlib.suppress(Exception):
            app.state.get_launcher().close()

    if no_tray:
        try:
            while not stop_event.is_set() and srv_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            on_exit_cleanup()
        return 0

    run_tray_main_loop(
        shell_cfg,
        url=url,
        data_dir=data_dir,
        assets_dir=assets_dir,
        outputs_dir=outputs_dir,
        stop_event=stop_event,
        on_release_gpu=on_release_gpu,
        on_exit_cleanup=on_exit_cleanup,
        log_fn=file_log,
    )
    return 0
