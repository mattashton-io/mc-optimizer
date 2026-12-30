import json
import os
from typing import Any

import google.auth
import google.auth.transport.requests
import requests
from google.adk.tools import ToolContext

from .project_utils import get_project_id

_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
_STATE_TOKEN_KEYS = (
    "drive_access_token",
    "google_drive_access_token",
    "user_access_token",
    "oauth_access_token",
)


def is_auto_drive_upload_enabled(explicit_flag: bool | None = None) -> bool:
    """Returns whether generated reports should automatically upload to Google Drive.

    Defaults to True unless explicitly disabled via `upload_to_drive=False` or
    `AUTO_UPLOAD_TO_DRIVE=false`.
    """
    if explicit_flag is not None:
        return bool(explicit_flag)
    env_val = os.environ.get("AUTO_UPLOAD_TO_DRIVE", "true").strip().lower()
    return env_val not in ("0", "false", "no", "off")


def _resolve_drive_token(
    tool_context: ToolContext | None = None,
) -> tuple[str | None, str | None]:
    """Resolves a Google Drive OAuth bearer token for the authenticated user.

    Resolution order:
    1. Per-user delegated OAuth token in `tool_context.state` (for ADK / Web / Agent Engine).
    2. `GOOGLE_DRIVE_ACCESS_TOKEN` environment variable.
    3. Application Default Credentials (ADC) with `drive.file` scope.
    """
    if tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            for key in _STATE_TOKEN_KEYS:
                val = tool_context.state.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip(), None
        except Exception:
            pass

    env_token = os.environ.get("GOOGLE_DRIVE_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token, None

    try:
        creds, _ = google.auth.default(scopes=[_DRIVE_SCOPE])
        auth_req = google.auth.transport.requests.Request()
        creds.refresh(auth_req)
        if creds.token:
            return creds.token, None
        return None, "ADC returned an empty access token."
    except Exception as e:
        return (
            None,
            f"Google Drive OAuth scope not authorized in current ADC ({e}). "
            "Run `gcloud auth application-default login --scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file` "
            "to enable direct Google Drive uploads.",
        )


def try_upload_to_google_drive(
    data_bytes: bytes,
    filename: str,
    mime_type: str = "application/pdf",
    folder_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> tuple[bool, str]:
    """Uploads a generated report to the authenticated user's Google Drive via Drive API v3.

    Supports My Drive and Shared Drives (`supportsAllDrives=true`). If `folder_id` is omitted,
    uses `GOOGLE_DRIVE_FOLDER_ID` when configured, otherwise uploads to the user's Drive root.
    """
    token, err = _resolve_drive_token(tool_context=tool_context)
    if not token:
        return False, err or "Unable to obtain Google Drive access token."

    target_folder = (
        folder_id or os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip() or None
    )
    metadata: dict[str, Any] = {"name": filename}
    if target_folder:
        metadata["parents"] = [target_folder]

    boundary = "-------mc_data_prep_drive_boundary"
    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + data_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    project_id = get_project_id()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    if project_id:
        headers["X-Goog-User-Project"] = project_id

    try:
        resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files"
            "?uploadType=multipart&supportsAllDrives=true&fields=id,name,webViewLink",
            headers=headers,
            data=body,
            timeout=30,
        )
        if resp.status_code in (200, 201):
            info = resp.json()
            link = (
                info.get("webViewLink")
                or f"https://drive.google.com/file/d/{info.get('id')}/view"
            )
            return True, link
        return (
            False,
            f"Google Drive API returned HTTP {resp.status_code} (insufficient Drive OAuth scope or API not enabled). "
            "Ensure `drive.googleapis.com` is enabled and re-authenticate with "
            "`gcloud auth application-default login --scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file`.",
        )
    except Exception as e:
        return False, f"Google Drive upload failed: {e}"
