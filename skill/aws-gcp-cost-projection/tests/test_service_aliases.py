"""data/service_aliases.json: every canonical name is a real catalog service and
merge_mappings applies it (and only it) without changing the priced product."""
import json
import os
import sys

import duckdb
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import merge_mappings
from resolve_sku import get_valid_catalog_services

ALIASES_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "service_aliases.json")


def _merge(tmp_path, monkeypatch, rows, manifest=None, group="misc"):
    monkeypatch.setenv("JOB_DIR", str(tmp_path))
    audit = tmp_path / "projection-audit"
    audit.mkdir()
    db = str(audit / "projection.duckdb")
    mdir = tmp_path / "mappings"
    mdir.mkdir()
    con = duckdb.connect(db)
    con.execute("CREATE TABLE aws_li_catalog (aws_li_key TEXT PRIMARY KEY, product TEXT, mechanic_group TEXT, aws_amortized_cost DOUBLE)")
    for r in rows:
        con.execute("INSERT INTO aws_li_catalog VALUES (?, 'p', ?, 100.0)", [r["aws_li_key"], group])
    con.close()
    (mdir / f"{group}_mappings.json").write_text(json.dumps(rows))
    if manifest is not None:
        (tmp_path / "phase2_manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(sys, "argv", ["merge_mappings.py", db, str(mdir)])
    with pytest.raises(SystemExit) as ex:
        merge_mappings.main()
    assert ex.value.code == 0
    con = duckdb.connect(db)
    out = {r[0]: r for r in con.execute(
        "SELECT aws_li_key, gcp_service, strategy, passthrough_reason, decided_by, mapper_note FROM aws_li_to_gcp_li").fetchall()}
    con.close()
    return out


def test_every_canonical_name_exists_in_catalog():
    services = get_valid_catalog_services()
    if not services:
        pytest.skip("catalog unavailable")
    data = json.load(open(ALIASES_PATH, encoding="utf-8"))
    assert "_meta" in data
    for alias, canon in data.items():
        if alias.startswith("_"):
            continue
        assert alias == alias.strip().lower(), alias
        assert canon in services, f"{alias!r} -> {canon!r} not in catalog"
    assert not any("valkey" in a for a in data), "Valkey must not be aliased"


def test_loader_honours_skill_dir(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "service_aliases.json").write_text(
        json.dumps({"_meta": {}, "Foo Svc": "Bar"}))
    monkeypatch.setenv("SKILL_DIR", str(tmp_path))
    assert merge_mappings.load_service_aliases() == {"foo svc": "Bar"}


def test_cloud_kms_resolves_and_valkey_stays_downgraded(tmp_path, monkeypatch, capsys):
    if not get_valid_catalog_services():
        pytest.skip("catalog unavailable")
    out = _merge(tmp_path, monkeypatch, [
        {"aws_li_key": "k_kms", "strategy": "map", "gcp_service": "Cloud KMS", "unit_multiplier": 1.0},
        {"aws_li_key": "k_vk", "strategy": "map", "gcp_service": "Memorystore for Valkey", "unit_multiplier": 1.0},
    ])
    assert out["k_kms"][1] == "Cloud Key Management Service (KMS)"
    assert out["k_kms"][2] == "map"
    assert out["k_kms"][3] is None
    err = capsys.readouterr().err
    assert "[merge-validate] kind=service_aliased key=k_kms" in err
    assert "service-alias" not in (out["k_kms"][5] or "")

    assert out["k_vk"][2] == "passthrough"
    assert out["k_vk"][3] == "unresolved_sku"
    assert out["k_vk"][4] == "merge_mappings.py"
    assert "kind=service_downgrade key=k_vk" in err
    assert "downgraded" not in (out["k_vk"][5] or "")
