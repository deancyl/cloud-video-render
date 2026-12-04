"""Subprocess isolation launcher that drives `colab-bridge` via its own .venv."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional


class ColabLauncherError(RuntimeError):
    """Error raised when orchestrating colab-bridge fails."""

    def __init__(self, message: str, *, code: str = "COLAB_LAUNCHER_ERROR", details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def normalize_gpu_option(gpu: Optional[str]) -> str:
    """Normalize hardware string so empty/NONE/NULL/CPU consistently map to 'CPU'."""
    cleaned = str(gpu or "").strip().upper()
    if cleaned in ("", "NONE", "CPU", "NULL"):
        return "CPU"
    return cleaned


_BRIDGE_RPC_SCRIPT = r"""
import json, sys
from pathlib import Path

req = json.loads(sys.stdin.read())
bridge_dir = Path(req["bridge_dir"]).resolve()
sys.path.insert(0, str(bridge_dir / "src"))

from storage import BridgePaths
from mcp_server import build_service

svc = build_service(BridgePaths(bridge_dir))
action = req["action"]
params = req.get("params") or {}

try:
    if action == "list_accounts":
        res = svc.list_accounts(refresh_usage=bool(params.get("refresh_usage", False)))
    elif action == "list_runtimes":
        res = svc.sync_and_list_runtimes(account=params.get("account"), sync_remote=bool(params.get("sync_remote", True)))
    elif action == "create_runtime":
        res = svc.create_runtime(
            account=params.get("account"),
            session_name=params.get("session_name"),
            gpu=params.get("gpu"),
            tpu=params.get("tpu"),
            high_mem=bool(params.get("high_mem", False)),
            auto_failover=bool(params.get("auto_failover", False)),
        )
    elif action == "stop_runtime":
        res = svc.stop_runtime(
            account=params["account"],
            session_name=params.get("session_name"),
            endpoint=params.get("endpoint"),
            stop_all_for_account=bool(params.get("stop_all_for_account", False)),
        )
    elif action == "upload_file":
        res = svc.upload_file(
            account=params["account"],
            local_path=params["local_path"],
            remote_path=params.get("remote_path"),
            session_name=params.get("session_name"),
        )
    elif action == "exec_code":
        res = svc.exec_code(
            params["code"],
            account=params.get("account"),
            session_name=params.get("session_name"),
            gpu=params.get("gpu"),
            auto_create=bool(params.get("auto_create", False)),
            timeout_sec=params.get("timeout_sec"),
        )
    else:
        raise ValueError(f"Unknown RPC action: {action}")
    print(json.dumps({"ok": True, "result": res}, ensure_ascii=False))
except Exception as exc:
    code = getattr(exc, "code", "COLAB_BRIDGE_ERROR")
    details = getattr(exc, "details", {})
    print(json.dumps({"ok": False, "error": {"code": code, "message": str(exc), "details": details}}, ensure_ascii=False))
    sys.exit(2)
"""


class ColabLauncher:
    """Isolated client invoking colab-bridge inside its dedicated .venv."""

    def __init__(self, colab_bridge_dir: Path | str) -> None:
        self.bridge_dir = Path(colab_bridge_dir).resolve()
        self.venv_python = self.bridge_dir / ".venv" / "Scripts" / "python.exe"
        if not self.venv_python.exists():
            alt = self.bridge_dir / ".venv" / "bin" / "python"
            if alt.exists():
                self.venv_python = alt
        if not self.venv_python.exists():
            raise ColabLauncherError(
                f"colab-bridge virtual environment Python not found: {self.venv_python}",
                code="COLAB_VENV_MISSING",
            )

    def _call_bridge(self, action: str, params: Optional[Dict[str, Any]] = None, timeout: float = 180.0) -> Dict[str, Any]:
        payload = json.dumps({"bridge_dir": str(self.bridge_dir), "action": action, "params": params or {}}, ensure_ascii=False)
        proc = subprocess.run(
            [str(self.venv_python), "-c", _BRIDGE_RPC_SCRIPT],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()

        parsed: Optional[Dict[str, Any]] = None
        for line in reversed(stdout.splitlines()):
            line_s = line.strip()
            if line_s.startswith("{") and line_s.endswith("}"):
                try:
                    parsed = json.loads(line_s)
                    break
                except json.JSONDecodeError:
                    continue

        if proc.returncode != 0 or not parsed or not parsed.get("ok"):
            err = (parsed or {}).get("error") if isinstance(parsed, dict) else {}
            msg = (err or {}).get("message") or stderr or stdout or f"colab-bridge RPC {action} failed (rc={proc.returncode})"
            code = (err or {}).get("code") or "COLAB_RPC_FAILED"
            raise ColabLauncherError(str(msg), code=str(code), details=(err or {}).get("details") or {})
        return parsed["result"]

    def list_accounts(self, refresh_usage: bool = False) -> Dict[str, Any]:
        return self._call_bridge("list_accounts", {"refresh_usage": refresh_usage})

    def list_runtimes(self, account: Optional[str] = None, sync_remote: bool = True) -> Dict[str, Any]:
        return self._call_bridge("list_runtimes", {"account": account, "sync_remote": sync_remote})

    def ensure_runtime(
        self,
        *,
        account: str,
        gpu: Optional[str] = "T4",
        session_name: str = "cvr-render",
        force_replace: bool = False,
    ) -> Dict[str, Any]:
        """Reuse matching cvr-* runtime or refuse to disturb foreign active runtimes unless forced."""
        target_hw = normalize_gpu_option(gpu)
        rt_list = self.list_runtimes(account=account, sync_remote=True)
        active = rt_list.get("runtimes") or []
        acct_active = [rt for rt in active if rt.get("account") == account]

        for rt in acct_active:
            sname = str(rt.get("session_name") or "")
            if (
                rt.get("managed")
                and sname.startswith("cvr-")
                and normalize_gpu_option(rt.get("hardware")) == target_hw
            ):
                return {
                    "reused": True,
                    "session_name": sname,
                    "hardware": rt["hardware"],
                    "endpoint": rt.get("endpoint"),
                }

        if acct_active:
            if not force_replace:
                names = [str(rt.get("session_name") or rt.get("endpoint") or "unknown") for rt in acct_active]
                raise ColabLauncherError(
                    f"Account '{account}' has active runtime(s) ({', '.join(names)}). "
                    "Refusing to terminate them automatically; switch account/hardware or pass --force-replace.",
                    code="RUNTIME_CONFLICT",
                    details={"account": account, "active_runtimes": acct_active},
                )
            for rt in acct_active:
                self._call_bridge(
                    "stop_runtime",
                    {
                        "account": account,
                        "session_name": rt.get("session_name") if rt.get("managed") else None,
                        "endpoint": rt.get("endpoint") if not rt.get("managed") else None,
                    },
                )

        created = self._call_bridge(
            "create_runtime",
            {
                "account": account,
                "session_name": session_name,
                "gpu": None if target_hw == "CPU" else target_hw,
                "auto_failover": False,
            },
            timeout=240.0,
        )
        return {
            "reused": False,
            "session_name": created["session_name"],
            "hardware": created.get("hardware", target_hw),
            "endpoint": created.get("endpoint"),
        }

    def upload_worker_files(
        self,
        *,
        account: str,
        session_name: str,
        remote_subdir: str,
        files_map: Dict[str, Path],
    ) -> List[str]:
        self._call_bridge(
            "exec_code",
            {
                "account": account,
                "session_name": session_name,
                "auto_create": False,
                "code": f"import os; os.makedirs('/content/{remote_subdir}', exist_ok=True)",
                "timeout_sec": 30.0,
            },
        )
        uploaded: List[str] = []
        for remote_name, local_path in files_map.items():
            # Colab Jupyter Contents API root is '/', so prefix with 'content/' to place inside /content/
            target = f"content/{remote_subdir}/{remote_name}"
            self._call_bridge(
                "upload_file",
                {
                    "account": account,
                    "session_name": session_name,
                    "local_path": str(Path(local_path).resolve()),
                    "remote_path": target,
                },
                timeout=90.0,
            )
            uploaded.append(f"/{target}")
        return uploaded

    def launch_detached_worker(
        self,
        *,
        account: str,
        session_name: str,
        remote_subdir: str,
    ) -> Dict[str, Any]:
        """Launch worker_bootstrap.py detached via nohup and verify alive after 1.5s."""
        remote_dir = f"/content/{remote_subdir}"
        launch_code = f"""
import json, os, subprocess, time
from pathlib import Path

job_dir = Path({remote_dir!r})
cred = job_dir / "oauth_cred.json"
if cred.exists():
    os.chmod(cred, 0o600)

with open(job_dir / "nohup_boot.log", "ab") as log_f:
    proc = subprocess.Popen(
        ["python3", str(job_dir / "worker_bootstrap.py"), "--job-dir", str(job_dir)],
        cwd=str(job_dir),
        stdin=subprocess.DEVNULL,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
time.sleep(1.5)
rc = proc.poll()
tail = ""
if (job_dir / "nohup_boot.log").exists():
    tail = (job_dir / "nohup_boot.log").read_text(errors="replace")[-1000:]
print(json.dumps({{"pid": proc.pid, "alive": rc is None, "returncode": rc, "boot_log_tail": tail}}))
if rc is not None:
    raise RuntimeError(f"Detached worker exited immediately (rc={{rc}}): {{tail}}")
"""
        res = self._call_bridge(
            "exec_code",
            {
                "account": account,
                "session_name": session_name,
                "auto_create": False,
                "code": launch_code,
                "timeout_sec": 45.0,
            },
        )
        if not res.get("ok", True) or res.get("status") == "error" or res.get("error"):
            raise ColabLauncherError(
                f"Remote detached worker failed to launch: {res.get('error') or res.get('stderr') or res}",
                code="WORKER_LAUNCH_FAILED",
                details=res,
            )
        stdout = str(res.get("stdout") or "").strip()
        for line in reversed(stdout.splitlines()):
            if line.strip().startswith("{"):
                try:
                    info = json.loads(line.strip())
                    if info.get("alive") is False:
                        raise ColabLauncherError(
                            f"Remote worker died immediately: {info.get('boot_log_tail')}",
                            code="WORKER_EXITED_EARLY",
                            details=info,
                        )
                    return info
                except json.JSONDecodeError:
                    pass
        return {"alive": True, "stdout": stdout}

    def stop_runtime(self, *, account: str, session_name: Optional[str] = None) -> Dict[str, Any]:
        return self._call_bridge(
            "stop_runtime",
            {
                "account": account,
                "session_name": session_name,
                "stop_all_for_account": session_name is None,
            },
        )
