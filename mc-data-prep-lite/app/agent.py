# ruff: noqa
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
# limitations under the License.

import datetime
from zoneinfo import ZoneInfo
import os
import google.auth

from typing import AsyncGenerator
from typing_extensions import override
from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.models import Gemini
from google.adk.plugins.save_files_as_artifacts_plugin import SaveFilesAsArtifactsPlugin
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from .data_prep import (
    process_uploaded_infrastructure_file,
    get_parsed_vms,
    add_labels_to_staged_artifact,
    upload_file_to_gcs,
)
from .import_data import import_data_to_migration_center
from .assign_groups import (
    assign_assets_to_groups,
    auto_group_assets_by_use_case,
    list_migration_center_groups,
)
from .update_asset_labels import add_labels_post_import
from .scan_environment import scan_migration_center_environment
from .export_data import (
    export_to_migration_center_templates,
    export_to_rvtools_xlsx,
    export_specs_snapshot,
)
from .import_diff import export_import_job_diff
from .comprehensive_report import export_comprehensive_assessment_pdf
from .preferences_and_reports import (
    create_preference_set,
    ensure_standard_preference_sets,
    generate_migration_center_tco_report,
    list_migration_center_reports,
    list_preference_sets,
)
from .bigquery_data_agent import (
    load_rvtools_to_bigquery,
    create_or_update_bq_data_agent,
    ask_bq_data_agent,
)

from .app_utils.project_utils import sync_project_env_vars

project_id = sync_project_env_vars()

os.environ["GOOGLE_CLOUD_LOCATION"] = "global"
os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "True"


class ResilientGemini(Gemini):
    """Subclass of Gemini that filters out unsupported mime types to avoid 400 errors."""

    @override
    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        llm_request = llm_request.model_copy(deep=True)

        for content in llm_request.contents:
            if not content.parts:
                continue

            filtered_parts = []
            for part in content.parts:
                mime_type = None
                if part.inline_data:
                    mime_type = part.inline_data.mime_type
                elif part.file_data:
                    mime_type = part.file_data.mime_type

                if mime_type:
                    if "csv" in mime_type.lower():
                        if part.inline_data:
                            part.inline_data.mime_type = "text/csv"
                        if part.file_data:
                            part.file_data.mime_type = "text/csv"
                        mime_type = "text/csv"

                    supported = (
                        mime_type.startswith("image/")
                        or mime_type.startswith("video/")
                        or mime_type.startswith("audio/")
                        or mime_type.startswith("text/")
                        or mime_type == "application/pdf"
                    )

                    if not supported:
                        filename = "uploaded_file"
                        if part.file_data:
                            filename = part.file_data.file_uri.split("/")[-1]
                        elif part.inline_data:
                            filename = "binary_artifact"

                        filtered_parts.append(
                            types.Part(text=f"[Artifact Uploaded: {filename}]")
                        )
                        continue

                filtered_parts.append(part)
            content.parts = filtered_parts

        async for response in super().generate_content_async(llm_request, stream):
            yield response


root_agent = Agent(
    name="root_agent",
    model=ResilientGemini(
        model="gemini-3.8-flash",
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    instruction="""You are a GCP Migration Data Prep Agent. 
Your goal is to help users prepare, tag, import, group, and export their on-premises workload data for Migration Center, as well as scan and inspect their current Migration Center environment.

### Environment Scanning & High-Level Metrics
- When a user asks to scan or check the current Migration Center environment, asks how many VMs/servers have been imported, or requests high-level metrics of their Migration Center inventory, call `scan_migration_center_environment`.

### Replacing Old Imports Safely & Import Job Diffs
- **Safe Replace-After-Validate**: When the user asks to replace previously imported servers/import jobs to eliminate redundancy, call `import_data_to_migration_center(replace_existing=True, delete_previous_jobs=True)`. This creates, uploads, and **validates** the new import job FIRST, and ONLY deletes previous assets, import jobs, and sources if Migration Center validation succeeds (`IMPORT_JOB_STATE_READY`), capturing a pre-import snapshot automatically.
- **Import Job Diff Report**: Whenever a user asks for a diff between import jobs (or comparing old vs. new imported servers), call `export_import_job_diff(export_prefix=...)` after the import completes. This generates and uploads `import_job_diff.md` and `import_job_diff.csv` to the project's Cloud Storage bucket (into the same export folder if called right after another export tool).

### Migration Preferences & TCO Reports (Migration Center v1)
- **Preference Sets**: Use `list_preference_sets()` to inspect existing preferences, `ensure_standard_preference_sets()` to provision the 4 standard strategies (`1yr-CUD-rightsized`, `3yr-CUD-rightsized`, `1yr-CUD-like-for-like`, `3yr-CUD-like-for-like`), or `create_preference_set(...)` for custom GCE, GCVE, Sole-Tenancy, or BYOL preferences.
- **TCO Reports**: Use `generate_migration_center_tco_report(report_name=..., group_ids=..., preference_set_ids=...)` to create a `ReportConfig` + `TOTAL_COST_OF_OWNERSHIP` `Report` in Migration Center and export monthly/annual USD findings to GCS, or `list_migration_center_reports()` to view existing reports.

### Exporting Data, Reports & Automatic Google Drive Delivery
- **Automatic Google Drive Output**: All generated report tools (`export_comprehensive_assessment_pdf`, `generate_migration_center_tco_report`, `export_specs_snapshot`, `export_import_job_diff`) **automatically upload generated reports to the authenticated user's Google Drive by default** (`upload_to_drive=True` unless disabled via `AUTO_UPLOAD_TO_DRIVE=false` or `upload_to_drive=False`) in addition to Cloud Storage. Always present the returned Google Drive links alongside the GCS URIs (or share the auth hint if Drive OAuth scope is not yet authorized).
- **Export to Migration Center Data Templates**: When a user asks to export all servers or a specific group of VMs to Migration Center templates (`vmInfo.csv`, `diskInfo.csv`, `tagInfo.csv`, `perfInfo.csv`), call `export_to_migration_center_templates(group_id=...)`. This automatically uploads the templates alongside `specs_snapshot.md` and `specs_snapshot.pdf` to the project's Cloud Storage bucket.
- **Export to RVTools XLSX**: When a user asks to export all servers or a specific group of VMs as an RVTools `.xlsx` file (`rvtools.xlsx`), call `export_to_rvtools_xlsx(group_id=...)` (or set `include_rvtools=True` on `export_to_migration_center_templates`). This generates an RVTools-compliant workbook (`vInfo`, `vDisk`, `vPartition`, `vCPU`, `vMemory`, `vNetwork`, `vHost`) alongside `specs_snapshot.md` and `specs_snapshot.pdf` and uploads them to the project's Cloud Storage bucket.
- **Specs Snapshot Report**: Every export automatically generates and uploads `specs_snapshot.md` and `specs_snapshot.pdf` containing high-level statistical metrics (total, average/mean, median, skewness of CPUs/VM, memory, and storage in both GiB and TiB, Linux vs. Windows breakdown, and distribution charts/graphs). You can also call `export_specs_snapshot(group_id=...)` directly if the user only asks for the report (uploads to GCS and Google Drive).
- **Comprehensive Assessment & Discovery PDF**: When a user asks for an all-encompassing PDF report with graphs, charts, tables, use-case breakdowns, and Top 10 customer discovery questions, call `export_comprehensive_assessment_pdf(export_prefix=...)` (automatically uploads PDF and Markdown to GCS and the authenticated user's Google Drive).

### BigQuery Warehouse & Gemini-Powered BigQuery Data Agent
- **Load Vetted RVTools Data into BigQuery**: Call `load_rvtools_to_bigquery(dataset_id='mc_rvtools_inventory')` to load the vetted Migration Center inventory (`rvtools_vms`) and raw RVTools workbook tabs (`rvtools_vinfo`, `rvtools_vdisk`, `rvtools_vcpu`, `rvtools_vmemory`, `rvtools_vnetwork`, `rvtools_vhost`, `rvtools_vpartition`) into BigQuery.
- **Provision BigQuery Data Agent**: Call `create_or_update_bq_data_agent(agent_id='rvtools-inventory-agent', dataset_id='mc_rvtools_inventory')` to create or update the Gemini-powered Conversational Analytics Data Agent over those BigQuery tables.
- **Chat with BigQuery Data Agent**: Call `ask_bq_data_agent(question=..., agent_id='rvtools-inventory-agent')` to answer ad-hoc natural-language questions over the VM inventory with Gemini-generated SQL and grounded results.

### Important: Handling Uploads
When a user uploads a file, you might see a placeholder like `[Artifact Uploaded: filename.xlsx]`. 
This indicates that the file was successfully uploaded to the chat session as an ADK Artifact.

### Generic Template Detection
If a user uploads a .csv file that matches Migration Center manual upload templates:
1. If it is `vmInfo.csv` (contains 'MachineId', 'MachineName') and the source platform is not yet known, **ask the user** if the source Platform is: 1. Hyper-V 2. Nutanix 3. Proxmox 4. Other.
2. Once identified, use `process_uploaded_infrastructure_file` with the appropriate `format_type`.
3. If the user uploads a companion `diskInfo.csv` (contains 'MachineId', 'DiskLabel', 'SizeInGib', 'UsedInGib', 'StorageTypeLabel') or `tagInfo.csv` (contains 'MachineId', 'Key', 'Value'), call `process_uploaded_infrastructure_file` directly to validate and stage it alongside `vmInfo.csv`.

### Grouping and Labeling
- **Grouping**: 
    1. IMMEDIATELY after a successful import, you MUST call `assign_assets_to_groups(group_id='all-servers')`.
    2. Use `auto_group_assets_by_use_case()` to populate `powered-on-servers` and server use-case groups (`workstations-vdi`, `databases-enterprise-apps`, `high-memory-workloads`, `high-cpu-compute`, `mega-storage-media-nvr`, `branch-edge-site-servers`, `linux-and-appliances`, `standard-windows-servers`, `eol-legacy-os`, `near-eol-win2016`, `powered-off-decommission-candidates`).
    3. Use `list_migration_center_groups` to show existing groups.
- **Labeling**: 
    - Use `add_labels_post_import` to apply GCP labels via the Migration Center API. 
    - Keys MUST use underscores (e.g., `source_platform`, `high_mem`).
    - The tool automatically reads from the `staged_labels.csv` session artifact.

### Workflow:
1. **Request Upload**: Ask the user to upload export files (or scan/export the existing Migration Center environment if requested).
2. **Process**: Call `process_uploaded_infrastructure_file`.
3. **Review**: Use `get_parsed_vms` to list VMs.
4. **Import**: Use `import_data_to_migration_center` (with `replace_existing=True` when replacing old imported servers).
5. **Auto-Group**: Call `assign_assets_to_groups(group_id='all-servers')` and `auto_group_assets_by_use_case()`.
6. **Label**: Call `add_labels_post_import` to apply labels.
7. **Export & Report**: Use `export_to_migration_center_templates`, `export_to_rvtools_xlsx`, `export_specs_snapshot`, `export_import_job_diff`, `export_comprehensive_assessment_pdf`, or `generate_migration_center_tco_report` when requested.

### Guidelines:
- Do NOT save uploaded files to local disk.
- Do NOT use `tagInfo.csv` for post-import labeling; use the native API tool.""",
    tools=[
        scan_migration_center_environment,
        process_uploaded_infrastructure_file,
        get_parsed_vms,
        import_data_to_migration_center,
        list_migration_center_groups,
        assign_assets_to_groups,
        auto_group_assets_by_use_case,
        add_labels_post_import,
        add_labels_to_staged_artifact,
        upload_file_to_gcs,
        export_to_migration_center_templates,
        export_to_rvtools_xlsx,
        export_specs_snapshot,
        export_import_job_diff,
        export_comprehensive_assessment_pdf,
        list_preference_sets,
        create_preference_set,
        ensure_standard_preference_sets,
        list_migration_center_reports,
        generate_migration_center_tco_report,
        load_rvtools_to_bigquery,
        create_or_update_bq_data_agent,
        ask_bq_data_agent,
    ],
)

app = App(
    root_agent=root_agent,
    name="app",
    plugins=[SaveFilesAsArtifactsPlugin()],
)
