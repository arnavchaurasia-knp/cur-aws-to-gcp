"""Unit tests for WORKORDER_report_variance_od_and_passthrough_leak (S2.3, S3.1-S3.4, S3.6-S3.7, and assumption sanity)."""
import json
import sys
from pathlib import Path

import duckdb

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_s2_3_quicksight_q_and_waf_passthrough_reasons():
    import apply_static_mappings as asm

    qs_rows = [{
        "aws_li_key": "qs-q-1",
        "product": "Amazon QuickSight",
        "usage_type": "APN1-Amazon-Q-QS-Fee",
        "operation": "Amazon Q in QuickSight",
        "unit": "Count",
        "total_usage": 1.0,
        "total_aws_cost": 250.0,
        "gcp_region": "asia-northeast1",
    }]
    qs_out = asm.map_quicksight(qs_rows)
    assert len(qs_out) == 1
    assert qs_out[0]["strategy"] == "passthrough"
    assert qs_out[0]["passthrough_reason"] == "no_gcp_equivalent"

    waf_req_rows = [{
        "aws_li_key": "waf-req-1",
        "product": "AWS WAF",
        "usage_type": "APN1-RequestV2-Tier2-2000WCU",
        "operation": "RequestV2",
        "unit": "Requests",
        "total_usage": 1000000.0,
        "total_aws_cost": 143.75,
        "gcp_region": "asia-northeast1",
    }]
    waf_req_out = asm.map_per_request(waf_req_rows)
    assert len(waf_req_out) == 1
    assert waf_req_out[0]["strategy"] == "passthrough"
    assert waf_req_out[0]["passthrough_reason"] == "unit_model_mismatch"


def test_s3_1_local_ssd_families_config():
    import config_loader as cfg
    data = cfg.load_data_config("local_ssd_families")
    assert "C4D" in data["lssd_families"]
    assert "C4A" in data["lssd_families"]
    assert data["non_lssd_fallback_family"]["N4D"] == "C4D"


def test_s3_2_burstable_shared_core_config_and_mapping():
    import config_loader as cfg
    import apply_static_mappings as asm

    sc = cfg.load_data_config("burstable_shared_core")
    assert sc["shared_core_sizes"]["micro"]["gcp_machine_type"] == "e2-micro"
    assert sc["shared_core_sizes"]["micro"]["vcpu_fraction"] == 0.25
    assert sc["shared_core_sizes"]["small"]["vcpu_fraction"] == 0.5
    assert sc["shared_core_sizes"]["medium"]["vcpu_fraction"] == 1.0

    # Ensure map_compute_burstable runs cleanly on t3.micro without error
    rows = [{
        "aws_li_key": "t3-micro-1",
        "product": "Amazon Elastic Compute Cloud",
        "usage_type": "APN1-BoxUsage:t3.micro",
        "operation": "RunInstances",
        "instance_type": "t3.micro",
        "unit": "Hrs",
        "total_usage": 730.0,
        "total_aws_cost": 9.93,
        "gcp_region": "asia-northeast1",
    }]
    out = asm.map_compute_burstable(rows)
    assert len(out) >= 1


def test_s3_3_transfer_family_passthrough():
    import apply_static_mappings as asm

    rows = [{
        "aws_li_key": "tf-1",
        "product": "AWS Transfer Family",
        "usage_type": "APN1-SFTP-Server-Hour",
        "operation": "SFTP",
        "unit": "Hrs",
        "total_usage": 730.0,
        "total_aws_cost": 219.0,
        "gcp_region": "asia-northeast1",
    }]
    out = asm.map_flat_hourly(rows)
    assert len(out) == 1
    assert out[0]["strategy"] == "passthrough"
    assert out[0]["passthrough_reason"] == "no_gcp_equivalent"


def test_s3_4_kafka_regional_rates_injected():
    import apply_rates as ar

    con = duckdb.connect(":memory:")
    con.execute(
        "CREATE TABLE gcp_sku_rates ("
        "sku_id VARCHAR, sku_description VARCHAR, service_display_name VARCHAR, "
        "category_family VARCHAR, category_group VARCHAR, usage_type VARCHAR, "
        "region VARCHAR, unit VARCHAR, unit_price DOUBLE, source VARCHAR, source_url VARCHAR, "
        "PRIMARY KEY (sku_id, region))"
    )
    ar.inject_kafka_rates(con)
    us_rate = con.execute(
        "SELECT unit_price FROM gcp_sku_rates WHERE sku_id='KAFKA-DCU-CPURAM' AND region='us-central1'"
    ).fetchone()[0]
    jp_rate = con.execute(
        "SELECT unit_price FROM gcp_sku_rates WHERE sku_id='KAFKA-DCU-CPURAM' AND region='asia-northeast1'"
    ).fetchone()[0]
    assert us_rate == 0.09
    assert jp_rate == 0.11475
    assert jp_rate > us_rate


def test_s3_6_render_report_formats_gcp_region_placeholder():
    import render_report as rr

    why_html, _ = rr._format_why_from_state(
        strategy="map",
        gcp_service="Compute Engine",
        gcp_base_sku_name="Static IP Charge",
        gcp_machine_type=None,
        lic_name=None,
        passthrough_reason=None,
        rate_source="catalog",
        rate_region_basis="dominant",
        rate_region_used="us-central1",
        license_status="none",
        review_flags=None,
        forced_assumption_key=None,
        pipeline_note=None,
        mapper_note=None,
        gcp_region="asia-northeast1",
    )
    assert "{gcp_region}" not in why_html
    assert "asia-northeast1" in why_html
    assert "us-central1" in why_html


def test_s3_7_pill_deduplicates_matching_category_prefix():
    import render_report as rr

    assert rr._pill_for_product("database", "Database Migration Service") == ""
    assert rr._pill_for_product("storage", "Storage Gateway") == ""
    assert "Compute" in rr._pill_for_product("compute", "Elastic Compute Cloud")


def test_assumption_sanity_warning_emitted(tmp_path):
    import config_loader as cfg
    import diagnostics as diag_mod

    assump_file = tmp_path / "assumptions.json"
    assump_file.write_text(json.dumps({"values": {"nat_vms_per_gateway": 0}}), encoding="utf-8")
    res = cfg.load_assumptions(job_dir=str(tmp_path))
    assert res["nat_vms_per_gateway"] == 0

    diag_log = Path(diag_mod._path(str(tmp_path)))
    assert diag_log.exists()
    events = [json.loads(line) for line in diag_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(e.get("code") == "assumption_sanity_warning" and "nat_vms_per_gateway" in e.get("message", "") for e in events)
