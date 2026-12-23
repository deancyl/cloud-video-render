"""Cross-platform Google Drive v3 transport & persistence client.

Designed to run identically on local Windows PC and remote Linux Colab workers
with minimal dependencies (`google-auth`, `requests`).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("cloud_video_render.drive")

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # Must be a multiple of 256 KiB


class DriveClientError(RuntimeError):
    """Structured error raised by DriveClient."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "DRIVE_ERROR",
        status_code: Optional[int] = None,
        action_required: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.action_required = action_required
        self.details: Dict[str, Any] = {}
        if status_code is not None:
            self.details["status_code"] = status_code
        if action_required:
            self.details["action_required"] = action_required


def atomic_write_bytes(dest: Path | str, data: bytes) -> Path:
    target = Path(dest).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def atomic_write_json(dest: Path | str, payload: Any) -> Path:
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return atomic_write_bytes(dest, raw)


def read_json_safe(path: Path | str) -> Any:
    text = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(text)


def load_credentials_from_file(token_path: Path | str, *, persist: bool = False) -> Credentials:
    """Load OAuth2 authorized user credentials from JSON and refresh if needed."""
    p = Path(token_path).resolve()
    if not p.exists():
        raise DriveClientError(f"OAuth token file not found: {p}", code="TOKEN_NOT_FOUND")
    info = read_json_safe(p)
    if not isinstance(info, dict):
        raise DriveClientError(f"Invalid OAuth token JSON in {p}", code="INVALID_TOKEN")
    scopes = info.get("scopes")
    creds = Credentials.from_authorized_user_info(info, scopes=scopes)
    if not creds.valid:
        if not creds.refresh_token:
            raise DriveClientError(
                f"Credentials expired and have no refresh_token: {p}",
                code="NEED_AUTH",
            )
        creds.refresh(GoogleAuthRequest())
        if persist:
            atomic_write_bytes(p, creds.to_json().encode("utf-8"))
    return creds


def resolve_and_enable_drive_quota_project(
    creds: Credentials,
    preferred_project_id: Optional[str] = None,
    *,
    account: str = "default",
    auto_enable: bool = True,
    timeout: float = 30.0,
) -> str:
    """Resolve an ACTIVE GCP project and ensure drive.googleapis.com is enabled on it.

    When manual user intervention is required, raises DriveClientError carrying
    structured `action_required` guidance (CREATE_GCP_PROJECT / ACCEPT_GCP_TOS / ENABLE_DRIVE_API).
    """
    import urllib.parse

    if not creds.valid or not creds.token:
        if not creds.refresh_token:
            raise DriveClientError("Credentials expired without refresh_token.", code="NEED_AUTH")
        creds.refresh(GoogleAuthRequest())
    headers = {"Authorization": f"Bearer {creds.token}"}
    aname = (account or "default").strip() or "default"

    project_id = (preferred_project_id or "").strip()
    if not project_id:
        resp = requests.get(
            "https://cloudresourcemanager.googleapis.com/v1/projects",
            headers=headers,
            timeout=(min(15.0, timeout), timeout),
        )
        if resp.status_code != 200:
            raise DriveClientError(
                f"Failed listing GCP projects ({resp.status_code}): {resp.text[:400]}",
                code="GCP_PROJECT_LIST_FAILED",
                status_code=resp.status_code,
            )
        projects = resp.json().get("projects") or []
        active = [p.get("projectId") for p in projects if p.get("lifecycleState") == "ACTIVE" and p.get("projectId")]
        if not active:
            raise DriveClientError(
                f"No ACTIVE GCP project found on account '{aname}' for Drive API quota.",
                code="CREATE_GCP_PROJECT",
                status_code=404,
                action_required={
                    "code": "CREATE_GCP_PROJECT",
                    "account": aname,
                    "project_id": "",
                    "url": "https://console.cloud.google.com/projectcreate",
                    "button_label": f"打开浏览器为 {aname} 创建免费 GCP 项目",
                    "message": f"账号 {aname} 尚未创建 GCP 项目，请点击按钮新建免费项目后再点「重新检测」。",
                },
            )
        project_id = str(active[0])

    quoted_pid = urllib.parse.quote(project_id, safe="")
    svc_url = f"https://serviceusage.googleapis.com/v1/projects/{quoted_pid}/services/drive.googleapis.com"
    check = requests.get(svc_url, headers=headers, timeout=(min(15.0, timeout), timeout))
    if check.status_code != 200:
        raise DriveClientError(
            f"Failed checking drive.googleapis.com status on {project_id} ({check.status_code}): {check.text[:400]}",
            code="SERVICE_USAGE_CHECK_FAILED",
            status_code=check.status_code,
        )
    if check.json().get("state") == "ENABLED":
        return project_id

    tos_url = "https://console.developers.google.com/terms/universal"
    enable_url = f"https://console.cloud.google.com/apis/library/drive.googleapis.com?project={quoted_pid}"
    if not auto_enable:
        raise DriveClientError(
            f"Project {project_id} has not enabled drive.googleapis.com.",
            code="ENABLE_DRIVE_API",
            status_code=403,
            action_required={
                "code": "ENABLE_DRIVE_API",
                "account": aname,
                "project_id": project_id,
                "url": tos_url,
                "enable_url": enable_url,
                "button_label": f"打开浏览器启用 Drive API（{aname}）",
                "message": f"账号 {aname}（项目 {project_id}）尚未启用 Google Drive API，请同意条款或手动启用后点「重新检测」。",
            },
        )

    en_resp = requests.post(f"{svc_url}:enable", headers=headers, json={}, timeout=(min(15.0, timeout), timeout))
    if en_resp.status_code not in (200, 201, 202):
        body_txt = en_resp.text[:500]
        if "UREQ_TOS_NOT_ACCEPTED" in body_txt or "terms/universal" in body_txt:
            raise DriveClientError(
                f"Project {project_id} requires accepting Google Cloud Terms of Service.",
                code="ACCEPT_GCP_TOS",
                status_code=en_resp.status_code,
                action_required={
                    "code": "ACCEPT_GCP_TOS",
                    "account": aname,
                    "project_id": project_id,
                    "url": tos_url,
                    "enable_url": enable_url,
                    "button_label": f"打开浏览器同意条款（{aname}）",
                    "message": f"账号 {aname}（项目 {project_id}）需先在浏览器点击一次「同意条款」，完成后点「重新检测」。",
                },
            )
        raise DriveClientError(
            f"Failed enabling drive.googleapis.com on {project_id} ({en_resp.status_code}): {body_txt}",
            code="ENABLE_DRIVE_API",
            status_code=en_resp.status_code,
            action_required={
                "code": "ENABLE_DRIVE_API",
                "account": aname,
                "project_id": project_id,
                "url": enable_url,
                "enable_url": enable_url,
                "button_label": f"打开浏览器手动启用 Drive API（{aname}）",
                "message": f"账号 {aname}（项目 {project_id}）自动启用 Drive API 返回 HTTP {en_resp.status_code}，请点按钮手动启用。",
            },
        )
    op = en_resp.json()
    op_name = op.get("name")
    if op_name and not op.get("done"):
        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            op_r = requests.get(
                f"https://serviceusage.googleapis.com/v1/{op_name}",
                headers=headers,
                timeout=(min(15.0, timeout), timeout),
            )
            if op_r.status_code == 200 and op_r.json().get("done"):
                break
            time.sleep(1.5)
    # Brief propagation grace period before probing Drive API
    time.sleep(2.0)
    return project_id


class DriveClient:
    """Google Drive v3 REST client with resumable upload and retry support."""

    def __init__(
        self,
        creds: Credentials,
        *,
        quota_project_id: Optional[str] = None,
        timeout: float = 60.0,
    ) -> None:
        self.creds = creds
        self.quota_project_id = (quota_project_id or "").strip() or None
        self.timeout = timeout
        self.http = requests.Session()

    def _ensure_token(self) -> str:
        if not self.creds.valid or not self.creds.token:
            if not self.creds.refresh_token:
                raise DriveClientError("Credentials expired without refresh_token.", code="NEED_AUTH")
            self.creds.refresh(GoogleAuthRequest())
        return str(self.creds.token)

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        hdrs = {"Authorization": f"Bearer {self._ensure_token()}"}
        if self.quota_project_id:
            hdrs["X-Goog-User-Project"] = self.quota_project_id
        if extra:
            hdrs.update(extra)
        return hdrs

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        max_attempts: int = 4,
        expected_statuses: tuple[int, ...] = (200, 201),
        **kwargs: Any,
    ) -> requests.Response:
        last_exc: Optional[Exception] = None
        last_resp: Optional[requests.Response] = None
        extra_headers = kwargs.pop("headers", None)
        timeout = kwargs.pop("timeout", self.timeout)
        req_timeout = (min(15.0, float(timeout)), float(timeout)) if isinstance(timeout, (int, float)) else timeout
        for attempt in range(max_attempts):
            try:
                resp = self.http.request(
                    method,
                    url,
                    headers=self._headers(extra_headers),
                    timeout=req_timeout,
                    **kwargs,
                )
                last_resp = resp
                if resp.status_code in expected_statuses:
                    return resp
                if resp.status_code == 401 and attempt == 0 and self.creds.refresh_token:
                    self.creds.refresh(GoogleAuthRequest())
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    time.sleep(min(12.0, 1.5 * (2 ** attempt)))
                    continue
                break
            except requests.RequestException as exc:
                last_exc = exc
                try:
                    self.http.close()
                except Exception as close_exc:
                    logger.debug("Drive HTTP session close error: %s", close_exc)
                self.http = requests.Session()
                if attempt < max_attempts - 1:
                    time.sleep(min(12.0, 1.5 * (2 ** attempt)))
                    continue
                raise DriveClientError(f"Drive network error: {exc}", code="NETWORK_ERROR") from exc

        if last_resp is not None:
            detail = last_resp.text[:500]
            code = "FORBIDDEN" if last_resp.status_code == 403 else "DRIVE_HTTP_ERROR"
            raise DriveClientError(
                f"Drive API {method} {url} failed ({last_resp.status_code}): {detail}",
                code=code,
                status_code=last_resp.status_code,
            )
        raise DriveClientError(f"Drive request failed: {last_exc}", code="DRIVE_ERROR")

    def about(self) -> Dict[str, Any]:
        resp = self._request_with_retry(
            "GET",
            DRIVE_ABOUT_URL,
            params={"fields": "user(displayName,emailAddress),storageQuota(limit,usage)"},
        )
        return resp.json()

    @staticmethod
    def web_view_url(file_id: str, *, is_folder: bool = False) -> str:
        if is_folder:
            return f"https://drive.google.com/drive/folders/{file_id}"
        return f"https://drive.google.com/file/d/{file_id}/view"

    def list_files(
        self,
        query: str,
        *,
        fields: str = "files(id,name,mimeType,size,modifiedTime,webViewLink)",
        page_size: int = 50,
    ) -> List[Dict[str, Any]]:
        resp = self._request_with_retry(
            "GET",
            DRIVE_FILES_URL,
            params={
                "q": query,
                "fields": fields,
                "pageSize": page_size,
                "orderBy": "modifiedTime desc",
            },
        )
        data = resp.json()
        files = data.get("files") if isinstance(data, dict) else []
        return files if isinstance(files, list) else []

    @staticmethod
    def _escape_q(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def find_file(self, name: str, parent_id: Optional[str] = None, *, mime_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
        clauses = [f"name = '{self._escape_q(name)}'", "trashed = false"]
        if parent_id:
            clauses.append(f"'{self._escape_q(parent_id)}' in parents")
        if mime_type:
            clauses.append(f"mimeType = '{self._escape_q(mime_type)}'")
        matches = self.list_files(" and ".join(clauses), page_size=5)
        return matches[0] if matches else None

    def ensure_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        folder_mime = "application/vnd.google-apps.folder"
        existing = self.find_file(name, parent_id=parent_id, mime_type=folder_mime)
        if existing and existing.get("id"):
            return str(existing["id"])

        metadata: Dict[str, Any] = {"name": name, "mimeType": folder_mime}
        if parent_id:
            metadata["parents"] = [parent_id]
        resp = self._request_with_retry(
            "POST",
            DRIVE_FILES_URL,
            params={"fields": "id,name,webViewLink"},
            json=metadata,
        )
        return str(resp.json()["id"])

    def ensure_folder_path(self, parts: List[str], parent_id: Optional[str] = None) -> str:
        """Ensure nested Drive folder path exists segment-by-segment without touching siblings."""
        if not parts:
            raise DriveClientError("Folder path parts cannot be empty.", code="INVALID_FOLDER_PATH")
        cur_parent = parent_id
        for raw_part in parts:
            part = str(raw_part).strip()
            if not part or part in (".", "..") or "/" in part or "\\" in part:
                raise DriveClientError(f"Unsafe Drive folder segment: {raw_part!r}", code="INVALID_FOLDER_PATH")
            cur_parent = self.ensure_folder(part, parent_id=cur_parent)
        assert cur_parent is not None
        return cur_parent

    def upload_file_resumable(
        self,
        local_path: Path | str,
        name: str,
        parent_id: Optional[str] = None,
        *,
        mime_type: str = "application/octet-stream",
        file_id: Optional[str] = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        src = Path(local_path).resolve()
        if not src.exists() or not src.is_file():
            raise DriveClientError(f"Upload file not found: {src}", code="FILE_NOT_FOUND")
        total_bytes = src.stat().st_size

        # Ensure chunk_size is a positive multiple of 256 KiB
        align = 256 * 1024
        chunk_size = max(align, (chunk_size // align) * align)

        metadata: Dict[str, Any] = {"name": name}
        if file_id:
            init_method = "PATCH"
            init_url = f"{DRIVE_UPLOAD_URL}/{file_id}"
        else:
            init_method = "POST"
            init_url = DRIVE_UPLOAD_URL
            if parent_id:
                metadata["parents"] = [parent_id]

        init_headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total_bytes),
        }
        init_resp = self._request_with_retry(
            init_method,
            init_url,
            params={"uploadType": "resumable", "fields": "id,name,size,webViewLink"},
            headers=init_headers,
            json=metadata,
            expected_statuses=(200,),
        )
        session_uri = init_resp.headers.get("Location")
        if not session_uri:
            raise DriveClientError("Missing Location header in Drive resumable upload init.", code="UPLOAD_INIT_FAILED")

        if total_bytes == 0:
            put_resp = self._request_with_retry(
                "PUT",
                session_uri,
                headers={"Content-Length": "0", "Content-Type": mime_type},
                data=b"",
                expected_statuses=(200, 201),
            )
            if progress_cb:
                progress_cb(0, 0)
            return put_resp.json()

        sent = 0
        with open(src, "rb") as fh:
            while sent < total_bytes:
                fh.seek(sent)
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                end = sent + len(chunk) - 1
                hdrs = {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {sent}-{end}/{total_bytes}",
                    "Content-Type": mime_type,
                }
                resp = None
                for attempt in range(4):
                    try:
                        resp = self.http.put(
                            session_uri,
                            headers=self._headers(hdrs),
                            data=chunk,
                            timeout=max(self.timeout, 120.0),
                        )
                        if resp.status_code in (200, 201, 308):
                            break
                        if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                            time.sleep(min(12.0, 1.5 * (2 ** attempt)))
                            continue
                        raise DriveClientError(
                            f"Chunk upload failed ({resp.status_code}): {resp.text[:400]}",
                            code="UPLOAD_CHUNK_FAILED",
                            status_code=resp.status_code,
                        )
                    except requests.RequestException as exc:
                        if attempt < 3:
                            time.sleep(min(12.0, 1.5 * (2 ** attempt)))
                            continue
                        raise DriveClientError(f"Chunk upload network error: {exc}", code="NETWORK_ERROR") from exc

                assert resp is not None
                sent = end + 1
                if progress_cb:
                    progress_cb(sent, total_bytes)
                if resp.status_code in (200, 201):
                    return resp.json()

        raise DriveClientError("Resumable upload ended without final server confirmation.", code="UPLOAD_INCOMPLETE")

    def upload_bytes_resumable(
        self,
        data: bytes,
        name: str,
        parent_id: Optional[str] = None,
        *,
        mime_type: str = "application/json",
        file_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(prefix=".drive_tmp_", suffix=".bin", delete=False) as fh:
                fh.write(data)
                fh.flush()
                tmp_path = Path(fh.name)
            return self.upload_file_resumable(
                tmp_path,
                name,
                parent_id=parent_id,
                mime_type=mime_type,
                file_id=file_id,
            )
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def upsert_json(
        self,
        payload: Any,
        name: str,
        parent_id: str,
        *,
        existing_file_id: Optional[str] = None,
    ) -> str:
        target_id = existing_file_id
        if not target_id:
            existing = self.find_file(name, parent_id=parent_id)
            if existing and existing.get("id"):
                target_id = str(existing["id"])
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        res = self.upload_bytes_resumable(
            raw,
            name,
            parent_id=parent_id,
            mime_type="application/json",
            file_id=target_id,
        )
        return str(res["id"])

    def read_json(self, file_id: str) -> Any:
        resp = self._request_with_retry(
            "GET",
            f"{DRIVE_FILES_URL}/{file_id}",
            params={"alt": "media"},
        )
        return json.loads(resp.content.decode("utf-8-sig"))

    def download_file(
        self,
        file_id: str,
        dest_path: Path | str,
        *,
        chunk_size: int = 4 * 1024 * 1024,
        progress_cb: Optional[Callable[[int, int], None]] = None,
    ) -> Path:
        dest = Path(dest_path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")

        try:
            with self._request_with_retry(
                "GET",
                f"{DRIVE_FILES_URL}/{file_id}",
                params={"alt": "media"},
                stream=True,
                timeout=max(self.timeout, 180.0),
            ) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        downloaded += len(chunk)
                        if progress_cb:
                            progress_cb(downloaded, total)
                    fh.flush()
                    os.fsync(fh.fileno())
            os.replace(tmp, dest)
            return dest
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
