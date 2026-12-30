import datetime
import io
import json
import os
import re
from typing import Any

import google.auth
import google.auth.transport.requests
import pandas as pd
import requests
from google.adk.tools import ToolContext
from google.cloud import bigquery, migrationcenter_v1

from .app_utils.project_utils import get_project_id
from .assign_groups import classify_asset_use_cases
from .export_data import _asset_to_vm_record

_GDA_BASE_URL = "https://geminidataanalytics.googleapis.com/v1beta"
_DEFAULT_DATASET_ID = "mc_rvtools_inventory"
_DEFAULT_AGENT_ID = "rvtools-inventory-agent"
_DEFAULT_BQ_LABELS = {"datacloud": "antigravity", "source": "mc-optimizer"}


def _sanitize_bq_col(name: str) -> str:
    """Converts an RVTools header into a valid BigQuery column identifier."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", str(name).strip().lower()).strip("_")
    if not cleaned:
        cleaned = "col"
    if cleaned[0].isdigit():
        cleaned = f"col_{cleaned}"
    return cleaned[:300]


def _get_adc_headers(project_id: str) -> dict[str, str]:
    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(google.auth.transport.requests.Request())
    return {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json",
        "X-Goog-User-Project": project_id,
    }


def _ensure_dataset(
    bq_client: bigquery.Client,
    project_id: str,
    dataset_id: str,
    location: str = "US",
) -> bigquery.Dataset:
    dataset_ref = f"{project_id}.{dataset_id}"
    dataset = bigquery.Dataset(dataset_ref)
    dataset.location = location
    dataset.description = (
        "Vetted RVTools and Migration Center VM inventory tables loaded by mc-optimizer."
    )
    dataset.labels = dict(_DEFAULT_BQ_LABELS)
    return bq_client.create_dataset(dataset, exists_ok=True)


def _load_json_rows_to_bq(
    bq_client: bigquery.Client,
    table_ref: str,
    rows: list[dict[str, Any]],
    schema: list[bigquery.SchemaField] | None = None,
) -> int:
    if not rows:
        return 0
    job_config = bigquery.LoadJobConfig(
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
        labels=dict(_DEFAULT_BQ_LABELS),
    )
    if schema:
        job_config.schema = schema
    else:
        job_config.autodetect = True

    job = bq_client.load_table_from_json(rows, table_ref, job_config=job_config)
    job.result()
    table = bq_client.get_table(table_ref)
    return int(table.num_rows or len(rows))


def _df_to_clean_json_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Normalizes DataFrame columns and values for BigQuery JSON ingestion."""
    out = df.copy()
    seen: dict[str, int] = {}
    new_cols: list[str] = []
    for raw_col in out.columns:
        col = _sanitize_bq_col(raw_col)
        if col in seen:
            seen[col] += 1
            col = f"{col}_{seen[col]}"
        else:
            seen[col] = 0
        new_cols.append(col)
    out.columns = new_cols

    rows: list[dict[str, Any]] = []
    for rec in out.to_dict(orient="records"):
        clean_rec: dict[str, Any] = {}
        for k, v in rec.items():
            if pd.isna(v):
                clean_rec[k] = None
            elif isinstance(v, (pd.Timestamp, datetime.datetime, datetime.date)):
                clean_rec[k] = v.isoformat()
            elif hasattr(v, "item"):
                clean_rec[k] = v.item()
            else:
                clean_rec[k] = v
        rows.append(clean_rec)
    return rows


_VMS_SCHEMA = [
    bigquery.SchemaField("machine_id", "STRING", description="Unique VM UUID / Asset ID"),
    bigquery.SchemaField("machine_name", "STRING", description="VM hostname / display name"),
    bigquery.SchemaField("power_state", "STRING", description="Normalized power state (ACTIVE, SUSPENDED, STOPPED)"),
    bigquery.SchemaField("vcpus", "INTEGER", description="Allocated vCPU core count"),
    bigquery.SchemaField("cpu_sockets", "INTEGER", description="Virtual CPU socket count"),
    bigquery.SchemaField("cpu_model", "STRING", description="Physical host CPU model / family"),
    bigquery.SchemaField("memory_mib", "INTEGER", description="Allocated memory in MiB"),
    bigquery.SchemaField("memory_gib", "FLOAT", description="Allocated memory in GiB"),
    bigquery.SchemaField("disk_allocated_gib", "FLOAT", description="Total allocated disk storage in GiB"),
    bigquery.SchemaField("disk_used_gib", "FLOAT", description="Total used disk storage in GiB"),
    bigquery.SchemaField("disk_free_gib", "FLOAT", description="Total free disk storage in GiB"),
    bigquery.SchemaField("disk_count", "INTEGER", description="Number of attached virtual disks"),
    bigquery.SchemaField("os_name", "STRING", description="Guest operating system name"),
    bigquery.SchemaField("os_family", "STRING", description="OS family (Linux, Windows, Other)"),
    bigquery.SchemaField("primary_ip", "STRING", description="Primary IPv4 address"),
    bigquery.SchemaField("cluster", "STRING", description="Cluster or hosting location"),
    bigquery.SchemaField("vcenter_folder", "STRING", description="vCenter folder path"),
    bigquery.SchemaField("use_case_groups", "STRING", mode="REPEATED", description="Migration Center use-case group classifications"),
    bigquery.SchemaField("ingested_at", "TIMESTAMP", description="UTC timestamp when loaded into BigQuery"),
]


async def load_rvtools_to_bigquery(
    dataset_id: str = _DEFAULT_DATASET_ID,
    location: str = "US",
    include_raw_rvtools_tabs: bool = True,
    rvtools_xlsx_path: str | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Loads vetted Migration Center & RVTools VM inventory into BigQuery tables for Gemini Data Agent analytics.

    Creates `{project}.{dataset_id}.rvtools_vms` (a flattened, strongly typed master table from
    the live vetted Migration Center inventory) and, when an `rvtools.xlsx` artifact or local
    path is available and `include_raw_rvtools_tabs=True`, also loads normalized RVTools tabs
    (`rvtools_vinfo`, `rvtools_vdisk`, `rvtools_vcpu`, `rvtools_vmemory`, `rvtools_vnetwork`,
    `rvtools_vhost`, `rvtools_vpartition`).

    Args:
        dataset_id: Target BigQuery dataset ID (created if missing). Defaults to `mc_rvtools_inventory`.
        location: BigQuery dataset location (e.g. `US` or `us-central1`).
        include_raw_rvtools_tabs: If True and an RVTools workbook is available, also loads individual RVTools sheets.
        rvtools_xlsx_path: Optional local path to a vetted RVTools `.xlsx` workbook.
        tool_context: The ADK tool context.

    Returns:
        Summary of loaded BigQuery tables, row counts, and table IDs.
    """
    project_id = get_project_id()
    mc_location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if mc_location == "global":
        mc_location = "us-central1"

    if not project_id:
        return "Error: GCP Project ID could not be determined."

    bq_client = bigquery.Client(project=project_id)
    _ensure_dataset(bq_client, project_id, dataset_id, location=location)

    loaded_tables: list[tuple[str, int]] = []
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # 1. Load vetted Migration Center assets into master table `rvtools_vms`
    parent = f"projects/{project_id}/locations/{mc_location}"
    try:
        mc_client = migrationcenter_v1.MigrationCenterClient()
        raw_assets = list(
            mc_client.list_assets(
                request=migrationcenter_v1.ListAssetsRequest(
                    parent=parent,
                    page_size=1000,
                    view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
                )
            )
        )
    except Exception as e:
        return f"Error reading vetted assets from Migration Center ({parent}): {e}"

    if raw_assets:
        vm_rows: list[dict[str, Any]] = []
        for idx, asset in enumerate(raw_assets, start=1):
            rec = _asset_to_vm_record(asset, idx)
            md = getattr(asset, "machine_details", None)
            arch = getattr(md, "architecture", None) if md else None
            cpu_model = str(getattr(arch, "cpu_name", "") or "") if arch else ""
            cpu_sockets = int(getattr(arch, "cpu_socket_count", 0) or 0) if arch else 0
            platform = getattr(md, "platform", None) if md else None
            vmware = getattr(platform, "vmware_details", None) if platform else None
            vcenter_folder = (
                str(getattr(vmware, "vcenter_folder", "") or "") if vmware else ""
            )
            disk_alloc = round(float(rec.total_disk_allocated_gib), 2)
            disk_used = round(float(rec.total_disk_used_gib), 2)
            disk_free = round(max(0.0, disk_alloc - disk_used), 2)

            p_state_obj = getattr(md, "power_state", None) if md else None
            power_state = (
                p_state_obj.name
                if hasattr(p_state_obj, "name")
                else str(getattr(rec, "power_state_mc", "") or "UNKNOWN")
            )

            vm_rows.append(
                {
                    "machine_id": rec.machine_id,
                    "machine_name": rec.machine_name,
                    "power_state": power_state,
                    "vcpus": int(rec.cores),
                    "cpu_sockets": cpu_sockets,
                    "cpu_model": cpu_model,
                    "memory_mib": int(round(rec.memory_gib * 1024)),
                    "memory_gib": round(float(rec.memory_gib), 2),
                    "disk_allocated_gib": disk_alloc,
                    "disk_used_gib": disk_used,
                    "disk_free_gib": disk_free,
                    "disk_count": len(rec.disks),
                    "os_name": rec.os_name,
                    "os_family": rec.os_family,
                    "primary_ip": rec.primary_ip,
                    "cluster": rec.cluster,
                    "vcenter_folder": vcenter_folder,
                    "use_case_groups": classify_asset_use_cases(asset),
                    "ingested_at": now_iso,
                }
            )

        master_ref = f"{project_id}.{dataset_id}.rvtools_vms"
        row_count = _load_json_rows_to_bq(bq_client, master_ref, vm_rows, schema=_VMS_SCHEMA)
        loaded_tables.append((master_ref, row_count))

    # 2. Optionally load raw RVTools workbook tabs (from local path or session artifact)
    if include_raw_rvtools_tabs:
        xlsx_bytes: bytes | None = None
        if rvtools_xlsx_path and os.path.exists(rvtools_xlsx_path):
            with open(rvtools_xlsx_path, "rb") as f:
                xlsx_bytes = f.read()
        elif tool_context is not None:
            try:
                part = await tool_context.load_artifact("rvtools.xlsx")
                if part and part.inline_data and part.inline_data.data:
                    xlsx_bytes = part.inline_data.data
            except Exception:
                pass

        if xlsx_bytes:
            sheets = pd.read_excel(io.BytesIO(xlsx_bytes), sheet_name=None)
            target_tabs = ("vInfo", "vDisk", "vPartition", "vCPU", "vMemory", "vNetwork", "vHost")
            for tab in target_tabs:
                if tab in sheets and not sheets[tab].empty:
                    tab_rows = _df_to_clean_json_rows(sheets[tab])
                    tab_ref = f"{project_id}.{dataset_id}.rvtools_{tab.lower()}"
                    cnt = _load_json_rows_to_bq(bq_client, tab_ref, tab_rows)
                    loaded_tables.append((tab_ref, cnt))

    if not loaded_tables:
        return "Error: No vetted Migration Center assets or RVTools workbook data found to load into BigQuery."

    lines = [
        f"### Loaded Vetted RVTools Data into BigQuery (`{project_id}.{dataset_id}`)",
        "",
        "| BigQuery Table | Rows Loaded |",
        "| :--- | ---: |",
        *[f"| `{t}` | **{c:,}** |" for t, c in loaded_tables],
    ]
    return "\n".join(lines)


def _default_agent_context(
    project_id: str,
    dataset_id: str,
    table_ids: list[str],
) -> dict[str, Any]:
    return {
        "systemInstruction": (
            "You are a Google Cloud Infrastructure Modernization and Migration Center "
            "Data Analyst specializing in VMware RVTools inventories. "
            "Always answer questions with accurate BigQuery SQL queries against the "
            "vetted RVTools tables. Report totals clearly (vCPUs, RAM in GiB/TiB, "
            "storage allocated vs used in GiB/TiB), break down Linux vs Windows and "
            "Active vs Suspended/Stopped VMs when relevant, and highlight rightsizing, "
            "consolidation, or OS EOL opportunities."
        ),
        "datasourceReferences": {
            "bq": {
                "tableReferences": [
                    {
                        "projectId": project_id,
                        "datasetId": dataset_id,
                        "tableId": tid,
                    }
                    for tid in table_ids
                ]
            }
        },
        "options": {
            "analysis": {"python": {"enabled": True}},
        },
        "exampleQueries": [
            {
                "naturalLanguageQuestion": "How many VMs, total vCPUs, and total memory TiB do we have by OS family and power state?",
                "sqlQuery": (
                    f"SELECT os_family, power_state, COUNT(*) AS vm_count, "
                    f"SUM(vcpus) AS total_vcpus, ROUND(SUM(memory_gib)/1024, 2) AS total_memory_tib "
                    f"FROM `{project_id}.{dataset_id}.rvtools_vms` "
                    f"GROUP BY os_family, power_state ORDER BY vm_count DESC"
                ),
            },
            {
                "naturalLanguageQuestion": "Which VMs are the top 10 largest by memory and vCPUs?",
                "sqlQuery": (
                    f"SELECT machine_name, vcpus, memory_gib, disk_allocated_gib, os_name, cpu_model "
                    f"FROM `{project_id}.{dataset_id}.rvtools_vms` "
                    f"ORDER BY memory_gib DESC, vcpus DESC LIMIT 10"
                ),
            },
        ],
    }


async def create_or_update_bq_data_agent(
    agent_id: str = _DEFAULT_AGENT_ID,
    dataset_id: str = _DEFAULT_DATASET_ID,
    table_ids: list[str] | None = None,
    display_name: str = "RVTools & Migration Center Data Agent",
    description: str = "Gemini-powered BigQuery Data Agent for natural-language analytics over vetted RVTools VM inventories.",
    tool_context: ToolContext | None = None,
) -> str:
    """Creates or updates a Gemini-powered BigQuery Data Agent (Conversational Analytics API) over the loaded RVTools BigQuery tables.

    Args:
        agent_id: Resource ID for the Data Agent (e.g. `rvtools-inventory-agent`).
        dataset_id: BigQuery dataset containing the loaded RVTools tables.
        table_ids: Optional list of BigQuery table IDs to attach. If omitted, auto-discovers tables in `dataset_id`.
        display_name: Display name shown in BigQuery Studio / Data Agents UI.
        description: Description of the Data Agent.
        tool_context: The ADK tool context.

    Returns:
        Summary with the Data Agent resource name, attached tables, and Console link.
    """
    project_id = get_project_id()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    if not table_ids:
        try:
            bq_client = bigquery.Client(project=project_id)
            tables = list(bq_client.list_tables(f"{project_id}.{dataset_id}"))
            table_ids = [t.table_id for t in tables]
        except Exception as e:
            return f"Error listing BigQuery tables in `{project_id}.{dataset_id}`: {e}"

    if not table_ids:
        return f"Error: No tables found in `{project_id}.{dataset_id}`. Run `load_rvtools_to_bigquery` first."

    headers = _get_adc_headers(project_id)
    parent = f"projects/{project_id}/locations/global"
    agent_name = f"{parent}/dataAgents/{agent_id}"
    context = _default_agent_context(project_id, dataset_id, table_ids)

    payload = {
        "displayName": display_name,
        "description": description,
        "labels": dict(_DEFAULT_BQ_LABELS),
        "dataAnalyticsAgent": {
            "publishedContext": context,
        },
    }

    # Check if DataAgent already exists
    check_resp = requests.get(f"{_GDA_BASE_URL}/{agent_name}", headers=headers, timeout=30)
    if check_resp.status_code == 200:
        resp = requests.patch(
            f"{_GDA_BASE_URL}/{agent_name}?updateMask=display_name,description,labels,data_analytics_agent.published_context",
            headers=headers,
            json=payload,
            timeout=60,
        )
        action = "Updated"
    else:
        resp = requests.post(
            f"{_GDA_BASE_URL}/{parent}/dataAgents?dataAgentId={agent_id}",
            headers=headers,
            json=payload,
            timeout=60,
        )
        action = "Created"

    if resp.status_code not in (200, 201):
        return (
            f"Error creating/updating BigQuery Data Agent `{agent_id}` "
            f"(HTTP {resp.status_code}): {resp.text}"
        )

    op = resp.json()
    # Poll LRO if returned
    if op.get("name") and "/operations/" in op["name"] and not op.get("done"):
        import time

        op_url = f"{_GDA_BASE_URL}/{op['name']}"
        for _ in range(30):
            time.sleep(2)
            op_resp = requests.get(op_url, headers=headers, timeout=30)
            if op_resp.status_code == 200:
                op_data = op_resp.json()
                if op_data.get("done"):
                    if op_data.get("error"):
                        return f"Error finalizing Data Agent `{agent_id}`: {op_data['error']}"
                    break

    return (
        f"### {action} Gemini-Powered BigQuery Data Agent\n"
        f"- **Resource**: `{agent_name}`\n"
        f"- **Display Name**: {display_name}\n"
        f"- **Dataset**: `{project_id}.{dataset_id}`\n"
        f"- **Attached Tables ({len(table_ids)})**: {', '.join(f'`{t}`' for t in sorted(table_ids))}\n"
        f"- **Console**: https://console.cloud.google.com/bigquery?project={project_id}"
    )


def _extract_chat_response(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Extracts natural-language text, generated SQL, and tabular rows from Conversational Analytics chat output."""
    text_parts: list[str] = []
    sql_queries: list[str] = []
    rows_preview: list[dict[str, Any]] = []

    for msg in chunks:
        sys_msg = msg.get("systemMessage") or {}
        text_obj = sys_msg.get("text") or {}
        parts = text_obj.get("parts") or []
        text_type = text_obj.get("textType", "")
        if parts and text_type != "THOUGHT":
            text_parts.extend(str(p) for p in parts if p)

        data_obj = sys_msg.get("data") or {}
        if data_obj.get("generatedSql"):
            sql_queries.append(str(data_obj["generatedSql"]))
        result_obj = data_obj.get("result") or {}
        if result_obj.get("data"):
            rows_preview = list(result_obj["data"])[:20]

    return {
        "text": "\n\n".join(text_parts).strip(),
        "sql_queries": sql_queries,
        "rows_preview": rows_preview,
    }


async def ask_bq_data_agent(
    question: str,
    agent_id: str = _DEFAULT_AGENT_ID,
    tool_context: ToolContext | None = None,
) -> str:
    """Asks a natural-language question to the Gemini-powered BigQuery Data Agent and returns grounded SQL and results.

    Args:
        question: Natural-language analytics question about the RVTools VM inventory.
        agent_id: Resource ID of the BigQuery Data Agent (defaults to `rvtools-inventory-agent`).
        tool_context: The ADK tool context.

    Returns:
        Formatted Markdown answer including the Gemini-generated SQL and query results.
    """
    project_id = get_project_id()
    if not project_id:
        return "Error: GCP Project ID could not be determined."

    headers = _get_adc_headers(project_id)
    parent = f"projects/{project_id}/locations/global"
    agent_name = f"{parent}/dataAgents/{agent_id}"

    body = {
        "parent": parent,
        "messages": [
            {
                "userMessage": {
                    "text": question,
                }
            }
        ],
        "dataAgentContext": {
            "dataAgent": agent_name,
            "contextVersion": "PUBLISHED",
        },
    }

    resp = requests.post(
        f"{_GDA_BASE_URL}/{parent}:chat",
        headers=headers,
        json=body,
        timeout=120,
    )
    if resp.status_code != 200:
        return f"Error querying BigQuery Data Agent `{agent_id}` (HTTP {resp.status_code}): {resp.text}"

    raw_json = resp.json()
    chunks = raw_json if isinstance(raw_json, list) else [raw_json]
    parsed = _extract_chat_response(chunks)

    sections = [f"### BigQuery Data Agent Answer (`{agent_id}`)\n**Question:** {question}"]
    if parsed["text"]:
        sections.append(parsed["text"])
    if parsed["sql_queries"]:
        sections.append("#### Generated BigQuery SQL\n```sql\n" + parsed["sql_queries"][-1].strip() + "\n```")
    if parsed["rows_preview"]:
        cols = list(parsed["rows_preview"][0].keys())
        header = "| " + " | ".join(cols) + " |"
        sep = "| " + " | ".join(["---"] * len(cols)) + " |"
        body_lines = [
            "| " + " | ".join(str(r.get(c, "")) for c in cols) + " |"
            for r in parsed["rows_preview"][:15]
        ]
        sections.append("#### Query Result Preview\n" + "\n".join([header, sep, *body_lines]))

    return "\n\n".join(sections)
