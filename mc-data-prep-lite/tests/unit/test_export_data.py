import io
from unittest.mock import AsyncMock, MagicMock, patch

import openpyxl
import pandas as pd
import pytest

from app.data_prep import _transform_in_memory, process_inventory_upload
from app.export_data import (
    DISK_INFO_REQUIRED_COLUMNS,
    PERF_INFO_COLUMNS,
    RVTOOLS_SHEETS,
    RVTOOLS_VCPU_HEADERS,
    RVTOOLS_VDISK_HEADERS,
    RVTOOLS_VHOST_HEADERS,
    RVTOOLS_VINFO_HEADERS,
    RVTOOLS_VMEMORY_HEADERS,
    RVTOOLS_VNETWORK_HEADERS,
    RVTOOLS_VPARTITION_HEADERS,
    TAG_INFO_COLUMNS,
    VM_INFO_COLUMNS,
    build_specs_snapshot_markdown,
    build_specs_snapshot_pdf,
    compute_specs_metrics,
    export_to_migration_center_templates,
    export_to_rvtools_xlsx,
    fetch_vm_records,
)


def _make_mock_asset(
    asset_id: str,
    machine_name: str,
    cores: int,
    memory_mb: int,
    disk_gb: int,
    free_gb: int,
    os_family: str,
    os_name: str,
    groups: list[str],
    labels: dict[str, str],
    location: str = "AVS-Cluster-1",
) -> MagicMock:
    asset = MagicMock()
    asset.name = f"projects/test-project/locations/us-central1/assets/{asset_id}"
    asset.create_time.seconds = 1792775058
    asset.labels = labels
    asset.assigned_groups = [
        f"projects/test-project/locations/us-central1/groups/{g}" for g in groups
    ]

    md = asset.machine_details
    md.uuid = asset_id
    md.machine_name = machine_name
    md.create_time.seconds = 1792627200
    md.core_count = cores
    md.memory_mb = memory_mb
    md.power_state.name = "ACTIVE"
    md.architecture.cpu_socket_count = 2 if cores >= 4 else 1

    md.guest_os.family.name = os_family
    md.guest_os.os_name = os_name
    md.guest_os.version = "2022"

    md.network.primary_ip_address = "10.10.1.15"
    md.network.public_ip_address = ""
    md.network.primary_mac_address = "00:50:56:01:02:03"
    adapter = MagicMock()
    adapter.mac_address = "00:50:56:01:02:03"
    adapter.adapter_type = "Vmxnet3"
    addr = MagicMock()
    addr.ip_address = "10.10.1.15"
    adapter.addresses.entries = [addr]
    md.network.adapters.entries = [adapter]

    cap_bytes = int(disk_gb * (1024**3))
    free_bytes = int(free_gb * (1024**3))
    md.disks.total_capacity_bytes = cap_bytes
    md.disks.total_free_bytes = free_bytes
    d_entry = MagicMock()
    d_entry.capacity_bytes = cap_bytes
    d_entry.free_bytes = free_bytes
    d_entry.disk_label = "Hard disk 1"
    d_entry.disk_label_type = "Standard"
    d_entry.vmware.thin_provisioned = True
    part = MagicMock()
    part.mount_point = "C:\\" if "WINDOWS" in os_family else "/"
    d_entry.partitions.entries = [part]
    md.disks.disks.entries = [d_entry]

    md.platform.generic_details.location = location
    md.platform.vmware_details.vcenter_folder = "/Datacenter-01/vm"
    md.platform.vmware_details.vcenter_uri = "vcenter.test.local"
    md.platform.vmware_details.vcenter_version = "8.0.3.0"
    md.platform.vmware_details.esx_version = "VMware ESXi 8.0.2"
    md.platform.vmware_details.vcenter_vm_id = f"vm-{asset_id}"
    md.platform._pb.WhichOneof.return_value = "vmware_details"

    agg = MagicMock()
    agg.date.year = 2026
    agg.date.month = 6
    agg.date.day = 15
    agg.cpu.utilization_percentage.mean = 42.5
    agg.memory.utilization_percentage.mean = 65.0
    agg.disk.iops.mean = 120.0
    agg.network.ingress_bps.mean = 5000.0
    agg.network.egress_bps.mean = 4000.0
    asset.performance_data.daily_resource_usage_aggregations = [agg]

    return asset


def _sample_mock_assets() -> list[MagicMock]:
    return [
        _make_mock_asset(
            asset_id="win-vm-01",
            machine_name="WIN-SRV-01",
            cores=4,
            memory_mb=16384,
            disk_gb=200,
            free_gb=50,
            os_family="OS_FAMILY_WINDOWS",
            os_name="Microsoft Windows Server 2022 (64-bit)",
            groups=["all-servers", "windows-servers"],
            labels={"env": "prod", "source_platform": "vmware"},
        ),
        _make_mock_asset(
            asset_id="lin-vm-01",
            machine_name="LIN-SRV-01",
            cores=8,
            memory_mb=32768,
            disk_gb=500,
            free_gb=200,
            os_family="OS_FAMILY_LINUX",
            os_name="Ubuntu 22.04 LTS",
            groups=["all-servers", "linux-servers"],
            labels={"env": "prod", "source_platform": "vmware"},
        ),
        _make_mock_asset(
            asset_id="lin-vm-02",
            machine_name="LIN-SRV-02",
            cores=32,
            memory_mb=131072,
            disk_gb=1500,
            free_gb=300,
            os_family="OS_FAMILY_LINUX",
            os_name="Red Hat Enterprise Linux 9 (64-bit)",
            groups=["all-servers", "linux-servers"],
            labels={"env": "staging", "source_platform": "vmware"},
        ),
    ]


@pytest.mark.asyncio
async def test_export_to_migration_center_templates_all_and_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    mock_client = MagicMock()
    mock_client.list_assets.return_value = _sample_mock_assets()

    g_win = MagicMock()
    g_win.name = "projects/test-project/locations/us-central1/groups/windows-servers"
    g_win.display_name = "Windows Servers"
    g_lin = MagicMock()
    g_lin.name = "projects/test-project/locations/us-central1/groups/linux-servers"
    g_lin.display_name = "Linux Servers"
    mock_client.list_groups.return_value = [g_win, g_lin]

    uploaded_blobs: dict[str, bytes] = {}

    def fake_write_gcs_bytes(
        gcs_path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> str:
        uploaded_blobs[gcs_path] = data
        return f"gs://test-project-mc-data-prep/{gcs_path}"

    mock_tool_ctx = MagicMock()
    mock_tool_ctx.save_artifact = AsyncMock()

    with (
        patch(
            "app.export_data.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.export_data.write_gcs_bytes", side_effect=fake_write_gcs_bytes),
        patch(
            "app.export_data.get_bucket_name", return_value="test-project-mc-data-prep"
        ),
    ):
        # 1. Export all servers
        res_all = await export_to_migration_center_templates(
            group_id=None,
            export_prefix="exports/test-all",
            tool_context=mock_tool_ctx,
        )
        assert "3 VMs" in res_all
        assert "exports/test-all/vmInfo.csv" in uploaded_blobs
        assert "exports/test-all/diskInfo.csv" in uploaded_blobs
        assert "exports/test-all/tagInfo.csv" in uploaded_blobs
        assert "exports/test-all/perfInfo.csv" in uploaded_blobs
        assert "exports/test-all/specs_snapshot.md" in uploaded_blobs
        assert "exports/test-all/specs_snapshot.pdf" in uploaded_blobs

        df_vminfo = pd.read_csv(
            io.BytesIO(uploaded_blobs["exports/test-all/vmInfo.csv"])
        )
        assert list(df_vminfo.columns) == VM_INFO_COLUMNS
        assert len(df_vminfo) == 3

        df_diskinfo = pd.read_csv(
            io.BytesIO(uploaded_blobs["exports/test-all/diskInfo.csv"])
        )
        assert list(df_diskinfo.columns) == DISK_INFO_REQUIRED_COLUMNS
        assert len(df_diskinfo) == 3

        df_taginfo = pd.read_csv(
            io.BytesIO(uploaded_blobs["exports/test-all/tagInfo.csv"])
        )
        assert list(df_taginfo.columns) == TAG_INFO_COLUMNS
        assert len(df_taginfo) == 6

        df_perfinfo = pd.read_csv(
            io.BytesIO(uploaded_blobs["exports/test-all/perfInfo.csv"])
        )
        assert list(df_perfinfo.columns) == PERF_INFO_COLUMNS
        assert len(df_perfinfo) == 3

        # 2. Export only Linux Servers group by display name
        uploaded_blobs.clear()
        res_linux = await export_to_migration_center_templates(
            group_id="Linux Servers",
            export_prefix="exports/test-linux",
            tool_context=mock_tool_ctx,
        )
        assert "2 VMs" in res_linux
        df_linux_vms = pd.read_csv(
            io.BytesIO(uploaded_blobs["exports/test-linux/vmInfo.csv"])
        )
        assert len(df_linux_vms) == 2
        assert set(df_linux_vms["MachineName"]) == {"LIN-SRV-01", "LIN-SRV-02"}


@pytest.mark.asyncio
async def test_export_to_rvtools_xlsx_matches_rvtools_requirements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    mock_client = MagicMock()
    mock_client.list_assets.return_value = _sample_mock_assets()
    mock_client.list_groups.return_value = []

    uploaded_blobs: dict[str, bytes] = {}

    def fake_write_gcs_bytes(
        gcs_path: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> str:
        uploaded_blobs[gcs_path] = data
        return f"gs://test-project-mc-data-prep/{gcs_path}"

    with (
        patch(
            "app.export_data.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.export_data.write_gcs_bytes", side_effect=fake_write_gcs_bytes),
        patch(
            "app.export_data.get_bucket_name", return_value="test-project-mc-data-prep"
        ),
    ):
        res = await export_to_rvtools_xlsx(
            group_id="all-servers",
            export_prefix="exports/rvtools-test",
        )

    assert "RVTools XLSX & Specs Snapshot Export Complete" in res
    assert "exports/rvtools-test/rvtools.xlsx" in uploaded_blobs
    assert "exports/rvtools-test/specs_snapshot.md" in uploaded_blobs
    assert "exports/rvtools-test/specs_snapshot.pdf" in uploaded_blobs

    xlsx_bytes = uploaded_blobs["exports/rvtools-test/rvtools.xlsx"]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))

    # 1. Verify exact sheet names and order
    assert wb.sheetnames == RVTOOLS_SHEETS

    # 2. Verify exact headers on every RVTools tab
    expected_headers = {
        "vInfo": RVTOOLS_VINFO_HEADERS,
        "vDisk": RVTOOLS_VDISK_HEADERS,
        "vPartition": RVTOOLS_VPARTITION_HEADERS,
        "vCPU": RVTOOLS_VCPU_HEADERS,
        "vMemory": RVTOOLS_VMEMORY_HEADERS,
        "vNetwork": RVTOOLS_VNETWORK_HEADERS,
        "vHost": RVTOOLS_VHOST_HEADERS,
    }
    for sheet_name, exp_cols in expected_headers.items():
        ws = wb[sheet_name]
        actual_cols = [c.value for c in ws[1]]
        assert actual_cols == exp_cols, f"Header mismatch in sheet {sheet_name}"

    # 3. Verify numeric types and values on vInfo row 2
    vinfo_row2 = dict(
        zip(RVTOOLS_VINFO_HEADERS, [c.value for c in wb["vInfo"][2]])
    )
    assert vinfo_row2["VM"] == "WIN-SRV-01"
    assert vinfo_row2["Powerstate"] == "poweredOn"
    assert vinfo_row2["Template"] == "False"
    assert isinstance(vinfo_row2["CPUs"], int) and vinfo_row2["CPUs"] == 4
    assert isinstance(vinfo_row2["Memory"], int) and vinfo_row2["Memory"] == 16384
    assert (
        isinstance(vinfo_row2["Total disk capacity MiB"], int)
        and vinfo_row2["Total disk capacity MiB"] == 200 * 1024
    )

    # 4. Verify round-trip compatibility with process_inventory_upload and _transform_in_memory
    sheets_dict = pd.read_excel(io.BytesIO(xlsx_bytes), sheet_name=None)
    merged_df = process_inventory_upload(sheets_dict)
    assert len(merged_df) == 3
    transformed = _transform_in_memory(merged_df, pd.DataFrame(), "vmware")
    assert len(transformed["vms"]) == 3
    assert set(transformed["vms"]["MachineName"]) == {
        "WIN-SRV-01",
        "LIN-SRV-01",
        "LIN-SRV-02",
    }


@pytest.mark.asyncio
async def test_specs_snapshot_markdown_and_pdf_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    mock_client = MagicMock()
    mock_client.list_assets.return_value = _sample_mock_assets()
    mock_client.list_groups.return_value = []

    with patch(
        "app.export_data.migrationcenter_v1.MigrationCenterClient",
        return_value=mock_client,
    ):
        records, project_id, location, scope = await fetch_vm_records()

    metrics = compute_specs_metrics(records)
    # CPUs: [4, 8, 32] -> total=44, mean=14.67, median=8.0, skew > 0 (right-skewed)
    assert metrics["cpu"]["total"] == 44.0
    assert round(metrics["cpu"]["mean"], 2) == 14.67
    assert metrics["cpu"]["median"] == 8.0
    assert metrics["cpu"]["skew"] > 1.0

    # Memory: [16, 32, 128] GiB = 176 GiB = 0.171875 TiB
    assert metrics["mem_gib"]["total"] == 176.0
    assert round(metrics["mem_tib"]["total"], 4) == round(176.0 / 1024.0, 4)

    # Storage: [200, 500, 1500] GiB = 2200 GiB = 2.1484375 TiB
    assert metrics["alloc_gib"]["total"] == 2200.0
    assert round(metrics["alloc_tib"]["total"], 3) == round(2200.0 / 1024.0, 3)

    # OS Breakdown: 1 Windows, 2 Linux
    assert metrics["os_breakdown"]["Windows"]["count"] == 1.0
    assert metrics["os_breakdown"]["Linux"]["count"] == 2.0

    md_text = build_specs_snapshot_markdown(records, project_id, location, scope)
    assert "44 vCPUs" in md_text
    assert "GiB" in md_text and "TiB" in md_text
    assert "Skewness" in md_text
    assert "Windows" in md_text and "Linux" in md_text
    assert "```mermaid" in md_text
    assert "xychart-beta" in md_text

    pdf_bytes = build_specs_snapshot_pdf(records, project_id, location, scope)
    assert pdf_bytes.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf_bytes
    assert b"Statistical Capacity & Distribution Metrics" in pdf_bytes
    assert b"Linux vs. Windows" in pdf_bytes
    assert b"GiB" in pdf_bytes and b"TiB" in pdf_bytes
