from unittest.mock import MagicMock, patch

import pytest

from app.assign_groups import auto_group_assets_by_use_case, classify_asset_use_cases
from app.comprehensive_report import (
    build_comprehensive_assessment_markdown,
    build_comprehensive_assessment_pdf,
    export_comprehensive_assessment_pdf,
)
from app.export_data import _asset_to_vm_record


def _make_asset(
    aid: str,
    cores: int,
    mem_mb: int,
    cap_gib: int,
    free_gib: int,
    os_name: str,
    os_family: str = "OS_FAMILY_WINDOWS",
    power: str = "ACTIVE",
    host: str = "VMM-HOST-0001",
) -> MagicMock:
    a = MagicMock()
    a.name = f"projects/test-project/locations/us-central1/assets/{aid}"
    a.assigned_groups = []
    a.labels = {"source_platform": "hyperv"}
    a.performance_data.daily_resource_usage_aggregations = []

    md = a.machine_details
    md.uuid = aid
    md.machine_name = f"SRV-{aid}"
    md.core_count = cores
    md.memory_mb = mem_mb
    md.power_state.name = power
    md.guest_os.os_name = os_name
    md.guest_os.family.name = os_family
    md.guest_os.version = ""
    md.disks.total_capacity_bytes = cap_gib * (1024**3)
    md.disks.total_free_bytes = free_gib * (1024**3)
    d = MagicMock()
    d.capacity_bytes = cap_gib * (1024**3)
    d.free_bytes = free_gib * (1024**3)
    d.disk_label = "DISK-01"
    d.disk_label_type = "DynamicallyExpanding"
    d.partitions.entries = []
    md.disks.disks.entries = [d]
    md.platform.generic_details.location = host
    md.platform.vmware_details = None
    md.platform.aws_ec2_details = None
    md.platform.azure_vm_details = None
    md.platform.physical_details = None
    md.network.primary_ip_address = ""
    md.network.public_ip_address = ""
    md.network.primary_mac_address = ""
    md.network.adapters.entries = []
    return a


def test_classify_asset_use_cases_covers_all_archetypes() -> None:
    ws = _make_asset("VM-WS", 4, 8192, 64, 10, "Windows 10")
    ws_groups = classify_asset_use_cases(ws)
    assert "powered-on-servers" in ws_groups
    assert "workstations-vdi" in ws_groups
    assert "eol-legacy-os" in ws_groups

    db = _make_asset("VM-DB", 16, 65536, 500, 100, "Windows Server 2022 Datacenter")
    db_groups = classify_asset_use_cases(db)
    assert "databases-enterprise-apps" in db_groups
    assert "high-memory-workloads" in db_groups
    assert "high-cpu-compute" in db_groups

    mega = _make_asset(
        "VM-NVR", 12, 16384, 115687, 90000, "Windows Server 2019 Standard", power="SUSPENDED"
    )
    mega_groups = classify_asset_use_cases(mega)
    assert "powered-off-decommission-candidates" in mega_groups
    assert "mega-storage-media-nvr" in mega_groups

    lin = _make_asset("VM-LIN", 4, 8192, 100, 50, "Unknown", os_family="OS_FAMILY_LINUX")
    lin_groups = classify_asset_use_cases(lin)
    assert "linux-and-appliances" in lin_groups


@pytest.mark.asyncio
async def test_auto_group_assets_by_use_case(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    assets = [
        _make_asset("VM-1", 4, 8192, 64, 10, "Windows 11"),
        _make_asset("VM-2", 16, 65536, 500, 100, "Windows Server 2016 Standard"),
    ]
    mock_client = MagicMock()
    mock_client.list_assets.return_value = assets
    mock_client.list_groups.return_value = []

    with patch(
        "app.assign_groups.migrationcenter_v1.MigrationCenterClient",
        return_value=mock_client,
    ):
        res = await auto_group_assets_by_use_case()

    assert "Migration Center Use-Case Groupings Populated" in res
    assert "`powered-on-servers`" in res
    assert "`workstations-vdi`" in res
    assert "`databases-enterprise-apps`" in res
    assert "`near-eol-win2016`" in res
    assert mock_client.create_group.call_count >= 5
    assert mock_client.add_assets_to_group.call_count >= 5


def test_build_comprehensive_assessment_pdf_and_markdown() -> None:
    assets = [
        _make_asset("VM-1", 4, 8192, 64, 10, "Windows 11"),
        _make_asset("VM-2", 16, 65536, 500, 100, "Windows Server 2022 Datacenter"),
        _make_asset("VM-3", 12, 16384, 115687, 90000, "Windows Server 2019 Standard", power="SUSPENDED"),
        _make_asset("VM-4", 4, 8192, 100, 50, "Unknown", os_family="OS_FAMILY_LINUX"),
    ]
    records = [_asset_to_vm_record(a, i + 1) for i, a in enumerate(assets)]

    pdf_bytes = build_comprehensive_assessment_pdf(
        records=records,
        raw_assets=assets,
        project_id="test-project",
        location="us-central1",
    )
    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert pdf_bytes.rstrip().endswith(b"%%EOF")
    assert len(pdf_bytes) > 5000

    md = build_comprehensive_assessment_markdown(
        records=records,
        raw_assets=assets,
        project_id="test-project",
        location="us-central1",
    )
    assert "Top 10 Customer Discovery Questions" in md
    assert "Q1." in md
    assert "Q10." in md


@pytest.mark.asyncio
async def test_export_comprehensive_assessment_pdf_uploads_to_gcs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    assets = [_make_asset("VM-1", 4, 8192, 64, 10, "Windows 11")]
    mock_client = MagicMock()
    mock_client.list_assets.return_value = assets

    uploaded: dict[str, bytes] = {}

    def fake_write(gcs_path: str, data: bytes, content_type: str = ""):
        uploaded[gcs_path] = data
        return f"gs://test-project-mc-data-prep/{gcs_path}"

    with (
        patch(
            "app.comprehensive_report.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.comprehensive_report.write_gcs_bytes", side_effect=fake_write),
        patch(
            "app.comprehensive_report.get_bucket_name",
            return_value="test-project-mc-data-prep",
        ),
    ):
        res = await export_comprehensive_assessment_pdf(
            export_prefix="exports/test-run", upload_to_drive=False
        )

    assert "exports/test-run/comprehensive_assessment_report.pdf" in uploaded
    assert "exports/test-run/comprehensive_assessment_report.md" in uploaded
    assert "Comprehensive Executive Assessment & Discovery Report Exported" in res
