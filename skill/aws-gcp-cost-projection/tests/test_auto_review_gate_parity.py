"""Parity: the Go no_illegal_passthroughs gate SQL and auto_review.py must pick
the same rows (gate rows are always flagged for the Phase 3 LLM).

The real gate SQL is dumped from Go (TestDumpIllegalPassthroughSQL) and run on a
small DuckDB fixture alongside auto_review.py (run as a subprocess in a temp job
dir). If `go` is unavailable the Go-dependent test is skipped; the pure-Python
predicate test still runs.
"""
import json
import os
import shutil
import subprocess
import sys

import duckdb
import pytest

SKILL = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(SKILL, "..", ".."))
sys.path.insert(0, os.path.join(SKILL, "scripts"))

import passthrough_reasons as pr  # noqa: E402

# (key, product, strategy, reason, note, cost, is_workload, expect_gate)
ROWS = [
    ("defect_rds",   "Amazon Relational Database Service", "passthrough", "unresolved_sku", None, 100.0, True, True),
    ("unclassified", "Amazon Elastic Compute Cloud",       "passthrough", "unclassified",   None, 100.0, True, True),
    ("null_reason",  "Amazon Elastic Block Store",         "passthrough", None,             None, 100.0, True, True),
    ("empty_reason", "Amazon ElastiCache",                 "passthrough", "  ",             None, 100.0, True, True),
    ("unknown_val",  "Amazon Simple Storage Service",      "passthrough", "totally_new",    None, 100.0, True, True),
    ("tiny_defect",  "Amazon Simple Storage Service",      "passthrough", "llm_dropped",    None, 0.5,   True, True),
    ("intent_s3",    "Amazon Simple Storage Service",      "passthrough", "unit_model_mismatch", None, 100.0, True, False),
    ("intent_ec2",   "Amazon Elastic Compute Cloud",       "passthrough", "no_gcp_equivalent",   None, 100.0, True, False),
    ("forced",       "Amazon Elastic Compute Cloud",       "passthrough", None, "[forced via assumption] x", 100.0, True, False),
    ("nat",          "Amazon Elastic Compute Cloud NatGateway", "passthrough", "unclassified", None, 100.0, True, False),
    ("nonworkload",  "Amazon Relational Database Service", "passthrough", "unclassified", None, 100.0, False, False),
    ("out_of_scope", "Amazon CloudWatch",                  "passthrough", "unclassified", None, 100.0, True, False),
    ("mapped",       "Amazon Relational Database Service", "map",         None,            None, 100.0, True, False),
    # no_rate_in_region is only a valid claim with a real gcp_region.
    ("nrr_paris",    "Amazon Elastic Compute Cloud",       "passthrough", "no_rate_in_region", None, 100.0, True, False),
    ("nrr_global",   "Amazon Elastic Compute Cloud",       "passthrough", "no_rate_in_region", None, 100.0, True, True),
    ("nrr_GLOBAL",   "Amazon Relational Database Service", "passthrough", "no_rate_in_region", None, 100.0, True, True),
    ("nrr_null",     "Amazon Simple Storage Service",      "passthrough", "no_rate_in_region", None, 100.0, True, True),
    ("nrr_empty",    "Amazon Elastic Block Store",         "passthrough", "no_rate_in_region", None, 100.0, True, True),
    ("nrr_unknown",  "Amazon ElastiCache",                 "passthrough", "no_rate_in_region", None, 100.0, True, True),
    ("nrr_nonwl",    "Amazon Elastic Compute Cloud",       "passthrough", "no_rate_in_region", None, 100.0, False, False),
    ("nrr_nat",      "Amazon Elastic Compute Cloud NatGateway", "passthrough", "no_rate_in_region", None, 100.0, True, False),
]
# per-row gcp_region override (default europe-west9)
REGION = {"nrr_global": "global", "nrr_GLOBAL": " Global ", "nrr_null": None,
          "nrr_empty": "  ", "nrr_unknown": "Unknown", "nrr_nonwl": "global", "nrr_nat": "global"}


def _build_db(path):
    con = duckdb.connect(path)
    con.execute("""CREATE TABLE aws_li_catalog(aws_li_key VARCHAR, product VARCHAR, usage_type VARCHAR,
        operation VARCHAR, aws_amortized_cost DOUBLE, aws_region VARCHAR, gcp_region VARCHAR,
        is_workload BOOLEAN, instance_type VARCHAR)""")
    con.execute("""CREATE TABLE aws_li_to_gcp_li(aws_li_key VARCHAR, strategy VARCHAR, passthrough_reason VARCHAR,
        projection_note VARCHAR, gcp_service VARCHAR, gcp_sku_name VARCHAR, gcp_sku_id VARCHAR,
        component VARCHAR, unit_multiplier DOUBLE, mapping_confidence DOUBLE, needs_reprice BOOLEAN)""")
    for key, prod, strat, reason, note, cost, wl, _ in ROWS:
        con.execute("INSERT INTO aws_li_catalog VALUES (?,?,?,?,?,?,?,?,NULL)",
                    [key, prod, "ut", "op", cost, "Europe (Paris)", REGION.get(key, "europe-west9"), wl])
        con.execute("INSERT INTO aws_li_to_gcp_li VALUES (?,?,?,?,NULL,NULL,%s,NULL,1.0,0.5,FALSE)"
                    % ("'AAAA-BBBB-CCCC'" if strat == "map" else "NULL"),
                    [key, strat, reason, note])
    con.close()


def _expected():
    return {r[0] for r in ROWS if r[7]}


def _run_auto_review(job_dir):
    env = dict(os.environ, SKILL_DIR=SKILL)
    env.pop("PYTHONPATH", None)
    r = subprocess.run([sys.executable, os.path.join(SKILL, "scripts", "auto_review.py")],
                       cwd=job_dir, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    with open(os.path.join(job_dir, "review_candidates.json")) as f:
        flagged = set(json.load(f).keys())
    with open(os.path.join(job_dir, "review_flags.md")) as f:
        md = f.read()
    return flagged, md


@pytest.fixture()
def job_dir(tmp_path):
    d = tmp_path / "job"
    (d / "projection-audit").mkdir(parents=True)
    _build_db(str(d / "projection-audit" / "projection.duckdb"))
    return str(d)


def _gate_sql(tmp_path):
    if not shutil.which("go"):
        pytest.skip("go toolchain not available")
    out = tmp_path / "gate_sql.json"
    env = dict(os.environ, PASSTHROUGH_GATE_SQL_OUT=str(out))
    r = subprocess.run(["go", "test", "./internal/jobs/", "-run", "TestDumpIllegalPassthroughSQL", "-count=1"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not out.exists():
        pytest.skip("could not run Go dump test: " + (r.stdout + r.stderr)[-300:])
    return json.loads(out.read_text())


def test_python_predicate_flags_expected_rows(job_dir):
    con = duckdb.connect(os.path.join(job_dir, "projection-audit", "projection.duckdb"))
    sys.path.insert(0, os.path.join(SKILL, "scripts"))
    import auto_review
    got = {r[0] for r in con.execute(
        "SELECT c.aws_li_key FROM aws_li_catalog c JOIN aws_li_to_gcp_li m USING(aws_li_key) WHERE "
        + auto_review.gate_predicate_sql()).fetchall()}
    assert got == _expected()


def test_gate_sql_and_auto_review_select_same_rows(job_dir, tmp_path):
    sql = _gate_sql(tmp_path)
    con = duckdb.connect(os.path.join(job_dir, "projection-audit", "projection.duckdb"), read_only=True)
    gate_keys = {r[0] for r in con.execute(sql["keys_sql"]).fetchall()}
    assert con.execute(sql["count_sql"]).fetchone()[0] == len(gate_keys)
    con.close()
    assert gate_keys == _expected()

    flagged, md = _run_auto_review(job_dir)
    # Every row the gate counts is flagged, so the LLM is never asked about an unseen row.
    assert gate_keys <= flagged
    # Intentional / operator-forced / non-workload / mapped rows are not flagged.
    # (nat / out_of_scope may appear via the broader materiality-based review set.)
    for k in ("intent_s3", "intent_ec2", "forced", "nonworkload", "mapped"):
        assert k not in flagged
    # Per-row context needed for region-correct SKU picking is shown.
    assert "europe-west9" in md and "Europe (Paris)" in md and "passthrough_reason" in md


def test_intentional_reasons_come_from_json():
    assert "unit_model_mismatch" in pr.INTENTIONAL_REASONS
    assert "unclassified" in pr.DEFECT_REASONS
