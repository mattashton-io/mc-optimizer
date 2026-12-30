from unittest.mock import MagicMock, patch

from app.app_utils.drive_utils import (
    is_auto_drive_upload_enabled,
    try_upload_to_google_drive,
)


def test_is_auto_drive_upload_enabled_defaults_and_overrides(monkeypatch) -> None:
    monkeypatch.delenv("AUTO_UPLOAD_TO_DRIVE", raising=False)
    assert is_auto_drive_upload_enabled() is True
    assert is_auto_drive_upload_enabled(False) is False
    assert is_auto_drive_upload_enabled(True) is True

    monkeypatch.setenv("AUTO_UPLOAD_TO_DRIVE", "false")
    assert is_auto_drive_upload_enabled() is False
    assert is_auto_drive_upload_enabled(True) is True


def test_try_upload_to_google_drive_uses_tool_context_user_token(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_DRIVE_FOLDER_ID", "folder-123")
    ctx = MagicMock()
    ctx.state = {"drive_access_token": "user-oauth-token-abc"}

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "id": "file-999",
        "name": "report.pdf",
        "webViewLink": "https://drive.google.com/file/d/file-999/view",
    }

    with (
        patch("app.app_utils.drive_utils.get_project_id", return_value="test-proj"),
        patch("app.app_utils.drive_utils.requests.post", return_value=mock_resp) as mock_post,
    ):
        ok, link = try_upload_to_google_drive(
            b"%PDF-1.4 sample",
            "report.pdf",
            mime_type="application/pdf",
            tool_context=ctx,
        )

    assert ok is True
    assert link == "https://drive.google.com/file/d/file-999/view"
    call_kwargs = mock_post.call_args.kwargs
    assert call_kwargs["headers"]["Authorization"] == "Bearer user-oauth-token-abc"
    assert b'"parents": ["folder-123"]' in call_kwargs["data"]
    assert "supportsAllDrives=true" in mock_post.call_args.args[0]


def test_try_upload_to_google_drive_graceful_fallback_without_scope(monkeypatch) -> None:
    monkeypatch.delenv("GOOGLE_DRIVE_ACCESS_TOKEN", raising=False)
    with patch(
        "app.app_utils.drive_utils.google.auth.default",
        side_effect=RuntimeError("no drive scope"),
    ):
        ok, msg = try_upload_to_google_drive(b"hello", "report.md", mime_type="text/markdown")

    assert ok is False
    assert "drive.file" in msg
