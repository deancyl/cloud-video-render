"""Detached Colab worker entrypoint executed via `nohup` on the remote VM.

Lifecycle:
1. Load `job_config.json` and temporary `oauth_cred.json`
2. Ensure Python dependencies (Colab ships torch, cv2, PIL, numpy, requests, google-auth)
3. Update `status.json` on Google Drive throughout each stage
4. Download `job_bundle.zip` from Drive and safely extract (Zip-Slip protected)
5. Run `cloud_engine.render_from_manifest(...)`
6. Upload rendered `output_1080p.mp4` and `render.log` to Google Drive
7. Always wipe and delete `oauth_cred.json` in `finally`
"""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

WORKER_DIR = Path(__file__).resolve().parent
if str(WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(WORKER_DIR))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _detect_gpu() -> Dict[str, Any]:
    try:
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            line = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            return {
                "has_gpu": True,
                "gpu_name": parts[0] if len(parts) > 0 else "NVIDIA GPU",
                "gpu_memory": parts[1] if len(parts) > 1 else None,
                "driver": parts[2] if len(parts) > 2 else None,
            }
    except Exception as exc:
        logging.getLogger("cloud_video_render.worker").debug("GPU detection skipped: %s", exc)
    return {"has_gpu": False, "gpu_name": None, "gpu_memory": None, "driver": None}


def _ensure_dependencies(logger: logging.Logger) -> None:
    required = {
        "google.auth": "google-auth>=2.29.0",
        "requests": "requests>=2.31.0",
        "numpy": "numpy>=1.26.0",
        "PIL": "Pillow>=10.3.0",
        "cv2": "opencv-python-headless>=4.9.0",
    }
    missing = []
    for mod, pkg in required.items():
        try:
            importlib.import_module(mod)
        except Exception:
            missing.append(pkg)
    if missing:
        logger.info("Installing missing packages: %s", missing)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", *missing], check=True, timeout=300)


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            rel = Path(member.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError(f"Unsafe zip member path blocked: {member.filename}")
            cleaned_parts = [f"_{p}" if p.split(".")[0].upper() in reserved else p for p in rel.parts]
            target = (dest_root / Path(*cleaned_parts)).resolve()
            if not target.is_relative_to(dest_root):
                raise RuntimeError(f"Zip-Slip path escape blocked: {member.filename}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)


ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences and collapse carriage-return tqdm overwrite lines."""
    if not text:
        return ""
    cleaned_lines = []
    for raw_line in text.splitlines():
        seg = raw_line.split("\r")[-1]
        seg = ANSI_RE.sub("", seg).rstrip()
        if seg:
            cleaned_lines.append(seg)
    return "\n".join(cleaned_lines)


def remote_self_unassign(creds: Any, endpoint: str, *, timeout: float = 20.0) -> bool:
    """Release this Colab runtime headlessly via Colab REST two-step unassign."""
    if not endpoint:
        return False
    import requests
    from google.auth.transport.requests import Request as GoogleAuthRequest

    if not creds.valid or not creds.token:
        if not creds.refresh_token:
            return False
        creds.refresh(GoogleAuthRequest())

    url = f"https://colab.research.google.com/tun/m/unassign/{endpoint}"
    common_headers = {
        "Authorization": f"Bearer {creds.token}",
        "Accept": "application/json",
        "X-Colab-Client-Agent": "colab-cli",
    }
    resp_get = requests.get(url, headers=common_headers, params={"authuser": "0"}, timeout=timeout)
    if resp_get.status_code >= 400:
        raise RuntimeError(f"Unassign GET failed ({resp_get.status_code}): {resp_get.text[:200]}")

    body = resp_get.text
    if body.startswith(")]}'\n"):
        body = body[len(")]}'\n"):]
    xsrf_token = json.loads(body).get("token")
    if not xsrf_token:
        raise RuntimeError("Missing XSRF token in Colab unassign response.")

    post_headers = {**common_headers, "X-Goog-Colab-Token": str(xsrf_token)}
    resp_post = requests.post(url, headers=post_headers, params={"authuser": "0"}, timeout=timeout)
    if resp_post.status_code >= 400:
        raise RuntimeError(f"Unassign POST failed ({resp_post.status_code}): {resp_post.text[:200]}")
    return True


def configure_quiet_third_party_loggers() -> None:
    """Suppress verbose HTTP/PIL transport debug logs inside remote render.log."""
    for name in ("urllib3", "requests", "PIL", "googleapiclient", "google.auth.transport"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _shred_file(path: Path) -> None:
    try:
        if path.exists():
            size = path.stat().st_size
            with open(path, "wb") as fh:
                fh.write(b"\x00" * max(size, 64))
                fh.flush()
                os.fsync(fh.fileno())
            path.unlink()
    except Exception as exc:
        logging.getLogger("cloud_video_render.worker").debug("Credential shred cleanup error: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Detached Colab video render worker")
    parser.add_argument("--job-dir", default=str(WORKER_DIR), help="Directory containing job_config.json")
    args = parser.parse_args()

    job_dir = Path(args.job_dir).resolve()
    log_path = job_dir / "render.log"
    cred_path = job_dir / "oauth_cred.json"
    cfg_path = job_dir / "job_config.json"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logger = logging.getLogger("cloud_video_render.worker")
    configure_quiet_third_party_loggers()
    worker_boot_mono = time.monotonic()
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("TQDM_DISABLE", "1")
    os.environ.setdefault("TQDM_MININTERVAL", "5")

    job_cfg: Dict[str, Any] = {}
    creds: Any = None
    try:
        if hasattr(os, "setsid"):
            try:
                os.setsid()
            except OSError:
                pass

        job_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        _ensure_dependencies(logger)

        from drive_client import DriveClient, load_credentials_from_file
        from cloud_engine import render_from_manifest

        creds = load_credentials_from_file(cred_path, persist=False)
        drive = DriveClient(creds, quota_project_id=job_cfg.get("quota_project_id"), timeout=90.0)

        job_id = job_cfg["job_id"]
        drive_folder_id = job_cfg["drive_folder_id"]
        status_file_id: Optional[str] = job_cfg.get("status_file_id")
        bundle_file_id = job_cfg["bundle_file_id"]
        output_filename = job_cfg.get("output_filename") or f"{job_id}_1080p.mp4"

        gpu_info = _detect_gpu()
        status_state: Dict[str, Any] = {
            "job_id": job_id,
            "status": "running",
            "stage": "booting",
            "progress_pct": 1.0,
            "message": "Worker started on Colab VM.",
            "pid": os.getpid(),
            "hostname": platform.node(),
            "cpu_count": os.cpu_count(),
            **gpu_info,
            "started_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
        }

        last_push_ts = 0.0
        last_stage = ""

        def push_status(force: bool = False) -> None:
            nonlocal status_file_id, last_push_ts, last_stage
            now = time.monotonic()
            cur_stage = str(status_state.get("stage", ""))
            if not force and cur_stage == last_stage and (now - last_push_ts) < 2.5:
                return
            status_state["updated_at"] = utc_now_iso()
            try:
                status_file_id = drive.upsert_json(
                    status_state,
                    "status.json",
                    drive_folder_id,
                    existing_file_id=status_file_id,
                )
                last_push_ts = now
                last_stage = cur_stage
            except Exception as exc:
                logger.warning("Failed pushing status.json to Drive: %s", exc)

        push_status(force=True)

        bundle_zip = job_dir / "bundle.zip"
        bundle_dir = job_dir / "bundle"
        work_dir = job_dir / "work"
        output_mp4 = job_dir / output_filename

        status_state.update({"stage": "downloading_bundle", "progress_pct": 4.0, "message": "Downloading job_bundle.zip from Google Drive..."})
        push_status(force=True)
        drive.download_file(bundle_file_id, bundle_zip)

        status_state.update({"stage": "extracting_bundle", "progress_pct": 7.0, "message": "Extracting asset bundle..."})
        push_status(force=True)
        _safe_extract_zip(bundle_zip, bundle_dir)

        manifest_rel = job_cfg.get("manifest_rel", "manifest.json")
        manifest_path = (bundle_dir / manifest_rel).resolve()

        def on_engine_progress(stage: str, pct: float, msg: str, extra: Optional[Dict[str, Any]] = None) -> None:
            # Map engine progress (0..100) into overall job window (10..88)
            overall = round(10.0 + (float(pct) * 0.78), 1)
            status_state.update({
                "stage": stage,
                "progress_pct": overall,
                "message": msg,
                "elapsed_sec": round(time.monotonic() - worker_boot_mono, 2),
            })
            if extra:
                status_state.update(extra)
            force_push = bool(
                extra
                and extra.get("total_segments")
                and extra.get("completed_segments") == extra.get("total_segments")
            )
            push_status(force=force_push)

        render_res = render_from_manifest(
            manifest_path=manifest_path,
            bundle_dir=bundle_dir,
            output_mp4=output_mp4,
            work_dir=work_dir,
            upscale_mode=job_cfg.get("upscale_mode", "none"),
            lipsync_mode=job_cfg.get("lipsync_mode", "2d"),
            preferred_encoder=job_cfg.get("preferred_encoder"),
            model_dir=job_cfg.get("model_dir", "/content/cvr_models"),
            progress_cb=on_engine_progress,
        )

        status_state.update({
            "stage": "uploading_output",
            "progress_pct": 90.0,
            "message": f"Uploading {output_filename} to Google Drive...",
            "encoder": render_res.get("encoder"),
            "duration_sec": render_res.get("duration_sec"),
            "ai_report": render_res.get("ai_report"),
            "eta_sec": 5.0,
        })
        push_status(force=True)

        up_mp4 = drive.upload_file_resumable(
            output_mp4,
            output_filename,
            parent_id=drive_folder_id,
            mime_type="video/mp4",
        )
        out_id = str(up_mp4["id"])
        out_url = up_mp4.get("webViewLink") or drive.web_view_url(out_id)

        up_log = drive.upload_file_resumable(
            log_path,
            "render.log",
            parent_id=drive_folder_id,
            mime_type="text/plain",
        )
        log_id = str(up_log["id"])

        status_state.update({
            "status": "completed",
            "stage": "completed",
            "progress_pct": 100.0,
            "message": "Render completed and uploaded to Google Drive.",
            "output_filename": output_filename,
            "output_file_id": out_id,
            "output_web_url": out_url,
            "folder_web_url": drive.web_view_url(drive_folder_id, is_folder=True),
            "log_file_id": log_id,
            "output_size_bytes": render_res.get("output_size_bytes"),
            "frames_written": render_res.get("frames_written"),
            "frames_expected": render_res.get("frames_expected"),
            "elapsed_sec": render_res.get("elapsed_sec"),
            "eta_sec": 0.0,
            "self_destruct_scheduled": bool(job_cfg.get("self_destruct") and job_cfg.get("runtime_endpoint")),
            "completed_at": utc_now_iso(),
        })
        push_status(force=True)
        logger.info("Worker completed successfully: %s", out_url)
        return 0

    except Exception as exc:
        tb = strip_ansi(traceback.format_exc())
        logger.error("Worker failed: %s\n%s", exc, tb)
        try:
            from drive_client import DriveClient, load_credentials_from_file

            if cred_path.exists() and cfg_path.exists():
                job_cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                creds = load_credentials_from_file(cred_path, persist=False)
                drive = DriveClient(creds, quota_project_id=job_cfg.get("quota_project_id"), timeout=60.0)
                drive_folder_id = job_cfg["drive_folder_id"]
                log_id = None
                if log_path.exists():
                    up_log = drive.upload_file_resumable(
                        log_path, "render.log", parent_id=drive_folder_id, mime_type="text/plain"
                    )
                    log_id = str(up_log["id"])
                drive.upsert_json(
                    {
                        "job_id": job_cfg.get("job_id"),
                        "status": "failed",
                        "stage": "failed",
                        "progress_pct": 0.0,
                        "message": strip_ansi(str(exc)),
                        "error": strip_ansi(str(exc)),
                        "eta_sec": 0.0,
                        "traceback_tail": tb[-2000:],
                        "log_file_id": log_id,
                        "self_destruct_scheduled": bool(job_cfg.get("self_destruct") and job_cfg.get("runtime_endpoint")),
                        "updated_at": utc_now_iso(),
                    },
                    "status.json",
                    drive_folder_id,
                    existing_file_id=job_cfg.get("status_file_id"),
                )
        except Exception as push_exc:
            logger.error("Additionally failed pushing failure status to Drive: %s", push_exc)
        return 1
    finally:
        if job_cfg.get("self_destruct") and job_cfg.get("runtime_endpoint") and creds is not None:
            try:
                logger.info("Executing headless remote self-unassign for endpoint=%s", job_cfg["runtime_endpoint"])
                remote_self_unassign(creds, str(job_cfg["runtime_endpoint"]))
            except Exception as un_exc:
                logger.warning("Remote self-unassign failed: %s", un_exc)
        _shred_file(cred_path)


if __name__ == "__main__":
    raise SystemExit(main())
