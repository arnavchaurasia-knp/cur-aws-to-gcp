#!/usr/bin/env python3
"""Tests for WORKORDER_charge_type_identity_and_gate_generalization (Pieces 1-3)."""
import os
import sys
import duckdb
import pytest

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import spec_dispatch as sd
from config_loader import load_data_config
from apply_static_mappings import map_efs, map_ignore, map_passthrough, map_redshift, map_per_request
import passthrough_reasons as pr


def test_aurora_io_dispatches_to_ignore():
    row = {
        "aws_li_key": "rds_io_1",
        "product": "Relational Database Service",
        "product_code": "AmazonRDS",
        "usage_type": "Amazon Relational Database Service Storage and I/O",
        "operation": "1 million I/O requests for Aurora PostgreSQL",
        "unit": "IOs",
        "aws_amortized_cost": 2888.62,
    }
    group, trace = sd.classify_via_specs_with_trace(row)
    assert group == "ignore"
    assert "aurora_io" in trace

    mapped = map_ignore([row])
    assert len(mapped) == 1
    assert mapped[0]["strategy"] == "ignore"
    assert mapped[0]["unit_multiplier"] == 0.0


def test_guardduty_detective_and_cloudtrail_spec_declarations():
    gd_row = {
        "aws_li_key": "gd1",
        "product": "Amazon GuardDuty",
        "product_code": "AmazonGuardDuty",
        "usage_type": "APS1-PaidEventsAnalyzed-Bytes",
        "operation": "",
        "unit": "GB",
        "aws_amortized_cost": 40.0,
    }
    d_gd = sd.dispatch(gd_row)
    assert d_gd is not None
    assert d_gd["strategy"] == "passthrough"
    assert d_gd["passthrough_reason"] == "no_gcp_equivalent"

    det_row = {
        "aws_li_key": "det1",
        "product": "Amazon Detective",
        "product_code": "AmazonDetective",
        "usage_type": "APN1-PaidDataAnalyzed-Bytes",
        "operation": "",
        "unit": "GB",
        "aws_amortized_cost": 20.0,
    }
    group, trace = sd.classify_via_specs_with_trace(det_row)
    assert group == "passthrough"
    mapped_det = map_passthrough([det_row])
    assert mapped_det[0]["strategy"] == "passthrough"
    assert mapped_det[0]["passthrough_reason"] == "no_gcp_equivalent"
    assert "Security Command Center" in mapped_det[0]["gcp_service"]

    ct_row = {
        "aws_li_key": "ct1",
        "product": "AWS CloudTrail",
        "product_code": "",
        "usage_type": "APN1-Ingestion-Bytes",
        "operation": "Ingestion",
        "unit": "GB",
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 15.0,
    }
    d_ct = sd.dispatch(ct_row)
    assert d_ct is not None
    assert d_ct["charge_type"] == "cloudtrail_ingestion"
    assert d_ct["strategy"] == "map"
    assert d_ct["gcp_target"]["service"] == "Cloud Logging"


def test_efs_elastic_throughput_and_basic_ssd_tier():
    elastic_row = {
        "aws_li_key": "efs_el",
        "product": "Amazon Elastic File System",
        "product_code": "AmazonEFS",
        "usage_type": "Amazon Elastic File System Standard Storage Class",
        "operation": "GB for Elastic Throughput reads (APN1)",
        "unit": "GB",
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 318.02,
    }
    d = sd.dispatch(elastic_row)
    assert d is not None
    assert d["charge_type"] == "efs_throughput_elastic"
    mapped = map_efs([elastic_row])
    assert len(mapped) == 1
    assert mapped[0]["strategy"] == "ignore"
    assert mapped[0]["unit_multiplier"] == 0.0

    std_row = {
        "aws_li_key": "efs_std",
        "product": "Amazon Elastic File System",
        "product_code": "AmazonEFS",
        "usage_type": "APS1-TimedStorage-ByteHrs",
        "operation": "GB-Mo for Standard storage (APS1)",
        "unit": "GB-Mo",
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 667.37,
    }
    mapped_std = map_efs([std_row])
    assert len(mapped_std) == 1
    assert "Basic SSD" in mapped_std[0]["gcp_sku_name"]


def test_redshift_assumptions_and_reason_enum():
    assert pr.is_valid("no_deterministic_compute_equivalent")
    assert pr.is_intentional("no_deterministic_compute_equivalent")

    cfg = load_data_config("redshift_slot_assumptions")
    assert cfg["is_assumption"] is True
    assert cfg["node_vcpu"]["ra3.4xlarge"] == 12

    node_row = {
        "aws_li_key": "rs_node_1",
        "product": "Amazon Redshift",
        "product_code": "AmazonRedshift",
        "usage_type": "APS3-NodeUsage:ra3.4xlarge",
        "operation": "Redshift, ra3.4xlarge reserved instance applied",
        "unit": "Hrs",
        "pricing_model": "OnDemand",
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 1000.0,
    }
    mapped = map_redshift([node_row])
    assert len(mapped) == 1
    # Either mapped via assumption (if catalog DB loaded in test env) or passthrough with declared reason
    if mapped[0]["strategy"] == "map":
        assert mapped[0]["is_assumption"] is True
        assert "[ASSUMPTION:" in mapped[0]["projection_note"]
        assert mapped[0]["unit_multiplier"] == 12.0
    else:
        assert mapped[0]["passthrough_reason"] == "no_deterministic_compute_equivalent"
