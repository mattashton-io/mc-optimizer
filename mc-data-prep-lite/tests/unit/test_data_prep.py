# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import io
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from google.genai import types

from app.data_prep import _transform_in_memory, process_inventory_upload


def test_process_inventory_upload_standard_mc_csv() -> None:
    """Tests that a standard Migration Center CSV is returned unmodified."""
    df_single = pd.DataFrame(
        {
            "VM": ["vm-1", "vm-2"],
            "AllocatedProcessorCoreCount": [2, 4],
            "MemoryGiB": [4.0, 8.0],
        }
    )
    file_dict = {"default": df_single}
    result = process_inventory_upload(file_dict)
    pd.testing.assert_frame_equal(result, df_single)


def test_process_inventory_upload_rvtools_format() -> None:
    """Tests that RVTools format sheets are correctly aggregated, joined, and fell back."""
    df_vinfo = pd.DataFrame(
        {
            "VM": ["vm-1", "vm-2"],
            "Path": ["[ds] vm-1/vm-1.vmx", "[ds] vm-2/vm-2.vmx"],
            "CPUs": [1, 2],  # Conflicting CPUs column in vInfo
            "Memory": [1024, 2048],
        }
    )
    df_vcpu = pd.DataFrame(
        {
            "VM": ["vm-1", "vm-2"],
            "CPUs": [2, 4],  # Correct CPU counts from vCPU sheet
        }
    )
    df_vmem = pd.DataFrame(
        {
            "VM": ["vm-1", "vm-2"],
            "Size MiB": [2048, 4096],  # Correct Memory sizes from vMemory sheet
        }
    )
    df_vpart = pd.DataFrame(
        {
            "VM": ["vm-1", "vm-1", "vm-2"],
            "Disk": ["C:\\", "D:\\", "C:\\"],
            "Capacity MiB": [10000, 20000, 30000],
            "Consumed MiB": [2000, 4000, 6000],
        }
    )

    file_dict = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    result = process_inventory_upload(file_dict)

    # Check merged and target columns are present
    assert "CPUs" in result.columns
    assert "Size MiB" in result.columns
    assert "Capacity MiB" in result.columns
    assert "Consumed MiB" in result.columns

    # Verify joined/aggregated values
    assert result.loc[result["VM"] == "vm-1", "CPUs"].values[0] == 1
    assert result.loc[result["VM"] == "vm-2", "CPUs"].values[0] == 2

    assert result.loc[result["VM"] == "vm-1", "Size MiB"].values[0] == 2048
    assert result.loc[result["VM"] == "vm-2", "Size MiB"].values[0] == 4096

    # vm-1 capacity: 10000 + 20000 = 30000. vm-1 consumed: 2000 + 4000 = 6000
    assert result.loc[result["VM"] == "vm-1", "Capacity MiB"].values[0] == 30000
    assert result.loc[result["VM"] == "vm-1", "Consumed MiB"].values[0] == 6000

    # vm-2 capacity: 30000. vm-2 consumed: 6000
    assert result.loc[result["VM"] == "vm-2", "Capacity MiB"].values[0] == 30000
    assert result.loc[result["VM"] == "vm-2", "Consumed MiB"].values[0] == 6000


def test_process_inventory_upload_rvtools_fallback_storage() -> None:
    """Tests that if vPartition has no data, Capacity MiB falls back to Total disk capacity MiB and Consumed MiB falls back to In Use MiB."""
    df_vinfo = pd.DataFrame(
        {
            "VM": ["vm-1"],
            "CPUs": [2],
            "Memory": [2048],
            "Total disk capacity MiB": [50000],  # Hardware disk capacity fallback
            "In Use MiB": [15000],  # Hardware used disk fallback
        }
    )
    df_vcpu = pd.DataFrame({"VM": ["vm-1"], "CPUs": [2]})
    df_vmem = pd.DataFrame({"VM": ["vm-1"], "Size MiB": [2048]})
    df_vpart = pd.DataFrame(
        columns=["VM", "Capacity MiB", "Consumed MiB"]
    )  # Empty partition sheet

    file_dict = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    result = process_inventory_upload(file_dict)

    # Verify that capacity and consumed fallback worked
    assert "Capacity MiB" in result.columns
    assert "Consumed MiB" in result.columns
    assert result.loc[result["VM"] == "vm-1", "Capacity MiB"].values[0] == 50000
    assert result.loc[result["VM"] == "vm-1", "Consumed MiB"].values[0] == 15000


def test_process_inventory_upload_failsafe_fallbacks() -> None:
    """Tests that if sheets fail to join (e.g. mismatched VM names or empty sheets), CPUs and Size MiB fall back to vInfo values."""
    df_vinfo = pd.DataFrame(
        {
            "VM": ["vm-1"],
            "CPUs": [8],  # Fail-safe CPUs in vInfo
            "Memory": [16384],  # Fail-safe Memory in vInfo
        }
    )
    df_vcpu = pd.DataFrame({"VM": ["vm-mismatched"], "CPUs": [2]})
    df_vmem = pd.DataFrame({"VM": ["vm-mismatched"], "Size MiB": [2048]})
    df_vpart = pd.DataFrame(columns=["VM", "Capacity MiB", "Consumed MiB"])

    file_dict = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    result = process_inventory_upload(file_dict)

    # CPUs and Size MiB should safely fall back to the vInfo values since join was empty/mismatched
    assert "CPUs" in result.columns
    assert "Size MiB" in result.columns
    assert result.loc[result["VM"] == "vm-1", "CPUs"].values[0] == 8
    assert result.loc[result["VM"] == "vm-1", "Size MiB"].values[0] == 16384


def test_transform_in_memory_vmware() -> None:
    """Tests that _transform_in_memory outputs exactly the official Google Cloud Migration Center manual CSV import headers and units."""
    df_info = pd.DataFrame(
        {
            "VM": ["vm-1"],
            "VM UUID": ["vm-uuid-1"],
            "Primary IP Address": ["10.0.0.1"],
            "Powerstate": ["poweredOn"],
            "OS according to the VMware Tools": ["Ubuntu Linux (64-bit)"],
            "CPUs": [2.0],
            "Size MiB": [2048.0],
            "Capacity MiB": [30000.0],
            "Consumed MiB": [24000.0],
        }
    )

    transformed = _transform_in_memory(df_info, pd.DataFrame(), "vmware")
    df_vms = transformed["vms"]

    # Verify correct official headers are present
    assert "MachineId" in df_vms.columns
    assert "MachineName" in df_vms.columns
    assert "PrimaryIPAddress(optional)" in df_vms.columns
    assert "TotalDiskAllocatedGiB" in df_vms.columns
    assert "TotalDiskUsedGiB" in df_vms.columns
    assert "AllocatedProcessorCoreCount" in df_vms.columns
    assert "MemoryGiB" in df_vms.columns
    assert "OsName" in df_vms.columns
    assert "OsType(optional)" in df_vms.columns
    assert "MachineStatus(optional)" in df_vms.columns

    # Verify unit conversions (MiB to GiB) and mappings
    assert (
        df_vms.loc[df_vms["MachineName"] == "vm-1", "MachineId"].values[0]
        == "vm-uuid-1"
    )
    assert (
        df_vms.loc[
            df_vms["MachineName"] == "vm-1", "PrimaryIPAddress(optional)"
        ].values[0]
        == "10.0.0.1"
    )
    assert (
        df_vms.loc[
            df_vms["MachineName"] == "vm-1", "AllocatedProcessorCoreCount"
        ].values[0]
        == 2.0
    )
    assert (
        df_vms.loc[df_vms["MachineName"] == "vm-1", "MemoryGiB"].values[0] == 2.0
    )  # 2048 / 1024
    assert (
        df_vms.loc[df_vms["MachineName"] == "vm-1", "TotalDiskAllocatedGiB"].values[0]
        == 30000.0 / 1024.0
    )
    assert (
        df_vms.loc[df_vms["MachineName"] == "vm-1", "TotalDiskUsedGiB"].values[0]
        == 24000.0 / 1024.0
    )
    assert (
        df_vms.loc[df_vms["MachineName"] == "vm-1", "MachineStatus(optional)"].values[0]
        == "running"
    )


def test_process_inventory_upload_fallback() -> None:
    """Tests that process_inventory_upload returns the first sheet as fallback if formats don't match."""
    df_any = pd.DataFrame(
        {
            "VMName": ["vm-1"],
            "Cores": [2],
        }
    )
    file_dict = {"some_other_sheet": df_any}
    result = process_inventory_upload(file_dict)
    pd.testing.assert_frame_equal(result, df_any)


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_xlsx_passthrough() -> None:
    # Prepare dummy sheets for pd.read_excel
    df_vinfo = pd.DataFrame({
        "VM": ["my-rvtools-vm-1"],
        "VM UUID": ["uuid-12345"],
        "CPUs": [4],
        "Memory": [4096],
    })
    df_vcpu = pd.DataFrame({"VM": ["my-rvtools-vm-1"], "CPUs": [4]})
    df_vmem = pd.DataFrame({"VM": ["my-rvtools-vm-1"], "Size MiB": [4096]})
    df_vpart = pd.DataFrame(columns=["VM", "Capacity MiB", "Consumed MiB"])

    mock_sheets = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    mock_part = MagicMock()
    mock_part.inline_data = MagicMock()
    mock_part.inline_data.data = b"dummy_xlsx_content"
    mock_part.text = None

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(return_value=mock_part)
    mock_tool_context.save_artifact = AsyncMock()

    from app.data_prep import process_uploaded_infrastructure_file

    with patch("pandas.read_excel", return_value=mock_sheets):
        result = await process_uploaded_infrastructure_file(
            artifact_id="rvtools_export.xlsx",
            format_type="vmware",
            tool_context=mock_tool_context
        )

    # 1. Verify success message contains notice about raw RVTools .xlsx staging
    assert "Successfully processed 1 VMs" in result
    assert "Staged raw 'rvtools.xlsx' artifact successfully" in result

    # 2. Verify all expected artifacts are saved
    saved_artifacts = [call[0][0] for call in mock_tool_context.save_artifact.call_args_list]
    assert "rvtools.xlsx" in saved_artifacts
    assert "vmInfo.csv" in saved_artifacts
    assert "staged_labels.csv" in saved_artifacts


def test_filter_powered_on_vms_all_formats() -> None:
    """Tests that only poweredOn VMs are kept when Powerstate columns are present."""
    from app.data_prep import filter_powered_on_vms

    # 1. Exact match with Powerstate (case-insensitive values)
    df_with_power = pd.DataFrame({
        "VM": ["vm-on", "vm-off", "vm-suspended"],
        "Powerstate": ["poweredOn", "poweredOff", "suspended"],
    })
    filtered = filter_powered_on_vms(df_with_power)
    assert len(filtered) == 1
    assert filtered.iloc[0]["VM"] == "vm-on"

    # 2. Match with "Power State" (or other spacing / casing)
    df_power_space = pd.DataFrame({
        "VM": ["vm-on", "vm-off"],
        "Power State": ["poweredOn", "poweredOff"],
    })
    filtered_space = filter_powered_on_vms(df_power_space)
    assert len(filtered_space) == 1
    assert filtered_space.iloc[0]["VM"] == "vm-on"

    # 3. Match with "power_state"
    df_power_underscore = pd.DataFrame({
        "VM": ["vm-on", "vm-off"],
        "power_state": ["poweredOn", "poweredOff"],
    })
    filtered_underscore = filter_powered_on_vms(df_power_underscore)
    assert len(filtered_underscore) == 1
    assert filtered_underscore.iloc[0]["VM"] == "vm-on"

    # 4. No power column: should do nothing (no filtering)
    df_no_power = pd.DataFrame({
        "VM": ["vm-1", "vm-2"],
        "OtherCol": ["val1", "val2"],
    })
    filtered_no_power = filter_powered_on_vms(df_no_power)
    assert len(filtered_no_power) == 2


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_filters_powered_off() -> None:
    """Tests that process_uploaded_infrastructure_file filters out poweredOff VMs."""
    df_vinfo = pd.DataFrame({
        "VM": ["powered-on-vm", "powered-off-vm"],
        "VM UUID": ["uuid-on", "uuid-off"],
        "Powerstate": ["poweredOn", "poweredOff"],
        "CPUs": [2, 4],
        "Memory": [2048, 4096],
    })
    df_vcpu = pd.DataFrame({"VM": ["powered-on-vm", "powered-off-vm"], "CPUs": [2, 4]})
    df_vmem = pd.DataFrame({"VM": ["powered-on-vm", "powered-off-vm"], "Size MiB": [2048, 4096]})
    df_vpart = pd.DataFrame(columns=["VM", "Capacity MiB", "Consumed MiB"])

    mock_sheets = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    mock_part = MagicMock()
    mock_part.inline_data = MagicMock()
    mock_part.inline_data.data = b"dummy_xlsx_content"
    mock_part.text = None

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(return_value=mock_part)
    mock_tool_context.save_artifact = AsyncMock()

    from app.data_prep import process_uploaded_infrastructure_file

    with patch("pandas.read_excel", return_value=mock_sheets):
        result = await process_uploaded_infrastructure_file(
            artifact_id="rvtools_export.xlsx",
            format_type="vmware",
            tool_context=mock_tool_context
        )

    # Success message should report only 1 VM (since 1 was filtered out as poweredOff)
    assert "Successfully processed 1 VMs" in result

    # Verify vmInfo.csv that is saved contains only the powered-on-vm
    save_calls = mock_tool_context.save_artifact.call_args_list
    vm_info_call = None
    for call in save_calls:
        if call[0][0] == "vmInfo.csv":
            vm_info_call = call
            break

    assert vm_info_call is not None
    saved_csv_content = vm_info_call[0][1].text
    assert "powered-on-vm" in saved_csv_content
    assert "powered-off-vm" not in saved_csv_content


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_excel_by_magic_bytes() -> None:
    """Tests that process_uploaded_infrastructure_file correctly detects and processes Excel files based on zip magic bytes PK\\x03\\x04 even if filename ends with trailing slash or has no extension."""
    df_vinfo = pd.DataFrame({
        "VM": ["powered-on-vm"],
        "VM UUID": ["uuid-on"],
        "Powerstate": ["poweredOn"],
        "CPUs": [2],
        "Memory": [2048],
    })
    df_vcpu = pd.DataFrame({"VM": ["powered-on-vm"], "CPUs": [2]})
    df_vmem = pd.DataFrame({"VM": ["powered-on-vm"], "Size MiB": [2048]})
    df_vpart = pd.DataFrame(columns=["VM", "Capacity MiB", "Consumed MiB"])

    mock_sheets = {
        "vInfo": df_vinfo,
        "vCPU": df_vcpu,
        "vMemory": df_vmem,
        "vPartition": df_vpart,
    }

    mock_part = MagicMock()
    mock_part.inline_data = MagicMock()
    # PK\x03\x04 followed by dummy bytes
    mock_part.inline_data.data = b"PK\x03\x04dummy_xlsx_content_that_starts_with_zip_signature"
    mock_part.text = None

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(return_value=mock_part)
    mock_tool_context.save_artifact = AsyncMock()

    from app.data_prep import process_uploaded_infrastructure_file

    # artifact_id is a path ending with trailing slash or no extension (just like the user's error case)
    with patch("pandas.read_excel", return_value=mock_sheets):
        result = await process_uploaded_infrastructure_file(
            artifact_id="/usr/local/google/home/mattashton/Documents/SA/SLED/FL-SWFWMD/",
            format_type="vmware",
            tool_context=mock_tool_context
        )

    # Success message should confirm it detected and processed it as Excel correctly
    assert "Successfully processed 1 VMs" in result
    assert "Notice: Detected a raw RVTools Excel file" in result

    # Verify vmInfo.csv that is saved contains the powered-on-vm
    save_calls = mock_tool_context.save_artifact.call_args_list
    vm_info_call = None
    for call in save_calls:
        if call[0][0] == "vmInfo.csv":
            vm_info_call = call
            break

    assert vm_info_call is not None
    saved_csv_content = vm_info_call[0][1].text
    assert "powered-on-vm" in saved_csv_content


def test_validate_and_prepare_disk_info_standards() -> None:
    """Tests diskInfo validation against Migration Center manual CSV rules."""
    from app.data_prep import validate_and_prepare_disk_info

    # 1. Valid diskInfo with casing normalization (SizeInGiB -> SizeInGib) and 0-size disk warning
    df_raw = pd.DataFrame({
        "MachineID": ["VM-00001 ", "VM-02202"],
        "UsedInGiB": [48.29, 0.0],
        "SizeInGiB": [64.0, 0.0],
        "DiskLabel": ["DISK-01", "DISK-02"],
        "StorageTypeLabel": ["DynamicallyExpanding", "FixedSize"],
    })
    cleaned, errors, warnings = validate_and_prepare_disk_info(df_raw)
    assert errors == []
    assert list(cleaned.columns) == [
        "MachineId",
        "DiskLabel",
        "SizeInGib",
        "UsedInGib",
        "StorageTypeLabel",
    ]
    assert cleaned.iloc[0]["MachineId"] == "VM-00001"
    assert any("Normalized column header casing" in w for w in warnings)
    assert any("Trimmed leading/trailing whitespace" in w for w in warnings)
    assert any("SizeInGib == 0" in w for w in warnings)

    # 2. Invalid rows: UsedInGib > SizeInGib, negative SizeInGib, invalid MachineId chars
    df_bad = pd.DataFrame({
        "MachineId": ["VM-00001", "VM-00002", "bad id!"],
        "DiskLabel": ["DISK-01", "DISK-02", "DISK-03"],
        "SizeInGib": [50.0, -10.0, 100.0],
        "UsedInGib": [60.0, 0.0, 20.0],
        "StorageTypeLabel": ["FixedSize", "FixedSize", "FixedSize"],
    })
    _, bad_errors, _ = validate_and_prepare_disk_info(df_bad)
    assert any("exceeds 'SizeInGib'" in e for e in bad_errors)
    assert any("negative value(s)" in e for e in bad_errors)
    assert any("invalid characters" in e for e in bad_errors)


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_disk_info_hyperv() -> None:
    """Tests that uploading diskInfo_redacted.csv with format_type='hyperv' stages diskInfo.csv without clobbering vmInfo.csv."""
    from app.data_prep import process_uploaded_infrastructure_file

    disk_csv = (
        "MachineId,DiskLabel,SizeInGib,UsedInGib,StorageTypeLabel\n"
        "VM-00001,DISK-01,64,48.29,DynamicallyExpanding\n"
        "VM-00002,DISK-01,100,48.82,DynamicallyExpanding\n"
        "VM-02202,DISK-02,0,0,DynamicallyExpanding\n"
    )
    vm_csv = (
        "MachineId,MachineName,TotalDiskAllocatedGiB,TotalDiskUsedGiB,AllocatedProcessorCoreCount,MemoryGiB,OsName,IsPhysical\n"
        "VM-00001,SERVER-00001,64,48.29,4,8,Windows 11,0\n"
        "VM-00002,SERVER-00002,100,48.82,16,20,Windows Server 2022,0\n"
        "VM-02202,SERVER-02202,0,0,4,8,Windows Server 2019,0\n"
        "VM-00521,SERVER-00521,0,0,4,8,Windows Server 2019,0\n"
    )

    disk_part = MagicMock()
    disk_part.inline_data = MagicMock()
    disk_part.inline_data.data = disk_csv.encode("utf-8")
    disk_part.text = None

    vm_part = MagicMock()
    vm_part.text = vm_csv
    vm_part.inline_data = None

    async def load_side_effect(artifact_name: str):
        if artifact_name == "diskInfo_redacted.csv":
            return disk_part
        if artifact_name == "vmInfo.csv":
            return vm_part
        return None

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(side_effect=load_side_effect)
    mock_tool_context.save_artifact = AsyncMock()

    result = await process_uploaded_infrastructure_file(
        artifact_id="diskInfo_redacted.csv",
        format_type="hyperv",
        tool_context=mock_tool_context,
    )

    assert "Successfully validated and staged 3 disk entries across 3 VMs in diskInfo.csv" in result
    assert "SizeInGib == 0" in result
    assert "1 VM(s) in staged vmInfo.csv have no disk rows in diskInfo.csv" in result

    saved_names = [call[0][0] for call in mock_tool_context.save_artifact.call_args_list]
    assert saved_names == ["diskInfo.csv"]


def test_transform_in_memory_generic_normalizes_scvmm_power_state() -> None:
    """Tests that generic vmInfo templates normalize invalid SCVMM power states."""
    df_vm = pd.DataFrame({
        "MachineId": ["VM-1", "VM-2", "VM-3"],
        "MachineName": ["SRV-1", "SRV-2", "SRV-3"],
        "TotalDiskAllocatedGiB": [100, 100, 100],
        "TotalDiskUsedGiB": [50, 50, 50],
        "AllocatedProcessorCoreCount": [4, 4, 4],
        "MemoryGiB": [8, 8, 8],
        "OsName": ["Windows Server 2019", "Windows Server 2019", "Ubuntu 22.04"],
        "MachineStatus(optional)": ["Running", "Host Not Responding", "Missing"],
        "IsPhysical": [0, 0, 0],
    })
    transformed = _transform_in_memory(df_vm, pd.DataFrame(), "hyperv", is_generic=True)
    statuses = transformed["vms"]["MachineStatus(optional)"].tolist()
    assert statuses == ["Running", "Stopped", "Stopped"]


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_fills_missing_rvtools_columns() -> None:
    """Tests that missing vInfo columns like DNS Name, Folder, VI SDK Server are added to rvtools.xlsx."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws_info = wb.active
    ws_info.title = "vInfo"
    ws_info.append(["VM", "Powerstate", "CPUs", "Memory", "Total disk capacity MiB", "OS according to the configuration file"])
    ws_info.append(["web-01", "poweredOn", 4, 8192, 102400, "Ubuntu Linux (64-bit)"])

    ws_cpu = wb.create_sheet("vCPU")
    ws_cpu.append(["VM", "CPUs"])
    ws_cpu.append(["web-01", 4])

    ws_mem = wb.create_sheet("vMemory")
    ws_mem.append(["VM", "Size MiB"])
    ws_mem.append(["web-01", 8192])

    ws_part = wb.create_sheet("vPartition")
    ws_part.append(["VM", "Capacity MiB", "Consumed MiB"])
    ws_part.append(["web-01", 102400, 40960])

    buf = io.BytesIO()
    wb.save(buf)

    mock_part = types.Part(
        inline_data=types.Blob(
            data=buf.getvalue(),
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    )
    saved: dict[str, types.Part] = {}

    async def save_side_effect(name: str, part: types.Part) -> None:
        saved[name] = part

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(return_value=mock_part)
    mock_tool_context.save_artifact = AsyncMock(side_effect=save_side_effect)

    from app.data_prep import process_uploaded_infrastructure_file

    result = await process_uploaded_infrastructure_file(
        artifact_id="GCVE_RVTools_10NOV2026.xlsx",
        format_type="vmware",
        tool_context=mock_tool_context,
    )

    assert "Successfully processed 1 VMs" in result
    assert "Auto-populated missing required RVTools columns" in result
    assert "rvtools.xlsx" in saved

    staged_wb = openpyxl.load_workbook(io.BytesIO(saved["rvtools.xlsx"].inline_data.data), read_only=True)
    vinfo_headers = [c.value for c in next(staged_wb["vInfo"].iter_rows(min_row=1, max_row=1))]
    for col in ("DNS Name", "Folder", "VI SDK Server"):
        assert col in vinfo_headers


@pytest.mark.asyncio
async def test_process_uploaded_infrastructure_file_derives_missing_vm_column() -> None:
    """Tests that anonymized RVTools xlsx exports missing the VM column derive VM from Path."""
    import openpyxl

    wb = openpyxl.Workbook()
    ws_info = wb.active
    ws_info.title = "vInfo"
    ws_info.append(["Powerstate", "CPUs", "Memory", "Path", "OS according to the configuration file"])
    ws_info.append(["poweredOn", 8, 8192, "[DS1] campc1/campc1.vmx", "Microsoft Windows 10 (64-bit)"])

    ws_cpu = wb.create_sheet("vCPU")
    ws_cpu.append(["Powerstate", "CPUs"])
    ws_cpu.append(["poweredOn", 8])

    ws_mem = wb.create_sheet("vMemory")
    ws_mem.append(["Size MiB"])
    ws_mem.append([8192])

    ws_part = wb.create_sheet("vPartition")
    ws_part.append(["Powerstate", "Capacity MiB", "Consumed MiB"])
    ws_part.append(["poweredOn", 152982, 120181])

    buf = io.BytesIO()
    wb.save(buf)

    mock_part = types.Part(
        inline_data=types.Blob(
            data=buf.getvalue(),
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    )
    saved: dict[str, types.Part] = {}

    async def save_side_effect(name: str, part: types.Part) -> None:
        saved[name] = part

    mock_tool_context = MagicMock()
    mock_tool_context.load_artifact = AsyncMock(return_value=mock_part)
    mock_tool_context.save_artifact = AsyncMock(side_effect=save_side_effect)

    from app.data_prep import process_uploaded_infrastructure_file

    result = await process_uploaded_infrastructure_file(
        artifact_id="RVTools_export_gcp.xlsx",
        format_type="vmware",
        tool_context=mock_tool_context,
    )

    assert "Successfully processed 1 VMs" in result
    staged_wb = openpyxl.load_workbook(io.BytesIO(saved["rvtools.xlsx"].inline_data.data), read_only=True)
    vinfo_rows = list(staged_wb["vInfo"].iter_rows(min_row=1, max_row=2, values_only=True))
    row_dict = dict(zip(vinfo_rows[0], vinfo_rows[1]))
    assert row_dict["VM"] == "campc1"


def test_transform_generic_and_hyperv_coerce_core_count_to_int() -> None:
    """Ensures AllocatedProcessorCoreCount is serialized as integer, never float strings like '8.0'."""
    df_generic = pd.DataFrame(
        {
            "MachineId": ["vm-1", "vm-2", "vm-3"],
            "MachineName": ["ARL-1", "ARL-2", "ARL-3"],
            "AllocatedProcessorCoreCount": [8.0, 1.0, float("nan")],
            "MemoryGiB": [23.15, 7.45, 3.54],
            "TotalDiskAllocatedGiB": [100.0, 50.0, 50.0],
            "TotalDiskUsedGiB": [10.0, 5.0, 5.0],
            "OsName": ["RHEL 9", "RHEL 8", "Windows Server 2019"],
            "IsPhysical": ["FALSE", "FALSE", "FALSE"],
        }
    )

    res_generic = _transform_in_memory(
        df_generic, pd.DataFrame(), "other", is_generic=True
    )
    csv_out = res_generic["vms"].to_csv(index=False)
    lines = [line.split(",") for line in csv_out.strip().splitlines()]
    core_idx = lines[0].index("AllocatedProcessorCoreCount")
    assert [row[core_idx] for row in lines[1:]] == ["8", "1", "0"]

    res_hyperv = _transform_in_memory(
        df_generic.copy(), pd.DataFrame(), "hyperv", is_generic=False
    )
    csv_hv = res_hyperv["vms"].to_csv(index=False)
    lines_hv = [line.split(",") for line in csv_hv.strip().splitlines()]
    core_idx_hv = lines_hv[0].index("AllocatedProcessorCoreCount")
    assert [row[core_idx_hv] for row in lines_hv[1:]] == ["8", "1", "0"]




