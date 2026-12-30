import io
import os
import re
import time
from typing import Any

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

_TARGET_PRODUCT_MAP = {
    "compute_engine": migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_ENGINE
    if hasattr(migrationcenter_v1.ComputeMigrationTargetProduct, "COMPUTE_ENGINE")
    else migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_COMPUTE_ENGINE,
    "gce": migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_COMPUTE_ENGINE,
    "vmware_engine": migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_VMWARE_ENGINE,
    "gcve": migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_VMWARE_ENGINE,
    "sole_tenancy": migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_SOLE_TENANCY,
}

_COMMITMENT_MAP = {
    "none": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_NONE,
    "on_demand": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_NONE,
    "1yr": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_ONE_YEAR,
    "one_year": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_ONE_YEAR,
    "3yr": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_THREE_YEARS,
    "three_years": migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_THREE_YEARS,
}

_SIZING_MAP = {
    "same_as_source": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_SAME_AS_SOURCE,
    "as_is": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_SAME_AS_SOURCE,
    "like_for_like": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_SAME_AS_SOURCE,
    "moderate": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_MODERATE,
    "rightsized": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_MODERATE,
    "aggressive": migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_AGGRESSIVE,
}

_LICENSE_MAP = {
    "default": migrationcenter_v1.LicenseType.LICENSE_TYPE_DEFAULT,
    "payg": migrationcenter_v1.LicenseType.LICENSE_TYPE_DEFAULT,
    "byol": migrationcenter_v1.LicenseType.LICENSE_TYPE_BRING_YOUR_OWN_LICENSE,
    "bring_your_own_license": migrationcenter_v1.LicenseType.LICENSE_TYPE_BRING_YOUR_OWN_LICENSE,
}

_STANDARD_PREF_SPECS: dict[str, dict[str, str]] = {
    "1yr-CUD-rightsized": {
        "display_name": "1yr-CUD-rightsized",
        "description": "GCE 1-year CUD with moderate rightsizing optimization",
        "target_product": "gce",
        "commitment_plan": "1yr",
        "sizing_strategy": "moderate",
        "license_type": "default",
    },
    "3yr-CUD-rightsized": {
        "display_name": "3yr-CUD-rightsized",
        "description": "GCE 3-year CUD with moderate rightsizing optimization",
        "target_product": "gce",
        "commitment_plan": "3yr",
        "sizing_strategy": "moderate",
        "license_type": "default",
    },
    "1yr-CUD-like-for-like": {
        "display_name": "1yr-CUD-like-for-like",
        "description": "GCE 1-year CUD with same-as-source (like-for-like) sizing",
        "target_product": "gce",
        "commitment_plan": "1yr",
        "sizing_strategy": "same_as_source",
        "license_type": "default",
    },
    "3yr-CUD-like-for-like": {
        "display_name": "3yr-CUD-like-for-like",
        "description": "GCE 3-year CUD with same-as-source (like-for-like) sizing",
        "target_product": "gce",
        "commitment_plan": "3yr",
        "sizing_strategy": "same_as_source",
        "license_type": "default",
    },
}


def _resolve_project_and_location() -> tuple[str | None, str]:
    project_id = get_project_id()
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if location == "global":
        location = "us-central1"
    return project_id, location


def _money_to_float(money_obj: Any) -> float:
    if not money_obj:
        return 0.0
    units = float(getattr(money_obj, "units", 0) or 0)
    nanos = float(getattr(money_obj, "nanos", 0) or 0)
    return round(units + nanos / 1e9, 2)


def _slugify_id(raw_id: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-z0-9-]", "-", str(raw_id or "").strip().lower())
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}".strip("-")
    return cleaned[:63]


def _build_preference_set_proto(
    display_name: str,
    description: str = "",
    target_product: str = "gce",
    region: str = "us-central1",
    commitment_plan: str = "1yr",
    sizing_strategy: str = "moderate",
    license_type: str = "default",
) -> migrationcenter_v1.PreferenceSet:
    tp_enum = _TARGET_PRODUCT_MAP.get(
        target_product.strip().lower(),
        migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_COMPUTE_ENGINE,
    )
    cp_enum = _COMMITMENT_MAP.get(
        commitment_plan.strip().lower(),
        migrationcenter_v1.CommitmentPlan.COMMITMENT_PLAN_ONE_YEAR,
    )
    sz_enum = _SIZING_MAP.get(
        sizing_strategy.strip().lower(),
        migrationcenter_v1.SizingOptimizationStrategy.SIZING_OPTIMIZATION_STRATEGY_MODERATE,
    )
    lic_enum = _LICENSE_MAP.get(
        license_type.strip().lower(),
        migrationcenter_v1.LicenseType.LICENSE_TYPE_DEFAULT,
    )

    vm_prefs = migrationcenter_v1.VirtualMachinePreferences(
        target_product=tp_enum,
        region_preferences=migrationcenter_v1.RegionPreferences(
            preferred_regions=[region]
        ),
        commitment_plan=cp_enum,
        sizing_optimization_strategy=sz_enum,
    )
    if (
        tp_enum
        == migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_COMPUTE_ENGINE
    ):
        vm_prefs.compute_engine_preferences = (
            migrationcenter_v1.ComputeEnginePreferences(license_type=lic_enum)
        )
    elif (
        tp_enum
        == migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_VMWARE_ENGINE
    ):
        vm_prefs.vmware_engine_preferences = (
            migrationcenter_v1.VmwareEnginePreferences(commitment_plan=cp_enum)
        )
    elif (
        tp_enum
        == migrationcenter_v1.ComputeMigrationTargetProduct.COMPUTE_MIGRATION_TARGET_PRODUCT_SOLE_TENANCY
    ):
        vm_prefs.sole_tenancy_preferences = (
            migrationcenter_v1.SoleTenancyPreferences(commitment_plan=cp_enum)
        )

    return migrationcenter_v1.PreferenceSet(
        display_name=display_name,
        description=description or display_name,
        virtual_machine_preferences=vm_prefs,
    )


async def list_preference_sets(tool_context: ToolContext | None = None) -> str:
    """Lists all Migration Center PreferenceSets configured in the current project."""
    project_id, location = _resolve_project_and_location()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    parent = f"projects/{project_id}/locations/{location}"
    try:
        client = migrationcenter_v1.MigrationCenterClient()
        prefs = list(client.list_preference_sets(parent=parent))
    except Exception as e:
        return f"Error listing preference sets in {parent}: {e}"

    if not prefs:
        return f"No preference sets found in `{parent}`."

    lines = [
        f"### Migration Center Preference Sets ({project_id} / {location})",
        "",
        "| Preference Set ID | Display Name | Target Product | Regions | Commitment | Sizing Strategy | License |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for p in prefs:
        pid = p.name.split("/")[-1]
        vp = getattr(p, "virtual_machine_preferences", None)
        tp = (
            vp.target_product.name.replace("COMPUTE_MIGRATION_TARGET_PRODUCT_", "")
            if vp and getattr(vp, "target_product", None)
            else "UNSPECIFIED"
        )
        regions = (
            ", ".join(vp.region_preferences.preferred_regions)
            if vp and getattr(vp, "region_preferences", None)
            else "—"
        )
        cp = (
            vp.commitment_plan.name.replace("COMMITMENT_PLAN_", "")
            if vp and getattr(vp, "commitment_plan", None)
            else "UNSPECIFIED"
        )
        sz = (
            vp.sizing_optimization_strategy.name.replace(
                "SIZING_OPTIMIZATION_STRATEGY_", ""
            )
            if vp and getattr(vp, "sizing_optimization_strategy", None)
            else "UNSPECIFIED"
        )
        lic = "DEFAULT"
        if vp and getattr(vp, "compute_engine_preferences", None):
            lt = getattr(vp.compute_engine_preferences, "license_type", None)
            if lt:
                lic = lt.name.replace("LICENSE_TYPE_", "")
        lines.append(
            f"| `{pid}` | {p.display_name or pid} | `{tp}` | {regions or '—'} | `{cp}` | `{sz}` | `{lic}` |"
        )
    return "\n".join(lines)


async def create_preference_set(
    preference_set_id: str,
    display_name: str | None = None,
    description: str | None = None,
    target_product: str = "gce",
    region: str | None = None,
    commitment_plan: str = "1yr",
    sizing_strategy: str = "moderate",
    license_type: str = "default",
    tool_context: ToolContext | None = None,
) -> str:
    """Creates a new Migration Center PreferenceSet using migrationcenter_v1.

    Args:
        preference_set_id: Unique ID (e.g., '1yr-CUD-rightsized').
        display_name: Human-readable name. Defaults to `preference_set_id`.
        description: Optional description.
        target_product: 'gce' (Compute Engine), 'gcve' (VMware Engine), or 'sole_tenancy'.
        region: Preferred GCP region (defaults to active GCP_LOCATION, e.g. 'us-central1').
        commitment_plan: 'none', '1yr', or '3yr'.
        sizing_strategy: 'same_as_source' ('like_for_like'), 'moderate' ('rightsized'), or 'aggressive'.
        license_type: 'default' (PAYG) or 'byol' (Bring Your Own License).
    """
    project_id, default_loc = _resolve_project_and_location()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    target_region = region or default_loc
    parent = f"projects/{project_id}/locations/{default_loc}"
    pref_proto = _build_preference_set_proto(
        display_name=display_name or preference_set_id,
        description=description or "",
        target_product=target_product,
        region=target_region,
        commitment_plan=commitment_plan,
        sizing_strategy=sizing_strategy,
        license_type=license_type,
    )

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        op = client.create_preference_set(
            request=migrationcenter_v1.CreatePreferenceSetRequest(
                parent=parent,
                preference_set_id=preference_set_id,
                preference_set=pref_proto,
            )
        )
        created = op.result() if hasattr(op, "result") else op
        return (
            f"Success: Created preference set `{created.name.split('/')[-1]}` in `{parent}` "
            f"(Target: `{target_product}`, Region: `{target_region}`, Commitment: `{commitment_plan}`, "
            f"Sizing: `{sizing_strategy}`, License: `{license_type}`)."
        )
    except Exception as e:
        return f"Error creating preference set `{preference_set_id}`: {e}"


async def ensure_standard_preference_sets(
    region: str | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Idempotently creates the standard preference sets from PREFERENCE_SET_IDS (1yr-CUD-rightsized, 3yr-CUD-rightsized, 1yr-CUD-like-for-like, 3yr-CUD-like-for-like)."""
    project_id, default_loc = _resolve_project_and_location()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    target_region = region or default_loc
    parent = f"projects/{project_id}/locations/{default_loc}"

    env_ids = [
        s.strip()
        for s in (os.environ.get("PREFERENCE_SET_IDS") or "").split(",")
        if s.strip()
    ]
    target_ids = env_ids or list(_STANDARD_PREF_SPECS.keys())

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        existing = {p.name.split("/")[-1] for p in client.list_preference_sets(parent=parent)}
    except Exception as e:
        return f"Error listing existing preference sets in {parent}: {e}"

    created_list: list[str] = []
    skipped_list: list[str] = []
    errors: list[str] = []

    for pid in target_ids:
        if pid in existing:
            skipped_list.append(pid)
            continue

        spec = _STANDARD_PREF_SPECS.get(pid)
        if not spec:
            low = pid.lower()
            spec = {
                "display_name": pid,
                "description": f"Auto-provisioned preference set {pid}",
                "target_product": "gcve" if "gcve" in low else "gce",
                "commitment_plan": "3yr" if "3yr" in low else ("1yr" if "1yr" in low else "none"),
                "sizing_strategy": "same_as_source"
                if ("like" in low or "as-is" in low)
                else "moderate",
                "license_type": "byol" if "byol" in low else "default",
            }

        pref_proto = _build_preference_set_proto(
            display_name=spec["display_name"],
            description=spec["description"],
            target_product=spec["target_product"],
            region=target_region,
            commitment_plan=spec["commitment_plan"],
            sizing_strategy=spec["sizing_strategy"],
            license_type=spec["license_type"],
        )
        try:
            op = client.create_preference_set(
                request=migrationcenter_v1.CreatePreferenceSetRequest(
                    parent=parent,
                    preference_set_id=pid,
                    preference_set=pref_proto,
                )
            )
            if hasattr(op, "result"):
                op.result()
            created_list.append(pid)
        except Exception as ce:
            errors.append(f"`{pid}`: {ce}")

    lines = [
        f"### Standard Preference Sets Provisioned ({project_id} / {target_region})",
        f"- **Created**: {', '.join(f'`{x}`' for x in created_list) if created_list else 'None'}",
        f"- **Already Present**: {', '.join(f'`{x}`' for x in skipped_list) if skipped_list else 'None'}",
    ]
    if errors:
        lines.append(f"- **Errors**: {'; '.join(errors)}")
    return "\n".join(lines)


async def list_migration_center_reports(
    tool_context: ToolContext | None = None,
) -> str:
    """Lists existing Migration Center ReportConfigs and their generated Reports."""
    project_id, location = _resolve_project_and_location()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    parent = f"projects/{project_id}/locations/{location}"
    try:
        client = migrationcenter_v1.MigrationCenterClient()
        rcs = list(client.list_report_configs(parent=parent))
    except Exception as e:
        return f"Error listing report configs in {parent}: {e}"

    if not rcs:
        return f"No ReportConfigs found in `{parent}`."

    lines = [
        f"### Migration Center Report Configs & Reports ({project_id} / {location})",
        "",
        "| ReportConfig ID | Display Name | Assignments | Latest Report State | Type |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for rc in rcs:
        rc_id = rc.name.split("/")[-1]
        assigns = ", ".join(
            f"{a.group.split('/')[-1]}->{a.preference_set.split('/')[-1]}"
            for a in rc.group_preferenceset_assignments
        )
        latest_state = "NONE"
        latest_type = "—"
        try:
            reps = list(client.list_reports(parent=rc.name))
            if reps:
                latest_state = reps[0].state.name
                latest_type = reps[0].type_.name
        except Exception:
            pass
        lines.append(
            f"| `{rc_id}` | {rc.display_name or rc_id} | {assigns[:60]} | `{latest_state}` | `{latest_type}` |"
        )
    return "\n".join(lines)


async def generate_migration_center_tco_report(
    report_name: str = "nov2026-tco-assessment",
    group_ids: list[str] | None = None,
    preference_set_ids: list[str] | None = None,
    export_prefix: str | None = None,
    upload_to_drive: bool | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Creates a Migration Center ReportConfig + TOTAL_COST_OF_OWNERSHIP Report, polls until SUCCEEDED, extracts monthly/annual TCO findings, and exports Markdown + CSV to Cloud Storage and Google Drive.

    Args:
        report_name: Display name / ID prefix for the ReportConfig and Report.
        group_ids: List of Migration Center group IDs to evaluate (defaults to ['powered-on-servers', 'all-servers']).
        preference_set_ids: List of PreferenceSet IDs to compare per group (defaults to PREFERENCE_SET_IDS from env).
        export_prefix: Optional GCS folder prefix inside the project bucket.
        upload_to_drive: Whether to upload the generated TCO summary files to the authenticated user's Google Drive. Defaults to True (controlled by `AUTO_UPLOAD_TO_DRIVE`).
    """
    project_id, location = _resolve_project_and_location()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    parent = f"projects/{project_id}/locations/{location}"
    target_groups = group_ids or ["powered-on-servers", "all-servers"]
    target_prefs = preference_set_ids or [
        s.strip()
        for s in (os.environ.get("PREFERENCE_SET_IDS") or "").split(",")
        if s.strip()
    ] or list(_STANDARD_PREF_SPECS.keys())

    assignments = []
    for gid in target_groups:
        for pid in target_prefs:
            assignments.append(
                migrationcenter_v1.ReportConfig.GroupPreferenceSetAssignment(
                    group=f"{parent}/groups/{gid}",
                    preference_set=f"{parent}/preferenceSets/{pid}",
                )
            )

    ts_suffix = int(time.time())
    rc_id = _slugify_id(f"{report_name}-{ts_suffix}", fallback="tco")
    rep_id = _slugify_id(f"{report_name}-run-{ts_suffix}", fallback="report")

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        rc_op = client.create_report_config(
            request=migrationcenter_v1.CreateReportConfigRequest(
                parent=parent,
                report_config_id=rc_id,
                report_config=migrationcenter_v1.ReportConfig(
                    display_name=report_name,
                    description=f"TCO report across groups={target_groups}, prefs={target_prefs}",
                    group_preferenceset_assignments=assignments,
                ),
            )
        )
        rc = rc_op.result() if hasattr(rc_op, "result") else rc_op

        rep_op = client.create_report(
            request=migrationcenter_v1.CreateReportRequest(
                parent=rc.name,
                report_id=rep_id,
                report=migrationcenter_v1.Report(
                    display_name=report_name,
                    type_=migrationcenter_v1.Report.Type.TOTAL_COST_OF_OWNERSHIP,
                ),
            )
        )
        rep = rep_op.result() if hasattr(rep_op, "result") else rep_op

        # Poll get_report until SUCCEEDED or FAILED (up to 300s)
        start = time.time()
        full_rep = None
        while time.time() - start < 300:
            full_rep = client.get_report(
                request=migrationcenter_v1.GetReportRequest(
                    name=rep.name,
                    view=migrationcenter_v1.ReportView.REPORT_VIEW_FULL,
                )
            )
            state_name = full_rep.state.name
            if state_name == "SUCCEEDED":
                break
            if state_name == "FAILED":
                return f"Error: Migration Center TCO Report `{rep.name}` FAILED."
            time.sleep(5)

        if not full_rep or full_rep.state.name != "SUCCEEDED":
            return f"Timeout: Migration Center TCO Report `{rep.name}` did not complete within 300s."
    except Exception as e:
        return f"Error generating Migration Center TCO report in {parent}: {e}"

    # Extract ReportSummary findings
    rows: list[dict[str, Any]] = []
    summary = getattr(full_rep, "summary", None)
    if summary and getattr(summary, "group_findings", None):
        for gf in summary.group_findings:
            g_disp = getattr(gf, "display_name", "") or "group"
            stats = getattr(gf, "asset_aggregate_stats", None)
            vm_count = int(getattr(stats, "total_assets", 0) or 0) if stats else 0
            for psf in getattr(gf, "preference_set_findings", None) or []:
                p_disp = getattr(psf, "display_name", "") or "preference_set"
                compute_m = _money_to_float(getattr(psf, "monthly_cost_compute", None))
                lic_m = _money_to_float(getattr(psf, "monthly_cost_os_license", None))
                stor_m = _money_to_float(getattr(psf, "monthly_cost_storage", None))
                net_m = _money_to_float(getattr(psf, "monthly_cost_network_egress", None))
                other_m = _money_to_float(getattr(psf, "monthly_cost_other", None))
                tot_m = _money_to_float(getattr(psf, "monthly_cost_total", None))
                rows.append(
                    {
                        "Group": g_disp,
                        "Assets": vm_count,
                        "PreferenceSet": p_disp,
                        "MonthlyComputeUSD": compute_m,
                        "MonthlyOSLicenseUSD": lic_m,
                        "MonthlyStorageUSD": stor_m,
                        "MonthlyNetworkUSD": net_m,
                        "MonthlyOtherUSD": other_m,
                        "MonthlyTotalUSD": tot_m,
                        "AnnualTotalUSD": round(tot_m * 12.0, 2),
                    }
                )

    md_lines = [
        f"# Migration Center TCO Report: {report_name}",
        "",
        f"- **Project**: `{project_id}` (`{location}`)",
        f"- **ReportConfig**: `{rc.name.split('/')[-1]}`",
        f"- **Report**: `{full_rep.name.split('/')[-1]}` (`SUCCEEDED`)",
        "",
        "| Group | Assets | Preference Set | Monthly Compute | Monthly OS License | Monthly Storage | Monthly Total | Annual Total (12m) |",
        "| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        md_lines.append(
            f"| {r['Group']} | {r['Assets']:,} | `{r['PreferenceSet']}` | "
            f"${r['MonthlyComputeUSD']:,.2f} | ${r['MonthlyOSLicenseUSD']:,.2f} | "
            f"${r['MonthlyStorageUSD']:,.2f} | **${r['MonthlyTotalUSD']:,.2f}** | **${r['AnnualTotalUSD']:,.2f}** |"
        )
    md_text = "\n".join(md_lines)

    csv_buf = io.StringIO()
    pd.DataFrame(rows).to_csv(csv_buf, index=False)
    csv_text = csv_buf.getvalue()

    # Resolve export prefix
    gcs_prefix = ""
    if export_prefix and str(export_prefix).strip():
        gcs_prefix = re.sub(
            r"[^a-zA-Z0-9_/-]", "_", str(export_prefix).strip().strip("/")
        ).replace("..", "_")
    elif tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            gcs_prefix = str(tool_context.state.get("last_export_prefix") or "")
        except Exception:
            gcs_prefix = ""
    if not gcs_prefix:
        gcs_prefix = f"exports/tco-report-{time.strftime('%Y%m%d-%H%M%S')}"

    md_filename = f"{_slugify_id(report_name, 'tco')}.md"
    csv_filename = f"{_slugify_id(report_name, 'tco')}.csv"

    try:
        if tool_context:
            await tool_context.save_artifact(md_filename, types.Part(text=md_text))
            await tool_context.save_artifact(csv_filename, types.Part(text=csv_text))
        md_uri = write_gcs_bytes(
            f"{gcs_prefix}/{md_filename}",
            md_text.encode("utf-8"),
            content_type="text/markdown",
        )
        csv_uri = write_gcs_bytes(
            f"{gcs_prefix}/{csv_filename}",
            csv_text.encode("utf-8"),
            content_type="text/csv",
        )
    except Exception as e:
        return f"Report `{full_rep.name}` succeeded, but GCS upload failed: {e}\n\n{md_text}"

    drive_note = ""
    if is_auto_drive_upload_enabled(upload_to_drive):
        ok_md, link_md = try_upload_to_google_drive(
            md_text.encode("utf-8"),
            md_filename,
            mime_type="text/markdown",
            tool_context=tool_context,
        )
        ok_csv, link_csv = try_upload_to_google_drive(
            csv_text.encode("utf-8"),
            csv_filename,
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
    return (
        f"### Migration Center TCO Report Generated & Exported\n"
        f"- **GCS Folder**: `gs://{bucket_name}/{gcs_prefix}/`\n"
        f"- **Markdown Summary**: `{md_uri}`\n"
        f"- **CSV Breakdown**: `{csv_uri}`\n"
        f"{drive_note}\n"
        f"{md_text}"
    )
