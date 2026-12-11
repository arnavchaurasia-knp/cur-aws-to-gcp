"""Unit tests for WORKORDER_passthrough_parity_and_report_staleness (D1-D4, M0)."""
import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_d1_windows_and_sql_license_scale_per_vcpu():
    import apply_static_mappings as asm

    rows = [
        {
            "aws_li_key": "win-1vcpu",
            "product": "Amazon Elastic Compute Cloud",
            "usage_type": "APN1-BoxUsage:t3.micro",
            "operation": "RunInstances:0002",
            "instance_type": "t3.micro",
            "instance_vcpus": 1,
            "instance_ram_gb": 1.0,
            "gcp_region": "asia-northeast1",
        },
        {
            "aws_li_key": "win-48vcpu",
            "product": "Amazon Elastic Compute Cloud",
            "usage_type": "APN1-BoxUsage:r5.12xlarge",
            "operation": "RunInstances:0002",
            "instance_type": "r5.12xlarge",
            "gcp_region": "asia-northeast1",
        },
        {
            "aws_li_key": "winsql-16vcpu",
            "product": "Amazon Elastic Compute Cloud",
            "usage_type": "APN1-BoxUsage:r5.4xlarge",
            "operation": "RunInstances:0006",
            "instance_type": "r5.4xlarge",
            "gcp_region": "asia-northeast1",
        },
    ]
    # Use explicit Windows + SQL product string on winsql-16vcpu
    rows[2]["product"] = "Amazon Elastic Compute Cloud (SQL Server Standard)"
    out = asm.map_compute_windows(rows)

    lic_1 = next(x for x in out if x["aws_li_key"] == "win-1vcpu" and x["component"] == "license")
    lic_48 = next(x for x in out if x["aws_li_key"] == "win-48vcpu" and x["component"] == "license")
    assert lic_48["unit_multiplier"] == 48.0
    assert lic_48["unit_multiplier"] == 24.0 * lic_1["unit_multiplier"] or lic_1["unit_multiplier"] in (1.0, 2.0)

    sql_16 = next(x for x in out if x["aws_li_key"] == "winsql-16vcpu" and x["component"] == "sql_license")
    assert sql_16["gcp_sku_id"] == "F685-956C-2D64"
    assert sql_16["unit_multiplier"] == 16.0


def test_d2_zero_gcp_equivalent_usage_types_route_to_ignore():
    import classify_mechanics as cm
    import apply_static_mappings as asm

    samples = [
        {"aws_li_key": "d2-s3", "product": "Amazon Simple Storage Service", "usage_type": "APN1-TagStorage-TagHrs", "operation": "TagStorage", "unit": "TagHrs", "aws_amortized_cost": 1353.13, "gcp_region": "asia-northeast1"},
        {"aws_li_key": "d2-r53", "product": "Amazon Route 53", "usage_type": "APN1-ResolverNetworkInterface-SecurityEnabled", "operation": "Resolver", "unit": "Hrs", "aws_amortized_cost": 1169.97, "gcp_region": "asia-northeast1"},
        {"aws_li_key": "d2-kin", "product": "Amazon Kinesis", "usage_type": "APN1-OnDemandStreamHr", "operation": "OnDemandStreamHr", "unit": "Hrs", "aws_amortized_cost": 149.76, "gcp_region": "asia-northeast1"},
        {"aws_li_key": "d2-cw", "product": "AmazonCloudWatch", "usage_type": "APN1-GetMetricData", "operation": "GetMetricData", "unit": "Requests", "aws_amortized_cost": 142.43, "gcp_region": "asia-northeast1"},
    ]
    for r in samples:
        r.setdefault("line_item_type", "Usage")
        r.setdefault("pricing_model", "OnDemand")
        r.setdefault("canonical", "")
        assert cm._is_gcp_free_usage_type(r), f"Expected free usage_type match for {r['usage_type']}"

    mapped = asm.map_ignore(samples)
    assert len(mapped) == 4
    for m in mapped:
        assert m["strategy"] == "ignore"
        assert m["unit_multiplier"] == 0.0
        assert "cloud.google.com/" in m["projection_note"]


def test_d3_ecr_and_eks_map_deterministically():
    import classify_mechanics as cm
    import apply_static_mappings as asm

    ecr_row = {
        "aws_li_key": "ecr-1",
        "product": "Amazon EC2 Container Registry (ECR)",
        "product_code": "AmazonEC2ContainerRegistry",
        "usage_type": "APN1-TimedStorage-ByteHrs",
        "operation": "TimedStorage-ByteHrs",
        "unit": "GB-Mo",
        "line_item_type": "Usage",
        "pricing_model": "OnDemand",
        "canonical": "ecr",
        "aws_amortized_cost": 50.0,
        "gcp_region": "asia-northeast1",
    }
    ecr_out, _ = asm.map_object_storage([ecr_row])
    assert len(ecr_out) == 1
    assert ecr_out[0]["strategy"] == "map"
    assert ecr_out[0]["gcp_service"] == "Artifact Registry"
    assert ecr_out[0]["gcp_sku_name"] == "Artifact Registry Storage"

    eks_row = {
        "aws_li_key": "eks-1",
        "product": "Amazon Elastic Container Service for Kubernetes",
        "usage_type": "APN1-CreateOperation",
        "operation": "CreateCluster",
        "unit": "Hours",
        "gcp_region": "asia-northeast1",
    }
    eks_out = asm.map_flat_hourly([eks_row])
    assert len(eks_out) == 1
    assert eks_out[0]["strategy"] == "map"
    assert eks_out[0]["gcp_service"] == "Kubernetes Engine"
    assert eks_out[0]["gcp_sku_name"] == "Zonal Kubernetes Clusters"


def test_d4_efs_assumption_and_scc_intentional_note():
    import apply_static_mappings as asm
    import config_loader as cfg

    assump = cfg.load_assumptions()
    assert assump.get("efs_filestore_min_tb") == 1.0

    efs_out = asm.map_efs([{
        "aws_li_key": "efs-1",
        "product": "Amazon Elastic File System",
        "usage_type": "APN1-TimedStorage-ByteHrs",
        "operation": "Storage",
        "gcp_region": "asia-northeast1",
    }])
    assert len(efs_out) == 1
    assert "efs_filestore_min_tb" in efs_out[0]["projection_note"]

    gd_out = asm.map_guardduty([{
        "aws_li_key": "gd-1",
        "product": "Amazon GuardDuty",
        "usage_type": "APN1-PaidEventsAnalyzed",
        "gcp_region": "asia-northeast1",
    }])
    assert gd_out[0]["strategy"] == "passthrough"
    assert gd_out[0]["passthrough_reason"] == "unit_model_mismatch"
    assert "quote-priced" in gd_out[0]["projection_note"]


def test_m0_provenance_stamp_and_deterministic_refresh_exists():
    import config_loader as cfg
    import refresh_deterministic as rd

    prov = cfg.get_provenance_stamp()
    assert prov["git_sha"]
    assert prov["catalog_version"]
    assert prov["generated_at"].endswith("Z")
    assert callable(rd.refresh_deterministic)
