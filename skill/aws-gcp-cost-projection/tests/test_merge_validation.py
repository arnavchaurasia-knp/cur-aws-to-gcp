"""merge_mappings merge-time validation: findings are logged, summarised as ONE
[diag] per kind, owned by merge_mappings.py, and never change the exit code."""
import json
import os
import sys

import duckdb
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import merge_mappings
from resolve_sku import get_valid_catalog_services, get_valid_catalog_skus, get_catalog_connection


def _setup(tmp_path, monkeypatch, rows, group="misc", manifest=None):
    monkeypatch.setenv("JOB_DIR", str(tmp_path))
    audit = tmp_path / "projection-audit"
    audit.mkdir(exist_ok=True)
    db = str(audit / "projection.duckdb")
    mdir = tmp_path / "mappings"
    mdir.mkdir(exist_ok=True)
    con = duckdb.connect(db)
    con.execute("CREATE TABLE aws_li_catalog (aws_li_key TEXT PRIMARY KEY, product TEXT, mechanic_group TEXT, aws_amortized_cost DOUBLE)")
    for r in rows:
        con.execute("INSERT INTO aws_li_catalog VALUES (?, 'p', ?, 250.0)", [r["aws_li_key"], group])
    con.close()
    (mdir / f"{group}_mappings.json").write_text(json.dumps(rows))
    if manifest is not None:
        (tmp_path / "phase2_manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(sys, "argv", ["merge_mappings.py", db, str(mdir)])
    return db


def _run(db):
    with pytest.raises(SystemExit) as ex:
        merge_mappings.main()
    assert ex.value.code == 0
    con = duckdb.connect(db)
    out = {r[0]: r for r in con.execute(
        "SELECT aws_li_key, gcp_service, strategy, passthrough_reason, decided_by, mapper_note, gcp_sku_id "
        "FROM aws_li_to_gcp_li").fetchall()}
    con.close()
    return out


def _diags(tmp_path):
    p = tmp_path / "projection-audit" / "diagnostics.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


needs_catalog = pytest.mark.skipif(not get_valid_catalog_services(), reason="catalog unavailable")


@needs_catalog
def test_downgrade_is_owned_and_single_diag_event(tmp_path, monkeypatch, capsys):
    rows = [
        {"aws_li_key": f"k{i}", "strategy": "map", "gcp_service": "Memorystore for Valkey", "unit_multiplier": 1.0}
        for i in range(3)
    ] + [{"aws_li_key": "kf", "strategy": "map", "gcp_service": "Compute Engine",
          "gcp_sku_id": "ZZZZ-FAKE-SKU0", "unit_multiplier": 1.0}]
    db = _setup(tmp_path, monkeypatch, rows)
    out = _run(db)
    err = capsys.readouterr().err
    for i in range(3):
        r = out[f"k{i}"]
        assert (r[2], r[3], r[4]) == ("passthrough", "unresolved_sku", "merge_mappings.py")
    assert out["kf"][2] == "passthrough" and out["kf"][3] == "unresolved_sku" and out["kf"][6] is None
    assert "[merge-validate] kind=service_downgrade key=k0" in err
    assert "kind=sku_unknown key=kf" in err
    # internal tags never reach mapper_note (rendered in the customer report)
    for k in ("k0", "k1", "k2", "kf"):
        assert not out[k][5] or "[" not in out[k][5], out[k][5]
    assert "src=misc_mappings.json" in err

    ev = [d for d in _diags(tmp_path) if d["code"] == "merge_service_downgrade"]
    assert len(ev) == 1
    assert ev[0]["rows"] == 3 and ev[0]["usd"] == 750.0
    assert len([d for d in _diags(tmp_path) if d["code"] == "merge_sku_unknown"]) == 1


@needs_catalog
def test_sku_service_is_authoritative_over_bad_name(tmp_path, monkeypatch):
    conn = get_catalog_connection()
    sku = next(iter(s for s in get_valid_catalog_skus()
                    if conn.execute("SELECT service_name FROM skus WHERE sku_id=?", [s]).fetchone()[0] == "Secret Manager"), None)
    if not sku:
        pytest.skip("no Secret Manager sku")
    db = _setup(tmp_path, monkeypatch, [
        {"aws_li_key": "k1", "strategy": "map", "gcp_service": "Made Up Secrets Thing",
         "gcp_sku_id": sku, "unit_multiplier": 1.0}])
    out = _run(db)
    assert out["k1"][1] == "Secret Manager" and out["k1"][2] == "map"
    assert any(d["code"] == "merge_service_from_sku" for d in _diags(tmp_path))


@needs_catalog
def test_region_mismatch_is_reported_not_changed(tmp_path, monkeypatch, capsys):
    conn = get_catalog_connection()
    valid = get_valid_catalog_skus()
    row = conn.execute(
        "SELECT sku_id FROM skus WHERE service_name='Compute Engine' AND len(service_regions)=1 "
        "AND service_regions[1] <> 'global' LIMIT 50").fetchall()
    sku = next((r[0] for r in row if r[0] in valid), None)
    if not sku:
        pytest.skip("no single-region sku")
    only = conn.execute("SELECT service_regions[1] FROM skus WHERE sku_id=?", [sku]).fetchone()[0]
    other = "us-central1" if only != "us-central1" else "europe-west1"
    db = _setup(tmp_path, monkeypatch, [
        {"aws_li_key": "k1", "strategy": "map", "gcp_service": "Compute Engine",
         "gcp_sku_id": sku, "gcp_region": other, "unit_multiplier": 1.0}])
    out = _run(db)
    assert out["k1"][2] == "map" and out["k1"][6] == sku
    assert "kind=region_mismatch key=k1" in capsys.readouterr().err
    assert any(d["code"] == "merge_region_mismatch" for d in _diags(tmp_path))


def test_invalid_reason_logged_and_mapped_row_reason_null(tmp_path, monkeypatch, capsys):
    db = _setup(tmp_path, monkeypatch, [
        {"aws_li_key": "k1", "strategy": "passthrough", "passthrough_reason": "bogus",
         "gcp_service": "Compute Engine", "unit_multiplier": 1.0},
        {"aws_li_key": "k2", "strategy": "map", "passthrough_reason": "no_gcp_equivalent",
         "gcp_service": "Compute Engine", "unit_multiplier": 1.0},
    ], manifest={"misc": {"needs_llm": False}})  # deterministic file: reasons are kept
    out = _run(db)
    assert out["k1"][3] == "unclassified"
    assert out["k2"][3] is None
    assert "kind=reason_invalid key=k1" in capsys.readouterr().err
    assert any(d["code"] == "merge_reason_invalid" for d in _diags(tmp_path))
