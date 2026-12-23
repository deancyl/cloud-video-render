"""Account OAuth, runtime stop-all, and Google Drive preflight routes for Cloud Video Render Studio."""

from __future__ import annotations

import json
from typing import Any, Callable, Dict

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

import main as cli_main
from colab_launcher import ColabLauncher, ColabLauncherError
from drive_client import DriveClient, DriveClientError


def build_accounts_router(
    *,
    gui_mod: Any,
    get_launcher: Callable[[], ColabLauncher],
    logs: Any,
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/accounts/login/start")
    def api_login_start(req: Dict[str, Any] = Body(default_factory=dict)) -> Dict[str, Any]:
        payload = gui_mod.LoginStartReq.model_validate(req)
        try:
            res = get_launcher().login_start(
                account_hint=payload.account_hint,
                label=payload.label,
                open_browser=payload.open_browser,
            )
            logs.append("已发起 Google 账号 OAuth 授权，请在浏览器完成后粘贴授权码。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"发起 OAuth 授权失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @router.post("/api/accounts/login/finish")
    def api_login_finish(req: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        payload = gui_mod.LoginFinishReq.model_validate(req)
        try:
            res = get_launcher().login_finish(
                flow_id=payload.flow_id,
                code=payload.code,
                account=payload.account,
                label=payload.label,
            )
            logs.append(f"账号 {res.get('account', '')} 绑定成功。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"完成账号绑定失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @router.post("/api/accounts/remove")
    def api_account_remove(req: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
        payload = gui_mod.AccountRemoveReq.model_validate(req)
        try:
            res = get_launcher().remove_account(payload.account)
            logs.append(f"已解绑 Google 账号：{payload.account}", json.dumps(res, ensure_ascii=False))
            return {"ok": True, **res}
        except ColabLauncherError as exc:
            logs.append(f"解绑账号 {payload.account} 失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc)}) from exc

    @router.post("/api/runtimes/stop-all")
    def api_stop_all_runtimes() -> Dict[str, Any]:
        try:
            res = get_launcher().stop_all_runtimes()
            logs.append("已发送释放全部云端 GPU/CPU 算力指令。", json.dumps(res, ensure_ascii=False))
            return {"ok": True, "result": res}
        except ColabLauncherError as exc:
            logs.append(f"释放全部云端算力失败（{exc.code}）：{exc}", str(exc), level="error")
            raise HTTPException(status_code=500, detail={"code": exc.code, "message": str(exc)}) from exc

    @router.post("/api/drive/preflight")
    def api_drive_preflight(req: Dict[str, Any] = Body(...)) -> JSONResponse:
        payload = gui_mod.DrivePreflightReq.model_validate(req)
        cur_cfg = cli_main.load_tool_config()
        token_path = cli_main._token_path_for_account(cur_cfg, payload.account)
        try:
            creds = gui_mod.load_credentials_from_file(token_path, persist=False)
            preferred_pid = cli_main.resolve_quota_project_for_account(cur_cfg, payload.account)
            pid = gui_mod.resolve_and_enable_drive_quota_project(
                creds,
                preferred_project_id=preferred_pid,
                account=payload.account,
                auto_enable=payload.auto_enable,
            )
            cli_main._persist_quota_project(payload.account, pid)
            drive = DriveClient(creds, quota_project_id=pid, timeout=20.0)
            about = drive.about()
            root_parts = cli_main.resolve_drive_root_path(cur_cfg, payload.account)
            detail: Dict[str, Any] = {
                "ok": True,
                "account": payload.account,
                "user": (about.get("user") or {}).get("emailAddress"),
                "quota_project": pid,
                "drive_root_path": "/".join(root_parts),
                "action_required": None,
            }
            if payload.init_drive_folder:
                fid = drive.ensure_folder_path(root_parts)
                detail["drive_folder_id"] = fid
                detail["drive_folder_url"] = drive.web_view_url(fid, is_folder=True)
            logs.append(f"账号 {payload.account} Google Drive 体检通过（目录：{'/'.join(root_parts)}）。", json.dumps(detail, ensure_ascii=False))
            return JSONResponse(status_code=200, content=detail)
        except DriveClientError as exc:
            err_body = {
                "ok": False,
                "account": payload.account,
                "code": exc.code,
                "message": str(exc),
                "action_required": exc.action_required,
            }
            logs.append(f"账号 {payload.account} Google Drive 需要处理：{exc}", json.dumps(err_body, ensure_ascii=False), level="warn")
            return JSONResponse(status_code=200, content=err_body)
        except Exception as exc:
            logs.append(f"账号 {payload.account} Google Drive 体检异常：{exc}", str(exc), level="error")
            return JSONResponse(status_code=200, content={"ok": False, "account": payload.account, "code": "DRIVE_PREFLIGHT_ERROR", "message": str(exc), "action_required": None})

    return router
