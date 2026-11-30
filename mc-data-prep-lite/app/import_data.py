import json
import os
import tempfile
import time
from typing import Any

import requests
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1
from google.genai import types

from .app_utils.project_utils import get_project_id

_BATCH_DELETE_CHUNK_SIZE = 500


def _timestamp_to_iso(ts: Any) -> str:
    if not ts:
        return ""
    try:
        if hasattr(ts, "isoformat"):
            iso_val = ts.isoformat()
            if isinstance(iso_val, str):
                return iso_val
        if hasattr(ts, "seconds") and isinstance(ts.seconds, (int, float)) and ts.seconds:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts.seconds)))
    except Exception:
        pass
    return str(ts) if isinstance(ts, (str, int, float)) else ""


def _snapshot_asset(asset: Any) -> dict[str, Any]:
    """Serializes a Migration Center Asset into a compact dict for import-job diffing."""
    asset_name = getattr(asset, "name", "") or ""
    asset_id = asset_name.split("/")[-1]
    md = getattr(asset, "machine_details", None)
    vm_details = getattr(asset, "virtual_machine_details", None)

    machine_name = asset_id
    cores = 0
    memory_mb = 0
    total_cap_bytes = 0
    total_free_bytes = 0
    disk_count = 0
    os_name = "Unknown"
    os_family = "Unknown"
    power_state = "UNKNOWN"
    hosting_location = ""
    machine_type_label = ""

    if md:
        if getattr(md, "machine_name", None):
            machine_name = str(md.machine_name).strip()
        cores = int(getattr(md, "core_count", 0) or 0)
        memory_mb = int(getattr(md, "memory_mb", 0) or 0)

        disks_obj = getattr(md, "disks", None)
        if disks_obj:
            total_cap_bytes = int(getattr(disks_obj, "total_capacity_bytes", 0) or 0)
            total_free_bytes = int(getattr(disks_obj, "total_free_bytes", 0) or 0)
            disk_list = getattr(disks_obj, "disks", None)
            entries = getattr(disk_list, "entries", None) if disk_list else None
            if entries is not None:
                disk_count = len(entries)

        guest_os = getattr(md, "guest_os", None)
        if guest_os:
            os_name = str(getattr(guest_os, "os_name", "") or "Unknown").strip()
            fam = getattr(guest_os, "family", None)
            fam_raw = fam.name if hasattr(fam, "name") else str(fam or "UNKNOWN")
            fam_clean = fam_raw.replace("OS_FAMILY_", "").upper()
            if "WIN" in fam_clean or "windows" in os_name.lower():
                os_family = "Windows"
            elif "LINUX" in fam_clean or any(
                k in os_name.lower()
                for k in ("linux", "ubuntu", "rhel", "red hat", "centos", "debian", "suse")
            ):
                os_family = "Linux"
            else:
                os_family = fam_clean.title() if fam_clean else "Other"

        p_state = getattr(md, "power_state", None)
        p_raw = p_state.name if hasattr(p_state, "name") else str(p_state or "UNKNOWN")
        power_state = p_raw.replace("POWER_STATE_", "").upper()

        platform = getattr(md, "platform", None)
        if platform:
            gen_det = getattr(platform, "generic_details", None)
            if gen_det and getattr(gen_det, "location", None):
                hosting_location = str(gen_det.location).strip()
            for det_attr in ("aws_ec2_details", "azure_vm_details"):
                det = getattr(platform, det_attr, None)
                if det and getattr(det, "machine_type_label", None):
                    machine_type_label = str(det.machine_type_label).strip()
                    break
    elif vm_details:
        if getattr(vm_details, "vm_name", None):
            machine_name = str(vm_details.vm_name).strip()
        cores = int(getattr(vm_details, "core_count", 0) or 0)
        memory_mb = int(getattr(vm_details, "memory_mb", 0) or 0)
        os_name = str(getattr(vm_details, "guest_os", "") or "Unknown").strip()
        os_family = "Windows" if "windows" in os_name.lower() else "Linux"

    used_bytes = (
        max(0, total_cap_bytes - total_free_bytes) if total_free_bytes > 0 else 0
    )
    if total_cap_bytes > 0 and total_free_bytes == 0 and disk_count > 0:
        # Check disk entries in case free_bytes was populated per disk or disk is 100% full
        disks_obj = getattr(md, "disks", None) if md else None
        disk_list = getattr(disks_obj, "disks", None) if disks_obj else None
        entries = getattr(disk_list, "entries", []) if disk_list else []
        if entries:
            entry_used = 0
            for d in entries:
                c_b = int(getattr(d, "capacity_bytes", 0) or 0)
                f_b = int(getattr(d, "free_bytes", 0) or 0)
                entry_used += max(0, c_b - f_b) if f_b > 0 else 0
            used_bytes = entry_used

    sources = [str(s).split("/")[-1] for s in (getattr(asset, "sources", None) or [])]
    groups = [
        str(g).split("/")[-1] for g in (getattr(asset, "assigned_groups", None) or [])
    ]
    labels = dict(asset.labels) if getattr(asset, "labels", None) else {}

    return {
        "asset_name": asset_name,
        "machine_id": asset_id,
        "machine_name": machine_name,
        "cores": cores,
        "memory_gib": round(memory_mb / 1024.0, 2),
        "total_disk_allocated_gib": round(total_cap_bytes / (1024.0**3), 2),
        "total_disk_used_gib": round(used_bytes / (1024.0**3), 2),
        "disk_count": disk_count,
        "os_name": os_name,
        "os_family": os_family,
        "power_state": power_state,
        "hosting_location": hosting_location,
        "machine_type_label": machine_type_label,
        "sources": sources,
        "source_count": len(sources),
        "groups": groups,
        "labels": labels,
    }


def _snapshot_import_job(client: Any, job: Any) -> dict[str, Any]:
    """Serializes a Migration Center ImportJob and its data file metadata."""
    job_name = getattr(job, "name", "") or ""
    state_obj = getattr(job, "state", None)
    state_str = (
        state_obj.name if hasattr(state_obj, "name") else str(state_obj or "UNKNOWN")
    )
    exec_report = getattr(job, "execution_report", None)
    frames_reported = (
        int(getattr(exec_report, "frames_reported", 0) or 0) if exec_report else 0
    )
    total_rows = (
        int(getattr(exec_report, "total_rows_count", 0) or 0) if exec_report else 0
    )

    data_files: list[dict[str, str]] = []
    try:
        for df in client.list_import_data_files(parent=job_name):
            fmt_obj = getattr(df, "format_", None)
            fmt_str = (
                fmt_obj.name if hasattr(fmt_obj, "name") else str(fmt_obj or "")
            )
            data_files.append(
                {
                    "id": str(getattr(df, "name", "")).split("/")[-1],
                    "display_name": str(getattr(df, "display_name", "") or ""),
                    "format": fmt_str,
                }
            )
    except Exception:
        pass

    return {
        "name": job_name,
        "job_id": job_name.split("/")[-1],
        "display_name": str(getattr(job, "display_name", "") or ""),
        "state": state_str,
        "asset_source": str(getattr(job, "asset_source", "") or ""),
        "asset_source_id": str(getattr(job, "asset_source", "") or "").split("/")[-1],
        "create_time": _timestamp_to_iso(getattr(job, "create_time", None)),
        "complete_time": _timestamp_to_iso(getattr(job, "complete_time", None)),
        "frames_reported": frames_reported,
        "total_rows_count": total_rows,
        "data_files": data_files,
    }


def _capture_environment_snapshot(
    client: Any,
    parent: str,
    exclude_job_name: str | None = None,
    exclude_source_name: str | None = None,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    """Captures all existing assets, import jobs, and sources prior to replacement/execution.

    Returns:
        Tuple of (snapshot_dict, asset_full_names, old_job_full_names, old_source_full_names).
    """
    raw_assets = list(
        client.list_assets(
            request=migrationcenter_v1.ListAssetsRequest(
                parent=parent,
                page_size=1000,
                view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
            )
        )
    )
    asset_snapshots = [_snapshot_asset(a) for a in raw_assets]
    asset_names = [a["asset_name"] for a in asset_snapshots if a["asset_name"]]

    old_jobs_meta: list[dict[str, Any]] = []
    old_job_names: list[str] = []
    try:
        for j in client.list_import_jobs(parent=parent):
            if exclude_job_name and j.name == exclude_job_name:
                continue
            old_jobs_meta.append(_snapshot_import_job(client, j))
            old_job_names.append(j.name)
    except Exception:
        pass

    old_sources_meta: list[dict[str, str]] = []
    old_source_names: list[str] = []
    try:
        for s in client.list_sources(parent=parent):
            if exclude_source_name and s.name == exclude_source_name:
                continue
            s_state = getattr(s, "state", None)
            old_sources_meta.append(
                {
                    "name": s.name,
                    "source_id": s.name.split("/")[-1],
                    "display_name": str(getattr(s, "display_name", "") or ""),
                    "state": s_state.name
                    if hasattr(s_state, "name")
                    else str(s_state or ""),
                    "create_time": _timestamp_to_iso(getattr(s, "create_time", None)),
                }
            )
            old_source_names.append(s.name)
    except Exception:
        pass

    snapshot = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "parent": parent,
        "asset_count": len(asset_snapshots),
        "assets": asset_snapshots,
        "import_jobs": old_jobs_meta,
        "sources": old_sources_meta,
    }
    return snapshot, asset_names, old_job_names, old_source_names


async def import_data_to_migration_center(
    tool_context: ToolContext,
    replace_existing: bool = False,
    delete_previous_jobs: bool = True,
) -> str:
    """Imports staged CSV files (vmInfo.csv, diskInfo.csv, tagInfo.csv) or rvtools.xlsx from session artifacts into Migration Center.

    Safety guarantee when `replace_existing=True`:
    The new import job is created, uploaded, and **fully validated** by Migration Center
    FIRST. Only after validation succeeds (`IMPORT_JOB_STATE_READY`) does the tool snapshot
    the existing inventory (for import-job diffing), remove the previously imported assets
    (and optionally previous import jobs/sources to eliminate redundancy), and then run the
    validated import job. If validation fails, no existing assets or import jobs are deleted.

    Args:
        tool_context: The ADK tool context.
        replace_existing: If True, replaces previously imported assets after the new import job
            passes Migration Center validation.
        delete_previous_jobs: When `replace_existing=True`, also deletes previous import jobs
            and sources after validation succeeds so there is no redundancy.

    Returns:
        A string indicating success or failure, including validation/replacement details.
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

    print(f"Using project: {project_id}, location: {location}")

    # Initialize Migration Center client
    try:
        client = migrationcenter_v1.MigrationCenterClient()
    except Exception as e:
        return f"Error initializing Migration Center client: {e}"

    job_id = f"agent-upload-{int(time.time())}"
    parent = f"projects/{project_id}/locations/{location}"

    print(f"Creating asset source in {parent}...")
    try:
        source_id = f"source-{int(time.time())}"
        source_op = client.create_source(
            parent=parent,
            source_id=source_id,
            source={"display_name": f"Source {time.strftime('%Y%m%d-%H%M%S')}"},
        )
        source = source_op.result()
        print(f"Asset source created: {source.name}")
    except Exception as e:
        return f"Error: Failed to create asset source in project '{project_id}' at '{location}': {e}."

    import_job = {
        "display_name": f"agent-upload-{time.strftime('%Y%m%d-%H%M%S')}",
        "asset_source": source.name,
    }
    request = migrationcenter_v1.CreateImportJobRequest(
        parent=parent,
        import_job_id=job_id,
        import_job=import_job,
    )

    print(f"Creating import job {job_id}...")
    try:
        operation = client.create_import_job(request=request)
        response = operation.result()
        job_name = response.name
        print(f"Import job created: {job_name}")
    except Exception as e:
        return f"Error: Failed to create import job: {e}"

    has_xlsx = False
    try:
        xlsx_part = await tool_context.load_artifact("rvtools.xlsx")
        if xlsx_part:
            has_xlsx = True
    except Exception:
        pass

    if has_xlsx:
        files = ["rvtools.xlsx"]
    else:
        files = ["vmInfo.csv", "diskInfo.csv", "tagInfo.csv"]

    uploaded_files = []
    failed_files = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        for file_name in files:
            local_path = os.path.join(tmp_dir, file_name)

            print(f"Loading {file_name} from session artifacts...")
            try:
                part = await tool_context.load_artifact(file_name)
                if not part:
                    raise ValueError("Artifact not found in session.")

                content_bytes = None
                if part.inline_data:
                    content_bytes = part.inline_data.data
                elif part.text:
                    content_bytes = part.text.encode("utf-8")

                if not content_bytes:
                    raise ValueError("Artifact is empty.")

                with open(local_path, "wb") as f:
                    f.write(content_bytes)
            except Exception as e:
                print(
                    f"File {file_name} not found or error loading from artifacts: {e}"
                )
                if file_name == "vmInfo.csv" or file_name == "rvtools.xlsx":
                    failed_files.append(file_name)
                continue

            if file_name == "rvtools.xlsx":
                import_data_file = {
                    "format": "IMPORT_JOB_FORMAT_RVTOOLS_XLSX",
                    "display_name": file_name,
                }
                import_data_file_id = "rvtools-xlsx"
            else:
                import_data_file = {
                    "format": "IMPORT_JOB_FORMAT_STRATOZONE_CSV",
                    "display_name": file_name,
                }
                import_data_file_id = file_name.split(".")[0].lower()

            req = migrationcenter_v1.CreateImportDataFileRequest(
                parent=job_name,
                import_data_file_id=import_data_file_id,
                import_data_file=import_data_file,
            )

            print(f"Creating import data file resource for {file_name}...")
            try:
                op = client.create_import_data_file(request=req)
                resp = op.result()
                upload_uri = resp.upload_file_info.signed_uri

                headers = dict(resp.upload_file_info.headers)
                if not headers:
                    headers = {"Content-Type": "application/octet-stream"}

                print(f"Uploading file {file_name} to signed URL...")
                with open(local_path, "rb") as f:
                    put_resp = requests.put(
                        upload_uri,
                        data=f,
                        headers=headers,
                    )
                    if put_resp.status_code == 200:
                        print(f"Successfully uploaded {file_name}")
                        uploaded_files.append(file_name)
                    else:
                        print(f"Failed to upload {file_name}: {put_resp.status_code}")
                        failed_files.append(file_name)
            except Exception as e:
                print(f"Failed to process {file_name}: {e}")
                failed_files.append(file_name)

    if failed_files:
        return f"Error: Import aborted due to missing or failed file uploads: {failed_files}. Uploaded: {uploaded_files}. Ensure you have run data transformation first."

    def wait_for_job_state(
        target_job_name, target_states, transitioning_states, timeout_sec=600
    ):
        start_time = time.time()
        while True:
            if time.time() - start_time > timeout_sec:
                return (
                    None,
                    f"Timeout: Job {target_job_name} timed out after {timeout_sec}s while waiting for states {target_states}.",
                )

            try:
                job = client.get_import_job(name=target_job_name)
                state = int(job.state)
                if state in target_states:
                    return job, None
                if state not in transitioning_states:
                    return job, None

                print(f"Job state is {job.state} ({state}). Waiting...")
                time.sleep(10)
            except Exception as e:
                return None, f"Error polling job state: {e}"

    # Step 1: ALWAYS validate the new import job BEFORE touching any previous assets/jobs
    print(f"Validating import job {job_name}...")
    try:
        client.validate_import_job(name=job_name)
        print("Waiting for validation to complete...")
        job, error = wait_for_job_state(job_name, [7, 6, 3, 4], [5, 1, 2])
        if error:
            return error

        print(f"Job state after validation: {job.state}")

        if int(job.state) in [4, 6]:
            report = job.validation_report
            error_msgs = []
            if report:
                if report.file_validations:
                    for fv in report.file_validations:
                        for err in fv.file_errors:
                            error_msgs.append(
                                f"File {fv.file_name}: {err.error_details}"
                            )
                        for row_err in fv.row_errors:
                            for err in row_err.errors:
                                error_msgs.append(
                                    f"File {fv.file_name} Row {row_err.row_number}: {err.error_details}"
                                )
                if hasattr(report, "job_errors") and report.job_errors:
                    for err in report.job_errors:
                        error_msgs.append(f"Job: {err.error_details}")
            return (
                f"Error: Validation failed with state {job.state}. "
                f"No previous assets or import jobs were deleted. "
                f"Errors: {'; '.join(error_msgs[:10])}{'...' if len(error_msgs) > 10 else ''}"
            )

        if int(job.state) not in [7, 3]:
            return (
                f"Error: Validation failed or job stuck. State: {job.state}. "
                f"No previous assets or import jobs were deleted. "
                f"Please ensure the generated CSV files are valid Migration Center exports."
            )
    except Exception as e:
        return f"Error: Validation failed (no previous assets or import jobs were deleted): {e}"

    # Step 2: Capture pre-import snapshot (assets + previous import jobs + sources) for diffing
    pre_snapshot: dict[str, Any] = {}
    old_asset_names: list[str] = []
    old_job_names: list[str] = []
    old_source_names: list[str] = []
    try:
        (
            pre_snapshot,
            old_asset_names,
            old_job_names,
            old_source_names,
        ) = _capture_environment_snapshot(
            client,
            parent=parent,
            exclude_job_name=job_name,
            exclude_source_name=source.name,
        )
        await tool_context.save_artifact(
            "pre_import_snapshot.json",
            types.Part(text=json.dumps(pre_snapshot)),
        )
    except Exception as snap_err:
        print(f"Warning: Could not capture pre-import snapshot: {snap_err}")

    # Step 3: If replace_existing=True, remove previously imported assets & jobs AFTER validation succeeded
    deleted_assets_count = 0
    deleted_jobs_count = 0
    deleted_sources_count = 0
    cleanup_warnings: list[str] = []

    if replace_existing:
        if old_asset_names:
            print(
                f"Validation passed! Removing {len(old_asset_names)} previously imported assets before running new import job..."
            )
            for idx in range(0, len(old_asset_names), _BATCH_DELETE_CHUNK_SIZE):
                chunk = old_asset_names[idx : idx + _BATCH_DELETE_CHUNK_SIZE]
                try:
                    client.batch_delete_assets(
                        request=migrationcenter_v1.BatchDeleteAssetsRequest(
                            parent=parent,
                            names=chunk,
                            allow_missing=True,
                        )
                    )
                    deleted_assets_count += len(chunk)
                except Exception as del_err:
                    cleanup_warnings.append(
                        f"Batch asset delete error (chunk {idx}): {del_err}"
                    )

        if delete_previous_jobs:
            for old_job_name in old_job_names:
                try:
                    op = client.delete_import_job(
                        request=migrationcenter_v1.DeleteImportJobRequest(
                            name=old_job_name,
                            force=True,
                        )
                    )
                    if hasattr(op, "result"):
                        op.result()
                    deleted_jobs_count += 1
                except Exception as job_err:
                    cleanup_warnings.append(
                        f"Could not delete previous import job {old_job_name.split('/')[-1]}: {job_err}"
                    )

            for old_source_name in old_source_names:
                try:
                    op = client.delete_source(
                        request=migrationcenter_v1.DeleteSourceRequest(
                            name=old_source_name,
                        )
                    )
                    if hasattr(op, "result"):
                        op.result()
                    deleted_sources_count += 1
                except Exception as src_err:
                    cleanup_warnings.append(
                        f"Could not delete previous source {old_source_name.split('/')[-1]}: {src_err}"
                    )

    # Step 4: Run the validated import job
    print(f"Running import job {job_name}...")
    try:
        client.run_import_job(name=job_name)
        print("Waiting for import job to complete...")
        job, error = wait_for_job_state(job_name, [3, 4], [1, 2, 5, 7])
        if error:
            return error

        print(f"Job state after run: {job.state}")
        if int(job.state) != 3:
            report = job.execution_report
            error_msgs = []
            if report and report.execution_errors:
                for err in report.execution_errors:
                    error_msgs.append(f"{err.error_details}")
            return f"Error: Run failed. State: {job.state}. Errors: {'; '.join(error_msgs[:10])}"
    except Exception as e:
        return f"Error: Run failed: {e}"

    # Step 5: Save new import job metadata artifact for downstream diff reporting
    try:
        new_job_meta = _snapshot_import_job(client, job)
        if not new_job_meta["data_files"]:
            new_job_meta["data_files"] = [
                {"id": f.split(".")[0].lower(), "display_name": f, "format": ""}
                for f in uploaded_files
            ]
        run_metadata = {
            "project_id": project_id,
            "location": location,
            "replace_existing": replace_existing,
            "delete_previous_jobs": delete_previous_jobs if replace_existing else False,
            "deleted_assets_count": deleted_assets_count,
            "deleted_jobs_count": deleted_jobs_count,
            "deleted_sources_count": deleted_sources_count,
            "cleanup_warnings": cleanup_warnings,
            "new_job": new_job_meta,
            "uploaded_files": uploaded_files,
        }
        await tool_context.save_artifact(
            "last_import_job_metadata.json",
            types.Part(text=json.dumps(run_metadata)),
        )
    except Exception as meta_err:
        print(f"Warning: Could not save import job metadata artifact: {meta_err}")

    summary = (
        f"Success: Data validated and imported in job {job_name}. "
        f"Uploaded files: {uploaded_files}."
    )
    if replace_existing:
        summary += (
            f" Replaced previous inventory after validation passed "
            f"(deleted {deleted_assets_count:,} old assets, "
            f"{deleted_jobs_count} old import job(s), and "
            f"{deleted_sources_count} old source(s))."
        )
        if cleanup_warnings:
            summary += f" Cleanup notes: {'; '.join(cleanup_warnings[:5])}."
    summary += " Assets are now available in Migration Center."
    return summary
