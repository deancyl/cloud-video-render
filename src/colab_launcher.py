"""Subprocess-isolated launcher driving `colab-bridge` via a persistent NDJSON worker pool."""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("cloud_video_render.launcher")

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
MIN_COLAB_CLI_VERSION = (0, 8, 1)

_TRANSPORT_ERROR_TOKENS = (
    "ssl",
    "eof occurred in violation of protocol",
    "remote end closed connection",
    "connection aborted",
    "connection reset",
    "connectionerror",
    "proxyerror",
    "readtimeout",
    "read timed out",
    "connecttimeout",
    "winerror 10054",
    "connection was lost",
    "broken pipe",
    "worker exited",
)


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


def is_transport_error(err_text: Any) -> bool:
    """Detect broken TLS/socket/proxy/pipe transport errors where persistent worker should be recycled."""
    low = str(err_text or "").lower()
    if "412" in low or "too many assignments" in low:
        return False
    return any(tok in low for tok in _TRANSPORT_ERROR_TOKENS)


def _parse_ver_tuple(ver: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(ver or ""))[:3]]
    return tuple(nums) if nums else (0, 0, 0)


def detect_colab_cli_info(bridge_dir: Path | str) -> Dict[str, Any]:
    """Zero-subprocess inspection of installed google-colab-cli version in colab-bridge/.venv."""
    bdir = Path(bridge_dir).resolve()
    ver = ""
    site_candidates = [
        bdir / ".venv" / "Lib" / "site-packages",
        *list((bdir / ".venv" / "lib").glob("python*/site-packages")),
    ]
    for sp in site_candidates:
        if not sp.is_dir():
            continue
        for d in sorted(sp.glob("google_colab_cli-*.dist-info"), reverse=True):
            m = re.search(r"google_colab_cli-([0-9][0-9A-Za-z._-]*)\.dist-info$", d.name)
            if m:
                ver = m.group(1)
                break
        if ver:
            break
    outdated = bool(ver and _parse_ver_tuple(ver) < MIN_COLAB_CLI_VERSION)
    return {
        "colab_cli_version": ver or "unknown",
        "colab_cli_min_version": "0.8.1",
        "colab_cli_outdated": outdated,
    }


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8", "gbk", "cp936", "latin1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class _PersistentBridgeWorker:
    """Single long-lived `bridge_worker_cli.py --serve` subprocess communicating via NDJSON."""

    def __init__(self, python_exe: Path, worker_cli: Path) -> None:
        self._closed = False
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        self._proc = subprocess.Popen([str(python_exe), str(worker_cli), "--serve"], **kwargs)
        self._resp_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, name="cvr-bridge-reader", daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            self._resp_q.put(None)
            return
        try:
            for raw in stdout:
                line = _decode_bytes(raw).strip()
                if line:
                    self._resp_q.put(line)
        except Exception as exc:
            logger.debug("Bridge reader loop terminated: %s", exc)
        finally:
            self._resp_q.put(None)

    def is_alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def call(self, payload: Dict[str, Any], timeout: float = 180.0) -> Dict[str, Any]:
        if not self.is_alive() or self._proc.stdin is None:
            raise RuntimeError("Persistent bridge worker exited unexpectedly.")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(line)
            self._proc.stdin.flush()
        except OSError as exc:
            self.close()
            raise RuntimeError(f"Broken pipe writing to bridge worker: {exc}") from exc

        try:
            resp_line = self._resp_q.get(timeout=timeout)
        except queue.Empty as exc:
            self.close()
            raise RuntimeError(f"ReadTimeout waiting for bridge worker ({timeout:.0f}s)") from exc

        if resp_line is None:
            self.close()
            raise RuntimeError("Bridge worker exited before returning a response.")
        try:
            parsed = json.loads(resp_line)
        except json.JSONDecodeError as exc:
            self.close()
            raise RuntimeError(f"Malformed NDJSON from bridge worker: {resp_line[:200]}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("Unexpected non-dict NDJSON response from bridge worker.")
        return parsed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.write(b'{"action":"shutdown"}\n')
                self._proc.stdin.flush()
                self._proc.stdin.close()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=1.5)
        if self._proc.poll() is None:
            with contextlib.suppress(Exception):
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
        if self._proc.poll() is None:
            with contextlib.suppress(Exception):
                self._proc.kill()
                self._proc.wait(timeout=1.0)
        with contextlib.suppress(Exception):
            if self._proc.stdout and not self._proc.stdout.closed:
                self._proc.stdout.close()


class ColabLauncher:
    """Isolated client invoking colab-bridge via a persistent NDJSON worker in its dedicated .venv."""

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
        self._worker_cli = Path(__file__).resolve().parent / "bridge_worker_cli.py"
        self._lock = threading.RLock()
        self._worker: Optional[_PersistentBridgeWorker] = None
        atexit.register(self.close)

    def close(self) -> None:
        with self._lock:
            w = self._worker
            self._worker = None
        if w is not None:
            w.close()

    def _ensure_worker_unlocked(self) -> _PersistentBridgeWorker:
        if self._worker is None or not self._worker.is_alive():
            if self._worker is not None:
                self._worker.close()
            self._worker = _PersistentBridgeWorker(self.venv_python, self._worker_cli)
        return self._worker

    def _call_bridge(
        self,
        action: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 180.0,
        *,
        isolated: bool = False,
    ) -> Dict[str, Any]:
        payload = {"bridge_dir": str(self.bridge_dir), "action": action, "params": params or {}}
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            if isolated:
                tmp_worker = _PersistentBridgeWorker(self.venv_python, self._worker_cli)
                try:
                    parsed = tmp_worker.call(payload, timeout=timeout)
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and is_transport_error(exc):
                        continue
                    raise ColabLauncherError(str(exc), code="COLAB_RPC_TRANSPORT_ERROR") from exc
                finally:
                    tmp_worker.close()
            else:
                with self._lock:
                    worker = self._ensure_worker_unlocked()
                    try:
                        parsed = worker.call(payload, timeout=timeout)
                    except Exception as exc:
                        worker.close()
                        self._worker = None
                        last_exc = exc
                        if attempt == 0 and is_transport_error(exc):
                            continue
                        raise ColabLauncherError(str(exc), code="COLAB_RPC_TRANSPORT_ERROR") from exc

            if parsed.get("ok"):
                return parsed["result"]

            err = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            msg = str(err.get("message") or f"colab-bridge RPC {action} failed")
            code = str(err.get("code") or "COLAB_RPC_FAILED")
            details = err.get("details") if isinstance(err.get("details"), dict) else {}

            if attempt == 0 and is_transport_error(msg):
                if not isolated:
                    self.close()
                time.sleep(0.4)
                continue
            raise ColabLauncherError(msg, code=code, details=details)

        raise ColabLauncherError(str(last_exc or "colab-bridge RPC failed"), code="COLAB_RPC_FAILED")

    def detect_cli_info(self) -> Dict[str, Any]:
        return detect_colab_cli_info(self.bridge_dir)

    def list_accounts(self, refresh_usage: bool = False) -> Dict[str, Any]:
        return self._call_bridge("list_accounts", {"refresh_usage": refresh_usage})

    def login_start(self, *, account_hint: Optional[str] = None, label: Optional[str] = None, open_browser: bool = True) -> Dict[str, Any]:
        return self._call_bridge(
            "login_start",
            {"account_hint": account_hint, "label": label, "open_browser": open_browser},
            timeout=60.0,
        )

    def login_finish(self, *, flow_id: str, code: str, account: Optional[str] = None, label: Optional[str] = None) -> Dict[str, Any]:
        return self._call_bridge(
            "login_finish",
            {"flow_id": flow_id, "code": code, "account": account, "label": label},
            timeout=60.0,
        )

    def remove_account(self, account: str) -> Dict[str, Any]:
        return self._call_bridge("remove_account", {"account": account}, timeout=45.0)

    def list_runtimes(self, account: Optional[str] = None, sync_remote: bool = True) -> Dict[str, Any]:
        return self._call_bridge("list_runtimes", {"account": account, "sync_remote": sync_remote})

    def ensure_runtime(
        self,
        *,
        account: str,
        gpu: Optional[str] = "T4",
        session_name: str = "cvr-render",
        force_replace: bool = False,
        wait_timeout_sec: int = 0,
        adopt_existing: bool = True,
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

        rpc_timeout = max(240.0, float(wait_timeout_sec) + 120.0)
        create_params: Dict[str, Any] = {
            "account": account,
            "session_name": session_name,
            "gpu": None if target_hw == "CPU" else target_hw,
            "auto_failover": False,
            "adopt_existing": adopt_existing,
        }
        if wait_timeout_sec > 0:
            create_params["wait_timeout_sec"] = int(wait_timeout_sec)
            create_params["wait_interval_sec"] = 60.0

        use_isolated = int(wait_timeout_sec or 0) > 0
        try:
            created = self._call_bridge("create_runtime", create_params, timeout=rpc_timeout, isolated=use_isolated)
        except ColabLauncherError as exc:
            # Handle stale 404/SESSION_EXISTS zombie session by rotating session name once
            if exc.code == "SESSION_EXISTS" or "404" in str(exc):
                rotated = f"{session_name}-{int(time.time()) % 10000}"
                create_params["session_name"] = rotated
                created = self._call_bridge("create_runtime", create_params, timeout=rpc_timeout, isolated=use_isolated)
            else:
                raise

        return {
            "reused": bool(created.get("adopted")),
            "session_name": created["session_name"],
            "hardware": created.get("hardware", target_hw),
            "endpoint": created.get("endpoint"),
            "api_backend": created.get("api_backend"),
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

    def stop_all_runtimes(self) -> Dict[str, Any]:
        return self._call_bridge("stop_all_runtimes", {}, timeout=90.0)
