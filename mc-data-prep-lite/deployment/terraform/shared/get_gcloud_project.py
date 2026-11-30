#!/usr/bin/env python3
"""Terraform external data source helper that resolves the active GCP project from gcloud config."""

import json
import os
import subprocess

_PLACEHOLDER_VALUES = {"(unset)", "your-gcp-project-id"}


def resolve_gcloud_project() -> str:
    """Returns the active GCP project from gcloud config, with env var fallback."""
    try:
        result = subprocess.run(
            ["gcloud", "config", "get-value", "project", "--quiet"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            project = result.stdout.strip()
            if project and project not in _PLACEHOLDER_VALUES:
                return project
    except OSError:
        pass

    for env_var in ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT"):
        val = (os.environ.get(env_var) or "").strip()
        if val and val not in _PLACEHOLDER_VALUES:
            return val

    return ""


if __name__ == "__main__":
    print(json.dumps({"project_id": resolve_gcloud_project()}))
