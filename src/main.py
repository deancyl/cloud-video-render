"""CLI entrypoint for cloud-video-render (gemini-web + Colab GPU + Google Drive)."""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SRC_DIR = Path(__file__).resolve().parent
TOOL_ROOT = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from colab_launcher import ColabLauncher, ColabLauncherError, detect_colab_cli_info, normalize_gpu_option
from drive_client import (
    DriveClient,
    DriveClientError,
    atomic_write_json,
    load_credentials_from_file,
    read_json_safe,
    resolve_and_enable_drive_quota_project,
)
from gemini_assets import GeminiAssetsError, check_daemon_health, prepare_missing_assets
from packager import PackagerError, build_job_bundle, generate_v14_beta2_manifest


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_tool_config() -> Dict[str, Any]:
    cfg_path = TOOL_ROOT / "config" / "config.json"
    if not cfg_path.exists():
        return {}
    raw = read_json_safe(cfg_path)
    return raw.get("settings") if isinstance(raw.get("settings"), dict) else {}


def _persist_quota_project(account: str, project_id: str) -> None:
    cfg_path = TOOL_ROOT / "config" / "config.json"
    if not cfg_path.exists():
        return
    try:
        raw = read_json_safe(cfg_path)
        settings = raw.setdefault("settings", {})
        qmap = settings.setdefault("drive_quota_projects", {})
        if isinstance(qmap, dict) and qmap.get(account) != project_id:
            qmap[account] = project_id
            atomic_write_json(cfg_path, raw)
    except Exception:
        pass


def resolve_quota_project_for_account(cfg: Dict[str, Any], account: str) -> Optional[str]:
    qmap = cfg.get("drive_quota_projects")
    if isinstance(qmap, dict) and qmap.get(account):
        return str(qmap[account])
    legacy_acc = cfg.get("default_colab_account") or "default"
    if account == legacy_acc and cfg.get("drive_quota_project"):
        return str(cfg["drive_quota_project"])
    return None


def resolve_drive_root_path(cfg: Dict[str, Any], account: str) -> List[str]:
    """Return nested Drive folder path for an account, enforcing any configured prefix lock."""
    rpaths = cfg.get("drive_root_paths")
    configured = rpaths.get(account) if isinstance(rpaths, dict) else None
    locked_map = cfg.get("locked_drive_prefixes")
    locked_prefix = locked_map.get(account) if isinstance(locked_map, dict) else None

    if isinstance(locked_prefix, list) and locked_prefix:
        prefix = [str(p).strip() for p in locked_prefix if str(p).strip()]
        if isinstance(configured, list) and len(configured) >= len(prefix):
            cleaned = [str(p).strip() for p in configured if str(p).strip()]
            if cleaned[:len(prefix)] == prefix:
                return cleaned
        return prefix

    if isinstance(configured, list) and configured:
        return [str(p).strip() for p in configured if str(p).strip()]
    root_name = str(cfg.get("drive_root_folder") or "Antigravity_Cloud_Video_Renders").strip()
    return [root_name]


def _is_bucket_cooled_down(acc_dict: Dict[str, Any], gpu: str) -> bool:
    cooldowns = acc_dict.get("cooldowns")
    if not isinstance(cooldowns, dict) or not cooldowns:
        return False
    hw = (gpu or "CPU").upper()
    now = datetime.now(timezone.utc)
    for key in ("ALL", hw, "GPU" if hw != "CPU" else "CPU"):
        raw_exp = cooldowns.get(key)
        if not raw_exp:
            continue
        try:
            exp_dt = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00"))
            if exp_dt > now:
                return True
        except Exception:
            return True
    return False


def select_account_cost_aware(
    launcher: ColabLauncher,
    *,
    gpu: str,
    explicit_account: Optional[str],
    default_account: str,
    low_ccu_threshold: float = 15.0,
) -> Tuple[str, str]:
    """Select Colab account using cost_aware routing (Free for CPU/T4, Pro for L4/A100/H100)."""
    accounts_resp = launcher.list_accounts(refresh_usage=False)
    accounts = accounts_resp.get("accounts") or []
    by_name = {str(a.get("account")): a for a in accounts if a.get("account")}

    if explicit_account:
        rec = by_name.get(explicit_account) or {}
        tier = str(rec.get("tier") or "free").lower()
        return explicit_account, tier

    hw = normalize_gpu_option(gpu)
    needs_pro_hw = hw in ("L4", "G4", "A100", "H100", "V5E1", "V6E1")
    eligible = [a for a in accounts if not _is_bucket_cooled_down(a, hw)] or accounts

    free_cands = [a for a in eligible if str(a.get("tier") or "free").lower() != "pro"]
    pro_cands = sorted(
        [a for a in eligible if str(a.get("tier") or "free").lower() == "pro"],
        key=lambda a: float(a.get("ccu_balance") or 0.0),
        reverse=True,
    )

    if needs_pro_hw:
        if not pro_cands:
            raise ColabLauncherError(
                f"Hardware '{hw}' requires a Pro Colab account, but none are available.",
                code="PRO_ACCOUNT_REQUIRED",
            )
        best = pro_cands[0]
        if hw in ("A100", "H100") and float(best.get("ccu_balance") or 0.0) < float(low_ccu_threshold):
            raise ColabLauncherError(
                f"Pro account '{best['account']}' CCU balance ({best.get('ccu_balance')}) is below "
                f"low_ccu_threshold ({low_ccu_threshold}) for {hw}.",
                code="LOW_CCU_PROTECTION",
            )
        return str(best["account"]), "pro"

    if free_cands:
        chosen = next((a for a in free_cands if a.get("account") == default_account), free_cands[0])
        return str(chosen["account"]), "free"
    if pro_cands:
        return str(pro_cands[0]["account"]), "pro"

    rec = by_name.get(default_account) or {}
    return default_account, str(rec.get("tier") or "free").lower()


def _is_gpu_unavailable_error(exc: ColabLauncherError) -> bool:
    """Return True only when GPU allocation failed due to quota/503/rate-limit/cooldown."""
    if exc.code in (
        "RUNTIME_CONFLICT",
        "NEED_AUTH",
        "ACCOUNT_NOT_FOUND",
        "TOO_MANY_ASSIGNMENTS",
        "LOW_CCU_PROTECTION",
        "ACCOUNT_DENYLISTED",
    ):
        return False
    if exc.code in ("QUOTA_EXCEEDED", "NO_ELIGIBLE_ACCOUNT", "NO_RUNTIMES", "GPU_INELIGIBLE"):
        return True
    details = exc.details if isinstance(exc.details, dict) else {}
    status_code = details.get("status_code")
    if status_code in (429, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "503",
            "502",
            "504",
            "429",
            "service unavailable",
            "quota",
            "usage limit",
            "cannot connect to gpu backend",
            "resource exhausted",
            "rate limit",
            "cooldown",
        )
    )


def _prioritize_free(accounts: List[Dict[str, Any]], default_account: str) -> List[Dict[str, Any]]:
    free_list = [a for a in accounts if str(a.get("tier") or "free").lower() != "pro"]
    return sorted(free_list, key=lambda a: 0 if a.get("account") == default_account else 1)


def allocate_runtime_with_fallback(
    launcher: ColabLauncher,
    *,
    requested_gpu: str,
    upscale_mode: str,
    lipsync_mode: str = "2d",
    explicit_account: Optional[str],
    default_account: str,
    low_ccu_threshold: float = 15.0,
    force_replace: bool = False,
    allow_cpu_fallback: bool = True,
    explicit_self_destruct: Optional[bool] = None,
    preferred_encoder: Optional[str] = None,
    wait_timeout_sec: int = 0,
) -> Dict[str, Any]:
    """Allocate Colab runtime with 3-tier compute cascade: Free GPU -> Healthy Pro GPU -> Free CPU (libx264)."""
    norm_gpu = normalize_gpu_option(requested_gpu)
    upscale = str(upscale_mode or "none").strip().lower()
    lipsync = str(lipsync_mode or "2d").strip().lower()
    needs_gpu_ai = (upscale != "none") or (lipsync != "2d")
    cpu_fallback_eligible = bool(allow_cpu_fallback and not needs_gpu_ai and norm_gpu != "CPU")

    accounts_resp = launcher.list_accounts(refresh_usage=False)
    accounts = accounts_resp.get("accounts") or []
    by_name = {str(a.get("account")): a for a in accounts if a.get("account")}

    # Candidate tuples: (account, tier, hw_label, session_name, fallback_reason)
    attempts: List[Tuple[str, str, str, str, Optional[str]]] = []

    if explicit_account:
        rec = by_name.get(explicit_account) or {}
        tier = str(rec.get("tier") or "free").lower()
        if norm_gpu == "CPU":
            attempts.append((explicit_account, tier, "CPU", "cvr-cpu", None))
        else:
            cooled = _is_bucket_cooled_down(rec, norm_gpu)
            has_warm_cvr = False
            if cooled and cpu_fallback_eligible:
                rt_list = launcher.list_runtimes(account=explicit_account, sync_remote=False)
                if isinstance(rt_list, dict):
                    has_warm_cvr = any(
                        rt.get("account") == explicit_account
                        and rt.get("managed")
                        and str(rt.get("session_name") or "").startswith("cvr-")
                        and normalize_gpu_option(rt.get("hardware")) == norm_gpu
                        for rt in (rt_list.get("runtimes") or [])
                    )
            if not (cooled and cpu_fallback_eligible and not has_warm_cvr):
                attempts.append((explicit_account, tier, norm_gpu, "cvr-render", None))
            if cpu_fallback_eligible:
                fb_msg = (
                    f"{norm_gpu} in cooldown on '{explicit_account}'; downgraded to CPU (libx264)."
                    if cooled and not has_warm_cvr
                    else f"{norm_gpu} unavailable on '{explicit_account}'; downgraded to CPU (libx264)."
                )
                attempts.append((explicit_account, tier, "CPU", "cvr-cpu", fb_msg))
    elif norm_gpu == "CPU":
        cpu_ready = [a for a in accounts if not _is_bucket_cooled_down(a, "CPU")] or accounts
        for acc in _prioritize_free(cpu_ready, default_account):
            attempts.append((str(acc["account"]), "free", "CPU", "cvr-cpu", None))
        pro_cpu = sorted(
            [a for a in cpu_ready if str(a.get("tier") or "free").lower() == "pro"],
            key=lambda a: float(a.get("ccu_balance") or 0.0),
            reverse=True,
        )
        for acc in pro_cpu:
            attempts.append((str(acc["account"]), "pro", "CPU", "cvr-cpu", None))
        if not attempts and default_account:
            attempts.append((default_account, "free", "CPU", "cvr-cpu", None))
    else:
        needs_pro_hw = norm_gpu in ("L4", "G4", "A100", "H100", "V5E1", "V6E1")
        gpu_ready = [a for a in accounts if not _is_bucket_cooled_down(a, norm_gpu)]
        pro_ready = sorted(
            [a for a in gpu_ready if str(a.get("tier") or "free").lower() == "pro"],
            key=lambda a: float(a.get("ccu_balance") or 0.0),
            reverse=True,
        )
        healthy_pro = [a for a in pro_ready if float(a.get("ccu_balance") or 0.0) >= float(low_ccu_threshold)]

        if needs_pro_hw:
            if not pro_ready:
                raise ColabLauncherError(
                    f"Hardware '{norm_gpu}' requires a Pro Colab account, but none are available.",
                    code="PRO_ACCOUNT_REQUIRED",
                )
            best = pro_ready[0]
            if norm_gpu in ("A100", "H100") and float(best.get("ccu_balance") or 0.0) < float(low_ccu_threshold):
                raise ColabLauncherError(
                    f"Pro account '{best['account']}' CCU balance ({best.get('ccu_balance')}) is below "
                    f"low_ccu_threshold ({low_ccu_threshold}) for {norm_gpu}.",
                    code="LOW_CCU_PROTECTION",
                )
            for acc in (healthy_pro or pro_ready):
                attempts.append((str(acc["account"]), "pro", norm_gpu, "cvr-render", None))
        else:
            free_ready = _prioritize_free(gpu_ready, default_account)
            for acc in free_ready:
                attempts.append((str(acc["account"]), "free", norm_gpu, "cvr-render", None))
            for acc in healthy_pro:
                fb_pro = None if not _prioritize_free(accounts, default_account) else (
                    f"Free {norm_gpu} throttled/cooled down; escalated to Pro {norm_gpu} (auto self-destruct)."
                )
                attempts.append((str(acc["account"]), "pro", norm_gpu, "cvr-render", fb_pro))
            if not attempts and not cpu_fallback_eligible and needs_gpu_ai:
                ai_desc = f"--upscale {upscale}" if upscale != "none" else f"--lipsync {lipsync}"
                err_code = "GPU_UNAVAILABLE_FOR_UPSCALE" if upscale != "none" else "GPU_UNAVAILABLE_FOR_AI_ENHANCE"
                raise ColabLauncherError(
                    f"No GPU runtime available for {ai_desc} (all Free {norm_gpu} cooled down and no healthy Pro).",
                    code=err_code,
                )

        if cpu_fallback_eligible:
            cpu_ready = [a for a in accounts if not _is_bucket_cooled_down(a, "CPU")] or accounts
            for acc in _prioritize_free(cpu_ready, default_account):
                attempts.append((
                    str(acc["account"]),
                    "free",
                    "CPU",
                    "cvr-cpu",
                    f"{norm_gpu} unavailable across GPU pool; downgraded to Free CPU (libx264).",
                ))

    if not attempts:
        raise ColabLauncherError(
            f"No eligible Colab account available for GPU={norm_gpu}.",
            code="NO_ELIGIBLE_ACCOUNT",
        )

    saw_foreign_conflict: Optional[ColabLauncherError] = None
    last_gpu_error: Optional[ColabLauncherError] = None

    for idx, (cand_acc, cand_tier, cand_hw, cand_session, fb_reason) in enumerate(attempts):
        is_last = idx == len(attempts) - 1
        call_kwargs: Dict[str, Any] = {
            "account": cand_acc,
            "gpu": (None if cand_hw == "CPU" else cand_hw),
            "session_name": cand_session,
            "force_replace": force_replace,
        }
        if wait_timeout_sec > 0 and cand_hw != "CPU" and (is_last or not cpu_fallback_eligible):
            call_kwargs["wait_timeout_sec"] = int(wait_timeout_sec)
        try:
            rt = launcher.ensure_runtime(**call_kwargs)
            return {
                "account": cand_acc,
                "tier": cand_tier,
                "gpu": cand_hw,
                "requested_gpu": norm_gpu,
                "session_name": rt["session_name"],
                "runtime_endpoint": rt.get("endpoint"),
                "runtime_reused": bool(rt.get("reused")),
                "self_destruct": resolve_self_destruct(tier=cand_tier, explicit_flag=explicit_self_destruct),
                "preferred_encoder": preferred_encoder or ("libx264" if cand_hw == "CPU" else None),
                "fallback_used": bool(fb_reason),
                "fallback_reason": fb_reason,
            }
        except ColabLauncherError as exc:
            if exc.code == "ACCOUNT_DENYLISTED":
                if explicit_account or is_last:
                    raise
                last_gpu_error = exc
                continue
            if exc.code == "RUNTIME_CONFLICT":
                if explicit_account:
                    raise
                saw_foreign_conflict = exc
                # Avoid silent escalation to Pro if primary slot had a foreign conflict without any GPU 503/quota error
                if last_gpu_error is None and fb_reason is None:
                    has_same_tier = any(a_fb is None and a_hw == cand_hw for _, _, a_hw, _, a_fb in attempts[idx + 1:])
                    if has_same_tier:
                        continue
                    raise
                if idx < len(attempts) - 1:
                    continue
                raise
            if _is_gpu_unavailable_error(exc):
                last_gpu_error = exc
                continue
            raise

    if needs_gpu_ai and last_gpu_error is not None:
        ai_desc = f"--upscale {upscale}" if upscale != "none" else f"--lipsync {lipsync}"
        err_code = "GPU_UNAVAILABLE_FOR_UPSCALE" if upscale != "none" else "GPU_UNAVAILABLE_FOR_AI_ENHANCE"
        raise ColabLauncherError(
            f"GPU '{norm_gpu}' unavailable for {ai_desc} (CPU fallback disabled): {last_gpu_error}",
            code=err_code,
            details=last_gpu_error.details,
        )
    if last_gpu_error is not None:
        raise last_gpu_error
    if saw_foreign_conflict is not None:
        raise saw_foreign_conflict
    raise ColabLauncherError(f"Failed allocating Colab runtime for {norm_gpu}.", code="COLAB_ALLOCATION_FAILED")


def resolve_self_destruct(*, tier: str, explicit_flag: Optional[bool]) -> bool:
    if explicit_flag is not None:
        return bool(explicit_flag)
    return str(tier or "").lower() == "pro"


def _job_file(job_id: str) -> Path:
    return TOOL_ROOT / "data" / "jobs" / f"{job_id}.json"


def _load_job(job_id: str) -> Dict[str, Any]:
    p = _job_file(job_id)
    if not p.exists():
        raise FileNotFoundError(f"Job record not found: {p}")
    return read_json_safe(p)


def _token_path_for_account(cfg: Dict[str, Any], account: str) -> Path:
    bridge_dir = Path(cfg.get("colab_bridge_dir") or (TOOL_ROOT.parent / "colab-bridge")).resolve()
    return bridge_dir / "data" / "tokens" / f"{account}.json"


def cmd_doctor(cfg: Dict[str, Any], account: str, *, init_drive_folder: bool = False) -> int:
    checks: List[Dict[str, Any]] = []
    ok = True

    py_ok = sys.version_info >= (3, 11)
    checks.append({"name": "python_version", "ok": py_ok, "detail": sys.version.split()[0]})
    ok = ok and py_ok

    for mod in ("google.auth", "requests", "numpy", "PIL", "cv2"):
        try:
            __import__(mod)
            checks.append({"name": f"import_{mod}", "ok": True, "detail": "available"})
        except Exception as exc:
            checks.append({"name": f"import_{mod}", "ok": False, "detail": str(exc)})
            ok = False

    bridge_dir = Path(cfg.get("colab_bridge_dir") or (TOOL_ROOT.parent / "colab-bridge")).resolve()
    cli_info = detect_colab_cli_info(bridge_dir)
    checks.append({
        "name": "google_colab_cli",
        "ok": not cli_info.get("colab_cli_outdated"),
        "detail": cli_info,
    })
    if cli_info.get("colab_cli_outdated"):
        ok = False
    try:
        launcher = ColabLauncher(bridge_dir)
        accs = launcher.list_accounts(refresh_usage=False)
        checks.append({
            "name": "colab_bridge",
            "ok": True,
            "detail": f"accounts={[(a.get('account'), a.get('tier')) for a in accs.get('accounts', [])]}",
        })
    except Exception as exc:
        checks.append({"name": "colab_bridge", "ok": False, "detail": str(exc)})
        ok = False

    token_path = _token_path_for_account(cfg, account)
    try:
        token_raw = read_json_safe(token_path)
        scopes = token_raw.get("scopes") or []
        has_drive = any("drive" in str(s) for s in scopes)
        creds = load_credentials_from_file(token_path, persist=False)
        preferred_pid = resolve_quota_project_for_account(cfg, account)
        quota_pid = resolve_and_enable_drive_quota_project(
            creds,
            preferred_project_id=preferred_pid,
            account=account,
        )
        _persist_quota_project(account, quota_pid)

        drive = DriveClient(creds, quota_project_id=quota_pid, timeout=20.0)
        about = drive.about()
        user_email = (about.get("user") or {}).get("emailAddress")
        root_parts = resolve_drive_root_path(cfg, account)
        drive_detail: Dict[str, Any] = {
            "user": user_email,
            "quota_project": quota_pid,
            "drive_scope": has_drive,
            "drive_root_path": "/".join(root_parts),
        }
        if init_drive_folder:
            folder_id = drive.ensure_folder_path(root_parts)
            drive_detail["drive_folder_id"] = folder_id
            drive_detail["drive_folder_url"] = drive.web_view_url(folder_id, is_folder=True)

        checks.append({
            "name": "google_drive_api",
            "ok": has_drive,
            "detail": drive_detail,
        })
        ok = ok and has_drive
    except DriveClientError as exc:
        err_entry: Dict[str, Any] = {"name": "google_drive_api", "ok": False, "detail": str(exc), "code": exc.code}
        if exc.action_required:
            err_entry["action_required"] = exc.action_required
        checks.append(err_entry)
        ok = False
    except Exception as exc:
        checks.append({"name": "google_drive_api", "ok": False, "detail": str(exc)})
        ok = False

    gweb_dir = Path(cfg.get("gemini_web_bridge_dir") or (TOOL_ROOT.parent / "gemini-web-bridge")).resolve()
    try:
        health = check_daemon_health(gweb_dir)
        checks.append({"name": "gemini_web_daemon", "ok": True, "detail": health["url"]})
    except Exception as exc:
        checks.append({"name": "gemini_web_daemon", "ok": True, "detail": f"offline (optional): {exc}"})

    print(json.dumps({"ok": ok, "account": account, "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def cmd_init_v14(cfg: Dict[str, Any], out_path: Optional[str], mini: bool) -> int:
    ai_dir = Path(cfg.get("ai_video_workspace_dir") or ".").resolve()
    default_name = "v14_beta2_mini_manifest.json" if mini else "v14_beta2_manifest.json"
    dest = Path(out_path).resolve() if out_path else (TOOL_ROOT / "data" / default_name)
    out = generate_v14_beta2_manifest(ai_dir, dest, mini=mini)
    print(json.dumps({"ok": True, "manifest_path": str(out), "mini": mini}, ensure_ascii=False, indent=2))
    return 0


def cmd_prepare_assets(cfg: Dict[str, Any], manifest: str, parallel: bool, force: bool) -> int:
    gweb_dir = Path(cfg.get("gemini_web_bridge_dir") or (TOOL_ROOT.parent / "gemini-web-bridge")).resolve()
    res = prepare_missing_assets(
        manifest,
        gweb_dir,
        allow_parallel=parallel,
        force_regen=force,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(
    cfg: Dict[str, Any],
    *,
    manifest: str,
    explicit_account: Optional[str],
    gpu: str,
    upscale: str,
    lipsync: str,
    reuse_bundle: Optional[str],
    wait: bool,
    auto_stop: bool,
    preferred_encoder: Optional[str],
    force_replace: bool,
    explicit_self_destruct: Optional[bool],
    allow_cpu_fallback: bool = True,
    wait_for_gpu_sec: int = 0,
    launcher_override: Optional[ColabLauncher] = None,
) -> int:
    job_record, drive, launcher = submit_job_detached(
        cfg,
        manifest=manifest,
        explicit_account=explicit_account,
        gpu=gpu,
        upscale=upscale,
        lipsync=lipsync,
        reuse_bundle=reuse_bundle,
        preferred_encoder=preferred_encoder,
        force_replace=force_replace,
        explicit_self_destruct=explicit_self_destruct,
        allow_cpu_fallback=allow_cpu_fallback,
        wait_for_gpu_sec=wait_for_gpu_sec,
        launcher_override=launcher_override,
    )
    job_id = job_record["job_id"]
    account = job_record["account"]
    session_name = job_record["session_name"]
    self_destruct = bool(job_record["self_destruct"])
    status_file_id = job_record["status_file_id"]

    if not wait:
        print(json.dumps({
            "ok": True,
            "detached": True,
            "offline_safe": True,
            **job_record,
        }, ensure_ascii=False, indent=2))
        return 0

    last_msg = None
    while True:
        time.sleep(4.0)
        st = drive.read_json(status_file_id)
        msg = f"[{st.get('stage')}] {st.get('progress_pct')}% - {st.get('message')}"
        if msg != last_msg:
            print(msg, file=sys.stderr, flush=True)
            last_msg = msg
        if st.get("status") in ("completed", "failed"):
            job_record["status"] = st.get("status")
            job_record["remote_status"] = st
            job_record["updated_at"] = utc_now_iso()
            atomic_write_json(_job_file(job_id), job_record)
            if auto_stop and not self_destruct:
                launcher.stop_runtime(account=account, session_name=session_name)
            print(json.dumps({"ok": st.get("status") == "completed", "job": job_record}, ensure_ascii=False, indent=2))
            return 0 if st.get("status") == "completed" else 1


def submit_job_detached(
    cfg: Dict[str, Any],
    *,
    manifest: str,
    explicit_account: Optional[str],
    gpu: str,
    upscale: str,
    lipsync: str,
    reuse_bundle: Optional[str],
    preferred_encoder: Optional[str],
    force_replace: bool,
    explicit_self_destruct: Optional[bool],
    allow_cpu_fallback: bool = True,
    wait_for_gpu_sec: int = 0,
    launcher_override: Optional[ColabLauncher] = None,
) -> Tuple[Dict[str, Any], DriveClient, ColabLauncher]:
    bridge_dir = Path(cfg.get("colab_bridge_dir") or (TOOL_ROOT.parent / "colab-bridge")).resolve()
    launcher = launcher_override or ColabLauncher(bridge_dir)
    default_account = cfg.get("default_colab_account") or "default"
    low_ccu_threshold = float(cfg.get("pro_low_ccu_threshold") or 15.0)

    # Check/allocate runtime BEFORE Drive uploads so conflicts fail fast without orphan bundles
    alloc = allocate_runtime_with_fallback(
        launcher,
        requested_gpu=gpu,
        upscale_mode=upscale,
        lipsync_mode=lipsync,
        explicit_account=explicit_account,
        default_account=default_account,
        low_ccu_threshold=low_ccu_threshold,
        force_replace=force_replace,
        allow_cpu_fallback=allow_cpu_fallback,
        explicit_self_destruct=explicit_self_destruct,
        preferred_encoder=preferred_encoder,
        wait_timeout_sec=int(wait_for_gpu_sec or 0),
    )
    account = alloc["account"]
    tier = alloc["tier"]
    actual_gpu = alloc["gpu"]
    session_name = alloc["session_name"]
    runtime_endpoint = alloc["runtime_endpoint"]
    self_destruct = alloc["self_destruct"]
    effective_encoder = alloc["preferred_encoder"]

    job_id = f"cvr-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    token_path = _token_path_for_account(cfg, account)
    creds = load_credentials_from_file(token_path, persist=False)
    preferred_pid = resolve_quota_project_for_account(cfg, account)
    quota_pid = resolve_and_enable_drive_quota_project(
        creds,
        preferred_project_id=preferred_pid,
        account=account,
    )
    _persist_quota_project(account, quota_pid)

    drive = DriveClient(creds, quota_project_id=quota_pid, timeout=90.0)
    root_parts = resolve_drive_root_path(cfg, account)
    job_folder_id = drive.ensure_folder_path([*root_parts, job_id])
    job_folder_url = drive.web_view_url(job_folder_id, is_folder=True)

    if reuse_bundle:
        bundle_file_id = reuse_bundle
        bundle_info = {"reused": True, "bundle_file_id": bundle_file_id}
    else:
        bundle_zip_path = TOOL_ROOT / "data" / "bundles" / f"{job_id}_bundle.zip"
        pkg = build_job_bundle(manifest, bundle_zip_path)
        up_bundle = drive.upload_file_resumable(
            bundle_zip_path,
            "job_bundle.zip",
            parent_id=job_folder_id,
            mime_type="application/zip",
        )
        bundle_file_id = str(up_bundle["id"])
        bundle_info = {
            "reused": False,
            "bundle_file_id": bundle_file_id,
            "file_count": pkg["file_count"],
            "zip_size_bytes": pkg["zip_size_bytes"],
        }

    init_status = {
        "job_id": job_id,
        "status": "queued",
        "stage": "submitted_to_drive",
        "progress_pct": 0.0,
        "message": "Bundle uploaded; launching detached worker.",
        "folder_web_url": job_folder_url,
        "self_destruct": self_destruct,
        "updated_at": utc_now_iso(),
    }
    status_file_id = drive.upsert_json(init_status, "status.json", job_folder_id)

    staging_dir = TOOL_ROOT / "data" / "jobs" / f".staging_{job_id}"
    staging_dir.mkdir(parents=True, exist_ok=True)
    try:
        output_filename = f"{job_id}_1080p.mp4"
        job_cfg = {
            "job_id": job_id,
            "quota_project_id": quota_pid,
            "drive_folder_id": job_folder_id,
            "status_file_id": status_file_id,
            "bundle_file_id": bundle_file_id,
            "manifest_rel": "manifest.json",
            "upscale_mode": upscale,
            "lipsync_mode": lipsync,
            "preferred_encoder": effective_encoder,
            "output_filename": output_filename,
            "model_dir": "/content/cvr_models",
            "self_destruct": self_destruct,
            "runtime_endpoint": runtime_endpoint,
        }
        cfg_file = staging_dir / "job_config.json"
        cred_file = staging_dir / "oauth_cred.json"
        atomic_write_json(cfg_file, job_cfg)
        atomic_write_json(cred_file, json.loads(creds.to_json()))

        remote_subdir = f"cvr_{job_id}"
        launcher.upload_worker_files(
            account=account,
            session_name=session_name,
            remote_subdir=remote_subdir,
            files_map={
                "drive_client.py": SRC_DIR / "drive_client.py",
                "ai_enhancers.py": SRC_DIR / "worker" / "ai_enhancers.py",
                "cloud_engine.py": SRC_DIR / "worker" / "cloud_engine.py",
                "worker_bootstrap.py": SRC_DIR / "worker" / "worker_bootstrap.py",
                "job_config.json": cfg_file,
                "oauth_cred.json": cred_file,
            },
        )
        launch_res = launcher.launch_detached_worker(
            account=account,
            session_name=session_name,
            remote_subdir=remote_subdir,
        )
    finally:
        for p in staging_dir.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            staging_dir.rmdir()
        except OSError:
            pass

    job_record = {
        "job_id": job_id,
        "account": account,
        "tier": tier,
        "quota_project_id": quota_pid,
        "requested_gpu": alloc["requested_gpu"],
        "gpu": actual_gpu,
        "fallback_used": alloc["fallback_used"],
        "fallback_reason": alloc["fallback_reason"],
        "session_name": session_name,
        "runtime_endpoint": runtime_endpoint,
        "runtime_reused": alloc["runtime_reused"],
        "self_destruct": self_destruct,
        "upscale": upscale,
        "lipsync": lipsync,
        "manifest_path": str(Path(manifest).resolve()),
        "drive_root_path": "/".join(root_parts),
        "drive_folder_id": job_folder_id,
        "drive_folder_url": job_folder_url,
        "status_file_id": status_file_id,
        "bundle_file_id": bundle_file_id,
        "bundle_info": bundle_info,
        "remote_worker": launch_res,
        "status": "running",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
    }
    atomic_write_json(_job_file(job_id), job_record)
    return job_record, drive, launcher


def cmd_status(cfg: Dict[str, Any], job_id: str) -> int:
    rec = _load_job(job_id)
    creds = load_credentials_from_file(_token_path_for_account(cfg, rec["account"]), persist=False)
    quota_pid = rec.get("quota_project_id") or resolve_quota_project_for_account(cfg, rec["account"])
    drive = DriveClient(creds, quota_project_id=quota_pid, timeout=30.0)
    st = drive.read_json(rec["status_file_id"])
    rec["status"] = st.get("status", rec.get("status"))
    rec["remote_status"] = st
    rec["updated_at"] = utc_now_iso()
    atomic_write_json(_job_file(job_id), rec)
    print(json.dumps({"ok": True, "job_id": job_id, "drive_folder_url": rec.get("drive_folder_url"), "remote_status": st}, ensure_ascii=False, indent=2))
    return 0


def cmd_pull(cfg: Dict[str, Any], job_id: str, out_dir: Optional[str]) -> int:
    rec = _load_job(job_id)
    creds = load_credentials_from_file(_token_path_for_account(cfg, rec["account"]), persist=False)
    quota_pid = rec.get("quota_project_id") or resolve_quota_project_for_account(cfg, rec["account"])
    drive = DriveClient(creds, quota_project_id=quota_pid, timeout=120.0)
    st = drive.read_json(rec["status_file_id"])
    if st.get("status") != "completed" or not st.get("output_file_id"):
        print(json.dumps({"ok": False, "error": "Job is not completed yet.", "remote_status": st}, ensure_ascii=False, indent=2))
        return 1

    dest_root = Path(out_dir).resolve() if out_dir else (TOOL_ROOT / "data" / "outputs" / job_id)
    dest_root.mkdir(parents=True, exist_ok=True)
    out_name = st.get("output_filename") or f"{job_id}_1080p.mp4"
    mp4_dest = drive.download_file(st["output_file_id"], dest_root / out_name)

    log_dest: Optional[Path] = None
    if st.get("log_file_id"):
        log_dest = drive.download_file(st["log_file_id"], dest_root / "render.log")

    rec["status"] = "completed"
    rec["local_output_path"] = str(mp4_dest)
    rec["remote_status"] = st
    rec["updated_at"] = utc_now_iso()
    atomic_write_json(_job_file(job_id), rec)

    print(json.dumps({
        "ok": True,
        "job_id": job_id,
        "output_path": str(mp4_dest),
        "output_size_bytes": mp4_dest.stat().st_size,
        "log_path": str(log_dest) if log_dest else None,
        "output_web_url": st.get("output_web_url"),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(cfg: Dict[str, Any], job_id: Optional[str], account: str) -> int:
    bridge_dir = Path(cfg.get("colab_bridge_dir") or (TOOL_ROOT.parent / "colab-bridge")).resolve()
    launcher = ColabLauncher(bridge_dir)
    if job_id:
        rec = _load_job(job_id)
        res = launcher.stop_runtime(account=rec["account"], session_name=rec.get("session_name"))
    else:
        res = launcher.stop_runtime(account=account, session_name=None)
    print(json.dumps({"ok": True, "result": res}, ensure_ascii=False, indent=2))
    return 0


def cmd_jobs() -> int:
    jobs_dir = TOOL_ROOT / "data" / "jobs"
    items = []
    if jobs_dir.exists():
        for p in sorted(jobs_dir.glob("cvr-*.json"), reverse=True):
            try:
                d = read_json_safe(p)
                items.append({
                    "job_id": d.get("job_id"),
                    "account": d.get("account"),
                    "status": d.get("status"),
                    "gpu": d.get("gpu"),
                    "upscale": d.get("upscale"),
                    "self_destruct": d.get("self_destruct"),
                    "created_at": d.get("created_at"),
                    "drive_folder_url": d.get("drive_folder_url"),
                })
            except Exception:
                pass
    print(json.dumps({"ok": True, "jobs": items}, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    cfg = load_tool_config()
    default_account = cfg.get("default_colab_account") or "default"
    default_gpu = cfg.get("default_gpu") or "T4"

    parser = argparse.ArgumentParser(prog="cloud-video-render", description="Cloud offline video renderer via gemini-web + Colab + Drive")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check environment, Colab bridge, Google Drive API, and gemini-web daemon")
    p_doc.add_argument("--account", default=default_account)
    p_doc.add_argument("--init-drive-folder", action="store_true", help="Verify/create account's isolated Drive root folder")

    p_init = sub.add_parser("init-v14-manifest", help="Generate portable V14 Beta2 manifest from AI视频 workspace")
    p_init.add_argument("--out", help="Output manifest JSON path")
    p_init.add_argument("--mini", action="store_true", help="Generate 2-segment fast verification manifest")

    p_prep = sub.add_parser("prepare-assets", help="Generate missing gemini_assets via gemini-web-bridge")
    p_prep.add_argument("--manifest", required=True)
    p_prep.add_argument("--parallel", action="store_true")
    p_prep.add_argument("--force", action="store_true")

    p_sub = sub.add_parser("submit", help="Bundle assets, upload to Drive, and launch detached Colab render")
    p_sub.add_argument("--manifest", required=True)
    p_sub.add_argument("--account", default=None, help="Explicit Colab account (omit for cost_aware routing)")
    p_sub.add_argument("--gpu", default=default_gpu)
    p_sub.add_argument("--upscale", default="none", choices=["none", "realesrgan"])
    p_sub.add_argument("--lipsync", default="2d", choices=["2d", "wav2lip"])
    p_sub.add_argument("--reuse-bundle", help="Reuse existing Drive bundle_file_id instead of re-uploading")
    p_sub.add_argument("--wait", action="store_true", help="Wait in foreground polling Drive status.json")
    p_sub.add_argument("--auto-stop", action="store_true", help="Stop Colab runtime automatically after --wait finishes")
    p_sub.add_argument("--force-replace", action="store_true", help="Allow stopping conflicting foreign active runtime on target account")
    p_sub.add_argument("--no-cpu-fallback", action="store_true", help="Disable automatic fallback to Free CPU when GPU returns 503/quota error")
    p_sub.add_argument("--wait-for-gpu", type=int, default=0, help="0-CCU low-frequency GPU queue wait timeout in seconds (e.g. 300)")
    sd_group = p_sub.add_mutually_exclusive_group()
    sd_group.add_argument("--self-destruct", dest="self_destruct", action="store_const", const=True, default=None, help="Force remote runtime unassign after Drive upload")
    sd_group.add_argument("--no-self-destruct", dest="self_destruct", action="store_const", const=False, help="Keep runtime alive after render completes")
    p_sub.add_argument("--encoder", help="Preferred FFmpeg encoder (e.g. h264_nvenc, libx264)")

    p_st = sub.add_parser("status", help="Query remote render progress from Google Drive status.json")
    p_st.add_argument("--job", required=True)

    p_pull = sub.add_parser("pull", help="Download finished MP4 and render.log from Google Drive")
    p_pull.add_argument("--job", required=True)
    p_pull.add_argument("--out", help="Output directory")

    p_stop = sub.add_parser("stop", help="Stop Colab runtime for a job or account")
    p_stop.add_argument("--job")
    p_stop.add_argument("--account", default=default_account)

    sub.add_parser("jobs", help="List submitted cloud render jobs")

    p_gui = sub.add_parser("gui", help="Launch standalone Cloud Video Render desktop GUI & system tray")
    p_gui.add_argument("--port", type=int, default=0, help="Override listen port (default 18815)")
    p_gui.add_argument("--no-browser", action="store_true", help="Start server without opening Edge/Chrome app window")
    p_gui.add_argument("--no-tray", action="store_true", help="Disable system tray icon loop")

    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            return cmd_doctor(cfg, args.account, init_drive_folder=args.init_drive_folder)
        if args.command == "init-v14-manifest":
            return cmd_init_v14(cfg, args.out, args.mini)
        if args.command == "prepare-assets":
            return cmd_prepare_assets(cfg, args.manifest, args.parallel, args.force)
        if args.command == "submit":
            return cmd_submit(
                cfg,
                manifest=args.manifest,
                explicit_account=args.account,
                gpu=args.gpu,
                upscale=args.upscale,
                lipsync=args.lipsync,
                reuse_bundle=args.reuse_bundle,
                wait=args.wait,
                auto_stop=args.auto_stop,
                preferred_encoder=args.encoder,
                force_replace=args.force_replace,
                explicit_self_destruct=args.self_destruct,
                allow_cpu_fallback=not args.no_cpu_fallback,
                wait_for_gpu_sec=args.wait_for_gpu,
            )
        if args.command == "status":
            return cmd_status(cfg, args.job)
        if args.command == "pull":
            return cmd_pull(cfg, args.job, args.out)
        if args.command == "stop":
            return cmd_stop(cfg, args.job, args.account)
        if args.command == "jobs":
            return cmd_jobs()
        if args.command == "gui":
            from gui_server import run_gui_entry

            return run_gui_entry(
                port=args.port,
                no_browser=args.no_browser,
                no_tray=args.no_tray,
            )
        return 1
    except (DriveClientError, GeminiAssetsError, ColabLauncherError, PackagerError, FileNotFoundError) as exc:
        err_out = {
            "ok": False,
            "error": {
                "code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc),
                "details": getattr(exc, "details", {}),
            },
        }
        print(json.dumps(err_out, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
