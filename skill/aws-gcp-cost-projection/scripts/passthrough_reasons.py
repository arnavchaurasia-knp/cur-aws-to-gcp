#!/usr/bin/env python3
"""Single source of truth for passthrough reason codes.

Loads data/passthrough_reasons.json and exposes the enum plus the
intentional/defect split. Import this instead of hardcoding reason strings.

This module is layer 1 of an ISOLATED passthrough-reason pipeline. Before
adding any new mechanism that stamps or re-infers passthrough_reason, read
"Passthrough-reason pipeline is ISOLATED" in AGENTS.md — stamping belongs in
apply_static_mappings.py (mapping time) / passthrough_enforcer.py (operator
forced) / merge_mappings.py (validation), not in a new wrapper or choke-point.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config_loader import load_data_config as _cfg

_CFG = _cfg("passthrough_reasons") or {}
REASONS = _CFG.get("reasons", {})
DEFECT_BUDGET_PCT = float(_CFG.get("defect_passthrough_budget_pct", 5.0))

VALID_REASONS = frozenset(REASONS.keys())
INTENTIONAL_REASONS = frozenset(
    k for k, v in REASONS.items() if v.get("kind") == "intentional"
)
DEFECT_REASONS = frozenset(
    k for k, v in REASONS.items() if v.get("kind") == "defect"
)
UNCLASSIFIED = "unclassified"


def is_valid(reason) -> bool:
    return reason in VALID_REASONS


def resolve_reason(reason: str | None, default: str = UNCLASSIFIED) -> str:
    """Normalize and validate a passthrough reason code.
    Returns reason if valid, else default."""
    if reason and reason in VALID_REASONS:
        return reason
    return default


def is_intentional(reason: str | None) -> bool:
    """Return True if reason is declared as an intentional passthrough."""
    return reason in INTENTIONAL_REASONS


def is_defect(reason: str | None) -> bool:
    """Return True if reason is declared as a defect passthrough."""
    return reason in DEFECT_REASONS


def kind(reason) -> str:
    """Return 'intentional', 'defect', or 'unknown'."""
    return REASONS.get(reason, {}).get("kind", "unknown")


def sql_in_list(reasons) -> str:
    """Return a SQL literal list, e.g. "'a', 'b'". Safe: keys are from our own
    JSON file and are validated identifiers, never user input."""
    safe = [r for r in sorted(reasons) if r.replace("_", "").isalnum()]
    return ", ".join("'" + r + "'" for r in safe) or "''"
