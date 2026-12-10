#!/usr/bin/env python3
"""Tests for WORKORDER_report_variance_od_and_passthrough_leak (S1.1 - S1.4)."""
import os
import sys

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from apply_static_mappings import map_flat_hourly, map_gpu_row, map_compute_windows, parse_instance, _aws_gpu_spec
from export_report import _build_query, _build_query_by_instance


def test_s1_1_export_queries_use_aws_od_cost():
    q_main = _build_query()
    assert 'ROUND(COALESCE(aws_od_cost, aws_cost), 2)          AS "AWS Cost' in q_main or 'ROUND(COALESCE(aws_od_cost, aws_cost), 2)' in q_main
    assert 'AS "_od_basis"' in q_main

    q_inst = _build_query_by_instance()
    assert 'ROUND(aws_od_cost, 2)                              AS "AWS Cost' in q_inst or 'ROUND(aws_od_cost, 2)' in q_inst


def test_s1_2_waf_webacl_prorated_hourly_not_divided_by_730():
    row = {
        "aws_li_key": "waf_webacl_1",
        "product": "WAF",
        "usage_type": "AWS WAF Global-WebACLV2",
        "operation": "web ACL created (prorated hourly)",
        "unit": "Hrs",
        "gcp_region": "global",
        "total_usage": 24.19048,
        "aws_amortized_cost": 120.95,
    }
    res = map_flat_hourly([row])
    assert len(res) == 1
    assert res[0]["strategy"] == "map"
    assert res[0]["unit_multiplier"] == 1.0
    assert "Cloud Armor Policy" in res[0]["gcp_sku_name"]


def test_s1_3_gpu_count_per_instance_wired():
    row_16xl = {
        "aws_li_key": "gpu_16xl",
        "product": "Amazon Elastic Compute Cloud",
        "usage_type": "APN1-BoxUsage:g4dn.16xlarge",
        "operation": "RunInstances",
        "instance_type": "g4dn.16xlarge",
        "instance_vcpus": 64,
        "instance_ram_gb": 256.0,
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 212.0,
    }
    parsed_16xl = parse_instance("g4dn.16xlarge")
    entries_16xl = map_gpu_row(row_16xl, parsed_16xl)
    accel_16xl = [e for e in entries_16xl if e["component"] == "accelerator"]
    assert len(accel_16xl) == 1
    assert accel_16xl[0]["unit_multiplier"] == 1.0  # 1x T4, not 4 or 16!

    row_12xl = {
        "aws_li_key": "gpu_12xl",
        "product": "Amazon Elastic Compute Cloud",
        "usage_type": "APN1-BoxUsage:g4dn.12xlarge",
        "operation": "RunInstances",
        "instance_type": "g4dn.12xlarge",
        "instance_vcpus": 48,
        "instance_ram_gb": 192.0,
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 800.0,
    }
    parsed_12xl = parse_instance("g4dn.12xlarge")
    entries_12xl = map_gpu_row(row_12xl, parsed_12xl)
    accel_12xl = [e for e in entries_12xl if e["component"] == "accelerator"]
    assert len(accel_12xl) == 1
    assert accel_12xl[0]["unit_multiplier"] == 4.0  # 4x T4


def test_s1_4_windows_license_scales_per_vcpu():
    small_row = {
        "aws_li_key": "win_small",
        "product": "Elastic Compute Cloud",
        "usage_type": "BoxUsage:m5.large",
        "operation": "RunInstances:0002",
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 100.0,
    }
    large_row = {
        "aws_li_key": "win_large",
        "product": "Elastic Compute Cloud",
        "usage_type": "BoxUsage:r5.12xlarge",
        "operation": "RunInstances:0002",
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 1779.29,
    }
    res = map_compute_windows([small_row, large_row])
    lic_by_key = {e["aws_li_key"]: e for e in res if e["component"] == "license"}
    assert lic_by_key["win_small"]["unit_multiplier"] == 2.0
    assert lic_by_key["win_large"]["unit_multiplier"] == 48.0
    assert lic_by_key["win_large"]["unit_multiplier"] > lic_by_key["win_small"]["unit_multiplier"]

    # SQL Server > 4 vCPU also scales by vcpu
    sql_row = {
        "aws_li_key": "win_sql",
        "product": "Elastic Compute Cloud",
        "usage_type": "BoxUsage:m4.4xlarge",
        "operation": "On Demand Windows with SQL Std m4.4xlarge Instance Hour",
        "gcp_region": "asia-northeast1",
        "aws_amortized_cost": 2655.36,
    }
    sql_res = map_compute_windows([sql_row])
    sql_comps = {e["component"]: e for e in sql_res}
    assert sql_comps["license"]["unit_multiplier"] == 16.0
    assert sql_comps["sql_license"]["unit_multiplier"] == 16.0

    # S2.1: r6a.16xlarge (not in _WIN_EC2_SPECS) falls back to _EC2_TYPES / row specs instead of passthrough
    r6a_row = {
        "aws_li_key": "win_r6a",
        "product": "Elastic Compute Cloud",
        "usage_type": "Amazon Elastic Compute Cloud running Windows",
        "operation": "On Demand Windows r6a.16xlarge Instance Hour",
        "instance_type": "r6a.16xlarge",
        "instance_vcpus": 64,
        "instance_ram_gb": 512.0,
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 2854.6,
    }
    r6a_res = map_compute_windows([r6a_row])
    r6a_comps = {e["component"]: e for e in r6a_res}
    assert r6a_comps["core"]["strategy"] == "map"
    assert r6a_comps["core"]["unit_multiplier"] == 64.0
    assert r6a_comps["license"]["unit_multiplier"] == 64.0
