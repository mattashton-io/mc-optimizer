from unittest.mock import MagicMock, patch

import pytest

from app.preferences_and_reports import (
    create_preference_set,
    ensure_standard_preference_sets,
    generate_migration_center_tco_report,
    list_preference_sets,
)


@pytest.mark.asyncio
async def test_create_preference_set_builds_gce_prefs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    mock_client = MagicMock()
    created = MagicMock()
    created.name = "projects/test-project/locations/us-central1/preferenceSets/custom-byol"
    mock_client.create_preference_set.return_value.result.return_value = created

    with patch(
        "app.preferences_and_reports.migrationcenter_v1.MigrationCenterClient",
        return_value=mock_client,
    ):
        res = await create_preference_set(
            preference_set_id="custom-byol",
            target_product="gce",
            commitment_plan="3yr",
            sizing_strategy="moderate",
            license_type="byol",
        )

    assert "Success: Created preference set `custom-byol`" in res
    req = mock_client.create_preference_set.call_args.kwargs["request"]
    assert req.preference_set_id == "custom-byol"
    vp = req.preference_set.virtual_machine_preferences
    assert vp.commitment_plan.name == "COMMITMENT_PLAN_THREE_YEARS"
    assert vp.sizing_optimization_strategy.name == "SIZING_OPTIMIZATION_STRATEGY_MODERATE"
    assert vp.compute_engine_preferences.license_type.name == "LICENSE_TYPE_BRING_YOUR_OWN_LICENSE"


@pytest.mark.asyncio
async def test_ensure_standard_preference_sets_creates_only_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")
    monkeypatch.setenv(
        "PREFERENCE_SET_IDS",
        "1yr-CUD-rightsized,3yr-CUD-rightsized,1yr-CUD-like-for-like,3yr-CUD-like-for-like",
    )

    existing_pref = MagicMock()
    existing_pref.name = "projects/test-project/locations/us-central1/preferenceSets/1yr-CUD-rightsized"
    mock_client = MagicMock()
    mock_client.list_preference_sets.return_value = [existing_pref]

    with patch(
        "app.preferences_and_reports.migrationcenter_v1.MigrationCenterClient",
        return_value=mock_client,
    ):
        res = await ensure_standard_preference_sets()

    assert "`1yr-CUD-rightsized`" in res
    assert mock_client.create_preference_set.call_count == 3


@pytest.mark.asyncio
async def test_generate_migration_center_tco_report_exports_to_gcs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    mock_client = MagicMock()
    rc = MagicMock()
    rc.name = "projects/test-project/locations/us-central1/reportConfigs/rc-1"
    mock_client.create_report_config.return_value.result.return_value = rc

    rep = MagicMock()
    rep.name = f"{rc.name}/reports/rep-1"
    mock_client.create_report.return_value.result.return_value = rep

    psf = MagicMock()
    psf.display_name = "1yr-CUD-rightsized"
    psf.monthly_cost_compute.units = 1000
    psf.monthly_cost_compute.nanos = 500000000
    psf.monthly_cost_os_license.units = 200
    psf.monthly_cost_os_license.nanos = 0
    psf.monthly_cost_storage.units = 500
    psf.monthly_cost_storage.nanos = 0
    psf.monthly_cost_network_egress.units = 0
    psf.monthly_cost_network_egress.nanos = 0
    psf.monthly_cost_other.units = 0
    psf.monthly_cost_other.nanos = 0
    psf.monthly_cost_total.units = 1700
    psf.monthly_cost_total.nanos = 500000000

    gf = MagicMock()
    gf.display_name = "powered-on-servers"
    gf.asset_aggregate_stats.total_assets = 2556
    gf.preference_set_findings = [psf]

    full_rep = MagicMock()
    full_rep.name = rep.name
    full_rep.state.name = "SUCCEEDED"
    full_rep.summary.group_findings = [gf]
    mock_client.get_report.return_value = full_rep

    uploaded: dict[str, bytes] = {}

    def fake_write(gcs_path: str, data: bytes, content_type: str = ""):
        uploaded[gcs_path] = data
        return f"gs://test-project-mc-data-prep/{gcs_path}"

    with (
        patch(
            "app.preferences_and_reports.migrationcenter_v1.MigrationCenterClient",
            return_value=mock_client,
        ),
        patch("app.preferences_and_reports.write_gcs_bytes", side_effect=fake_write),
        patch(
            "app.preferences_and_reports.get_bucket_name",
            return_value="test-project-mc-data-prep",
        ),
    ):
        res = await generate_migration_center_tco_report(
            report_name="nov-tco",
            group_ids=["powered-on-servers"],
            preference_set_ids=["1yr-CUD-rightsized"],
            export_prefix="exports/test-tco",
        )

    assert "exports/test-tco/nov-tco.md" in uploaded
    assert "exports/test-tco/nov-tco.csv" in uploaded
    assert "$1,700.50" in res
    assert "$20,406.00" in res


@pytest.mark.asyncio
async def test_list_preference_sets_formats_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")
    monkeypatch.setenv("GCP_LOCATION", "us-central1")

    p = MagicMock()
    p.name = "projects/test-project/locations/us-central1/preferenceSets/default"
    p.display_name = "Default"
    p.virtual_machine_preferences.target_product.name = "COMPUTE_MIGRATION_TARGET_PRODUCT_COMPUTE_ENGINE"
    p.virtual_machine_preferences.region_preferences.preferred_regions = ["us-central1"]
    p.virtual_machine_preferences.commitment_plan.name = "COMMITMENT_PLAN_NONE"
    p.virtual_machine_preferences.sizing_optimization_strategy.name = "SIZING_OPTIMIZATION_STRATEGY_MODERATE"
    p.virtual_machine_preferences.compute_engine_preferences.license_type.name = "LICENSE_TYPE_DEFAULT"

    mock_client = MagicMock()
    mock_client.list_preference_sets.return_value = [p]

    with patch(
        "app.preferences_and_reports.migrationcenter_v1.MigrationCenterClient",
        return_value=mock_client,
    ):
        res = await list_preference_sets()

    assert "`default`" in res
    assert "`COMPUTE_ENGINE`" in res
    assert "us-central1" in res
