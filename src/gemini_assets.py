"""Bridge client for gemini-web-bridge local daemon to fulfill missing AI assets."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

STOP_ERROR_CODES = {
    "NEED_AUTH",
    "NEED_USER_ACTION",
    "RATE_LIMITED",
    "CIRCUIT_BREAKER_OPEN",
    "ALL_ACCOUNTS_QUOTA_EXCEEDED",
    "PROFILE_LOCKED_BY_LOGIN_WINDOW",
}


class GeminiAssetsError(RuntimeError):
    """Structured error from gemini-web-bridge asset preparation."""

    def __init__(self, message: str, *, code: str = "GEMINI_ASSET_ERROR", details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def load_daemon_info(bridge_dir: Path | str) -> Dict[str, Any]:
    daemon_file = Path(bridge_dir).resolve() / "data" / "daemon.json"
    if not daemon_file.exists():
        raise GeminiAssetsError(
            f"gemini-web-bridge daemon.json not found: {daemon_file}. Please start gemini-web-bridge first.",
            code="DAEMON_NOT_RUNNING",
        )
    data = json.loads(daemon_file.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not data.get("host") or not data.get("port") or not data.get("token"):
        raise GeminiAssetsError(f"Invalid daemon.json: {daemon_file}", code="INVALID_DAEMON_JSON")
    return data


def check_daemon_health(bridge_dir: Path | str, timeout: float = 4.0) -> Dict[str, Any]:
    info = load_daemon_info(bridge_dir)
    url = f"http://{info['host']}:{info['port']}/api/health"
    try:
        resp = requests.get(url, timeout=timeout)
        payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    except Exception as exc:
        raise GeminiAssetsError(f"Cannot reach gemini-web-bridge health endpoint ({url}): {exc}", code="DAEMON_UNREACHABLE") from exc

    if resp.status_code != 200 or not isinstance(payload, dict) or payload.get("app") != "gemini-web-bridge":
        raise GeminiAssetsError(
            f"Unexpected health response from {url}: status={resp.status_code}, payload={payload}",
            code="DAEMON_IDENTITY_MISMATCH",
        )
    return {"ok": True, "url": url, "daemon": payload, "token": info["token"], "host": info["host"], "port": info["port"]}


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p.resolve()
    return (base_dir / p).resolve()


def _submit_ask_task(base_url: str, token: str, asset_spec: Dict[str, Any], base_dir: Path, allow_parallel: bool) -> str:
    files_raw = asset_spec.get("files") or []
    files_resolved: List[str] = []
    for f in files_raw:
        fp = _resolve_path(str(f), base_dir)
        if not fp.exists():
            raise GeminiAssetsError(f"Reference file for gemini asset does not exist: {fp}", code="REF_FILE_MISSING")
        files_resolved.append(str(fp))

    body: Dict[str, Any] = {
        "prompt": asset_spec["prompt"],
        "mode": asset_spec.get("mode", "image"),
        "allowParallel": bool(allow_parallel),
    }
    if files_resolved:
        body["files"] = files_resolved
    if asset_spec.get("account"):
        body["account"] = asset_spec["account"]
    if asset_spec.get("model"):
        body["model"] = asset_spec["model"]
    if asset_spec.get("gem"):
        body["gem"] = asset_spec["gem"]

    resp = requests.post(
        f"{base_url}/api/tasks/ask",
        headers={"x-bridge-token": token, "Content-Type": "application/json"},
        json=body,
        timeout=30.0,
    )
    data = resp.json()
    if resp.status_code not in (200, 202) or not data.get("ok"):
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        code = str(err.get("code") or "GEMINI_SUBMIT_FAILED")
        msg = str(err.get("message") or resp.text[:300])
        raise GeminiAssetsError(msg, code=code, details=err)
    return str(data["taskId"])


def _poll_task(base_url: str, token: str, task_id: str, timeout_sec: float, poll_interval: float) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        resp = requests.get(
            f"{base_url}/api/tasks/{task_id}",
            headers={"x-bridge-token": token},
            timeout=20.0,
        )
        data = resp.json()
        if resp.status_code != 200 or not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise GeminiAssetsError(
                str(err.get("message") or f"Failed polling task {task_id}"),
                code=str(err.get("code") or "POLL_FAILED"),
                details=err,
            )
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        status = task.get("status")
        if status == "completed":
            return task
        if status in ("failed", "need_auth"):
            err = task.get("error") if isinstance(task.get("error"), dict) else {}
            code = str(err.get("code") or ("NEED_AUTH" if status == "need_auth" else "TASK_FAILED"))
            msg = str(err.get("message") or f"gemini-web task {task_id} ended with status={status}")
            raise GeminiAssetsError(msg, code=code, details=err)
        time.sleep(poll_interval)
    raise GeminiAssetsError(f"Timed out waiting for gemini-web task {task_id} after {timeout_sec}s", code="TIMEOUT")


def prepare_missing_assets(
    manifest_path: Path | str,
    bridge_dir: Path | str,
    *,
    allow_parallel: bool = False,
    force_regen: bool = False,
    timeout_sec: float = 600.0,
    poll_interval: float = 3.0,
) -> Dict[str, Any]:
    """Ensure all declared `gemini_assets` in manifest exist locally via gemini-web-bridge."""
    mpath = Path(manifest_path).resolve()
    manifest = json.loads(mpath.read_text(encoding="utf-8-sig"))
    base_dir = Path(manifest["base_dir"]).resolve() if manifest.get("base_dir") else mpath.parent
    specs = manifest.get("gemini_assets") or []

    pending: List[tuple[Dict[str, Any], Path]] = []
    skipped: List[str] = []
    for spec in specs:
        target = _resolve_path(str(spec["target_path"]), base_dir)
        if not force_regen and target.exists() and target.stat().st_size > 1000:
            skipped.append(str(target))
        else:
            pending.append((spec, target))

    if not pending:
        return {
            "ok": True,
            "total": len(specs),
            "generated": [],
            "skipped": skipped,
        }

    health = check_daemon_health(bridge_dir)
    base_url = f"http://{health['host']}:{health['port']}"
    token = health["token"]

    generated: List[Dict[str, Any]] = []
    if allow_parallel and len(pending) > 1:
        submitted: List[tuple[str, Dict[str, Any], Path]] = []
        for spec, target in pending:
            tid = _submit_ask_task(base_url, token, spec, base_dir, allow_parallel=True)
            submitted.append((tid, spec, target))
        for tid, spec, target in submitted:
            task = _poll_task(base_url, token, tid, timeout_sec=timeout_sec, poll_interval=poll_interval)
            media = (task.get("result") or {}).get("media") or []
            if not media or not media[0].get("localPath"):
                raise GeminiAssetsError(f"Task {tid} completed with no downloadable media.", code="NO_MEDIA_OUTPUT")
            src_media = Path(media[0]["localPath"]).resolve()
            _atomic_copy(src_media, target)
            generated.append({"id": spec.get("id", target.name), "task_id": tid, "target_path": str(target), "source_path": str(src_media)})
    else:
        for spec, target in pending:
            tid = _submit_ask_task(base_url, token, spec, base_dir, allow_parallel=False)
            task = _poll_task(base_url, token, tid, timeout_sec=timeout_sec, poll_interval=poll_interval)
            media = (task.get("result") or {}).get("media") or []
            if not media or not media[0].get("localPath"):
                raise GeminiAssetsError(f"Task {tid} completed with no downloadable media.", code="NO_MEDIA_OUTPUT")
            src_media = Path(media[0]["localPath"]).resolve()
            _atomic_copy(src_media, target)
            generated.append({"id": spec.get("id", target.name), "task_id": tid, "target_path": str(target), "source_path": str(src_media)})

    return {
        "ok": True,
        "total": len(specs),
        "generated": generated,
        "skipped": skipped,
    }
