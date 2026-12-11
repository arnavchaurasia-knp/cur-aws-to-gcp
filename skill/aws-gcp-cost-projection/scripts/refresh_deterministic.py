#!/usr/bin/env python3
"""Deterministic-only refresh path (M0).

Re-runs deterministic mappers (apply_static_mappings.py), merges updated
deterministic rows into gcp_mapping while preserving existing LLM-authored rows,
guards against deterministic coverage regression, and re-runs apply_rates.py +
render_report.py without invoking any LLM / agy call.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

import duckdb

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))


def _deterministic_coverage(conn: duckdb.DuckDBPyConnection) -> int:
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM gcp_mapping "
            "WHERE strategy IN ('map', 'ignore') "
            "  AND COALESCE(mapping_source, '') NOT LIKE 'llm%'"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def refresh_deterministic(db_path: str, out_html: str | None = None) -> int:
    if not os.path.exists(db_path):
        print(f"ERROR: DuckDB not found: {db_path}", file=sys.stderr)
        return 1

    con = duckdb.connect(db_path, read_only=True)
    before_cov = _deterministic_coverage(con)
    con.close()

    py = sys.executable
    steps = [
        [py, os.path.join(_SCRIPTS_DIR, "apply_static_mappings.py"), db_path],
        [py, os.path.join(_SCRIPTS_DIR, "merge_mappings.py"), db_path, "--deterministic-only"],
    ]
    for cmd in steps:
        res = subprocess.run(cmd, cwd=os.path.dirname(os.path.dirname(db_path)))
        if res.returncode != 0:
            # Fallback if merge_mappings.py does not accept --deterministic-only
            if "--deterministic-only" in cmd:
                res = subprocess.run(cmd[:-1], cwd=os.path.dirname(os.path.dirname(db_path)))
            if res.returncode != 0:
                print(f"ERROR: Step failed: {' '.join(cmd)}", file=sys.stderr)
                return res.returncode

    con = duckdb.connect(db_path, read_only=True)
    after_cov = _deterministic_coverage(con)
    con.close()
    if before_cov > 0 and after_cov < before_cov:
        print(
            f"ERROR: Deterministic coverage dropped ({before_cov} -> {after_cov}); aborting refresh.",
            file=sys.stderr,
        )
        return 1

    tail_steps = [
        [py, os.path.join(_SCRIPTS_DIR, "apply_rates.py"), db_path],
        [py, os.path.join(_SCRIPTS_DIR, "render_report.py"), db_path]
        + ([out_html] if out_html else []),
    ]
    for cmd in tail_steps:
        res = subprocess.run(cmd, cwd=os.path.dirname(os.path.dirname(db_path)))
        if res.returncode != 0:
            print(f"ERROR: Step failed: {' '.join(cmd)}", file=sys.stderr)
            return res.returncode

    print(f"Deterministic refresh complete (coverage: {before_cov} -> {after_cov} rows).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh deterministic projection rows without LLM/agy.")
    parser.add_argument("db_path", help="Path to projection.duckdb")
    parser.add_argument("--deterministic-only", action="store_true", default=True, help="Run deterministic-only refresh")
    parser.add_argument("--out-html", default=None, help="Optional HTML output path")
    args = parser.parse_args()
    return refresh_deterministic(args.db_path, out_html=args.out_html)


if __name__ == "__main__":
    raise SystemExit(main())
