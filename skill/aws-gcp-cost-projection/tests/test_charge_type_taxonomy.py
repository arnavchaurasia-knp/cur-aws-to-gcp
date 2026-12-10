#!/usr/bin/env python3
"""Tests for Piece 1: charge_type_taxonomy.json and check_egress_strategy_invariant."""
import os
import sys
import duckdb

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from config_loader import load_data_config
from validate_fix import check_egress_strategy_invariant


def test_charge_type_taxonomy_loaded():
    tax = load_data_config("charge_type_taxonomy")
    assert "families" in tax
    nt = tax["families"]["network_transfer"]
    assert "data_transfer" in nt["members"]
    assert set(nt["exempt_components"]) == {"nat", "cdn", "gwlb"}
    ma = tax["families"]["metered_analysis"]
    assert "guardduty" in ma["members"]
    assert "detective" in ma["members"]


def test_egress_gate_ignores_metered_analysis_bytes_and_flags_data_transfer():
    con = duckdb.connect(":memory:")
    con.execute("""
        CREATE TABLE aws_li_catalog (
            aws_li_key VARCHAR PRIMARY KEY,
            product VARCHAR,
            usage_type VARCHAR,
            operation VARCHAR,
            aws_amortized_cost DOUBLE,
            is_workload BOOLEAN,
            mechanic_group VARCHAR
        );
        CREATE TABLE aws_li_to_gcp_li (
            aws_li_key VARCHAR,
            strategy VARCHAR,
            gcp_sku_id VARCHAR,
            component VARCHAR,
            rate_source VARCHAR
        );
    """)

    # 1. GuardDuty row ending in -Bytes set to passthrough -> must NOT be flagged
    con.execute("""
        INSERT INTO aws_li_catalog VALUES (
            'gd1', 'Amazon GuardDuty', 'APS1-PaidEventsAnalyzed-Bytes', 'Analyze',
            50.0, TRUE, 'guardduty'
        );
        INSERT INTO aws_li_to_gcp_li VALUES (
            'gd1', 'passthrough', NULL, 'security', NULL
        );
    """)

    # 2. Actual data_transfer row set to passthrough -> MUST be flagged
    con.execute("""
        INSERT INTO aws_li_catalog VALUES (
            'dt1', 'Amazon EC2', 'USE1-DataTransfer-Out-Bytes', 'Transfer',
            100.0, TRUE, 'data_transfer'
        );
        INSERT INTO aws_li_to_gcp_li VALUES (
            'dt1', 'passthrough', NULL, 'transfer', NULL
        );
    """)

    # 3. Exempt component (nat) in data_transfer set to passthrough -> must NOT be flagged
    con.execute("""
        INSERT INTO aws_li_catalog VALUES (
            'nat1', 'Amazon VPC', 'USE1-NatGateway-Bytes', 'NatGateway',
            25.0, TRUE, 'data_transfer'
        );
        INSERT INTO aws_li_to_gcp_li VALUES (
            'nat1', 'passthrough', NULL, 'nat', NULL
        );
    """)

    violations = check_egress_strategy_invariant(con)
    assert len(violations) == 1
    assert violations[0]["aws_li_key"] == "dt1"
    con.close()
