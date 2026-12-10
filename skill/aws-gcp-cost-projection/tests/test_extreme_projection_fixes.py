#!/usr/bin/env python3
"""Tests for WORKORDER_extreme_projection_failures_and_od_basis (§0, §A, §B, §C)."""
import os
import sys

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from apply_static_mappings import map_flat_hourly, map_db_row, parse_instance
from config_loader import load_data_config


def test_nat_gateway_splits_bytes_from_hours():
    bytes_row = {
        "aws_li_key": "nat_bytes_1",
        "product": "Elastic Compute Cloud",
        "usage_type": "Amazon Elastic Compute Cloud NatGateway",
        "operation": "GB Data Processed by NAT Gateways",
        "unit": "GB",
        "gcp_region": "asia-south1",
        "total_usage": 141648.0,
        "aws_amortized_cost": 8357.28,
    }
    hours_row = {
        "aws_li_key": "nat_hrs_1",
        "product": "Elastic Compute Cloud",
        "usage_type": "Amazon Elastic Compute Cloud NatGateway",
        "operation": "NAT Gateway Hour",
        "unit": "Hrs",
        "gcp_region": "asia-south1",
        "total_usage": 1000.0,
        "aws_amortized_cost": 45.0,
    }

    res = map_flat_hourly([bytes_row, hours_row])
    by_key = {r["aws_li_key"]: r for r in res}

    assert "Data Processing" in by_key["nat_bytes_1"]["gcp_sku_name"]
    assert by_key["nat_bytes_1"]["component"] == "transfer"
    assert by_key["nat_bytes_1"]["unit_multiplier"] == 1.0

    assert "Uptime" in by_key["nat_hrs_1"]["gcp_sku_name"]
    assert by_key["nat_hrs_1"]["component"] in ("nat", "hourly")


def test_rds_sql_server_li_adds_license_and_byol_does_not():
    cfg = load_data_config("sql_server_licensing")
    assert cfg["editions"]["standard"]["sku_gt4"] == "F685-956C-2D64"

    li_row = {
        "aws_li_key": "rds_li_1",
        "product": "Relational Database Service",
        "usage_type": "Amazon Relational Database Service for SQL Server SE (LI)",
        "operation": "db.m5.8xlarge Single-AZ instance hour (or partial hour) running SQL Server SE (LI)",
        "database_engine": "SQL Server SE",
        "deployment_option": "Single-AZ",
        "instance_type": "db.m5.8xlarge",
        "instance_vcpus": 32,
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 8138.72,
    }
    li_parsed = parse_instance("db.m5.8xlarge")
    li_res = map_db_row(li_row, li_parsed)
    comps = {e["component"]: e for e in li_res}
    assert "core" in comps
    assert "ram" in comps
    assert "db_license" in comps
    assert comps["db_license"]["gcp_sku_id"] == "F685-956C-2D64"
    assert comps["db_license"]["unit_multiplier"] == 32.0

    byol_row = {
        "aws_li_key": "rds_byol_1",
        "product": "Relational Database Service",
        "usage_type": "Amazon Relational Database Service for SQL Server SE (BYOL)",
        "operation": "db.m5.8xlarge Single-AZ instance hour running SQL Server SE (BYOL)",
        "database_engine": "SQL Server SE",
        "deployment_option": "Single-AZ",
        "instance_type": "db.m5.8xlarge",
        "instance_vcpus": 32,
        "gcp_region": "asia-south1",
        "aws_amortized_cost": 2500.0,
    }
    byol_res = map_db_row(byol_row, li_parsed)
    byol_comps = {e["component"] for e in byol_res}
    assert "db_license" not in byol_comps


def test_eks_extended_support_maps_to_extended_sku_not_base():
    eks_ext_row = {
        "aws_li_key": "eks_ext_1",
        "product": "Elastic Container Service for Kubernetes",
        "usage_type": "Amazon Elastic Container Service for Kubernetes ExtendedSupport",
        "operation": "Amazon EKS extended support usage in Asia Pacific (Singapore)",
        "unit": "Hrs",
        "gcp_region": "asia-southeast1",
        "total_usage": 5040.0,
        "aws_amortized_cost": 2520.0,
    }
    res = map_flat_hourly([eks_ext_row])
    assert len(res) == 1
    if res[0]["strategy"] == "map":
        assert "Extended Period" in res[0]["gcp_sku_name"]
    else:
        assert res[0]["passthrough_reason"] == "no_gcp_equivalent"
