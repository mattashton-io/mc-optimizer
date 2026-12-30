from collections import Counter
import datetime
import io
import json
import os
import re
import time
from typing import Any

import numpy as np
import pandas as pd
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1
from google.genai import types

from .app_utils.drive_utils import (
    is_auto_drive_upload_enabled,
    try_upload_to_google_drive,
)
from .app_utils.gcs_utils import get_bucket_name, write_gcs_bytes
from .app_utils.project_utils import get_project_id
from .import_data import _snapshot_asset, _snapshot_import_job

DIFF_CSV_COLUMNS = [
    "MachineId",
    "MachineName",
    "ChangeType",
    "ChangedFields",
    "OldCores",
    "NewCores",
    "DeltaCores",
    "OldMemoryGiB",
    "NewMemoryGiB",
    "DeltaMemoryGiB",
    "OldDiskAllocatedGiB",
    "NewDiskAllocatedGiB",
    "DeltaDiskAllocatedGiB",
    "OldDiskUsedGiB",
    "NewDiskUsedGiB",
    "DeltaDiskUsedGiB",
    "OldDiskCount",
    "NewDiskCount",
    "OldPowerState",
    "NewPowerState",
    "OldOsFamily",
    "NewOsFamily",
    "OldOsName",
    "NewOsName",
    "OldHostingLocation",
    "NewHostingLocation",
    "OldSourceCount",
    "NewSourceCount",
    "OldLabels",
    "NewLabels",
]

_CHANGE_PRIORITY = {
    "ADDED": 0,
    "REMOVED": 1,
    "SPEC_MODIFIED": 2,
    "METADATA_ONLY_MODIFIED": 3,
    "UNCHANGED": 4,
}


def _aggregate_snapshot_metrics(assets: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(assets)
    cores_list = [float(a.get("cores", 0) or 0) for a in assets]
    mem_list = [float(a.get("memory_gib", 0.0) or 0.0) for a in assets]
    alloc_list = [float(a.get("total_disk_allocated_gib", 0.0) or 0.0) for a in assets]
    used_list = [float(a.get("total_disk_used_gib", 0.0) or 0.0) for a in assets]
    disks_total = sum(int(a.get("disk_count", 0) or 0) for a in assets)
    source_counts = [int(a.get("source_count", 0) or 0) for a in assets]

    power_counts = Counter(
        str(a.get("power_state", "UNKNOWN") or "UNKNOWN").upper() for a in assets
    )
    os_family_counts = Counter(
        str(a.get("os_family", "Other") or "Other") for a in assets
    )
    os_name_counts = Counter(
        str(a.get("os_name", "Unknown") or "Unknown") for a in assets
    )

    active_vms = sum(
        v
        for k, v in power_counts.items()
        if k in ("ACTIVE", "RUNNING", "ON", "POWEREDON", "POWERED_ON")
    )
    stopped_vms = count - active_vms

    def _stats(vals: list[float]) -> dict[str, float]:
        if not vals:
            return {"total": 0.0, "mean": 0.0, "median": 0.0}
        arr = np.array(vals, dtype=float)
        return {
            "total": float(np.sum(arr)),
            "mean": float(np.mean(arr)),
            "median": float(np.median(arr)),
        }

    return {
        "total_vms": count,
        "active_vms": active_vms,
        "stopped_vms": stopped_vms,
        "windows_vms": os_family_counts.get("Windows", 0),
        "linux_vms": os_family_counts.get("Linux", 0),
        "other_os_vms": count
        - os_family_counts.get("Windows", 0)
        - os_family_counts.get("Linux", 0),
        "total_disks": disks_total,
        "avg_sources_per_asset": (
            float(np.mean(source_counts)) if source_counts else 0.0
        ),
        "multi_source_assets": sum(1 for sc in source_counts if sc > 1),
        "cpu": _stats(cores_list),
        "mem_gib": _stats(mem_list),
        "alloc_gib": _stats(alloc_list),
        "used_gib": _stats(used_list),
        "power_states": dict(power_counts),
        "os_families": dict(os_family_counts),
        "os_names": dict(os_name_counts),
    }


def _format_labels(labels: dict[str, str] | None) -> str:
    if not labels:
        return ""
    return ";".join(f"{k}={v}" for k, v in sorted(labels.items()))


def compute_import_job_diff(
    pre_snapshot: dict[str, Any],
    post_assets: list[dict[str, Any]],
    new_job_meta: dict[str, Any] | None = None,
    run_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Computes a comprehensive diff between pre-import and post-import Migration Center inventories."""
    pre_assets = list(pre_snapshot.get("assets") or [])
    pre_map = {
        str(a.get("machine_id", "")).strip().lower(): a
        for a in pre_assets
        if str(a.get("machine_id", "")).strip()
    }
    post_map = {
        str(a.get("machine_id", "")).strip().lower(): a
        for a in post_assets
        if str(a.get("machine_id", "")).strip()
    }

    all_keys = sorted(set(pre_map.keys()) | set(post_map.keys()))

    rows: list[dict[str, Any]] = []
    counts = Counter()

    for key in all_keys:
        old = pre_map.get(key)
        new = post_map.get(key)

        if old is None and new is not None:
            change_type = "ADDED"
            changed_fields = ["new_server"]
            row = {
                "MachineId": new.get("machine_id", key),
                "MachineName": new.get("machine_name", ""),
                "ChangeType": change_type,
                "ChangedFields": ",".join(changed_fields),
                "OldCores": 0,
                "NewCores": int(new.get("cores", 0) or 0),
                "DeltaCores": int(new.get("cores", 0) or 0),
                "OldMemoryGiB": 0.0,
                "NewMemoryGiB": round(float(new.get("memory_gib", 0.0) or 0.0), 2),
                "DeltaMemoryGiB": round(float(new.get("memory_gib", 0.0) or 0.0), 2),
                "OldDiskAllocatedGiB": 0.0,
                "NewDiskAllocatedGiB": round(
                    float(new.get("total_disk_allocated_gib", 0.0) or 0.0), 2
                ),
                "DeltaDiskAllocatedGiB": round(
                    float(new.get("total_disk_allocated_gib", 0.0) or 0.0), 2
                ),
                "OldDiskUsedGiB": 0.0,
                "NewDiskUsedGiB": round(
                    float(new.get("total_disk_used_gib", 0.0) or 0.0), 2
                ),
                "DeltaDiskUsedGiB": round(
                    float(new.get("total_disk_used_gib", 0.0) or 0.0), 2
                ),
                "OldDiskCount": 0,
                "NewDiskCount": int(new.get("disk_count", 0) or 0),
                "OldPowerState": "",
                "NewPowerState": str(new.get("power_state", "")),
                "OldOsFamily": "",
                "NewOsFamily": str(new.get("os_family", "")),
                "OldOsName": "",
                "NewOsName": str(new.get("os_name", "")),
                "OldHostingLocation": "",
                "NewHostingLocation": str(new.get("hosting_location", "")),
                "OldSourceCount": 0,
                "NewSourceCount": int(new.get("source_count", 0) or 0),
                "OldLabels": "",
                "NewLabels": _format_labels(new.get("labels")),
            }
        elif new is None and old is not None:
            change_type = "REMOVED"
            changed_fields = ["removed_server"]
            old_cores = int(old.get("cores", 0) or 0)
            old_mem = round(float(old.get("memory_gib", 0.0) or 0.0), 2)
            old_alloc = round(
                float(old.get("total_disk_allocated_gib", 0.0) or 0.0), 2
            )
            old_used = round(float(old.get("total_disk_used_gib", 0.0) or 0.0), 2)
            row = {
                "MachineId": old.get("machine_id", key),
                "MachineName": old.get("machine_name", ""),
                "ChangeType": change_type,
                "ChangedFields": ",".join(changed_fields),
                "OldCores": old_cores,
                "NewCores": 0,
                "DeltaCores": -old_cores,
                "OldMemoryGiB": old_mem,
                "NewMemoryGiB": 0.0,
                "DeltaMemoryGiB": round(-old_mem, 2),
                "OldDiskAllocatedGiB": old_alloc,
                "NewDiskAllocatedGiB": 0.0,
                "DeltaDiskAllocatedGiB": round(-old_alloc, 2),
                "OldDiskUsedGiB": old_used,
                "NewDiskUsedGiB": 0.0,
                "DeltaDiskUsedGiB": round(-old_used, 2),
                "OldDiskCount": int(old.get("disk_count", 0) or 0),
                "NewDiskCount": 0,
                "OldPowerState": str(old.get("power_state", "")),
                "NewPowerState": "",
                "OldOsFamily": str(old.get("os_family", "")),
                "NewOsFamily": "",
                "OldOsName": str(old.get("os_name", "")),
                "NewOsName": "",
                "OldHostingLocation": str(old.get("hosting_location", "")),
                "NewHostingLocation": "",
                "OldSourceCount": int(old.get("source_count", 0) or 0),
                "NewSourceCount": 0,
                "OldLabels": _format_labels(old.get("labels")),
                "NewLabels": "",
            }
        else:
            assert old is not None and new is not None
            old_cores = int(old.get("cores", 0) or 0)
            new_cores = int(new.get("cores", 0) or 0)
            old_mem = round(float(old.get("memory_gib", 0.0) or 0.0), 2)
            new_mem = round(float(new.get("memory_gib", 0.0) or 0.0), 2)
            old_alloc = round(
                float(old.get("total_disk_allocated_gib", 0.0) or 0.0), 2
            )
            new_alloc = round(
                float(new.get("total_disk_allocated_gib", 0.0) or 0.0), 2
            )
            old_used = round(float(old.get("total_disk_used_gib", 0.0) or 0.0), 2)
            new_used = round(float(new.get("total_disk_used_gib", 0.0) or 0.0), 2)
            old_disks = int(old.get("disk_count", 0) or 0)
            new_disks = int(new.get("disk_count", 0) or 0)
            old_ps = str(old.get("power_state", "") or "")
            new_ps = str(new.get("power_state", "") or "")
            old_os_fam = str(old.get("os_family", "") or "")
            new_os_fam = str(new.get("os_family", "") or "")
            old_os = str(old.get("os_name", "") or "")
            new_os = str(new.get("os_name", "") or "")
            old_host = str(old.get("hosting_location", "") or "")
            new_host = str(new.get("hosting_location", "") or "")
            old_name = str(old.get("machine_name", "") or "")
            new_name = str(new.get("machine_name", "") or "")
            old_src_cnt = int(old.get("source_count", 0) or 0)
            new_src_cnt = int(new.get("source_count", 0) or 0)
            old_lbls = _format_labels(old.get("labels"))
            new_lbls = _format_labels(new.get("labels"))

            spec_changes: list[str] = []
            meta_changes: list[str] = []

            if old_name != new_name:
                spec_changes.append("machine_name")
            if old_cores != new_cores:
                spec_changes.append("cores")
            if abs(old_mem - new_mem) > 0.05:
                spec_changes.append("memory_gib")
            if abs(old_alloc - new_alloc) > 0.05:
                spec_changes.append("disk_allocated_gib")
            if abs(old_used - new_used) > 0.05:
                spec_changes.append("disk_used_gib")
            if old_disks != new_disks:
                spec_changes.append("disk_count")
            if old_ps != new_ps:
                spec_changes.append("power_state")
            if old_os != new_os:
                spec_changes.append("os_name")
            if old_os_fam != new_os_fam:
                spec_changes.append("os_family")
            if old_host != new_host:
                spec_changes.append("hosting_location")

            if old_src_cnt != new_src_cnt or set(old.get("sources") or []) != set(
                new.get("sources") or []
            ):
                meta_changes.append("sources")
            if old_lbls != new_lbls:
                meta_changes.append("labels")

            if spec_changes:
                change_type = "SPEC_MODIFIED"
            elif meta_changes:
                change_type = "METADATA_ONLY_MODIFIED"
            else:
                change_type = "UNCHANGED"

            changed_fields = spec_changes + meta_changes
            row = {
                "MachineId": new.get("machine_id", key),
                "MachineName": new_name or old_name,
                "ChangeType": change_type,
                "ChangedFields": ",".join(changed_fields),
                "OldCores": old_cores,
                "NewCores": new_cores,
                "DeltaCores": new_cores - old_cores,
                "OldMemoryGiB": old_mem,
                "NewMemoryGiB": new_mem,
                "DeltaMemoryGiB": round(new_mem - old_mem, 2),
                "OldDiskAllocatedGiB": old_alloc,
                "NewDiskAllocatedGiB": new_alloc,
                "DeltaDiskAllocatedGiB": round(new_alloc - old_alloc, 2),
                "OldDiskUsedGiB": old_used,
                "NewDiskUsedGiB": new_used,
                "DeltaDiskUsedGiB": round(new_used - old_used, 2),
                "OldDiskCount": old_disks,
                "NewDiskCount": new_disks,
                "OldPowerState": old_ps,
                "NewPowerState": new_ps,
                "OldOsFamily": old_os_fam,
                "NewOsFamily": new_os_fam,
                "OldOsName": old_os,
                "NewOsName": new_os,
                "OldHostingLocation": old_host,
                "NewHostingLocation": new_host,
                "OldSourceCount": old_src_cnt,
                "NewSourceCount": new_src_cnt,
                "OldLabels": old_lbls,
                "NewLabels": new_lbls,
            }

        counts[change_type] += 1
        rows.append(row)

    rows.sort(key=lambda r: (_CHANGE_PRIORITY.get(r["ChangeType"], 99), r["MachineId"]))

    pre_metrics = _aggregate_snapshot_metrics(pre_assets)
    post_metrics = _aggregate_snapshot_metrics(post_assets)

    return {
        "generated_at": datetime.datetime.now(tz=datetime.timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S UTC"
        ),
        "pre_captured_at": pre_snapshot.get("captured_at", ""),
        "previous_jobs": pre_snapshot.get("import_jobs") or [],
        "previous_sources": pre_snapshot.get("sources") or [],
        "new_job": new_job_meta or {},
        "run_metadata": run_metadata or {},
        "pre_metrics": pre_metrics,
        "post_metrics": post_metrics,
        "change_counts": {
            "ADDED": counts["ADDED"],
            "REMOVED": counts["REMOVED"],
            "SPEC_MODIFIED": counts["SPEC_MODIFIED"],
            "METADATA_ONLY_MODIFIED": counts["METADATA_ONLY_MODIFIED"],
            "UNCHANGED": counts["UNCHANGED"],
        },
        "rows": rows,
    }


def _fmt_delta(old_val: float, new_val: float, decimals: int = 2) -> tuple[str, str]:
    delta = new_val - old_val
    if decimals == 0:
        delta_str = f"{int(round(delta)):+,}"
    else:
        delta_str = f"{delta:+,.{decimals}f}"
    if abs(old_val) > 1e-9:
        pct_str = f"{(delta / old_val) * 100.0:+.2f}%"
    elif abs(new_val) > 1e-9:
        pct_str = "+100.00%"
    else:
        pct_str = "0.00%"
    return delta_str, pct_str


def build_import_job_diff_markdown(
    diff: dict[str, Any],
    project_id: str,
    location: str,
) -> str:
    """Renders a comprehensive Markdown report showing the diff between previous and new import jobs."""
    pre = diff["pre_metrics"]
    post = diff["post_metrics"]
    cc = diff["change_counts"]
    prev_jobs = diff["previous_jobs"]
    new_job = diff["new_job"]
    run_meta = diff["run_metadata"]
    rows = diff["rows"]

    lines = [
        "# Migration Center Import Job Diff Report",
        "",
        f"- **Project**: `{project_id}`",
        f"- **Location**: `{location}`",
        f"- **Generated At**: `{diff['generated_at']}`",
        f"- **Pre-Import Baseline Captured At**: `{diff['pre_captured_at'] or 'N/A'}`",
        f"- **Replacement Mode**: `{'Validate-Before-Delete Replace' if run_meta.get('replace_existing') else 'Additive / Standard'}`",
        "",
        "---",
        "",
        "## 1. Import Job Comparison (Previous vs. New)",
        "",
        "| Role | Job ID | Display Name | State | Source ID | Files | Frames Reported | Completed At | Status After Run |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
    ]

    deleted_jobs = run_meta.get("delete_previous_jobs", False)
    for pj in prev_jobs:
        file_names = ", ".join(
            (f.get("display_name") or f.get("id") or "")
            for f in (pj.get("data_files") or [])
        ) or "N/A"
        status_after = "Deleted (Replaced)" if deleted_jobs else "Retained"
        lines.append(
            f"| **Previous** | `{pj.get('job_id', '')}` | {pj.get('display_name', '')} | "
            f"`{pj.get('state', '')}` | `{pj.get('asset_source_id', '')}` | {file_names} | "
            f"{int(pj.get('frames_reported', 0) or 0):,} | {pj.get('complete_time') or '—'} | {status_after} |"
        )
    if not prev_jobs:
        lines.append(
            "| **Previous** | *(none)* | — | — | — | — | 0 | — | — |"
        )

    if new_job:
        nf_names = ", ".join(
            (f.get("display_name") or f.get("id") or "")
            for f in (new_job.get("data_files") or [])
        ) or ", ".join(run_meta.get("uploaded_files") or []) or "N/A"
        lines.append(
            f"| **New (Active)** | `{new_job.get('job_id', '')}` | {new_job.get('display_name', '')} | "
            f"`{new_job.get('state', '')}` | `{new_job.get('asset_source_id', '')}` | {nf_names} | "
            f"{int(new_job.get('frames_reported', 0) or 0):,} | {new_job.get('complete_time') or '—'} | **Active** |"
        )

    if run_meta.get("replace_existing"):
        lines.extend(
            [
                "",
                "### Redundancy & Cleanup Verification",
                f"- **Validation Guard**: New import job passed Migration Center validation (`IMPORT_JOB_STATE_READY`) **before** any previous assets or import jobs were deleted.",
                f"- **Old Assets Removed**: **{int(run_meta.get('deleted_assets_count', 0)):,}**",
                f"- **Old Import Jobs Removed**: **{int(run_meta.get('deleted_jobs_count', 0))}**",
                f"- **Old Asset Sources Removed**: **{int(run_meta.get('deleted_sources_count', 0))}**",
                f"- **Assets with Duplicate/Multiple Sources**: `{pre['multi_source_assets']:,}` (Before, avg `{pre['avg_sources_per_asset']:.2f}` sources/VM) -> **`{post['multi_source_assets']:,}`** (After, avg `{post['avg_sources_per_asset']:.2f}` sources/VM)",
            ]
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. Aggregate Capacity & Inventory Diff (Before vs. After)",
            "",
            "| Metric | Before (Previous Import) | After (New Import) | Delta | % Change |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )

    metric_rows = [
        ("Total VMs / Servers", pre["total_vms"], post["total_vms"], 0),
        ("Running / Active VMs", pre["active_vms"], post["active_vms"], 0),
        ("Stopped / Suspended VMs", pre["stopped_vms"], post["stopped_vms"], 0),
        ("Windows VMs", pre["windows_vms"], post["windows_vms"], 0),
        ("Linux VMs", pre["linux_vms"], post["linux_vms"], 0),
        ("Total Attached Disks", pre["total_disks"], post["total_disks"], 0),
        ("Total vCPUs / Cores", pre["cpu"]["total"], post["cpu"]["total"], 0),
        ("Mean vCPUs / VM", pre["cpu"]["mean"], post["cpu"]["mean"], 2),
        ("Total Memory (GiB)", pre["mem_gib"]["total"], post["mem_gib"]["total"], 2),
        (
            "Total Memory (TiB)",
            pre["mem_gib"]["total"] / 1024.0,
            post["mem_gib"]["total"] / 1024.0,
            3,
        ),
        (
            "Total Allocated Storage (GiB)",
            pre["alloc_gib"]["total"],
            post["alloc_gib"]["total"],
            2,
        ),
        (
            "Total Allocated Storage (TiB)",
            pre["alloc_gib"]["total"] / 1024.0,
            post["alloc_gib"]["total"] / 1024.0,
            3,
        ),
        (
            "Total Used Storage (GiB)",
            pre["used_gib"]["total"],
            post["used_gib"]["total"],
            2,
        ),
        (
            "Total Used Storage (TiB)",
            pre["used_gib"]["total"] / 1024.0,
            post["used_gib"]["total"] / 1024.0,
            3,
        ),
    ]

    for label, old_v, new_v, dec in metric_rows:
        d_str, p_str = _fmt_delta(old_v, new_v, dec)
        if dec == 0:
            lines.append(
                f"| **{label}** | {int(round(old_v)):,} | {int(round(new_v)):,} | {d_str} | {p_str} |"
            )
        else:
            lines.append(
                f"| **{label}** | {old_v:,.{dec}f} | {new_v:,.{dec}f} | {d_str} | {p_str} |"
            )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. Server-Level Diff Breakdown",
            "",
            "| Change Category | Server Count | Description |",
            "| :--- | ---: | :--- |",
            f"| **ADDED** | **{cc['ADDED']:,}** | New servers present only in the new import job |",
            f"| **REMOVED** | **{cc['REMOVED']:,}** | Servers present in the previous import but absent from the new import |",
            f"| **SPEC_MODIFIED** | **{cc['SPEC_MODIFIED']:,}** | Existing servers whose hardware, storage, OS, power state, host, or name changed |",
            f"| **METADATA_ONLY_MODIFIED** | **{cc['METADATA_ONLY_MODIFIED']:,}** | Servers with identical specs whose source/label metadata changed (e.g., source deduplication) |",
            f"| **UNCHANGED** | **{cc['UNCHANGED']:,}** | Servers completely identical across specs and metadata |",
        ]
    )

    added_rows = [r for r in rows if r["ChangeType"] == "ADDED"]
    removed_rows = [r for r in rows if r["ChangeType"] == "REMOVED"]
    spec_mod_rows = [r for r in rows if r["ChangeType"] == "SPEC_MODIFIED"]

    if added_rows:
        lines.extend(
            [
                "",
                f"### Added Servers (Showing up to 25 of {len(added_rows):,})",
                "",
                "| MachineId | MachineName | vCPUs | Memory (GiB) | Alloc Disk (GiB) | Power State | OS |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for r in added_rows[:25]:
            lines.append(
                f"| `{r['MachineId']}` | {r['MachineName']} | {r['NewCores']} | "
                f"{r['NewMemoryGiB']:,.2f} | {r['NewDiskAllocatedGiB']:,.2f} | "
                f"{r['NewPowerState']} | {r['NewOsName']} |"
            )

    if removed_rows:
        lines.extend(
            [
                "",
                f"### Removed Servers (Showing up to 25 of {len(removed_rows):,})",
                "",
                "| MachineId | MachineName | vCPUs | Memory (GiB) | Alloc Disk (GiB) | Power State | OS |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
            ]
        )
        for r in removed_rows[:25]:
            lines.append(
                f"| `{r['MachineId']}` | {r['MachineName']} | {r['OldCores']} | "
                f"{r['OldMemoryGiB']:,.2f} | {r['OldDiskAllocatedGiB']:,.2f} | "
                f"{r['OldPowerState']} | {r['OldOsName']} |"
            )

    if spec_mod_rows:
        lines.extend(
            [
                "",
                f"### Spec-Modified Servers (Showing up to 25 of {len(spec_mod_rows):,})",
                "",
                "| MachineId | MachineName | Changed Fields | vCPU (Old -> New) | RAM GiB (Old -> New) | Alloc GiB (Old -> New) | Power (Old -> New) |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for r in spec_mod_rows[:25]:
            lines.append(
                f"| `{r['MachineId']}` | {r['MachineName']} | `{r['ChangedFields']}` | "
                f"{r['OldCores']} -> {r['NewCores']} | "
                f"{r['OldMemoryGiB']:,.2f} -> {r['NewMemoryGiB']:,.2f} | "
                f"{r['OldDiskAllocatedGiB']:,.2f} -> {r['NewDiskAllocatedGiB']:,.2f} | "
                f"{r['OldPowerState']} -> {r['NewPowerState']} |"
            )

    # Section 4: OS Distribution Diff
    all_os_names = sorted(
        set(pre["os_names"].keys()) | set(post["os_names"].keys()),
        key=lambda k: -(post["os_names"].get(k, 0) + pre["os_names"].get(k, 0)),
    )
    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. Operating System Breakdown Diff",
            "",
            "| Operating System | Before | After | Delta |",
            "| :--- | ---: | ---: | ---: |",
        ]
    )
    for os_n in all_os_names[:15]:
        o_c = pre["os_names"].get(os_n, 0)
        n_c = post["os_names"].get(os_n, 0)
        lines.append(f"| {os_n} | {o_c:,} | {n_c:,} | {n_c - o_c:+,} |")

    lines.extend(
        [
            "",
            "---",
            "*Full server-by-server comparison is exported in companion `import_job_diff.csv`.*",
        ]
    )
    return "\n".join(lines)


def build_import_job_diff_csv(diff: dict[str, Any]) -> str:
    """Serializes the server-level diff rows to CSV."""
    df = pd.DataFrame(diff["rows"], columns=DIFF_CSV_COLUMNS)
    buf = io.StringIO()
    df.to_csv(buf, index=False)
    return buf.getvalue()


def _resolve_diff_prefix(
    export_prefix: str | None, tool_context: ToolContext | None
) -> str:
    if export_prefix and str(export_prefix).strip():
        cleaned = re.sub(
            r"[^a-zA-Z0-9_/-]", "_", str(export_prefix).strip().strip("/")
        )
        cleaned = cleaned.replace("..", "_")
        if cleaned:
            return cleaned
    if tool_context is not None:
        state = getattr(tool_context, "state", None)
        if state is not None:
            try:
                last_prefix = state.get("last_export_prefix")
                if last_prefix:
                    return str(last_prefix)
            except Exception:
                pass
    return f"exports/import-job-diff-{time.strftime('%Y%m%d-%H%M%S')}"


async def export_import_job_diff(
    export_prefix: str | None = None,
    upload_to_drive: bool | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Exports a Markdown and CSV diff report comparing the previous Migration Center import job(s) and inventory against the newly imported servers, and uploads them to Cloud Storage.

    Uses the `pre_import_snapshot.json` and `last_import_job_metadata.json` artifacts captured
    during `import_data_to_migration_center`, compared against the current live Migration Center
    inventory. If called after an export tool without an explicit `export_prefix`, uploads the
    diff files into the same GCS export directory alongside `specs_snapshot.md` and `specs_snapshot.pdf`.

    Args:
        export_prefix: Optional GCS folder prefix inside the project bucket.
        tool_context: The ADK tool context.

    Returns:
        Summary of the import job diff, aggregate deltas, and GCS URIs for `import_job_diff.md` and `import_job_diff.csv`.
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

    pre_snapshot: dict[str, Any] = {}
    run_metadata: dict[str, Any] = {}

    if tool_context:
        try:
            snap_part = await tool_context.load_artifact("pre_import_snapshot.json")
            if snap_part:
                snap_text = snap_part.text or (
                    snap_part.inline_data.data.decode("utf-8")
                    if snap_part.inline_data
                    else ""
                )
                if snap_text:
                    pre_snapshot = json.loads(snap_text)
        except Exception as e:
            print(f"Warning: Could not load pre_import_snapshot.json: {e}")

        try:
            meta_part = await tool_context.load_artifact("last_import_job_metadata.json")
            if meta_part:
                meta_text = meta_part.text or (
                    meta_part.inline_data.data.decode("utf-8")
                    if meta_part.inline_data
                    else ""
                )
                if meta_text:
                    run_metadata = json.loads(meta_text)
        except Exception as e:
            print(f"Warning: Could not load last_import_job_metadata.json: {e}")

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        live_assets = list(
            client.list_assets(
                request=migrationcenter_v1.ListAssetsRequest(
                    parent=parent,
                    page_size=1000,
                    view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
                )
            )
        )
        post_assets = [_snapshot_asset(a) for a in live_assets]

        new_job_meta = run_metadata.get("new_job") or {}
        if not new_job_meta:
            live_jobs = sorted(
                list(client.list_import_jobs(parent=parent)),
                key=lambda j: getattr(getattr(j, "create_time", None), "seconds", 0)
                or 0,
                reverse=True,
            )
            if live_jobs:
                new_job_meta = _snapshot_import_job(client, live_jobs[0])
                if not pre_snapshot.get("import_jobs") and len(live_jobs) > 1:
                    pre_snapshot.setdefault(
                        "import_jobs",
                        [_snapshot_import_job(client, j) for j in live_jobs[1:]],
                    )
    except Exception as e:
        return f"Error querying Migration Center for import job diff: {e}"

    diff = compute_import_job_diff(
        pre_snapshot=pre_snapshot,
        post_assets=post_assets,
        new_job_meta=new_job_meta,
        run_metadata=run_metadata,
    )

    md_content = build_import_job_diff_markdown(diff, project_id, location)
    csv_content = build_import_job_diff_csv(diff)

    gcs_prefix = _resolve_diff_prefix(export_prefix, tool_context)

    try:
        if tool_context:
            await tool_context.save_artifact(
                "import_job_diff.md", types.Part(text=md_content)
            )
            await tool_context.save_artifact(
                "import_job_diff.csv", types.Part(text=csv_content)
            )

        md_uri = write_gcs_bytes(
            f"{gcs_prefix}/import_job_diff.md",
            md_content.encode("utf-8"),
            content_type="text/markdown",
        )
        csv_uri = write_gcs_bytes(
            f"{gcs_prefix}/import_job_diff.csv",
            csv_content.encode("utf-8"),
            content_type="text/csv",
        )
    except Exception as e:
        return f"Error uploading import job diff files to Cloud Storage: {e}"

    drive_note = ""
    if is_auto_drive_upload_enabled(upload_to_drive):
        ok_md, link_md = try_upload_to_google_drive(
            md_content.encode("utf-8"),
            f"{project_id}_import_job_diff.md",
            mime_type="text/markdown",
            tool_context=tool_context,
        )
        ok_csv, link_csv = try_upload_to_google_drive(
            csv_content.encode("utf-8"),
            f"{project_id}_import_job_diff.csv",
            mime_type="text/csv",
            tool_context=tool_context,
        )
        if ok_md or ok_csv:
            drive_note = (
                f"- **Google Drive (Markdown)**: {link_md if ok_md else 'skipped'}\n"
                f"- **Google Drive (CSV)**: {link_csv if ok_csv else 'skipped'}\n"
            )
        else:
            drive_note = f"- **Google Drive Status**: Skipped — {link_md}\n"

    bucket_name = get_bucket_name()
    cc = diff["change_counts"]
    return (
        f"### Import Job Diff Report Exported to Cloud Storage\n"
        f"- **GCS Folder**: `gs://{bucket_name}/{gcs_prefix}/`\n"
        f"- **Markdown Diff Report**: `{md_uri}`\n"
        f"- **Server-by-Server CSV Diff**: `{csv_uri}` ({len(diff['rows']):,} rows)\n"
        f"{drive_note}"
        f"- **Changes Summary**: Added: **{cc['ADDED']:,}** | Removed: **{cc['REMOVED']:,}** | "
        f"Spec Modified: **{cc['SPEC_MODIFIED']:,}** | Metadata-Only Modified: **{cc['METADATA_ONLY_MODIFIED']:,}** | "
        f"Unchanged: **{cc['UNCHANGED']:,}**\n\n"
        f"{md_content}"
    )
