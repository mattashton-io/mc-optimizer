from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from app.bigquery_data_agent import (
    _df_to_clean_json_rows,
    _extract_chat_response,
    _sanitize_bq_col,
    ask_bq_data_agent,
    create_or_update_bq_data_agent,
)


def test_sanitize_bq_col_and_df_rows() -> None:
    assert _sanitize_bq_col("OS according to the configuration file") == "os_according_to_the_configuration_file"
    assert _sanitize_bq_col("# vCPUs") == "vcpus"
    assert _sanitize_bq_col("1st_col") == "col_1st_col"

    df = pd.DataFrame({"VM": ["vm-1"], "CPUs": [8], "CPU usage %": [float("nan")]})
    rows = _df_to_clean_json_rows(df)
    assert rows == [{"vm": "vm-1", "cpus": 8, "cpu_usage": None}]


def test_extract_chat_response() -> None:
    chunks = [
        {"systemMessage": {"text": {"textType": "THOUGHT", "parts": ["thinking..."]}}},
        {
            "systemMessage": {
                "data": {
                    "generatedSql": "SELECT COUNT(*) AS cnt FROM `proj.ds.rvtools_vms`",
                    "result": {"data": [{"cnt": 600}]},
                }
            }
        },
        {"systemMessage": {"text": {"textType": "FINAL_RESPONSE", "parts": ["There are 600 VMs."]}}},
    ]
    parsed = _extract_chat_response(chunks)
    assert parsed["text"] == "There are 600 VMs."
    assert "SELECT COUNT(*)" in parsed["sql_queries"][0]
    assert parsed["rows_preview"] == [{"cnt": 600}]


@pytest.mark.asyncio
async def test_create_or_update_and_ask_bq_data_agent() -> None:
    get_404 = MagicMock(status_code=404)
    post_200 = MagicMock(status_code=200)
    post_200.json.return_value = {"name": "projects/p/locations/global/dataAgents/rvtools-inventory-agent"}

    chat_200 = MagicMock(status_code=200)
    chat_200.json.return_value = [
        {
            "systemMessage": {
                "data": {
                    "generatedSql": "SELECT SUM(vcpus) AS total_vcpus FROM `p.mc_rvtools_inventory.rvtools_vms`",
                    "result": {"data": [{"total_vcpus": 4128}]},
                }
            }
        },
        {"systemMessage": {"text": {"parts": ["Total vCPUs across the fleet is 4,128."]}}},
    ]

    with (
        patch("app.bigquery_data_agent.get_project_id", return_value="p"),
        patch("app.bigquery_data_agent._get_adc_headers", return_value={"Authorization": "Bearer tok"}),
        patch("app.bigquery_data_agent.requests.get", return_value=get_404),
        patch("app.bigquery_data_agent.requests.post", side_effect=[post_200, chat_200]),
    ):
        res_create = await create_or_update_bq_data_agent(
            agent_id="rvtools-inventory-agent",
            dataset_id="mc_rvtools_inventory",
            table_ids=["rvtools_vms"],
        )
        assert "Created Gemini-Powered BigQuery Data Agent" in res_create
        assert "`rvtools_vms`" in res_create

        res_ask = await ask_bq_data_agent("How many total vCPUs do we have?")
        assert "4,128" in res_ask
        assert "SELECT SUM(vcpus)" in res_ask
