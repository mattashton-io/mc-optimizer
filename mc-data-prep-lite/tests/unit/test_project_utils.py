import importlib.util
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from app.app_utils.project_utils import get_project_id, sync_project_env_vars

_TF_HELPER_PATH = (
    Path(__file__).resolve().parents[2]
    / "deployment"
    / "terraform"
    / "shared"
    / "get_gcloud_project.py"
)


def _load_tf_helper():
    spec = importlib.util.spec_from_file_location("get_gcloud_project", _TF_HELPER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_get_project_id_reads_gcloud_config_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("CLOUDSDK_CORE_PROJECT", raising=False)

    mock_proc = MagicMock(returncode=0, stdout="chicago-ps-ashton\n")
    with patch("app.app_utils.project_utils.subprocess.run", return_value=mock_proc):
        assert get_project_id() == "chicago-ps-ashton"


def test_get_project_id_ignores_placeholder_env_and_reads_gcloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "your-gcp-project-id")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "(unset)")
    monkeypatch.delenv("CLOUDSDK_CORE_PROJECT", raising=False)

    mock_proc = MagicMock(returncode=0, stdout="chicago-ps-ashton\n")
    with patch("app.app_utils.project_utils.subprocess.run", return_value=mock_proc):
        assert get_project_id() == "chicago-ps-ashton"


def test_sync_project_env_vars_sets_both_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("CLOUDSDK_CORE_PROJECT", raising=False)

    mock_proc = MagicMock(returncode=0, stdout="chicago-ps-ashton\n")
    with patch("app.app_utils.project_utils.subprocess.run", return_value=mock_proc):
        resolved = sync_project_env_vars()
        assert resolved == "chicago-ps-ashton"
        assert os.environ["GOOGLE_CLOUD_PROJECT"] == "chicago-ps-ashton"
        assert os.environ["GCP_PROJECT_ID"] == "chicago-ps-ashton"


def test_tf_gcloud_helper_reads_gcloud_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = _load_tf_helper()
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("CLOUDSDK_CORE_PROJECT", raising=False)

    mock_proc = MagicMock(returncode=0, stdout="chicago-ps-ashton\n")
    with patch.object(helper.subprocess, "run", return_value=mock_proc):
        assert helper.resolve_gcloud_project() == "chicago-ps-ashton"


def test_tf_gcloud_helper_script_outputs_valid_json() -> None:
    result = subprocess.run(
        ["python3", str(_TF_HELPER_PATH)],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout)
    assert "project_id" in payload
    assert isinstance(payload["project_id"], str)
