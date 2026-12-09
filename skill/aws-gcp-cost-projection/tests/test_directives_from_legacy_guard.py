"""directives_from_legacy: review overrides are never dropped silently, and
overrides for keys outside review_candidates.json are rejected (same rule as
apply_review_fixes.py)."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from directives_from_legacy import convert_legacy_to_directives, override_in_flagged_set


def _job(tmp_path, fixes, cands=None):
    (tmp_path / "review_fixes.json").write_text(json.dumps(fixes))
    if cands is not None:
        (tmp_path / "review_candidates.json").write_text(json.dumps(cands))
    return str(tmp_path)


def _diag_codes(tmp_path, monkeypatch=None):
    p = tmp_path / "projection-audit" / "diagnostics.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_flagged_set_helper_matches_apply_review_fixes_rule():
    assert override_in_flagged_set({}, "x")            # no candidates -> unrestricted
    assert override_in_flagged_set({"x": {}}, "x")
    assert not override_in_flagged_set({"y": {}}, "x")


def test_empty_override_is_loud(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOB_DIR", str(tmp_path))
    job = _job(tmp_path, [{"aws_li_key": "k1", "decision": "override", "reason": "r"}])
    assert convert_legacy_to_directives(job) == []
    assert "WARNING review override for k1 ignored" in capsys.readouterr().err
    assert any(d["code"] == "legacy_override_dropped" and d["rows"] == 1 for d in _diag_codes(tmp_path))


def test_out_of_flagged_set_override_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOB_DIR", str(tmp_path))
    job = _job(
        tmp_path,
        [{"aws_li_key": "bad", "decision": "override", "gcp_service": "Compute Engine"},
         {"aws_li_key": "good", "decision": "override", "gcp_service": "Compute Engine"}],
        cands={"good": {"candidate": {}}},
    )
    ds = convert_legacy_to_directives(job)
    assert [d.selector["aws_li_keys"] for d in ds] == [["good"]]
    assert "bad was never flagged" in capsys.readouterr().err
    assert any(d["code"] == "legacy_override_rejected" and d["rows"] == 1 for d in _diag_codes(tmp_path))


def test_no_candidates_file_means_no_restriction(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_DIR", str(tmp_path))
    job = _job(tmp_path, [{"aws_li_key": "any", "decision": "override", "gcp_service": "Cloud SQL"}])
    assert len(convert_legacy_to_directives(job)) == 1
