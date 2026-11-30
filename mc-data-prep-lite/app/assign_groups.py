import io
import os

import google.auth
import google.auth.transport.requests
import pandas as pd
import requests
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1

from .app_utils.project_utils import get_project_id


async def list_migration_center_groups(tool_context: ToolContext) -> str:
    """Lists all existing groups in the Migration Center project.

    Returns:
        A list of group names and their display names.
    """
    project_id = get_project_id()
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )

    if location == "global":
        location = "us-central1"

    if not project_id:
        return "Error: GCP Project ID could not be determined."

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        parent = f"projects/{project_id}/locations/{location}"

        groups = client.list_groups(parent=parent)
        group_list = []
        for group in groups:
            group_list.append(
                f"- ID: {group.name.split('/')[-1]}, Display Name: {group.display_name}"
            )

        if not group_list:
            return "No existing groups found in Migration Center."

        return "Existing Groups:\n" + "\n".join(group_list)
    except Exception as e:
        return f"Error listing groups: {e}"


async def assign_assets_to_groups(
    group_id: str,
    asset_ids: list[str] | None = None,
    tool_context: ToolContext | None = None,
    group_display_name: str | None = None,
) -> str:
    """Assigns specific assets to a group in Migration Center using native APIs.

    If asset_ids is not provided, it will attempt to assign ALL unique VMs from the 'vmInfo.csv' artifact.
    If the group does not exist, it will be created.

    Args:
        group_id: The ID of the group (e.g., 'all-servers').
        asset_ids: Optional list of asset IDs to add. If None, uses all unique VMs from current session.
        tool_context: The ADK tool context.
        group_display_name: Optional display name for the group.
    """
    logs = []

    def log(msg: str):
        print(msg)
        logs.append(msg)

    project_id = get_project_id()
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if location == "global":
        location = "us-central1"

    if not project_id:
        return "Error: GCP Project ID could not be determined."

    log(f"Using project: {project_id}, location: {location}")

    # 1. Resolve Asset IDs if not provided (Automatic "all-servers" grouping)
    final_asset_ids = asset_ids or []
    if not final_asset_ids:
        log(
            "No asset_ids provided. Attempting to load all unique VMs from session artifacts..."
        )
        try:
            part = await tool_context.load_artifact("vmInfo.csv")
            if part:
                content = part.text or part.inline_data.data.decode("utf-8")
                df = pd.read_csv(io.StringIO(content))
                if "MachineId" in df.columns:
                    raw_ids = df["MachineId"].dropna().unique().tolist()
                    final_asset_ids = [
                        str(aid).strip() for aid in raw_ids if str(aid).strip()
                    ]
                    log(f"Found {len(final_asset_ids)} unique assets in session.")
            else:
                log("No 'vmInfo.csv' artifact found to resolve assets automatically.")
        except Exception as e:
            log(f"Warning: Failed to load assets from artifact: {e}")
    else:
        final_asset_ids = [
            str(aid).strip()
            for aid in final_asset_ids
            if pd.notna(aid) and str(aid).strip()
        ]

    if not final_asset_ids:
        return "Error: No assets found to assign to group."

    # 2. API Setup
    try:
        credentials, _ = google.auth.default()
        auth_req = google.auth.transport.requests.Request()
        credentials.refresh(auth_req)
        token = credentials.token
        client = migrationcenter_v1.MigrationCenterClient()
    except Exception as e:
        return f"Error: API client setup failed: {e}"

    parent = f"projects/{project_id}/locations/{location}"
    group_name = f"{parent}/groups/{group_id}"

    # 3. Ensure Group Exists
    try:
        client.get_group(name=group_name)
        log(f"Group '{group_id}' already exists.")
    except Exception:
        log(f"Group '{group_id}' not found. Creating...")
        try:
            new_group = migrationcenter_v1.Group(
                display_name=group_display_name or group_id
            )
            client.create_group(
                request=migrationcenter_v1.CreateGroupRequest(
                    parent=parent, group=new_group, group_id=group_id
                )
            ).result()
            log(f"Group '{group_id}' created successfully.")
        except Exception as ce:
            return f"Error: Failed to create group {group_id}: {ce}"

    # 4. Add Assets to Group
    log(f"Adding {len(final_asset_ids)} assets to group '{group_id}'...")

    mapped_asset_names = []
    unmapped_ids = []

    try:
        log("Listing assets from Migration Center to resolve asset IDs...")
        assets_pager = client.list_assets(parent=parent)
        assets_list = list(assets_pager)
    except Exception as e:
        log(f"Warning: Failed to list assets from Migration Center: {e}. Falling back to direct construction.")
        assets_list = []

    if assets_list:
        by_asset_id: dict[str, str] = {}
        by_vm_name: dict[str, str] = {}
        by_bios_uuid: dict[str, str] = {}

        for asset in assets_list:
            asset_full_name = asset.name
            asset_id = asset.name.split("/")[-1].lower().strip()
            by_asset_id.setdefault(asset_id, asset_full_name)

            vm_details = getattr(asset, "virtual_machine_details", None)
            md = getattr(asset, "machine_details", None)
            vm_name = ""
            bios_uuid = ""
            if vm_details:
                raw_vm_name = getattr(vm_details, "vm_name", "")
                raw_uuid = getattr(vm_details, "bios_uuid", "")
                if isinstance(raw_vm_name, str) and raw_vm_name:
                    vm_name = raw_vm_name.lower().strip()
                if isinstance(raw_uuid, str) and raw_uuid:
                    bios_uuid = raw_uuid.lower().strip()
            if md:
                raw_md_name = getattr(md, "machine_name", "")
                raw_md_uuid = getattr(md, "uuid", "")
                if not vm_name and isinstance(raw_md_name, str) and raw_md_name:
                    vm_name = raw_md_name.lower().strip()
                if not bios_uuid and isinstance(raw_md_uuid, str) and raw_md_uuid:
                    bios_uuid = raw_md_uuid.lower().strip()

            if vm_name:
                by_vm_name.setdefault(vm_name, asset_full_name)
            if bios_uuid:
                by_bios_uuid.setdefault(bios_uuid, asset_full_name)

        for aid in final_asset_ids:
            if aid.startswith("projects/"):
                mapped_asset_names.append(aid)
                continue

            aid_clean = aid.lower().strip()
            resolved = (
                by_asset_id.get(aid_clean)
                or by_vm_name.get(aid_clean)
                or by_bios_uuid.get(aid_clean)
            )
            if resolved:
                mapped_asset_names.append(resolved)
            else:
                unmapped_ids.append(aid)

    if not mapped_asset_names:
        log(
            "No matching asset IDs resolved via VM details. Falling back to direct asset ID construction..."
        )
        for aid in final_asset_ids:
            if aid.startswith("projects/"):
                mapped_asset_names.append(aid)
            else:
                mapped_asset_names.append(f"{parent}/assets/{aid}")
    else:
        if unmapped_ids:
            log(
                f"Note: Could not find matching Migration Center assets for {len(unmapped_ids)} IDs: {unmapped_ids[:5]}..."
            )

    url = f"https://migrationcenter.googleapis.com/v1/{group_name}:addAssets"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # Migration Center :addAssets accepts at most 1,000 asset IDs per request
    batch_size = 1000
    try:
        for i in range(0, len(mapped_asset_names), batch_size):
            chunk = mapped_asset_names[i : i + batch_size]
            body = {"assets": {"assetIds": chunk}, "allowExisting": True}
            resp = requests.post(url, headers=headers, json=body)
            if resp.status_code != 200:
                return f"Error: API failed with {resp.status_code}: {resp.text}"
        return (
            f"Success: Assigned {len(mapped_asset_names)} assets to group '{group_id}'.\n"
            + "\n".join(logs)
        )
    except Exception as e:
        return f"Error: Request failed: {e}"


USE_CASE_GROUP_METADATA: dict[str, tuple[str, str]] = {
    "powered-on-servers": (
        "Powered-On Servers",
        "All currently active / running VMs in Migration Center.",
    ),
    "powered-off-decommission-candidates": (
        "Powered-Off / Decommission Candidates",
        "Stopped or suspended VMs to review for retirement or archival prior to migration.",
    ),
    "workstations-vdi": (
        "Workstations & VDI (Win 10 / Win 11)",
        "Desktop client OS VMs (Windows 10 and Windows 11) suited for VDI, ChromeOS, or retirement.",
    ),
    "databases-enterprise-apps": (
        "Databases & Enterprise Apps",
        "High-spec server workloads (>=8 vCPU & >=32 GiB RAM, or >=64 GiB RAM) typical of SQL/ERP/core enterprise databases.",
    ),
    "high-memory-workloads": (
        "High-Memory Workloads (>=32 GiB RAM)",
        "Memory-intensive workloads with >=32 GiB RAM suited for N2/M2/M3 optimization.",
    ),
    "high-cpu-compute": (
        "High-CPU Compute (>=16 vCPUs)",
        "Compute-intensive workloads with >=16 vCPUs suited for C3/C4/N2 high-CPU families.",
    ),
    "mega-storage-media-nvr": (
        "Mega-Storage / Media & NVR (>10 TiB)",
        "VMs with >10 TiB provisioned storage (e.g., surveillance/NVR, large file shares) suited for GCS/NetApp/Filestore offload.",
    ),
    "branch-edge-site-servers": (
        "Branch / Site Edge Servers (~1.45 TiB Std)",
        "Standardized 8-vCPU / ~1,455 GiB Windows branch/school-site infrastructure servers.",
    ),
    "linux-and-appliances": (
        "Linux & Network/Security Appliances",
        "All Linux/UNIX VMs and virtual appliances (including Unknown Linux OS requiring guest discovery).",
    ),
    "standard-windows-servers": (
        "Standard Windows Application Servers",
        "General-purpose Windows Server workloads outside mega-storage, branch-edge, and DB tiers.",
    ),
    "eol-legacy-os": (
        "End-of-Life (EOL) OS Remediation",
        "VMs running past-EOL OS versions (Windows Server 2008/2012, Windows 10, CentOS 8) requiring upgrade/modernization or ESU.",
    ),
    "near-eol-win2016": (
        "Near-EOL Windows Server 2016",
        "Windows Server 2016 VMs approaching Extended Support end (January 12, 2027).",
    ),
}


def classify_asset_use_cases(asset: object) -> list[str]:
    """Classifies a Migration Center Asset into power-state, workload use-case, sizing, and lifecycle groups."""
    md = getattr(asset, "machine_details", None)
    vm_details = getattr(asset, "virtual_machine_details", None)

    cores = 0
    mem_gib = 0.0
    alloc_gib = 0.0
    os_name = ""
    os_family = ""
    power_state = ""

    if md:
        cores = int(getattr(md, "core_count", 0) or 0)
        mem_gib = float(getattr(md, "memory_mb", 0) or 0) / 1024.0
        disks_obj = getattr(md, "disks", None)
        if disks_obj:
            alloc_gib = float(getattr(disks_obj, "total_capacity_bytes", 0) or 0) / (
                1024.0**3
            )
        guest_os = getattr(md, "guest_os", None)
        if guest_os:
            os_name = str(getattr(guest_os, "os_name", "") or "").strip()
            fam = getattr(guest_os, "family", None)
            os_family = fam.name if hasattr(fam, "name") else str(fam or "")
        p_state = getattr(md, "power_state", None)
        power_state = p_state.name if hasattr(p_state, "name") else str(p_state or "")
    elif vm_details:
        cores = int(getattr(vm_details, "core_count", 0) or 0)
        mem_gib = float(getattr(vm_details, "memory_mb", 0) or 0) / 1024.0
        os_name = str(getattr(vm_details, "guest_os", "") or "").strip()

    os_lower = os_name.lower()
    fam_lower = os_family.lower()
    ps_clean = power_state.upper().replace("POWER_STATE_", "")

    is_on = ps_clean in ("ACTIVE", "RUNNING", "ON", "POWEREDON", "POWERED_ON")
    is_ws = ("windows 10" in os_lower) or ("windows 11" in os_lower)
    is_linux = ("linux" in fam_lower) or (
        ("windows" not in os_lower)
        and ("win" not in fam_lower)
        and (
            any(
                k in os_lower
                for k in (
                    "linux",
                    "ubuntu",
                    "rhel",
                    "red hat",
                    "centos",
                    "debian",
                    "suse",
                    "unix",
                    "unknown",
                    "other",
                )
            )
        )
    )
    is_mega = alloc_gib > 10240.0
    is_branch = (
        (not is_ws)
        and (not is_linux)
        and (1450.0 <= alloc_gib <= 1460.0)
        and (cores == 8)
    )
    is_db = (not is_ws) and ((mem_gib >= 32.0 and cores >= 8) or (mem_gib >= 64.0))
    is_himem = mem_gib >= 32.0
    is_hicpu = cores >= 16
    is_eol = any(
        k in os_lower
        for k in (
            "server 2008",
            "server 2012",
            "windows 10",
            "centos linux 8",
            "centos 8",
        )
    )
    is_win2016 = "server 2016" in os_lower
    is_std_win = (
        (not is_ws)
        and (not is_linux)
        and (not is_mega)
        and (not is_branch)
        and (not is_db)
    )

    assigned: list[str] = []
    if is_on:
        assigned.append("powered-on-servers")
    else:
        assigned.append("powered-off-decommission-candidates")

    if is_ws:
        assigned.append("workstations-vdi")
    if is_db:
        assigned.append("databases-enterprise-apps")
    if is_himem:
        assigned.append("high-memory-workloads")
    if is_hicpu:
        assigned.append("high-cpu-compute")
    if is_mega:
        assigned.append("mega-storage-media-nvr")
    if is_branch:
        assigned.append("branch-edge-site-servers")
    if is_linux:
        assigned.append("linux-and-appliances")
    if is_std_win:
        assigned.append("standard-windows-servers")
    if is_eol:
        assigned.append("eol-legacy-os")
    if is_win2016:
        assigned.append("near-eol-win2016")

    return assigned


async def auto_group_assets_by_use_case(
    tool_context: ToolContext | None = None,
    include_groups: list[str] | None = None,
) -> str:
    """Automatically creates/updates and populates Migration Center groups by power state and server use case.

    Populates `powered-on-servers`, `powered-off-decommission-candidates`, `workstations-vdi`,
    `databases-enterprise-apps`, `high-memory-workloads`, `high-cpu-compute`,
    `mega-storage-media-nvr`, `branch-edge-site-servers`, `linux-and-appliances`,
    `standard-windows-servers`, `eol-legacy-os`, and `near-eol-win2016`.

    Args:
        tool_context: The ADK tool context.
        include_groups: Optional allow-list of group IDs to populate. If omitted, populates all matching use-case groups.

    Returns:
        A formatted summary table of all created/updated Migration Center groups and their populated asset counts.
    """
    project_id = get_project_id()
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if location == "global":
        location = "us-central1"

    if not project_id:
        return "Error: GCP Project ID could not be determined."

    parent = f"projects/{project_id}/locations/{location}"

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        assets = list(
            client.list_assets(
                request=migrationcenter_v1.ListAssetsRequest(
                    parent=parent,
                    page_size=1000,
                    view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
                )
            )
        )
    except Exception as e:
        return f"Error listing Migration Center assets in {parent}: {e}"

    if not assets:
        return f"Info: No assets found in Migration Center ({parent}) to group."

    # Classify all assets
    buckets: dict[str, list[str]] = {gid: [] for gid in USE_CASE_GROUP_METADATA}
    for asset in assets:
        for gid in classify_asset_use_cases(asset):
            buckets.setdefault(gid, []).append(asset.name)

    target_group_ids = (
        [g for g in include_groups if g in USE_CASE_GROUP_METADATA]
        if include_groups
        else list(USE_CASE_GROUP_METADATA.keys())
    )

    existing_groups: dict[str, object] = {}
    try:
        for g in client.list_groups(parent=parent):
            existing_groups[g.name.split("/")[-1]] = g
    except Exception:
        pass

    results_rows: list[str] = []
    errors: list[str] = []

    for gid in target_group_ids:
        asset_names = buckets.get(gid, [])
        if not asset_names:
            continue

        display_name, description = USE_CASE_GROUP_METADATA[gid]
        group_name = f"{parent}/groups/{gid}"

        if gid not in existing_groups:
            try:
                new_group = migrationcenter_v1.Group(
                    display_name=display_name,
                    description=description,
                )
                op = client.create_group(
                    request=migrationcenter_v1.CreateGroupRequest(
                        parent=parent, group=new_group, group_id=gid
                    )
                )
                if hasattr(op, "result"):
                    op.result()
            except Exception as ce:
                errors.append(f"Create group `{gid}` failed: {ce}")
                continue

        # Assign assets in chunks of 1,000 via native SDK LRO
        assigned_ok = 0
        for i in range(0, len(asset_names), 1000):
            chunk = asset_names[i : i + 1000]
            try:
                op = client.add_assets_to_group(
                    request=migrationcenter_v1.AddAssetsToGroupRequest(
                        group=group_name,
                        assets=migrationcenter_v1.AssetList(asset_ids=chunk),
                        allow_existing=True,
                    )
                )
                if hasattr(op, "result"):
                    op.result()
                assigned_ok += len(chunk)
            except Exception as ae:
                errors.append(f"Assign to `{gid}` (batch {i}) failed: {ae}")

        results_rows.append(
            f"| `{gid}` | {display_name} | **{assigned_ok:,}** | {description} |"
        )

    lines = [
        "### Migration Center Use-Case Groupings Populated",
        f"- **Project**: `{project_id}` (`{location}`)",
        f"- **Total Fleet Classified**: **{len(assets):,}** assets across **{len(results_rows)}** groups",
        "",
        "| Group ID | Display Name | Assets Assigned | Purpose |",
        "| :--- | :--- | ---: | :--- |",
        *results_rows,
    ]
    if errors:
        lines.extend(["", "#### Warnings / Errors:", *[f"- {e}" for e in errors[:10]]])
    return "\n".join(lines)
