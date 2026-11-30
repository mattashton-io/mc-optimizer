import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types

from app.import_data import import_data_to_migration_center
from app.import_diff import (
    build_import_job_diff_csv,
    build_import_job_diff_markdown,
    compute_import_job_diff,
    export_import_job_diff,
)


def _mock_asset(
    asset_id: str,
    name: str,
    cores: int,
    mem_mb: int,
    cap_gib: int,
    free_gib: int,
    power: str = "ACTIVE",
    os_name: str = "Windows Server 2022",
    os_family: str = "OS_FAMILY_WINDOWS",
    sources: list[str] | None = None,
    labels: dict[str, str] | None = None,
) -> MagicMock:
    a = MagicMock()
    a.name = f"projects/test-project/locations/us-central1/assets/{asset_id}"
    a.sources = [
        f"projects/test-project/locations/us-central1/sources/{s}"
        for s in (sources or ["src-1"])
    ]
    a.assigned_groups = ["projects/test-project/locations/us-central1/groups/all-servers"]
    a.labels = labels or {}

    md = a.machine_details
    md.machine_name = name
    md.core_count = cores
    md.memory_mb = mem_mb
    md.power_state.name = power
    md.guest_os.os_name = os_name
    md.guest_os.family.name = os_family
    md.disks.total_capacity_bytes = cap_gib * (1024**3)
    md.disks.total_free_bytes = free_gib * (1024**3)
    d = MagicMock()
    d.capacity_bytes = cap_gib * (1024**3)
    d.free_bytes = free_gib * (1024**3)
    md.disks.disks.entries = [d]
    md.platform.generic_details.location = "VMM-HOST-01"
    md.platform.aws_ec2_details = None
    md.platform.azure_vm_details = None
    return a


class _FakeToolContext:
    def __init__(self, artifacts: dict[str, types.Part] | None = None) -> None:
        self.artifacts: dict[str, types.Part] = dict(artifacts or {})
        self.state: dict[str, str] = {}

    async def load_artifact(self, name: str):
        return self.artifacts.get(name)

    async def save_artifact(self, name: str, part: types.Part):
        self.artifacts[name] = part
        return 0


@pytest.mark.asyncio
async def test_replace_existing_does_not_delete_when_validation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    ctx = _FakeToolContext(
        {
            "vmInfo.csv": types.Part(text="MachineId,MachineName\nVM-1,SRV-1\n"),
            "diskInfo.csv": types.Part(
                text="MachineId,DiskLabel,SizeInGib,UsedInGib,StorageTypeLabel\nVM-1,DISK-1,64,32,Fixed\n"
            ),
        }
    )

    mock_client = MagicMock()
    src_obj = MagicMock()
    src_obj.name = "projects/test-project/locations/us-central1/sources/new-src"
    mock_client.create_source.return_value.result.return_value = src_obj

    job_obj = MagicMock()
    job_obj.name = "projects/test-project/locations/us-central1/importJobs/new-job"
    mock_client.create_import_job.return_value.result.return_value = job_obj

    df_resp = MagicMock()
    df_resp.upload_file_info.signed_uri = "https://upload.example.com"
    df_resp.upload_file_info.headers = {}
    mock_client.create_import_data_file.return_value.result.return_value = df_resp

    # Validation FAILS (state = 6 = FAILED_VALIDATION)
    failed_job = MagicMock()
    failed_job.state = 6
    failed_job.validation_report.file_validations = []
    failed_job.validation_report.job_errors = [
        MagicMock(error_details="Invalid CSV format")
    ]
    mock_client.get_import_job.return_value = failed_job

    put_ok = MagicMock(status_code=200)

    with (
        patch(
            "app.import_data.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.import_data.requests.put", return_value=put_ok),
    ):
        res = await import_data_to_migration_center(
            tool_context=ctx, replace_existing=True, delete_previous_jobs=True
        )

    assert "Error: Validation failed" in res
    assert "No previous assets or import jobs were deleted" in res
    mock_client.batch_delete_assets.assert_not_called()
    mock_client.delete_import_job.assert_not_called()
    mock_client.delete_source.assert_not_called()
    mock_client.run_import_job.assert_not_called()


@pytest.mark.asyncio
async def test_replace_existing_validates_then_snapshots_deletes_and_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    ctx = _FakeToolContext(
        {
            "vmInfo.csv": types.Part(text="MachineId,MachineName\nVM-1,SRV-1\n"),
            "diskInfo.csv": types.Part(
                text="MachineId,DiskLabel,SizeInGib,UsedInGib,StorageTypeLabel\nVM-1,DISK-1,64,32,Fixed\n"
            ),
        }
    )

    mock_client = MagicMock()
    new_src = MagicMock()
    new_src.name = "projects/test-project/locations/us-central1/sources/new-src"
    mock_client.create_source.return_value.result.return_value = new_src

    new_job = MagicMock()
    new_job.name = "projects/test-project/locations/us-central1/importJobs/new-job"
    mock_client.create_import_job.return_value.result.return_value = new_job

    df_resp = MagicMock()
    df_resp.upload_file_info.signed_uri = "https://upload.example.com"
    df_resp.upload_file_info.headers = {}
    mock_client.create_import_data_file.return_value.result.return_value = df_resp

    # First poll: READY (7) after validate; second poll: COMPLETED (3) after run
    ready_job = MagicMock()
    ready_job.name = new_job.name
    ready_job.state = 7

    done_job = MagicMock()
    done_job.name = new_job.name
    done_job.display_name = "new-job-display"
    done_job.state = 3
    done_job.asset_source = new_src.name
    done_job.execution_report.frames_reported = 1
    done_job.execution_report.total_rows_count = 1
    mock_client.get_import_job.side_effect = [ready_job, done_job]

    old_asset = _mock_asset("VM-1", "SRV-1", 4, 8192, 64, 16, sources=["old-src", "src-2"])
    mock_client.list_assets.return_value = [old_asset]

    old_job = MagicMock()
    old_job.name = "projects/test-project/locations/us-central1/importJobs/old-job"
    old_job.display_name = "old-job-display"
    old_job.state.name = "IMPORT_JOB_STATE_COMPLETED"
    old_job.asset_source = "projects/test-project/locations/us-central1/sources/old-src"
    old_job.execution_report.frames_reported = 1
    old_job.execution_report.total_rows_count = 1
    mock_client.list_import_jobs.return_value = [old_job, new_job]

    old_src = MagicMock()
    old_src.name = "projects/test-project/locations/us-central1/sources/old-src"
    old_src.display_name = "Old Source"
    old_src.state.name = "ACTIVE"
    mock_client.list_sources.return_value = [old_src, new_src]
    mock_client.list_import_data_files.return_value = []

    put_ok = MagicMock(status_code=200)

    with (
        patch(
            "app.import_data.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.import_data.requests.put", return_value=put_ok),
    ):
        res = await import_data_to_migration_center(
            tool_context=ctx, replace_existing=True, delete_previous_jobs=True
        )

    assert "Success: Data validated and imported" in res
    assert "deleted 1 old assets, 1 old import job(s), and 1 old source(s)" in res
    mock_client.batch_delete_assets.assert_called_once()
    mock_client.delete_import_job.assert_called_once()
    mock_client.delete_source.assert_called_once()
    mock_client.run_import_job.assert_called_once_with(name=new_job.name)
    assert "pre_import_snapshot.json" in ctx.artifacts
    assert "last_import_job_metadata.json" in ctx.artifacts


@pytest.mark.asyncio
async def test_export_import_job_diff_generates_md_and_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    pre_snapshot = {
        "captured_at": "2026-11-30T19:00:00Z",
        "import_jobs": [
            {
                "job_id": "old-job-1",
                "display_name": "oct-import",
                "state": "IMPORT_JOB_STATE_COMPLETED",
                "asset_source_id": "old-src-1",
                "frames_reported": 2,
                "complete_time": "2026-10-21T15:26:04Z",
                "data_files": [{"id": "vminfo", "display_name": "vmInfo.csv"}],
            }
        ],
        "assets": [
            {
                "machine_id": "VM-001",
                "machine_name": "SRV-001",
                "cores": 4,
                "memory_gib": 8.0,
                "total_disk_allocated_gib": 100.0,
                "total_disk_used_gib": 50.0,
                "disk_count": 1,
                "os_name": "Windows Server 2022",
                "os_family": "Windows",
                "power_state": "ACTIVE",
                "hosting_location": "HOST-1",
                "sources": ["old-src-1", "old-src-2"],
                "source_count": 2,
                "labels": {"source_platform": "hyperv"},
            },
            {
                "machine_id": "VM-002",
                "machine_name": "SRV-002",
                "cores": 8,
                "memory_gib": 16.0,
                "total_disk_allocated_gib": 200.0,
                "total_disk_used_gib": 100.0,
                "disk_count": 1,
                "os_name": "Ubuntu 22.04",
                "os_family": "Linux",
                "power_state": "ACTIVE",
                "hosting_location": "HOST-2",
                "sources": ["old-src-1"],
                "source_count": 1,
                "labels": {},
            },
        ],
    }

    run_meta = {
        "replace_existing": True,
        "delete_previous_jobs": True,
        "deleted_assets_count": 2,
        "deleted_jobs_count": 1,
        "deleted_sources_count": 2,
        "uploaded_files": ["vmInfo.csv", "diskInfo.csv"],
        "new_job": {
            "job_id": "new-job-2",
            "display_name": "nov-import",
            "state": "IMPORT_JOB_STATE_COMPLETED",
            "asset_source_id": "new-src-2",
            "frames_reported": 2,
            "complete_time": "2026-11-30T19:35:00Z",
            "data_files": [{"id": "vminfo", "display_name": "vmInfo.csv"}],
        },
    }

    ctx = _FakeToolContext(
        {
            "pre_import_snapshot.json": types.Part(text=json.dumps(pre_snapshot)),
            "last_import_job_metadata.json": types.Part(text=json.dumps(run_meta)),
        }
    )
    ctx.state["last_export_prefix"] = "exports/all-servers-20261130"

    # Post-import live assets: VM-001 changed cores 4->8 & deduplicated sources 2->1; VM-002 removed; VM-003 added
    live_assets = [
        _mock_asset(
            "VM-001",
            "SRV-001",
            cores=8,
            mem_mb=8192,
            cap_gib=100,
            free_gib=50,
            sources=["new-src-2"],
            labels={"source_platform": "hyperv"},
        ),
        _mock_asset(
            "VM-003",
            "SRV-003",
            cores=2,
            mem_mb=4096,
            cap_gib=64,
            free_gib=32,
            sources=["new-src-2"],
            labels={"source_platform": "hyperv"},
        ),
    ]

    mock_client = MagicMock()
    mock_client.list_assets.return_value = live_assets

    uploaded: dict[str, bytes] = {}

    def fake_write(gcs_path: str, data: bytes, content_type: str = ""):
        uploaded[gcs_path] = data
        return f"gs://test-project-mc-data-prep/{gcs_path}"

    with (
        patch(
            "app.import_diff.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.import_diff.write_gcs_bytes", side_effect=fake_write),
        patch("app.import_diff.get_bucket_name", return_value="test-project-mc-data-prep"),
    ):
        res = await export_import_job_diff(tool_context=ctx)

    assert "exports/all-servers-20261130/import_job_diff.md" in uploaded
    assert "exports/all-servers-20261130/import_job_diff.csv" in uploaded
    assert "Added: **1** | Removed: **1** | Spec Modified: **1**" in res

    md_text = uploaded["exports/all-servers-20261130/import_job_diff.md"].decode("utf-8")
    assert "oct-import" in md_text
    assert "nov-import" in md_text
    assert "VM-003" in md_text
    assert "VM-002" in md_text
    assert "VM-001" in md_text

    csv_text = uploaded["exports/all-servers-20261130/import_job_diff.csv"].decode("utf-8")
    assert "ADDED" in csv_text
    assert "REMOVED" in csv_text
    assert "SPEC_MODIFIED" in csv_text
