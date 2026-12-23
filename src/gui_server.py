"""FastAPI desktop studio server for Cloud Video Render v2.0.0."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

SRC_DIR = Path(__file__).resolve().parent
TOOL_ROOT = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import main as cli_main
from colab_launcher import ColabLauncher, detect_colab_cli_info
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
    atomic_write_json,
    load_credentials_from_file,
    read_json_safe,
    resolve_and_enable_drive_quota_project,
)
from presets import RENDER_PRESETS

# Re-exported hooks for router modules & unit test patching
_ROUTE_HOOKS = (load_credentials_from_file, resolve_and_enable_drive_quota_project)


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
    app = FastAPI(title=APP_TITLE, version="2.0.2")
    started_build_id = compute_disk_build_id(SRC_DIR)
    started_at = datetime.now(timezone.utc).isoformat()
    state = runtime_state if runtime_state is not None else {"port": DEFAULT_PORT, "url": f"http://127.0.0.1:{DEFAULT_PORT}"}
    logs = LogBuffer(file_log_fn=file_log_fn)
    logs.append("Cloud Video Render Studio v2.0.2 已启动，可随时离线提交渲染任务。", f"boot build_id={started_build_id}")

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
            "version": "2.0.2",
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
            "version": "2.0.2",
            "presets": RENDER_PRESETS,
            "accounts": accounts,
            "runtimes": runtimes,
            "bridge_error": bridge_error,
            "colab_cli": cli_info,
            "jobs": _list_local_jobs()[:30],
            "default_account": cur_cfg.get("default_colab_account") or "",
        }

    import routes_accounts
    import routes_jobs

    gui_mod = sys.modules[__name__]
    app.include_router(
        routes_accounts.build_accounts_router(
            gui_mod=gui_mod,
            get_launcher=get_launcher,
            logs=logs,
        )
    )
    app.include_router(
        routes_jobs.build_jobs_router(
            gui_mod=gui_mod,
            tool_root=TOOL_ROOT,
            get_launcher=get_launcher,
            sync_running_jobs=sync_running_jobs_from_drive,
            logs=logs,
        )
    )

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
