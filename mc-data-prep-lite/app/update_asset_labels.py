import io
import os
import re

import pandas as pd
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1
from google.protobuf import field_mask_pb2

from .app_utils.project_utils import get_project_id


async def add_labels_post_import(
    tool_context: ToolContext, labels_dict: dict[str, dict[str, str]] | None = None
) -> str:
    """Updates labels for assets in Migration Center using native APIs.

    If labels_dict is not provided, it reads from the 'staged_labels.csv' session artifact.
    """
    logs = []

    def log(msg: str):
        print(msg)
        logs.append(msg)

    # 1. Resolve Labels to Apply
    final_labels_dict = labels_dict or {}

    if not final_labels_dict:
        log("No labels_dict provided. Checking 'staged_labels.csv' artifact...")
        try:
            part = await tool_context.load_artifact("staged_labels.csv")
            if part:
                content = part.text or part.inline_data.data.decode("utf-8")
                df = pd.read_csv(io.StringIO(content))
                for _, row in df.iterrows():
                    m_id = str(row["MachineId"]).strip()
                    k = str(row["Key"]).strip()
                    v = str(row["Value"]).strip()
                    if m_id not in final_labels_dict:
                        final_labels_dict[m_id] = {}
                    final_labels_dict[m_id][k] = v
                log(
                    f"Loaded labels for {len(final_labels_dict)} assets from session artifact."
                )
        except Exception as e:
            log(f"Warning: Failed to load staged labels: {e}")

    if not final_labels_dict:
        return "Info: No labels found to apply."

    # 2. Setup MC Client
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

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        parent = f"projects/{project_id}/locations/{location}"

        log("Listing assets from Migration Center...")
        assets = client.list_assets(parent=parent)

        updated_count = 0
        skipped_count = 0
        errors = []

        def normalize_key(k: str) -> str:
            # GCP Labels: Lowercase, alphanumeric, underscores or hyphens.
            # Must start with a lowercase letter. Max 63 chars.
            clean = re.sub(r"[^a-z0-9_-]", "_", k.lower())
            if clean and not clean[0].islower():
                clean = "l_" + clean
            return clean[:63]

        normalized_labels_map = {
            m_id.lower().strip(): labels for m_id, labels in final_labels_dict.items()
        }
        pending_requests: list[migrationcenter_v1.UpdateAssetRequest] = []
        update_mask = field_mask_pb2.FieldMask(paths=["labels"])

        # 3. Process Updates per Asset
        for asset in assets:
            asset_full_name = asset.name
            asset_id = asset.name.split("/")[-1].lower().strip()

            # Get VM details if available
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

            # Find metadata for this asset (case-insensitive ID, name, or bios_uuid match)
            new_labels = (
                normalized_labels_map.get(asset_id)
                or (normalized_labels_map.get(vm_name) if vm_name else None)
                or (normalized_labels_map.get(bios_uuid) if bios_uuid else None)
            )

            if not new_labels:
                continue

            current_labels = dict(asset.labels) if asset.labels else {}
            needs_update = False

            for raw_k, raw_v in new_labels.items():
                k_norm = normalize_key(raw_k)
                v_str = str(raw_v).lower()[:63]
                v_norm = re.sub(r"[^a-z0-9_-]", "_", v_str)

                if current_labels.get(k_norm) != v_norm:
                    current_labels[k_norm] = v_norm
                    needs_update = True

            if needs_update:
                updated_asset = migrationcenter_v1.Asset()
                updated_asset.name = asset_full_name
                for k, v in current_labels.items():
                    updated_asset.labels[k] = v
                pending_requests.append(
                    migrationcenter_v1.UpdateAssetRequest(
                        asset=updated_asset, update_mask=update_mask
                    )
                )
            else:
                skipped_count += 1

        # 4. Execute Updates in Batches (up to 500 per RPC for speed & reliability)
        batch_size = 500
        if pending_requests:
            log(f"Applying labels to {len(pending_requests)} assets in batches of {batch_size}...")
            for i in range(0, len(pending_requests), batch_size):
                chunk = pending_requests[i : i + batch_size]
                try:
                    client.batch_update_assets(
                        request=migrationcenter_v1.BatchUpdateAssetsRequest(
                            parent=parent,
                            requests=chunk,
                        )
                    )
                    updated_count += len(chunk)
                except Exception as batch_ex:
                    log(
                        f"Batch update failed ({batch_ex}); falling back to individual updates for chunk {i}..."
                    )
                    for req_item in chunk:
                        try:
                            client.update_asset(request=req_item)
                            updated_count += 1
                        except Exception as ex:
                            errors.append(
                                f"Failed {req_item.asset.name.split('/')[-1]}: {ex}"
                            )

        summary = (
            f"Labeling Complete. Updated: {updated_count}, Skipped: {skipped_count}."
        )
        if errors:
            summary += f" Errors: {len(errors)}"
        return summary + "\nLogs:\n" + "\n".join(logs)

    except Exception as e:
        return f"Error: Failed post-import labeling: {e}"
