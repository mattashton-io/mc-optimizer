import io
import re

import numpy as np
import openpyxl
import pandas as pd
from google.adk.tools import ToolContext
from google.genai import types

_RVTOOLS_REQUIRED_HEADERS: dict[str, list[str]] = {
    "vInfo": [
        "VM",
        "Powerstate",
        "Template",
        "Config status",
        "DNS Name",
        "Connection state",
        "Guest state",
        "CPUs",
        "Memory",
        "Active Memory",
        "NICs",
        "Disks",
        "Total disk capacity MiB",
        "Provisioned MiB",
        "In Use MiB",
        "Primary IP Address",
        "Network #1",
        "Datacenter",
        "Cluster",
        "Host",
        "Folder",
        "OS according to the configuration file",
        "OS according to the VMware Tools",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
        "VI SDK API Version",
    ],
    "vDisk": [
        "VM",
        "Powerstate",
        "Disk",
        "Disk Key",
        "Capacity MiB",
        "Disk Mode",
        "Thin",
        "Controller",
        "Disk Path",
        "Raw Comp. Mode",
        "Datacenter",
        "Cluster",
        "Host",
        "OS according to the configuration file",
        "OS according to the VMware Tools",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
    ],
    "vPartition": [
        "VM",
        "Powerstate",
        "Disk Key",
        "Disk",
        "Capacity MiB",
        "Consumed MiB",
        "Free MiB",
        "Free %",
        "OS according to the configuration file",
        "OS according to the VMware Tools",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
    ],
    "vCPU": [
        "VM",
        "Powerstate",
        "CPUs",
        "Sockets",
        "Cores p/s",
        "Cluster",
        "Host",
        "OS according to the configuration file",
        "OS according to the VMware Tools",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
    ],
    "vMemory": [
        "VM",
        "Powerstate",
        "Size MiB",
        "Consumed",
        "Cluster",
        "Host",
        "OS according to the configuration file",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
    ],
    "vNetwork": [
        "VM",
        "Powerstate",
        "NIC label",
        "Adapter",
        "Network",
        "Mac Address",
        "IPv4 Address",
        "IPv6 Address",
        "Cluster",
        "OS according to the configuration file",
        "OS according to the VMware Tools",
        "VM ID",
        "VM UUID",
        "VI SDK Server",
    ],
    "vHost": [
        "Host",
        "Datacenter",
        "Cluster",
        "Config status",
        "CPU Model",
        "Speed",
        "HT Available",
        "HT Active",
        "# CPU",
        "Cores per CPU",
        "# Cores",
        "CPU usage %",
        "# Memory",
        "Memory usage %",
        "# NICs",
        "# HBAs",
        "# VMs total",
        "# VMs",
        "VMs per Core",
        "# vCPUs",
        "vCPUs per Core",
        "vRAM",
        "ESX Version",
        "Boot time",
        "Vendor",
        "Model",
        "NTP Server(s)",
        "Time Zone",
    ],
}


def _extract_vm_name_from_path(path_val: object) -> str:
    """Extracts a VM name from a vSphere .vmx Path value if present."""
    if path_val is None:
        return ""
    text = str(path_val).strip()
    if not text or text.lower() == "nan":
        return ""
    match = re.search(r"([^/\\\]]+)\.vmx$", text, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return ""


def _default_rvtools_cell_value(
    col_name: str, row_idx: int, row_lookup: dict[str, object]
) -> str:
    """Returns a safe default value for a missing required RVTools column."""
    if col_name == "VM":
        from_path = _extract_vm_name_from_path(row_lookup.get("Path"))
        if from_path:
            return from_path
        dns_name = str(row_lookup.get("DNS Name") or "").strip()
        if dns_name and dns_name.lower() != "nan":
            return dns_name.split(".")[0]
        return f"vm-{row_idx - 1}"
    if col_name == "Host":
        return f"host-{row_idx - 1}"
    if col_name == "Template":
        return "False"
    if col_name == "Powerstate":
        return "poweredOn"
    if col_name == "HT Active":
        return "False"
    if col_name == "Sockets":
        return "1"
    return ""


def _normalize_rvtools_xlsx(file_bytes: bytes) -> tuple[bytes, list[str]]:
    """Ensures required RVTools headers exist on vInfo and companion tabs.

    Returns (possibly updated xlsx bytes, list of '<sheet>: <added cols>' summaries).
    """
    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes))
    except Exception:
        return file_bytes, []

    if "vInfo" not in wb.sheetnames:
        return file_bytes, []

    added_summary: list[str] = []
    for sheet_name, required_headers in _RVTOOLS_REQUIRED_HEADERS.items():
        if sheet_name not in wb.sheetnames:
            continue
        ws = wb[sheet_name]
        if ws.max_row < 1:
            continue

        existing_headers: list[str] = []
        for cell in ws[1]:
            val = str(cell.value).strip() if cell.value is not None else ""
            if cell.value is not None and val != cell.value:
                cell.value = val
            existing_headers.append(val)

        missing = [h for h in required_headers if h not in existing_headers]
        if not missing:
            continue

        added_summary.append(f"{sheet_name}: {', '.join(missing)}")
        col_indices = {h: idx + 1 for idx, h in enumerate(existing_headers) if h}
        next_col = len(existing_headers) + 1

        for h in missing:
            ws.cell(row=1, column=next_col, value=h)
            col_indices[h] = next_col
            next_col += 1

        for row_idx in range(2, ws.max_row + 1):
            row_lookup = {
                h: ws.cell(row=row_idx, column=c_idx).value
                for h, c_idx in col_indices.items()
                if h not in missing
            }
            for h in missing:
                ws.cell(
                    row=row_idx,
                    column=col_indices[h],
                    value=_default_rvtools_cell_value(h, row_idx, row_lookup),
                )

    if not added_summary:
        return file_bytes, []

    out_buf = io.BytesIO()
    wb.save(out_buf)
    return out_buf.getvalue(), added_summary


def filter_powered_on_vms(df: pd.DataFrame) -> pd.DataFrame:
    """Filters the DataFrame to only keep poweredOn VMs if any power state column is present."""
    if df.empty:
        return df

    power_cols = []
    for col in df.columns:
        norm = str(col).lower().replace(" ", "").replace("_", "").replace("-", "")
        if norm == "powerstate":
            power_cols.append(col)

    for col in power_cols:
        def is_powered_on(val):
            if pd.isna(val):
                return False
            val_str = str(val).strip().lower()
            return val_str == "poweredon"
        df = df[df[col].apply(is_powered_on)]

    return df


def process_inventory_upload(file_dict: dict[str, pd.DataFrame]) -> pd.DataFrame:
    # Standardize column headers by stripping whitespace
    for sheet in file_dict:
        file_dict[sheet].columns = file_dict[sheet].columns.str.strip()

    # 1. Detect Standard Migration Center CSV
    if len(file_dict) == 1:
        df_single = next(iter(file_dict.values()))
        if (
            "AllocatedProcessorCoreCount" in df_single.columns
            and "MemoryGiB" in df_single.columns
        ):
            return df_single

    # 2. Detect RVTools Format
    expected_rvtools_sheets = ["vInfo", "vCPU", "vMemory", "vPartition"]
    is_rvtools = all(sheet in file_dict for sheet in expected_rvtools_sheets)

    if is_rvtools:
        df_vinfo = file_dict["vInfo"].copy()
        df_vinfo = filter_powered_on_vms(df_vinfo)

        df_vmem = file_dict["vMemory"].copy()
        df_vpart = file_dict["vPartition"].copy()

        # Derive VM column on vInfo if missing (e.g. anonymized exports)
        if "VM" not in df_vinfo.columns:
            df_vinfo["VM"] = [
                _default_rvtools_cell_value(
                    "VM",
                    idx + 2,
                    {"Path": row.get("Path"), "DNS Name": row.get("DNS Name")},
                )
                for idx, (_, row) in enumerate(df_vinfo.iterrows())
            ]

        # Strip trailing/leading spaces from VM names to ensure robust merging
        df_vinfo["VM"] = df_vinfo["VM"].astype(str).str.strip()
        if "VM" in df_vmem.columns:
            df_vmem["VM"] = df_vmem["VM"].astype(str).str.strip()
        if "VM" in df_vpart.columns:
            df_vpart["VM"] = df_vpart["VM"].astype(str).str.strip()

        vmem_data = (
            df_vmem[["VM", "Size MiB"]].drop_duplicates(subset=["VM"])
            if "VM" in df_vmem.columns and "Size MiB" in df_vmem.columns
            else pd.DataFrame()
        )

        if (
            "VM" in df_vpart.columns
            and "Capacity MiB" in df_vpart.columns
            and "Consumed MiB" in df_vpart.columns
        ):
            vpart_agg = (
                df_vpart.groupby("VM")
                .agg({"Capacity MiB": "sum", "Consumed MiB": "sum"})
                .reset_index()
            )
        else:
            vpart_agg = pd.DataFrame()

        # Rename Size MiB in sheet data before merging to prevent conflict with vInfo's own columns
        if not vmem_data.empty:
            vmem_data = vmem_data.rename(columns={"Size MiB": "vmem_SizeMiB"})

        master_df = df_vinfo.copy()

        if not vmem_data.empty:
            master_df = master_df.merge(vmem_data, on="VM", how="left")
        if not vpart_agg.empty:
            master_df = master_df.merge(vpart_agg, on="VM", how="left")

        # Fallback for Size MiB: use 'vmem_SizeMiB' if present and not NaN, else fall back to 'Memory' from vInfo
        if "vmem_SizeMiB" in master_df.columns:
            master_df["Size MiB"] = master_df["vmem_SizeMiB"].fillna(
                master_df.get("Memory", 0)
            )
            master_df = master_df.drop(columns=["vmem_SizeMiB"])
        elif "Memory" in master_df.columns:
            master_df["Size MiB"] = master_df["Memory"]

        # Fallback for Capacity MiB / Consumed MiB if vPartition had no data
        if "Capacity MiB" not in master_df.columns:
            master_df["Capacity MiB"] = 0.0
            master_df["Consumed MiB"] = 0.0

        if "Total disk capacity MiB" in master_df.columns:
            zero_mask = (master_df["Capacity MiB"] == 0) | master_df[
                "Capacity MiB"
            ].isna()
            master_df.loc[zero_mask, "Capacity MiB"] = master_df.loc[
                zero_mask, "Total disk capacity MiB"
            ]

            # Fallback for Consumed MiB using In Use MiB
            if "In Use MiB" in master_df.columns:

                def clean_val(val):
                    if pd.isna(val):
                        return 0.0
                    if isinstance(val, str):
                        val = val.replace(",", "").replace('"', "")
                        try:
                            return float(val)
                        except ValueError:
                            return 0.0
                    return float(val)

                in_use_mib = master_df["In Use MiB"].apply(clean_val).fillna(0)
                master_df.loc[zero_mask, "Consumed MiB"] = in_use_mib.loc[zero_mask]

        master_df["Capacity MiB"] = master_df["Capacity MiB"].fillna(0)
        master_df["Consumed MiB"] = master_df["Consumed MiB"].fillna(0)

        return master_df

    # 3. Fallback
    return next(iter(file_dict.values()))


DISK_INFO_REQUIRED_COLUMNS = [
    "MachineId",
    "DiskLabel",
    "SizeInGib",
    "UsedInGib",
    "StorageTypeLabel",
]

_DISK_INFO_HEADER_MAP = {col.lower(): col for col in DISK_INFO_REQUIRED_COLUMNS}

_VALID_MC_POWER_STATES = {
    "",
    "active",
    "provisioning",
    "on",
    "powered on",
    "poweredon",
    "running",
    "vm running",
    "provisioning succeeded",
    "suspending",
    "suspended",
    "off",
    "powered off",
    "poweredoff",
    "stopped",
    "user stopped",
    "deleting",
    "deallocating",
    "deleted",
    "deallocated",
    "vm deallocated",
}


def validate_and_prepare_disk_info(
    df_disks: pd.DataFrame,
) -> tuple[pd.DataFrame, list[str], list[str]]:
    """Validates and normalizes a diskInfo DataFrame against Migration Center manual CSV standards.

    Returns:
        A tuple of (cleaned_df, errors, warnings).
    """
    errors: list[str] = []
    warnings: list[str] = []

    if df_disks.empty:
        return df_disks, ["Uploaded diskInfo.csv contains no rows."], warnings

    df = df_disks.copy()
    df.columns = [str(col).strip() for col in df.columns]

    # Normalize case-insensitive header variants (e.g., SizeInGiB -> SizeInGib)
    renamed_cols: dict[str, str] = {}
    for col in df.columns:
        canonical = _DISK_INFO_HEADER_MAP.get(col.lower())
        if canonical and col != canonical:
            renamed_cols[col] = canonical

    if renamed_cols:
        df = df.rename(columns=renamed_cols)
        rename_desc = ", ".join(f"'{k}' -> '{v}'" for k, v in renamed_cols.items())
        warnings.append(
            f"Normalized column header casing to Migration Center standard: {rename_desc}."
        )

    missing_cols = [col for col in DISK_INFO_REQUIRED_COLUMNS if col not in df.columns]
    if missing_cols:
        errors.append(
            f"Uploaded diskInfo.csv is missing required columns: {', '.join(missing_cols)}. "
            f"Expected columns: {', '.join(DISK_INFO_REQUIRED_COLUMNS)}."
        )
        return df, errors, warnings

    # 1. Validate MachineId (blocking, alphanumeric/underscore/hyphen only)
    raw_machine_ids = df["MachineId"]
    null_mid_mask = raw_machine_ids.isna() | (
        raw_machine_ids.astype(str).str.strip() == ""
    )
    if null_mid_mask.any():
        bad_rows = (df.index[null_mid_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'MachineId' contains {int(null_mid_mask.sum())} empty/null value(s) (e.g. CSV rows {bad_rows})."
        )

    mid_str = raw_machine_ids.fillna("").astype(str)
    ws_mask = (~null_mid_mask) & (mid_str != mid_str.str.strip())
    if ws_mask.any():
        warnings.append(
            f"Trimmed leading/trailing whitespace from {int(ws_mask.sum())} 'MachineId' value(s)."
        )
    df["MachineId"] = mid_str.str.strip()

    invalid_uuid_mask = (~null_mid_mask) & (
        ~df["MachineId"].str.match(r"^[a-zA-Z0-9_-]+$")
    )
    if invalid_uuid_mask.any():
        bad_rows = (df.index[invalid_uuid_mask] + 2).tolist()[:5]
        bad_vals = df.loc[invalid_uuid_mask, "MachineId"].head(3).tolist()
        errors.append(
            f"Column 'MachineId' has {int(invalid_uuid_mask.sum())} value(s) with invalid characters "
            f"(must contain only alphanumeric characters, underscores, and hyphens; e.g. rows {bad_rows}: {bad_vals})."
        )

    # 2. Validate SizeInGib (required numeric float >= 0)
    def _parse_float_series(series: pd.Series) -> pd.Series:
        if pd.api.types.is_numeric_dtype(series):
            return series.astype(float)
        cleaned = (
            series.astype(str)
            .str.strip()
            .str.replace(",", "", regex=False)
            .str.replace('"', "", regex=False)
        )
        cleaned = cleaned.replace({"": np.nan, "nan": np.nan, "None": np.nan})
        return pd.to_numeric(cleaned, errors="coerce")

    size_num = _parse_float_series(df["SizeInGib"])
    invalid_size_mask = size_num.isna()
    if invalid_size_mask.any():
        bad_rows = (df.index[invalid_size_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'SizeInGib' has {int(invalid_size_mask.sum())} missing or non-numeric value(s) (e.g. CSV rows {bad_rows})."
        )

    neg_size_mask = (~invalid_size_mask) & (size_num < 0)
    if neg_size_mask.any():
        bad_rows = (df.index[neg_size_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'SizeInGib' has {int(neg_size_mask.sum())} negative value(s) (must be non-negative; e.g. CSV rows {bad_rows})."
        )

    zero_size_mask = (~invalid_size_mask) & (size_num == 0)
    if zero_size_mask.any():
        zero_samples = [
            f"{row.MachineId}/{row.DiskLabel}"
            for _, row in df.loc[zero_size_mask, ["MachineId", "DiskLabel"]]
            .head(5)
            .iterrows()
        ]
        warnings.append(
            f"{int(zero_size_mask.sum())} disk row(s) have SizeInGib == 0 (e.g. {', '.join(zero_samples)})."
        )

    df["SizeInGib"] = size_num

    # 3. Validate UsedInGib (optional in Migration Center; when present must be >= 0 and <= SizeInGib)
    raw_used = df["UsedInGib"]
    empty_used_mask = raw_used.isna() | (raw_used.astype(str).str.strip() == "")
    used_num = _parse_float_series(raw_used)

    invalid_used_mask = (~empty_used_mask) & used_num.isna()
    if invalid_used_mask.any():
        bad_rows = (df.index[invalid_used_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'UsedInGib' has {int(invalid_used_mask.sum())} non-numeric value(s) (e.g. CSV rows {bad_rows})."
        )

    neg_used_mask = (~used_num.isna()) & (used_num < 0)
    if neg_used_mask.any():
        bad_rows = (df.index[neg_used_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'UsedInGib' has {int(neg_used_mask.sum())} negative value(s) (must be non-negative; e.g. CSV rows {bad_rows})."
        )

    exceeds_size_mask = (~used_num.isna()) & (~size_num.isna()) & (used_num > size_num)
    if exceeds_size_mask.any():
        bad_rows = (df.index[exceeds_size_mask] + 2).tolist()[:5]
        errors.append(
            f"Column 'UsedInGib' exceeds 'SizeInGib' on {int(exceeds_size_mask.sum())} row(s) "
            f"(must be lower or equal to value in column 'SizeInGib'; e.g. CSV rows {bad_rows})."
        )

    zero_used_mask = (~used_num.isna()) & (used_num == 0) & (size_num > 0)
    if zero_used_mask.any():
        warnings.append(
            f"{int(zero_used_mask.sum())} non-zero disk row(s) report UsedInGib == 0."
        )

    df["UsedInGib"] = used_num

    # 4. Clean DiskLabel and StorageTypeLabel strings
    df["DiskLabel"] = df["DiskLabel"].fillna("").astype(str).str.strip()
    df["StorageTypeLabel"] = df["StorageTypeLabel"].fillna("").astype(str).str.strip()

    # Ensure exact canonical column order (SizeInGib must precede UsedInGib for MC parser)
    df = df[DISK_INFO_REQUIRED_COLUMNS]
    return df, errors, warnings


async def process_uploaded_infrastructure_file(
    artifact_id: str, format_type: str, tool_context: ToolContext
) -> str:
    """Processes an infrastructure export file in memory and saves it as session artifacts.

    Args:
        artifact_id: The ID (filename) of the artifact in the ADK chat.
        format_type: The source format ('vmware', 'hyperv', 'nutanix', 'proxmox', or others).

    Returns:
        A summary of the processed data.
    """
    try:
        part = await tool_context.load_artifact(artifact_id)
        if not part:
            return f"Error: Artifact '{artifact_id}' not found."

        file_bytes = None
        if part.inline_data:
            file_bytes = part.inline_data.data
        elif part.text:
            file_bytes = part.text.encode("utf-8")

        if not file_bytes:
            return f"Error: Could not retrieve data for artifact '{artifact_id}'."

        # Robust Excel file detection using file extension and magic bytes
        is_excel = (
            artifact_id.lower().endswith((".xlsx", ".xls")) or
            file_bytes.startswith(b"PK\x03\x04") or
            file_bytes.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        )

        # Check for raw RVTools Excel file pass-through
        added_rvtools_cols: list[str] = []
        if is_excel:
            file_bytes, added_rvtools_cols = _normalize_rvtools_xlsx(file_bytes)
            if added_rvtools_cols:
                part = types.Part(
                    inline_data=types.Blob(
                        data=file_bytes,
                        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                )
            print(
                "Notice: Detected a raw RVTools Excel file. Google Cloud Migration Center natively supports this format. Staging raw 'rvtools.xlsx' artifact for direct upload..."
            )
            # Save the bytes as 'rvtools.xlsx' artifact for direct upload
            await tool_context.save_artifact("rvtools.xlsx", part)

        # Detect structure
        is_generic_template = False
        is_tag_info = False
        is_disk_info = False
        if not is_excel:
            with io.BytesIO(file_bytes) as f:
                header_line = f.readline().decode("utf-8-sig", errors="replace").lower()
                if "machineid" in header_line and "machinename" in header_line:
                    is_generic_template = True
                elif (
                    "machineid" in header_line
                    and "key" in header_line
                    and "value" in header_line
                ):
                    is_tag_info = True
                elif (
                    "machineid" in header_line
                    and ("disklabel" in header_line or "sizeingib" in header_line)
                    and "machinename" not in header_line
                ):
                    is_disk_info = True

        # Handle diskInfo.csv specially
        if is_disk_info:
            with io.BytesIO(file_bytes) as f:
                try:
                    df_disks_raw = pd.read_csv(f)
                except Exception as e:
                    return f"Error reading diskInfo CSV file: {e}"

            cleaned_disks, errors, warnings = validate_and_prepare_disk_info(
                df_disks_raw
            )
            if errors:
                return (
                    f"Error: diskInfo.csv failed Migration Center validation: "
                    f"{' | '.join(errors)}"
                )

            # Optional cross-validation against staged vmInfo.csv if already loaded in session
            try:
                vm_part = await tool_context.load_artifact("vmInfo.csv")
                if vm_part:
                    vm_content = vm_part.text or (
                        vm_part.inline_data.data.decode("utf-8")
                        if vm_part.inline_data
                        else ""
                    )
                    if vm_content:
                        df_staged_vms = pd.read_csv(io.StringIO(vm_content))
                        if "MachineId" in df_staged_vms.columns:
                            vm_ids = set(
                                df_staged_vms["MachineId"].astype(str).str.strip()
                            )
                            disk_vm_ids = set(cleaned_disks["MachineId"])
                            unmatched_disk_vms = disk_vm_ids - vm_ids
                            vms_without_disks = vm_ids - disk_vm_ids
                            if unmatched_disk_vms:
                                warnings.append(
                                    f"{len(unmatched_disk_vms)} MachineId(s) in diskInfo.csv do not exist in staged vmInfo.csv."
                                )
                            if vms_without_disks:
                                warnings.append(
                                    f"{len(vms_without_disks)} VM(s) in staged vmInfo.csv have no disk rows in diskInfo.csv."
                                )
            except Exception:
                pass

            csv_content = cleaned_disks.to_csv(index=False)
            await tool_context.save_artifact(
                "diskInfo.csv", types.Part(text=csv_content)
            )

            total_disks = len(cleaned_disks)
            unique_vms = int(cleaned_disks["MachineId"].nunique())
            total_size_gib = float(cleaned_disks["SizeInGib"].sum())
            total_used_gib = float(cleaned_disks["UsedInGib"].fillna(0).sum())

            msg = (
                f"Successfully validated and staged {total_disks} disk entries across "
                f"{unique_vms} VMs in diskInfo.csv ({total_size_gib:,.2f} GiB allocated, "
                f"{total_used_gib:,.2f} GiB used). "
            )
            if warnings:
                msg += f"Validation notes: {'; '.join(warnings)} "
            msg += "You can now run 'get_parsed_vms' to review or 'import_data_to_migration_center' to proceed."
            return msg

        # Handle tagInfo.csv specially
        if is_tag_info:
            with io.BytesIO(file_bytes) as f:
                df_tags = pd.read_csv(f)

            required_cols = ["MachineId", "Key", "Value"]
            if not all(col in df_tags.columns for col in required_cols):
                return "Error: Uploaded tagInfo.csv is missing required columns (MachineId, Key, Value)."

            def validate_tag(row):
                key = str(row["Key"])
                val = str(row["Value"])
                if not re.match(r"^[a-z][a-z0-9_-]{0,62}$", key.lower()):
                    return False
                if not re.match(r"^[a-z0-9_-]{0,63}$", val.lower()):
                    return False
                return True

            df_tags["valid"] = df_tags.apply(validate_tag, axis=1)
            if not df_tags["valid"].all():
                invalid = df_tags[~df_tags["valid"]]
                return f"Error: tagInfo.csv contains invalid tags. Examples: {invalid[['Key', 'Value']].head(2).to_dict()}"

            csv_content = df_tags[required_cols].to_csv(index=False)
            await tool_context.save_artifact(
                "tagInfo.csv", types.Part(text=csv_content)
            )
            await tool_context.save_artifact(
                "staged_labels.csv", types.Part(text=csv_content)
            )
            return "Successfully validated and saved tagInfo.csv/staged_labels.csv as session artifacts."

        # Load sheets or CSV
        file_dict = {}
        if is_excel:
            with io.BytesIO(file_bytes) as f:
                try:
                    file_dict = pd.read_excel(f, sheet_name=None)
                except Exception as e:
                    return f"Error reading Excel file: {e}"
        else:
            with io.BytesIO(file_bytes) as f:
                try:
                    file_dict = {"default": pd.read_csv(f)}
                except Exception as e:
                    return f"Error reading CSV file: {e}"

        # Standardize column headers by stripping whitespace
        for sheet in file_dict:
            file_dict[sheet].columns = file_dict[sheet].columns.str.strip()

        # 1. Detect Standard Migration Center CSV
        is_standard_mc = False
        if len(file_dict) == 1:
            df_single = next(iter(file_dict.values()))
            if "vCPU" in df_single.columns and "Memory (MiB)" in df_single.columns:
                is_standard_mc = True

        # 2. Detect RVTools Format
        expected_rvtools_sheets = ["vInfo", "vCPU", "vMemory", "vPartition"]
        is_rvtools = all(sheet in file_dict for sheet in expected_rvtools_sheets)

        if is_standard_mc:
            df_single = next(iter(file_dict.values()))
            await tool_context.save_artifact(
                "vmInfo.csv", types.Part(text=df_single.to_csv(index=False))
            )
            # Create basic staged_labels.csv from Standard MC CSV
            tags = pd.DataFrame(columns=["MachineId", "Key", "Value"])
            m_col = (
                "MachineId"
                if "MachineId" in df_single.columns
                else (
                    "VM"
                    if "VM" in df_single.columns
                    else ("MachineName" if "MachineName" in df_single.columns else None)
                )
            )
            if m_col:
                tags["MachineId"] = df_single[m_col]
            else:
                tags["MachineId"] = [f"vm-{i}" for i in range(1, len(df_single) + 1)]
            tags["Key"] = "source_platform"
            tags["Value"] = format_type.lower()
            await tool_context.save_artifact(
                "staged_labels.csv", types.Part(text=tags.to_csv(index=False))
            )
            return (
                f"Successfully processed {len(df_single)} VMs from Standard MC CSV. "
                f"Transformed files (vmInfo.csv) have been saved as session artifacts. "
                f"You can now run 'get_parsed_vms' to review or 'import_data_to_migration_center' to proceed."
            )

        df_info = pd.DataFrame()
        df_disk = pd.DataFrame()

        if is_rvtools:
            df_info = process_inventory_upload(file_dict)
            df_disk = pd.DataFrame()
        else:
            # Fallback / original non-RVTools parsing logic
            if format_type.lower() == "vmware":
                if "vInfo" in file_dict:
                    df_info = file_dict["vInfo"]
                    df_disk = file_dict.get("vDisk", pd.DataFrame())
                else:
                    df_info = next(iter(file_dict.values()))
                    df_disk = pd.DataFrame()
            else:
                df_info = next(iter(file_dict.values()))
                df_disk = pd.DataFrame()

        # Apply power state filtering for all formats
        df_info = filter_powered_on_vms(df_info)

        if df_info.empty:
            return (
                "Error: The uploaded file appears to be empty or could not be parsed."
            )

        # Perform transformation logic
        transformed = _transform_in_memory(
            df_info, df_disk, format_type.lower(), is_generic_template
        )

        # Save as artifacts
        await tool_context.save_artifact(
            "vmInfo.csv", types.Part(text=transformed["vms"].to_csv(index=False))
        )
        if not transformed["disks"].empty:
            await tool_context.save_artifact(
                "diskInfo.csv",
                types.Part(text=transformed["disks"].to_csv(index=False)),
            )

        # Save generated tags to staged_labels.csv for API labeling
        await tool_context.save_artifact(
            "staged_labels.csv",
            types.Part(text=transformed["tags"].to_csv(index=False)),
        )

        success_msg = (
            f"Successfully processed {len(transformed['vms'])} VMs from {format_type}. "
            f"Transformed files (vmInfo.csv) have been saved as session artifacts. "
        )
        if is_excel:
            success_msg += "Notice: Detected a raw RVTools Excel file. Staged raw 'rvtools.xlsx' artifact successfully for native Google Cloud Migration Center import. "
            if added_rvtools_cols:
                success_msg += f"Auto-populated missing required RVTools columns: {'; '.join(added_rvtools_cols)}. "
        success_msg += "You can now run 'get_parsed_vms' to review or 'import_data_to_migration_center' to proceed."

        return success_msg

    except Exception as e:
        return f"Error processing artifact: {e}"


async def get_parsed_vms(tool_context: ToolContext) -> str:
    """Retrieves the list of parsed VMs from the 'vmInfo.csv' session artifact."""
    try:
        part = await tool_context.load_artifact("vmInfo.csv")
        if not part:
            return "Error: 'vmInfo.csv' artifact not found. Please run 'process_uploaded_infrastructure_file' first."

        content = part.text or part.inline_data.data.decode("utf-8")
        df = pd.read_csv(io.StringIO(content))
        return df.to_csv(index=False)
    except Exception as e:
        return f"Error retrieving parsed VMs: {e}"


async def add_labels_to_staged_artifact(
    machine_ids: list[str], key: str, value: str, tool_context: ToolContext
) -> str:
    """Adds or updates a label for a list of machine IDs in the 'staged_labels.csv' session artifact."""
    try:
        part = await tool_context.load_artifact("staged_labels.csv")
        if not part:
            tags_df = pd.DataFrame(columns=["MachineId", "Key", "Value"])
        else:
            content = part.text or part.inline_data.data.decode("utf-8")
            tags_df = pd.read_csv(io.StringIO(content))

        new_rows = []
        for mid in machine_ids:
            # Deduplicate by MachineId and Key
            tags_df = tags_df[
                ~((tags_df["MachineId"] == mid) & (tags_df["Key"] == key))
            ]
            new_rows.append({"MachineId": mid, "Key": key, "Value": value})

        if new_rows:
            tags_df = pd.concat([tags_df, pd.DataFrame(new_rows)], ignore_index=True)

        await tool_context.save_artifact(
            "staged_labels.csv", types.Part(text=tags_df.to_csv(index=False))
        )
        return f"Successfully updated label '{key}={value}' for {len(machine_ids)} servers in session artifacts."
    except Exception as e:
        return f"Error updating staged labels: {e}"


def _transform_in_memory(
    df_info: pd.DataFrame,
    df_disk: pd.DataFrame,
    source_type: str,
    is_generic: bool = False,
) -> dict[str, pd.DataFrame]:
    def clean_number(val):
        if pd.isna(val):
            return np.nan
        if isinstance(val, str):
            val = val.replace(",", "").replace('"', "")
            try:
                return float(val)
            except ValueError:
                return np.nan
        return float(val)

    def extract_vm_name(path):
        if pd.isna(path):
            return "unknown-vm"
        match = re.search(r"\]\s*([^/]+)/", path)
        if match:
            return match.group(1).strip()
        match = re.search(r"([^/]+)\.(vmx|vmdk)$", path)
        if match:
            name = match.group(1)
            return re.sub(r"_\d+$", "", name)
        return re.sub(r"[^a-zA-Z0-9_-]", "_", str(path))

    def map_os_type(os_name):
        os_name = str(os_name).lower()
        if "windows" in os_name:
            return "Windows"
        if any(x in os_name for x in ["linux", "ubuntu", "rhel", "debian"]):
            return "Linux"
        return "Linux"

    def normalize_mc_power_state(val):
        if pd.isna(val):
            return ""
        raw = str(val).strip()
        if raw.lower() in _VALID_MC_POWER_STATES:
            return raw
        if any(k in raw.lower() for k in ["run", "online", "active"]):
            return "Running"
        return "Stopped"

    vm_info = pd.DataFrame()
    disk_info = pd.DataFrame()

    if is_generic:
        vm_info = df_info.copy()
        if "AllocatedProcessorCoreCount" in vm_info.columns:
            vm_info["AllocatedProcessorCoreCount"] = (
                vm_info["AllocatedProcessorCoreCount"]
                .apply(clean_number)
                .fillna(0)
                .round()
                .astype(int)
            )
        if "OsName" in vm_info.columns and "OsType(optional)" not in vm_info.columns:
            vm_info["OsType(optional)"] = vm_info["OsName"].apply(map_os_type)
        if "MachineTypeLabel(optional)" not in vm_info.columns:
            vm_info["MachineTypeLabel(optional)"] = f"{source_type.title()} VM"
        if "MachineStatus(optional)" in vm_info.columns:
            vm_info["MachineStatus(optional)"] = vm_info[
                "MachineStatus(optional)"
            ].apply(normalize_mc_power_state)
        disk_info = df_disk.copy()

    elif source_type == "vmware":
        # Extract MachineId
        if "VM UUID" in df_info.columns:
            df_info["MachineId"] = df_info["VM UUID"].astype(str).str.strip()
        elif "VI SDK UUID" in df_info.columns:
            df_info["MachineId"] = df_info["VI SDK UUID"].astype(str).str.strip()
        else:
            df_info["MachineId"] = df_info["VM"].astype(str).str.strip()

        # MachineName
        df_info["MachineName"] = df_info["VM"].astype(str).str.strip()

        # PrimaryIPAddress
        df_info["PrimaryIPAddress(optional)"] = (
            df_info["Primary IP Address"]
            if "Primary IP Address" in df_info.columns
            else (
                df_info["PrimaryIPAddress(optional)"]
                if "PrimaryIPAddress(optional)" in df_info.columns
                else ""
            )
        )

        # OsName
        df_info["OsName"] = (
            df_info["OS according to the VMware Tools"]
            if "OS according to the VMware Tools" in df_info.columns
            else (
                df_info["OS according to the configuration file"]
                if "OS according to the configuration file" in df_info.columns
                else df_info.get("OsName", "Linux")
            )
        )

        # MachineStatus
        def map_machine_status(power_state):
            if pd.isna(power_state):
                return "user stopped"
            state = str(power_state).strip().lower()
            if state == "poweredon":
                return "running"
            if state == "poweredoff":
                return "user stopped"
            return "user stopped"

        df_info["MachineStatus(optional)"] = (
            df_info["Powerstate"].apply(map_machine_status)
            if "Powerstate" in df_info.columns
            else "running"
        )

        # MemoryGiB
        if "Size MiB" in df_info.columns:
            df_info["MemoryGiB"] = df_info["Size MiB"].apply(clean_number) / 1024.0
        elif "Memory" in df_info.columns:
            df_info["MemoryGiB"] = df_info["Memory"].apply(clean_number) / 1024.0
        else:
            df_info["MemoryGiB"] = 0.0

        # AllocatedProcessorCoreCount
        if "CPUs" in df_info.columns:
            df_info["AllocatedProcessorCoreCount"] = (
                df_info["CPUs"].apply(clean_number).fillna(0).round().astype(int)
            )
        else:
            df_info["AllocatedProcessorCoreCount"] = 0

        # TotalDiskAllocatedGiB and TotalDiskUsedGiB
        if "Capacity MiB" in df_info.columns:
            df_info["TotalDiskAllocatedGiB"] = (
                df_info["Capacity MiB"].apply(clean_number) / 1024.0
            )
            if "Consumed MiB" in df_info.columns:
                df_info["TotalDiskUsedGiB"] = (
                    df_info["Consumed MiB"].apply(clean_number) / 1024.0
                )
            else:
                df_info["TotalDiskUsedGiB"] = df_info["TotalDiskAllocatedGiB"]
            df_vm = df_info.copy()
        elif not df_disk.empty:
            df_disk["Path_Name"] = (
                df_disk["Path"].apply(extract_vm_name)
                if "Path" in df_disk.columns
                else df_disk["VM"]
            )
            df_disk["MachineId"] = df_disk["Path_Name"]
            df_disk["CapacityMiB"] = df_disk["Capacity MiB"].apply(clean_number)
            disk_sum = df_disk.groupby("MachineId")["CapacityMiB"].sum().reset_index()
            disk_sum.rename(columns={"CapacityMiB": "CapacityMiB_Sum"}, inplace=True)
            df_vm = pd.merge(df_info, disk_sum, on="MachineId", how="left")
            df_vm["TotalDiskAllocatedGiB"] = df_vm["CapacityMiB_Sum"].fillna(0) / 1024.0
            df_vm["TotalDiskUsedGiB"] = df_vm["TotalDiskAllocatedGiB"]

            disk_info["MachineId"] = df_disk["MachineId"]
            disk_info["DiskLabel"] = df_disk.get("Disk", "disk-0")
            disk_info["SizeInGib"] = df_disk["CapacityMiB"] / 1024.0
            disk_info["UsedInGib"] = 0
            disk_info["StorageTypeLabel"] = df_disk.get("Label", "VMware")
        else:
            df_vm = df_info.copy()
            df_vm["TotalDiskAllocatedGiB"] = 0.0
            df_vm["TotalDiskUsedGiB"] = 0.0

        vm_info["MachineId"] = df_vm["MachineId"]
        vm_info["MachineName"] = df_vm["MachineName"]
        vm_info["PrimaryIPAddress(optional)"] = df_vm["PrimaryIPAddress(optional)"]
        vm_info["TotalDiskAllocatedGiB"] = df_vm["TotalDiskAllocatedGiB"]
        vm_info["TotalDiskUsedGiB"] = df_vm["TotalDiskUsedGiB"]
        vm_info["AllocatedProcessorCoreCount"] = df_vm["AllocatedProcessorCoreCount"]
        vm_info["MemoryGiB"] = df_vm["MemoryGiB"]
        vm_info["OsName"] = df_vm["OsName"]
        vm_info["OsType(optional)"] = df_vm["OsName"].apply(map_os_type)
        vm_info["MachineStatus(optional)"] = df_vm["MachineStatus(optional)"]
        vm_info["IsPhysical"] = "FALSE"
        vm_info["MachineTypeLabel(optional)"] = "VMware VM"

    elif source_type == "hyperv":
        df_info["MachineId"] = [f"hv-vm-{i}" for i in range(1, len(df_info) + 1)]
        df_info["MachineName"] = df_info["MachineId"]

        vm_info["MachineId"] = df_info["MachineId"]
        vm_info["MachineName"] = df_info["MachineName"]
        vm_info["PrimaryIPAddress(optional)"] = ""
        vm_info["TotalDiskAllocatedGiB"] = df_info["TotalDiskAllocatedGiB"]
        vm_info["TotalDiskUsedGiB"] = df_info["TotalDiskUsedGiB"]
        vm_info["AllocatedProcessorCoreCount"] = (
            df_info["AllocatedProcessorCoreCount"]
            .apply(clean_number)
            .fillna(0)
            .round()
            .astype(int)
        )
        vm_info["MemoryGiB"] = df_info["MemoryGiB"]
        vm_info["OsName"] = df_info["OsName"]
        vm_info["OsType(optional)"] = df_info["OsName"].apply(map_os_type)
        vm_info["MachineStatus(optional)"] = "running"
        vm_info["IsPhysical"] = "FALSE"
        vm_info["MachineTypeLabel(optional)"] = "Hyper-V VM"

        disk_info["MachineId"] = df_info["MachineId"]
        disk_info["DiskLabel"] = "disk-0"
        disk_info["SizeInGib"] = df_info["TotalDiskAllocatedGiB"]
        disk_info["UsedInGib"] = df_info["TotalDiskUsedGiB"]
        disk_info["StorageTypeLabel"] = "Hyper-V"

    tags = pd.DataFrame(columns=["MachineId", "Key", "Value"])
    tags["MachineId"] = vm_info["MachineId"]
    # Use underscore consistently to avoid duplicate-like behavior with source-platform
    tags["Key"] = "source_platform"
    tags["Value"] = source_type

    return {"vms": vm_info, "disks": disk_info, "tags": tags}


def upload_file_to_gcs(local_path: str, gcs_path: str) -> str:
    """Uploads a local file to the project GCS bucket. (Warning: May trigger SSL issues)"""
    from .app_utils.gcs_utils import upload_to_gcs

    try:
        uri = upload_to_gcs(local_path, gcs_path)
        return f"Successfully uploaded {local_path} to {uri}"
    except Exception as e:
        return f"Error uploading file to GCS: {e}"


def transform_infrastructure_data() -> str:
    """Deprecated: Use process_uploaded_infrastructure_file instead."""
    return "Error: This tool is deprecated. Please upload your file to the chat."
