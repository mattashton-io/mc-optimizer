import os
import subprocess

import google.auth


_PLACEHOLDER_PROJECT_IDS = {"(unset)", "your-gcp-project-id"}


def _clean_project_id(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned or cleaned in _PLACEHOLDER_PROJECT_IDS:
        return None
    return cleaned


def get_project_id() -> str | None:
    """Returns the GCP project ID.

    Resolution order:
    1. Explicit environment variables (`GCP_PROJECT_ID`, `GOOGLE_CLOUD_PROJECT`,
       `CLOUDSDK_CORE_PROJECT`), ignoring empty or placeholder values.
    2. Active `gcloud` CLI config (`gcloud config get-value project --quiet`).
    3. Application Default Credentials (`google.auth.default()`).
    """
    # 1. Check explicit environment variables (e.g., Agent Runtime, Cloud Run, tests)
    for env_var in ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT"):
        project_id = _clean_project_id(os.environ.get(env_var))
        if project_id:
            return project_id

    # 2. Check active gcloud CLI configuration
    try:
        result = subprocess.run(
            ["gcloud", "config", "get-value", "project", "--quiet"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            project_id = _clean_project_id(result.stdout)
            if project_id:
                return project_id
    except OSError:
        pass
    except Exception:
        pass

    # 3. Check Application Default Credentials
    try:
        _, project_id = google.auth.default()
        project_id = _clean_project_id(project_id)
        if project_id:
            return project_id
    except Exception:
        pass

    return None


def sync_project_env_vars() -> str | None:
    """Resolves the active GCP project and populates standard project env vars."""
    project_id = get_project_id()
    if project_id:
        os.environ["GOOGLE_CLOUD_PROJECT"] = project_id
        os.environ["GCP_PROJECT_ID"] = project_id
    return project_id
