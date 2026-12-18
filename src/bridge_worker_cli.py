"""Persistent NDJSON worker executed inside colab-bridge's isolated .venv.

Supports both one-shot JSON-on-stdin mode and `--serve` persistent NDJSON loop with
`os.dup(1)` stdout isolation so stray third-party prints never corrupt protocol frames.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict


def _dispatch(svc: Any, action: str, params: Dict[str, Any]) -> Any:
    if action == "ping":
        return {"pong": True}
    if action == "list_accounts":
        return svc.list_accounts(refresh_usage=bool(params.get("refresh_usage", False)))
    if action == "login_start":
        return svc.auth_manager.start_login(
            account_hint=params.get("account_hint"),
            label=params.get("label"),
            open_browser=bool(params.get("open_browser", True)),
        )
    if action == "login_finish":
        return svc.auth_manager.finish_login(
            flow_id=str(params["flow_id"]),
            code=str(params["code"]),
            account=params.get("account"),
            label=params.get("label"),
        )
    if action == "remove_account":
        return svc.auth_manager.remove_account(str(params["account"]))
    if action == "list_runtimes":
        return svc.sync_and_list_runtimes(
            account=params.get("account"),
            sync_remote=bool(params.get("sync_remote", True)),
        )
    if action == "create_runtime":
        kwargs: Dict[str, Any] = {
            "account": params.get("account"),
            "session_name": params.get("session_name"),
            "gpu": params.get("gpu"),
            "tpu": params.get("tpu"),
            "high_mem": bool(params.get("high_mem", False)),
            "auto_failover": bool(params.get("auto_failover", False)),
        }
        if "wait_timeout_sec" in params and params["wait_timeout_sec"]:
            kwargs["wait_timeout_sec"] = int(params["wait_timeout_sec"])
        if "wait_interval_sec" in params and params["wait_interval_sec"]:
            kwargs["wait_interval_sec"] = float(params["wait_interval_sec"])
        if "adopt_existing" in params:
            kwargs["adopt_existing"] = bool(params["adopt_existing"])
        if "probe_eligibility" in params:
            kwargs["probe_eligibility"] = bool(params["probe_eligibility"])
        return svc.create_runtime(**kwargs)
    if action == "stop_runtime":
        return svc.stop_runtime(
            account=params["account"],
            session_name=params.get("session_name"),
            endpoint=params.get("endpoint"),
            stop_all_for_account=bool(params.get("stop_all_for_account", False)),
        )
    if action == "stop_all_runtimes":
        accs = svc.list_accounts(refresh_usage=False).get("accounts") or []
        stopped = []
        for a in accs:
            aname = a.get("account")
            if not aname:
                continue
            try:
                res = svc.stop_runtime(account=aname, stop_all_for_account=True)
                stopped.append({"account": aname, "ok": True, "result": res})
            except Exception as exc:
                stopped.append({"account": aname, "ok": False, "error": str(exc)})
        return {"ok": True, "accounts": stopped}
    if action == "upload_file":
        return svc.upload_file(
            account=params["account"],
            local_path=params["local_path"],
            remote_path=params.get("remote_path"),
            session_name=params.get("session_name"),
        )
    if action == "exec_code":
        return svc.exec_code(
            params["code"],
            account=params.get("account"),
            session_name=params.get("session_name"),
            gpu=params.get("gpu"),
            auto_create=bool(params.get("auto_create", False)),
            timeout_sec=params.get("timeout_sec"),
        )
    if action == "drive_preflight":
        from drive_preflight import resolve_and_enable_drive_api

        account = str(params["account"])
        sess = svc.auth_manager.get_authorized_session(account)
        creds = sess.credentials
        token = str(getattr(creds, "token", "") or "")
        return resolve_and_enable_drive_api(
            token,
            account,
            preferred_project_id=str(params.get("preferred_project_id") or ""),
            auto_enable=bool(params.get("auto_enable", True)),
        )
    raise ValueError(f"Unknown RPC action: {action}")


def _build_svc(bridge_dir: str):
    bdir = Path(bridge_dir).resolve()
    src_str = str(bdir / "src")
    if src_str not in sys.path:
        sys.path.insert(0, src_str)
    from storage import BridgePaths
    from mcp_server import build_service

    return build_service(BridgePaths(bdir))


def _handle_req(svc_cache: Dict[str, Any], req: Dict[str, Any]) -> Dict[str, Any]:
    try:
        bridge_dir = str(req["bridge_dir"])
        svc = svc_cache.get(bridge_dir)
        if svc is None:
            svc = _build_svc(bridge_dir)
            svc_cache[bridge_dir] = svc
        res = _dispatch(svc, str(req["action"]), req.get("params") or {})
        return {"ok": True, "result": res}
    except Exception as exc:
        code = getattr(exc, "code", "COLAB_BRIDGE_ERROR")
        details = getattr(exc, "details", {})
        return {"ok": False, "error": {"code": str(code), "message": str(exc), "details": details}}


def main() -> int:
    serve_mode = "--serve" in sys.argv[1:]
    # Duplicate real stdout fd so stray library prints go to stderr and never corrupt NDJSON
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    svc_cache: Dict[str, Any] = {}

    if not serve_mode:
        raw = sys.stdin.read().strip()
        if not raw:
            return 1
        req = json.loads(raw)
        resp = _handle_req(svc_cache, req)
        proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        proto_out.flush()
        return 0 if resp.get("ok") else 2

    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            req = json.loads(text)
        except json.JSONDecodeError as exc:
            proto_out.write(
                json.dumps({"ok": False, "error": {"code": "INVALID_JSON", "message": str(exc)}}, ensure_ascii=False)
                + "\n"
            )
            proto_out.flush()
            continue
        if req.get("action") == "shutdown":
            proto_out.write(json.dumps({"ok": True, "result": {"shutdown": True}}, ensure_ascii=False) + "\n")
            proto_out.flush()
            break
        resp = _handle_req(svc_cache, req)
        proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        proto_out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
