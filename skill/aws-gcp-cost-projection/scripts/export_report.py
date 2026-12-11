#!/usr/bin/env python3
"""Export projection data as XLSX, CSV, or JSON."""
import csv
import datetime
import hashlib
import json
import os
import sys

import duckdb
from config_loader import load_report_settings, load_assumptions, get_provenance_stamp
from assumptions_impact import load_assumption_impact
from currency_utils import load_currency_info
from license_split import get_aws_license_split
from schema_contract import mapping_columns, catalog_columns, require_columns


def _augment_aws_license_split(headers, rows, cur_sym):
    """Insert AWS 'instance + license' split columns (L-5) so CSV/XLSX match the HTML
    report. Uses the shared license_fraction logic; splits the row's AWS cost into
    aws_instance_cost + aws_license_cost. Rows with no authoritative fraction keep the
    full AWS cost as the instance cost and a blank license (never fabricated)."""
    headers = list(headers)
    try:
        aws_cost_idx = headers.index(f"AWS Cost{cur_sym}")
        inst_idx = headers.index("AWS Instance")
        licname_idx = headers.index("license_name")
    except ValueError:
        return headers, [list(r) for r in rows]  # expected columns absent — no-op

    ins_at = aws_cost_idx + 1
    headers[ins_at:ins_at] = [f"AWS Instance Cost{cur_sym}", f"AWS License Cost{cur_sym}"]

    out_rows = []
    for r in rows:
        r = list(r)
        itype = r[inst_idx]
        lic_name = r[licname_idx]
        aws_cost = r[aws_cost_idx]
        split = get_aws_license_split(itype, lic_name, aws_cost)
        if split:
            aws_base, aws_lic, _ = split
        else:
            aws_base, aws_lic = aws_cost, ""   # no fraction → full cost, blank license
        r[ins_at:ins_at] = [aws_base, aws_lic]
        out_rows.append(r)
    return headers, out_rows


def _augment_applied_directives(headers, rows, job_dir, conn):
    """Insert 'Refinement' column disclosing applied directive provenance per row (mirroring license-split symmetry)."""
    headers = list(headers)
    out_rows = [list(r) for r in rows]
    if conn is None:
        return headers, out_rows

    try:
        m_cols = mapping_columns(conn)
        if "applied_directives" not in m_cols:
            return headers, out_rows

        dir_map = {}
        directives_file = os.path.join(job_dir, "directives.json")
        if os.path.exists(directives_file):
            try:
                with open(directives_file, "r", encoding="utf-8") as f:
                    d_list = json.load(f)
                for d in d_list:
                    if isinstance(d, dict) and d.get("id"):
                        dir_map[d["id"]] = d.get("source_utterance") or d.get("id")
            except Exception:
                pass

        key_dirs = conn.execute("""
            SELECT aws_li_key, applied_directives
            FROM aws_li_to_gcp_li
            WHERE applied_directives IS NOT NULL AND applied_directives != '[]'
        """).fetchall()

        key_to_prov = {}
        for k, ad_json in key_dirs:
            try:
                ids = json.loads(ad_json) if isinstance(ad_json, str) else (ad_json or [])
                clauses = []
                for did in ids:
                    utt = dir_map.get(did, did)
                    clauses.append(f"Changed by your request: {utt} [id: {did}]")
                if clauses:
                    key_to_prov[k] = "; ".join(clauses)
            except Exception:
                pass

        if not key_to_prov:
            return headers, out_rows

        key_idx = headers.index("AWS Key") if "AWS Key" in headers else None

        headers.append("Refinement")
        for r in out_rows:
            prov = ""
            if key_idx is not None and key_idx < len(r):
                k = r[key_idx]
                prov = key_to_prov.get(k, "")
            r.append(prov)

        return headers, out_rows
    except Exception:
        return headers, out_rows

JOB_DIR = os.getcwd()
DB_PATH = os.path.join(JOB_DIR, "projection-audit", "projection.duckdb")


def _build_assumptions_table(job_dir: str, conn=None):
    """Build (headers, rows) for the Assumptions sheet/export, sourced from
    load_assumptions(job_dir) and load_assumption_impact() (C-3a)."""
    _data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
    defaults_path = os.path.join(_data_dir, "assumption-defaults.json")
    d_values = {}
    d_categories = {}
    if os.path.exists(defaults_path):
        try:
            with open(defaults_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            d_values = d.get("values", {})
            d_categories = d.get("categories", {})
        except Exception:
            pass

    active_values = load_assumptions(job_dir)
    impacts = load_assumption_impact()

    all_keys = sorted(set(list(d_values.keys()) + list(active_values.keys()) + list(impacts.keys())))
    headers = [
        "Assumption Key",
        "Category",
        "Active Value",
        "Default Value",
        "Is Custom",
        "Impacted Services",
        "Impacted Charge Types",
        "Modeling Decision / Description",
    ]
    rows = []
    category_labels = {
        "compute_sizing": "Compute Sizing",
        "licensing": "Licensing",
        "storage": "Storage",
        "networking": "Networking",
        "commitment": "Commitment",
        "pricing_policy": "Pricing Policy",
        "other": "Other",
    }
    for k in all_keys:
        raw_cat = d_categories.get(k, "other")
        cat = category_labels.get(raw_cat, raw_cat.replace("_", " ").title())
        act = active_values.get(k, d_values.get(k, ""))
        dft = d_values.get(k, "")
        is_custom = "Yes" if (dft != "" and act != "" and act != dft) else "No"
        imp = impacts.get(k, {})
        svcs = ", ".join(imp.get("services", []))
        cts = ", ".join(imp.get("charge_types", []))
        decision = imp.get("decision_it_changes", "")
        rows.append([k, cat, act, dft, is_custom, svcs, cts, decision])

    return headers, rows


def _build_query_line_item(fx_rate=1.0, curr_code="USD", aws_fx_rate=1.0, conn=None):
    cur_sym = f" ({curr_code})" if curr_code != "USD" else " ($)"
    sku_name_col = "m.gcp_sku_id"
    comp_col = "m.component"
    machine_type_col = "NULL"
    usage_type_col = "c.usage_type"
    desc_col = "c.line_item_description"
    assumption_col = "''"
    if conn is not None:
        try:
            m_cols_chk = mapping_columns(conn)
            if "assumption_note" in m_cols_chk:
                assumption_col = "COALESCE(NULLIF(m.assumption_note, ''), '')"
            elif "is_assumption" in m_cols_chk:
                assumption_col = "CASE WHEN m.is_assumption THEN 'Pricing assumption applied' ELSE '' END"
        except Exception:
            pass
    if conn is not None:
        try:
            m_cols = mapping_columns(conn)
            if "gcp_sku_name" in m_cols:
                sku_name_col = "COALESCE(NULLIF(m.gcp_sku_name, ''), m.gcp_sku_id)"
            if "component" not in m_cols:
                comp_col = "'default'"
            if "gcp_machine_type" in m_cols:
                machine_type_col = "m.gcp_machine_type"
            c_cols = catalog_columns(conn)
            if "usage_type" not in c_cols:
                usage_type_col = "''"
            if "line_item_description" not in c_cols:
                desc_col = "''"
        except Exception:
            pass

    return f"""
    SELECT
        ROW_NUMBER() OVER (ORDER BY c.aws_amortized_cost DESC) AS "#",
        c.aws_li_key                                         AS "AWS Key",
        c.product                                             AS "AWS Service",
        COALESCE({usage_type_col}, '')                        AS "Usage Type",
        COALESCE(c.instance_type, '')                         AS "AWS Instance",
        COALESCE(p.gcp_service, '')                           AS "GCP Service",
        COALESCE({machine_type_col}, '')                      AS "GCP Mapping",
        COALESCE({sku_name_col}, '')                          AS "GCP SKU",
        COALESCE({comp_col}, 'default')                       AS "Component",
        COALESCE(p.gcp_region, '')                            AS "Region",
        ROUND(c.aws_amortized_cost * {aws_fx_rate}, 2)        AS "AWS Cost{cur_sym}",
        ROUND(COALESCE(p.gcp_projected_cost * {fx_rate}, (CASE WHEN m.strategy = 'ignore' THEN 0.0 ELSE c.aws_amortized_cost * {aws_fx_rate} END)), 2) AS "GCP OD{cur_sym}",
        ROUND(COALESCE(p.gcp_cost_1yr_cud * {fx_rate}, p.gcp_projected_cost * {fx_rate}, (CASE WHEN m.strategy = 'ignore' THEN 0.0 ELSE c.aws_amortized_cost * {aws_fx_rate} END)), 2) AS "GCP 1yr CUD{cur_sym}",
        ROUND(COALESCE(p.gcp_cost_3yr_cud * {fx_rate}, p.gcp_projected_cost * {fx_rate}, (CASE WHEN m.strategy = 'ignore' THEN 0.0 ELSE c.aws_amortized_cost * {aws_fx_rate} END)), 2) AS "GCP 3yr CUD{cur_sym}",
        COALESCE(m.strategy, '')                              AS "Strategy",
        COALESCE(CAST(m.mapping_confidence AS VARCHAR), '')    AS "Confidence",
        COALESCE({assumption_col}, '')                        AS "Assumption",
        COALESCE({desc_col}, '')                              AS "Description"
    FROM aws_li_catalog c
    LEFT JOIN aws_li_to_gcp_li m USING (aws_li_key)
    LEFT JOIN gcp_projection p ON p.aws_li_key = m.aws_li_key AND p.component = m.component
    ORDER BY c.aws_amortized_cost DESC
    """


def _filter_columns_by_settings(headers, rows, settings):
    """Filter out columns toggled off in report_settings while keeping totals / values intact."""
    if not settings:
        return headers, rows

    drop_indices = set()
    for idx, h in enumerate(headers):
        h_lower = h.lower()
        if "1yr cud" in h_lower or "1-year cud" in h_lower:
            if settings.get("col_gcp_cud_1yr", "true").lower() == "false":
                drop_indices.add(idx)
        elif "3yr cud" in h_lower or "3-year cud" in h_lower:
            if settings.get("col_gcp_cud_3yr", "true").lower() == "false":
                drop_indices.add(idx)
        elif "diff" in h_lower:
            if settings.get("col_diff", "true").lower() == "false":
                drop_indices.add(idx)
        elif "region" in h_lower and h_lower == "region":
            if settings.get("col_region", "false").lower() == "false":
                drop_indices.add(idx)

    if not drop_indices:
        return headers, rows

    keep_indices = [i for i in range(len(headers)) if i not in drop_indices]
    new_headers = [headers[i] for i in keep_indices]
    new_rows = [[r[i] for i in keep_indices] for r in rows]
    return new_headers, new_rows


def _build_query(fx_rate=1.0, curr_code="USD", aws_fx_rate=1.0, conn=None):
    cur_sym = f" ({curr_code})" if curr_code != "USD" else " ($)"
    sku_name_col = "m.gcp_sku_id"
    comp_col = "m.component"
    machine_type_col = "NULL"
    od_cost_col = "c.aws_amortized_cost"
    od_basis_col = "'amortized_fallback'"
    if conn is not None:
        try:
            m_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('aws_li_to_gcp_li')").fetchall()}
            if "gcp_sku_name" in m_cols:
                sku_name_col = "COALESCE(NULLIF(m.gcp_sku_name, ''), m.gcp_sku_id)"
            if "component" not in m_cols:
                comp_col = "'default'"
            if "gcp_machine_type" in m_cols:
                machine_type_col = "m.gcp_machine_type"

            p_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('gcp_projection')").fetchall()}
            c_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('aws_li_catalog')").fetchall()}
            if "od_basis" in p_cols and "od_basis" in c_cols:
                od_basis_col = "COALESCE(p.od_basis, c.od_basis, 'amortized_fallback')"
            elif "od_basis" in c_cols:
                od_basis_col = "COALESCE(c.od_basis, 'amortized_fallback')"
            if "aws_od_cost" in p_cols and "aws_od_cost" in c_cols:
                od_cost_col = "COALESCE(p.aws_od_cost, c.aws_od_cost, c.aws_amortized_cost)"
            elif "aws_od_cost" in p_cols:
                od_cost_col = "COALESCE(p.aws_od_cost, c.aws_amortized_cost)"
            elif "aws_od_cost" in c_cols:
                od_cost_col = "COALESCE(c.aws_od_cost, c.aws_amortized_cost)"
            else:
                od_cost_col = "c.aws_amortized_cost"
        except Exception:
            pass

    return f"""
WITH per_component AS (
    SELECT
        c.aws_li_key,
        c.aws_amortized_cost,
        {od_cost_col} AS aws_od_cost,
        {od_basis_col} AS od_basis,
        c.product,
        c.instance_type,
        c.is_workload,
        p.gcp_service,
        {machine_type_col} AS gcp_machine_type,
        p.gcp_region,
        m.strategy,
        m.mapping_confidence,
        {comp_col} AS comp,
        {sku_name_col} AS sku_name,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN p.gcp_projected_cost * {fx_rate}
            ELSE NULL
        END AS comp_od_cost,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN COALESCE(p.gcp_cost_1yr_cud, p.gcp_projected_cost) * {fx_rate}
            ELSE NULL
        END AS comp_1yr_cost,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN COALESCE(p.gcp_cost_3yr_cud, p.gcp_projected_cost) * {fx_rate}
            ELSE NULL
        END AS comp_3yr_cost
    FROM aws_li_catalog c
    LEFT JOIN aws_li_to_gcp_li m USING (aws_li_key)
    LEFT JOIN gcp_projection p ON p.aws_li_key = m.aws_li_key AND p.component = m.component
),
per_item AS (
    SELECT
        aws_li_key,
        ANY_VALUE(product) AS product,
        ANY_VALUE(instance_type) AS instance_type,
        ANY_VALUE(gcp_service) AS gcp_service,
        ANY_VALUE(gcp_machine_type) AS gcp_machine_type,
        ANY_VALUE(gcp_region) AS gcp_region,
        ANY_VALUE(strategy) AS strategy,
        ANY_VALUE(od_basis) AS od_basis,
        ANY_VALUE(mapping_confidence) AS mapping_confidence,
        ANY_VALUE(aws_amortized_cost) AS raw_aws_cost,
        ANY_VALUE(aws_amortized_cost) * {aws_fx_rate} AS aws_cost,
        ANY_VALUE(aws_od_cost) * {aws_fx_rate} AS aws_od_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_od_cost) > 0
                THEN SUM(COALESCE(comp_od_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_od_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_1yr_cost) > 0
                THEN SUM(COALESCE(comp_1yr_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_1yr_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_3yr_cost) > 0
                THEN SUM(COALESCE(comp_3yr_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_3yr_cost,
        CASE
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND BOOL_OR(is_workload) AND COUNT(comp_od_cost) > 0 AND ANY_VALUE(aws_amortized_cost) > 0
                THEN 'A'
            ELSE 'B'
        END AS section,
        SUM(CASE WHEN comp NOT IN ('license', 'sql_license') THEN COALESCE(comp_od_cost, 0.0) ELSE 0.0 END) AS base_cost,
        STRING_AGG(DISTINCT CASE WHEN comp IN ('license', 'sql_license') THEN COALESCE(NULLIF(sku_name, ''), comp) ELSE NULL END, ', ') AS lic_name,
        NULLIF(SUM(CASE WHEN comp IN ('license', 'sql_license') THEN comp_od_cost ELSE NULL END), NULL) AS lic_cost
    FROM per_component
    GROUP BY aws_li_key
)
SELECT
    ROW_NUMBER() OVER (ORDER BY raw_aws_cost DESC)       AS "#",
    product                                              AS "AWS Service",
    COALESCE(instance_type, '')                          AS "AWS Instance",
    COALESCE(gcp_service, '')                            AS "GCP Service",
    COALESCE(gcp_machine_type, '')                       AS "GCP Mapping",
    COALESCE(gcp_region, '')                             AS "Region",
    ROUND(COALESCE(aws_od_cost, aws_cost), 2)          AS "AWS Cost{cur_sym}",
    ROUND(gcp_od_cost, 2)                                AS "GCP OD{cur_sym}",
    ROUND(base_cost, 2)                                  AS "instance_cost",
    COALESCE(lic_name, '')                               AS "license_name",
    ROUND(lic_cost, 2)                                   AS "license_cost",
    ROUND(COALESCE(aws_od_cost, aws_cost) - gcp_od_cost, 2) AS "Diff{cur_sym}",
    ROUND(gcp_1yr_cost, 2)                               AS "GCP 1yr CUD{cur_sym}",
    ROUND(gcp_3yr_cost, 2)                               AS "GCP 3yr CUD{cur_sym}",
    section                                              AS "Section",
    COALESCE(strategy, '')                               AS "Strategy",
    COALESCE(od_basis, 'amortized_fallback')             AS "_od_basis"
FROM per_item
ORDER BY raw_aws_cost DESC
"""


def _build_query_by_instance(fx_rate=1.0, curr_code="USD", aws_fx_rate=1.0, conn=None):
    cur_sym = f" ({curr_code})" if curr_code != "USD" else " ($)"
    sku_name_col = "m.gcp_sku_id"
    comp_col = "m.component"
    machine_type_col = "NULL"
    od_cost_col = "c.aws_amortized_cost"
    od_basis_col = "'amortized_fallback'"
    if conn is not None:
        try:
            m_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('aws_li_to_gcp_li')").fetchall()}
            if "gcp_sku_name" in m_cols:
                sku_name_col = "COALESCE(NULLIF(m.gcp_sku_name, ''), m.gcp_sku_id)"
            if "component" not in m_cols:
                comp_col = "'default'"
            if "gcp_machine_type" in m_cols:
                machine_type_col = "m.gcp_machine_type"

            p_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('gcp_projection')").fetchall()}
            c_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('aws_li_catalog')").fetchall()}
            if "od_basis" in p_cols and "od_basis" in c_cols:
                od_basis_col = "COALESCE(p.od_basis, c.od_basis, 'amortized_fallback')"
            elif "od_basis" in c_cols:
                od_basis_col = "COALESCE(c.od_basis, 'amortized_fallback')"
            if "aws_od_cost" in p_cols and "aws_od_cost" in c_cols:
                od_cost_col = "COALESCE(p.aws_od_cost, c.aws_od_cost, c.aws_amortized_cost)"
            elif "aws_od_cost" in p_cols:
                od_cost_col = "COALESCE(p.aws_od_cost, c.aws_amortized_cost)"
            elif "aws_od_cost" in c_cols:
                od_cost_col = "COALESCE(c.aws_od_cost, c.aws_amortized_cost)"
            else:
                od_cost_col = "c.aws_amortized_cost"
        except Exception:
            pass

    return f"""
WITH per_component AS (
    SELECT
        c.aws_li_key,
        c.product,
        COALESCE(c.instance_type, '') AS instance_type,
        c.aws_amortized_cost,
        {od_cost_col} AS aws_od_cost,
        COALESCE(p.gcp_region, c.gcp_region, '') AS gcp_region,
        {machine_type_col} AS gcp_machine_type,
        m.strategy,
        {comp_col} AS comp,
        {sku_name_col} AS sku_name,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN p.gcp_projected_cost * {fx_rate}
            ELSE NULL
        END AS comp_od_cost,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN COALESCE(p.gcp_cost_1yr_cud, p.gcp_projected_cost) * {fx_rate}
            ELSE NULL
        END AS comp_1yr_cost,
        CASE
            WHEN m.strategy = 'ignore' THEN 0.0
            WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                THEN COALESCE(p.gcp_cost_3yr_cud, p.gcp_projected_cost) * {fx_rate}
            ELSE NULL
        END AS comp_3yr_cost
    FROM aws_li_catalog c
    LEFT JOIN aws_li_to_gcp_li m USING (aws_li_key)
    LEFT JOIN gcp_projection p ON p.aws_li_key = m.aws_li_key AND p.component = m.component
    WHERE COALESCE(c.instance_type, '') != ''
),
per_item AS (
    SELECT
        aws_li_key,
        ANY_VALUE(product) AS product,
        ANY_VALUE(instance_type) AS instance_type,
        COALESCE(MAX(NULLIF(gcp_machine_type, '')), '') AS gcp_mapping,
        COALESCE(MAX(NULLIF(gcp_region, '')), '') AS region,
        COALESCE(ANY_VALUE(strategy), 'passthrough') AS strategy,
        ANY_VALUE(aws_amortized_cost) * {aws_fx_rate} AS aws_cost,
        ANY_VALUE(aws_od_cost) * {aws_fx_rate} AS aws_od_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_od_cost) > 0
                THEN SUM(COALESCE(comp_od_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_od_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_1yr_cost) > 0
                THEN SUM(COALESCE(comp_1yr_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_1yr_cost,
        CASE
            WHEN ANY_VALUE(strategy) = 'ignore' THEN 0.0
            WHEN ANY_VALUE(strategy) IN ('map', 'break_down') AND COUNT(comp_3yr_cost) > 0
                THEN SUM(COALESCE(comp_3yr_cost, 0.0))
            ELSE ANY_VALUE(aws_amortized_cost) * {aws_fx_rate}
        END AS gcp_3yr_cost,
        SUM(CASE WHEN comp NOT IN ('license', 'sql_license') THEN COALESCE(comp_od_cost, 0.0) ELSE 0.0 END) AS base_cost,
        STRING_AGG(DISTINCT CASE WHEN comp IN ('license', 'sql_license') THEN COALESCE(NULLIF(sku_name, ''), comp) ELSE NULL END, ', ') AS lic_name,
        NULLIF(SUM(CASE WHEN comp IN ('license', 'sql_license') THEN comp_od_cost ELSE NULL END), NULL) AS lic_cost
    FROM per_component
    GROUP BY aws_li_key
),
grouped AS (
    SELECT
        product,
        instance_type,
        gcp_mapping,
        region,
        CASE
            WHEN BOOL_OR(strategy IN ('map', 'break_down')) THEN ANY_VALUE(CASE WHEN strategy IN ('map', 'break_down') THEN strategy END)
            WHEN BOOL_OR(strategy = 'ignore') THEN 'ignore'
            ELSE MAX(strategy)
        END AS strategy,
        COUNT(*) AS line_items,
        SUM(aws_cost) AS aws_cost,
        SUM(COALESCE(aws_od_cost, aws_cost)) AS aws_od_cost,
        SUM(gcp_od_cost) AS gcp_od_cost,
        SUM(base_cost) AS base_cost,
        COALESCE(STRING_AGG(DISTINCT lic_name, ', '), '') AS lic_name,
        SUM(lic_cost) AS lic_cost,
        SUM(gcp_1yr_cost) AS gcp_1yr_cost,
        SUM(gcp_3yr_cost) AS gcp_3yr_cost
    FROM per_item
    GROUP BY product, instance_type, gcp_mapping, region
),
grouped_with_svc AS (
    SELECT
        *,
        SUM(aws_cost) OVER (PARTITION BY product) AS service_aws_cost
    FROM grouped
)
SELECT
    ROW_NUMBER() OVER (ORDER BY service_aws_cost DESC, product ASC, aws_cost DESC) AS "#",
    product                                            AS "AWS Service",
    instance_type                                      AS "AWS Instance",
    gcp_mapping                                        AS "GCP Mapping",
    region                                             AS "Region",
    line_items                                         AS "Line Items",
    ROUND(aws_od_cost, 2)                              AS "AWS Cost{cur_sym}",
    ROUND(gcp_od_cost, 2)                              AS "GCP OD{cur_sym}",
    ROUND(base_cost, 2)                                AS "instance_cost",
    lic_name                                           AS "license_name",
    ROUND(lic_cost, 2)                                 AS "license_cost",
    ROUND(aws_od_cost - gcp_od_cost, 2)                AS "Diff{cur_sym}",
    ROUND(gcp_1yr_cost, 2)                             AS "GCP 1yr CUD{cur_sym}",
    ROUND(gcp_3yr_cost, 2)                             AS "GCP 3yr CUD{cur_sym}",
    strategy                                           AS "Strategy"
FROM grouped_with_svc
ORDER BY service_aws_cost DESC, product ASC, aws_cost DESC
"""


def _build_query_discounts(curr_code="USD", aws_fx_rate=1.0):
    cur_sym = f" ({curr_code})" if curr_code != "USD" else " ($)"
    return f"""
SELECT
    ROW_NUMBER() OVER (ORDER BY discount_amount DESC) AS "#",
    service                                            AS "AWS Service",
    discount_types                                     AS "Discount Type",
    item_count                                         AS "Line Items",
    ROUND(discount_amount, 2)                          AS "Discount Amount{cur_sym}"
FROM (
    SELECT
        COALESCE(c.product, 'Discounts & Credits') AS service,
        STRING_AGG(DISTINCT COALESCE(NULLIF(c.line_item_type, ''), c.mechanic_group), ', ') AS discount_types,
        COUNT(*)                                   AS item_count,
        SUM(ABS(c.aws_amortized_cost)) * {aws_fx_rate}             AS discount_amount
    FROM aws_li_catalog c
    WHERE c.aws_amortized_cost < 0
    GROUP BY c.product
    HAVING discount_amount > 0.005
)
ORDER BY discount_amount DESC
"""


_QUERY = _build_query()
_QUERY_BY_INSTANCE = _build_query_by_instance()
_QUERY_DISCOUNTS = _build_query_discounts()


def _safe_prospect(conn):
    try:
        row = conn.execute(
            "SELECT prospect FROM run_results ORDER BY ts_utc DESC LIMIT 1"
        ).fetchone()
        return (row[0] or "").strip() if row else ""
    except Exception:
        return ""


_REGION_NAMES = {
    "asia-southeast1": "Singapore",
    "asia-northeast1": "Tokyo",
    "asia-south1": "Mumbai",
    "us-east4": "N. Virginia",
    "us-central1": "Iowa",
    "us-west1": "Oregon",
    "us-west2": "Los Angeles",
    "europe-west1": "Belgium",
    "europe-west4": "Netherlands",
}


def _fmt_money(val, sym="$"):
    return f"{sym}{float(val or 0.0):,.2f}"


def _pct_vs_aws(aws, gcp):
    if not aws:
        return ""
    p = (gcp - aws) / aws * 100.0
    s = "+" if p >= 0 else "-"
    return f"{s}{abs(p):.1f}% vs AWS"


def _compute_report_summary(conn, job_dir, settings, curr_code, fx_rate, aws_fx_rate, curr_sym):
    """Compute HTML-equivalent report metadata, data gap warnings, and summary cards."""
    customer_name = "Prospect"
    cust_file = os.path.join(job_dir, "customer_name.txt")
    if os.path.exists(cust_file):
        try:
            with open(cust_file, "r", encoding="utf-8") as f:
                customer_name = f.read().strip() or "Prospect"
        except Exception:
            pass
    if customer_name == "Prospect":
        p_name = _safe_prospect(conn)
        if p_name:
            customer_name = p_name

    now = datetime.datetime.now(datetime.timezone.utc)
    analysis_date = now.strftime("%B %Y")

    try:
        total_li = int(conn.execute("SELECT COUNT(*) FROM aws_li_catalog").fetchone()[0] or 0)
    except Exception:
        total_li = 0

    try:
        region_row = conn.execute("""
            SELECT gcp_region, COUNT(*) n FROM gcp_projection
            WHERE is_workload AND gcp_region IS NOT NULL
            GROUP BY gcp_region ORDER BY n DESC LIMIT 1
        """).fetchone()
        gcp_region_display = region_row[0] if region_row else "see individual rows"
    except Exception:
        gcp_region_display = "see individual rows"
    if gcp_region_display in _REGION_NAMES:
        gcp_region_display = f"{gcp_region_display} ({_REGION_NAMES[gcp_region_display]})"

    # AWS Net Bill & AWS List Total (Gross)
    try:
        aws_grand = float(conn.execute(
            "SELECT COALESCE(SUM(aws_amortized_cost), 0) FROM aws_li_catalog"
        ).fetchone()[0] or 0.0) * aws_fx_rate
    except Exception:
        aws_grand = 0.0

    try:
        aws_gross = float(conn.execute("""
            SELECT COALESCE(SUM(p_dedup.aws_od_cost), 0)
            FROM (
                SELECT aws_li_key, ANY_VALUE(aws_od_cost) AS aws_od_cost
                FROM gcp_projection
                WHERE aws_amortized_cost > 0
                GROUP BY aws_li_key
            ) p_dedup
        """).fetchone()[0] or 0.0) * aws_fx_rate
        if aws_gross < aws_grand:
            aws_gross = aws_grand
    except Exception:
        try:
            aws_gross = float(conn.execute(
                "SELECT COALESCE(SUM(aws_amortized_cost), 0) FROM aws_li_catalog WHERE aws_amortized_cost > 0"
            ).fetchone()[0] or 0.0) * aws_fx_rate
        except Exception:
            aws_gross = aws_grand
    aws_discounts = max(0.0, aws_gross - aws_grand)

    # Section A (Mapped Workload) and Section B (Passthrough / Non-workload / Unpriced)
    sec_a_aws = sec_a_gcp_od = sec_a_gcp_1yr = sec_a_gcp_3yr = 0.0
    sec_b_aws = sec_b_gcp_od = sec_b_gcp_1yr = sec_b_gcp_3yr = 0.0
    try:
        p_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('gcp_projection')").fetchall()}
        c_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info('aws_li_catalog')").fetchall()}
        if "aws_od_cost" in p_cols and "aws_od_cost" in c_cols:
            od_col = "COALESCE(p.aws_od_cost, c.aws_od_cost, c.aws_amortized_cost)"
        elif "aws_od_cost" in p_cols:
            od_col = "COALESCE(p.aws_od_cost, c.aws_amortized_cost)"
        elif "aws_od_cost" in c_cols:
            od_col = "COALESCE(c.aws_od_cost, c.aws_amortized_cost)"
        else:
            od_col = "c.aws_amortized_cost"

        sec_rows = conn.execute(f"""
            WITH per_comp AS (
                SELECT
                    c.aws_li_key,
                    c.aws_amortized_cost,
                    {od_col} AS aws_od_cost,
                    c.is_workload,
                    m.strategy,
                    CASE WHEN m.strategy = 'ignore' THEN 0.0
                         WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                              THEN p.gcp_projected_cost * {fx_rate}
                         ELSE NULL END AS comp_od,
                    CASE WHEN m.strategy = 'ignore' THEN 0.0
                         WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                              THEN COALESCE(p.gcp_cost_1yr_cud, p.gcp_projected_cost) * {fx_rate}
                         ELSE NULL END AS comp_1yr,
                    CASE WHEN m.strategy = 'ignore' THEN 0.0
                         WHEN m.strategy IN ('map', 'break_down') AND p.gcp_projected_cost IS NOT NULL
                              THEN COALESCE(p.gcp_cost_3yr_cud, p.gcp_projected_cost) * {fx_rate}
                         ELSE NULL END AS comp_3yr
                FROM aws_li_catalog c
                LEFT JOIN aws_li_to_gcp_li m USING (aws_li_key)
                LEFT JOIN gcp_projection p ON p.aws_li_key = m.aws_li_key AND p.component = m.component
                WHERE c.aws_amortized_cost >= 0
            ),
            per_key AS (
                SELECT
                    aws_li_key,
                    ANY_VALUE(aws_amortized_cost) * {aws_fx_rate} AS aws_amort,
                    ANY_VALUE(aws_od_cost) * {aws_fx_rate} AS aws_od,
                    BOOL_OR(is_workload) AS is_wl,
                    ANY_VALUE(strategy) AS strat,
                    COUNT(comp_od) AS has_od,
                    SUM(COALESCE(comp_od, 0.0)) AS od,
                    SUM(COALESCE(comp_1yr, 0.0)) AS c1,
                    SUM(COALESCE(comp_3yr, 0.0)) AS c3
                FROM per_comp
                GROUP BY aws_li_key
            )
            SELECT is_wl, strat, aws_amort, aws_od, has_od, od, c1, c3 FROM per_key
        """).fetchall()
        for is_wl, strat, aws_amort, aws_od, has_od, od, c1, c3 in sec_rows:
            aws_base = aws_od if aws_od is not None else aws_amort
            if is_wl and (aws_amort or 0.0) > 0 and ((strat in ("map", "break_down") and has_od > 0) or strat == "ignore"):
                sec_a_aws += aws_base
                if strat != "ignore":
                    sec_a_gcp_od += od
                    sec_a_gcp_1yr += c1
                    sec_a_gcp_3yr += c3
            else:
                sec_b_aws += aws_base
                carry = 0.0 if strat == "ignore" else aws_base
                sec_b_gcp_od += carry
                sec_b_gcp_1yr += carry
                sec_b_gcp_3yr += carry
    except Exception:
        pass

    # Data Gap Warning is hidden from customer-facing reports.
    gap_warnings = []

    show_cud_1yr = settings.get("col_gcp_cud_1yr", "true").lower() != "false"
    show_cud_3yr = settings.get("col_gcp_cud_3yr", "true").lower() != "false"

    aws_total_sub = "Current monthly AWS spend (no discounts)"
    if aws_discounts > 0.5:
        aws_total_sub = f"Net bill: {_fmt_money(aws_grand, curr_sym)} after {_fmt_money(aws_discounts, curr_sym)} discounts"

    cards = [
        {"label": "AWS List Total", "value": round(aws_gross, 2), "formatted": _fmt_money(aws_gross, curr_sym), "sub": aws_total_sub},
        {"label": "AWS Mapped Cost", "value": round(sec_a_aws, 2), "formatted": _fmt_money(sec_a_aws, curr_sym), "sub": "Section A workload baseline priced to GCP"},
        {"label": "GCP On-Demand", "value": round(sec_a_gcp_od, 2), "formatted": _fmt_money(sec_a_gcp_od, curr_sym), "sub": _pct_vs_aws(sec_a_aws, sec_a_gcp_od)},
    ]
    if show_cud_1yr:
        cards.append({"label": "GCP 1-Year CUD", "value": round(sec_a_gcp_1yr, 2), "formatted": _fmt_money(sec_a_gcp_1yr, curr_sym), "sub": _pct_vs_aws(sec_a_aws, sec_a_gcp_1yr)})
    if show_cud_3yr:
        cards.append({"label": "GCP 3-Year CUD", "value": round(sec_a_gcp_3yr, 2), "formatted": _fmt_money(sec_a_gcp_3yr, curr_sym), "sub": _pct_vs_aws(sec_a_aws, sec_a_gcp_3yr)})

    generated_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    engine_name = os.environ.get("AGY_MODEL") or settings.get("default_engine") or "gemini-4-hydrogen-medium"
    rs_version = hashlib.sha256(
        ";".join(f"{k}={v}" for k, v in sorted(settings.items())).encode()
    ).hexdigest()[:12]

    return {
        "customer_name": customer_name,
        "analysis_date": analysis_date,
        "generated_at": generated_at,
        "engine": engine_name,
        "settings_version": rs_version,
        "line_items": total_li,
        "primary_gcp_region": gcp_region_display,
        "currency": curr_code,
        "curr_sym_str": curr_sym,
        "aws_list_total": round(aws_gross, 2),
        "aws_net_bill": round(aws_grand, 2),
        "aws_discounts": round(aws_discounts, 2),
        "aws_mapped_cost": round(sec_a_aws, 2),
        "gcp_on_demand": round(sec_a_gcp_od, 2),
        "gcp_1yr_cud": round(sec_a_gcp_1yr, 2) if show_cud_1yr else None,
        "gcp_3yr_cud": round(sec_a_gcp_3yr, 2) if show_cud_3yr else None,
        "show_cud_1yr": show_cud_1yr,
        "show_cud_3yr": show_cud_3yr,
        "section_a": {
            "aws_cost": round(sec_a_aws, 2),
            "gcp_od": round(sec_a_gcp_od, 2),
            "gcp_1yr_cud": round(sec_a_gcp_1yr, 2) if show_cud_1yr else None,
            "gcp_3yr_cud": round(sec_a_gcp_3yr, 2) if show_cud_3yr else None,
        },
        "section_b": {
            "aws_cost": round(sec_b_aws, 2),
            "gcp_od": round(sec_b_gcp_od, 2),
            "gcp_1yr_cud": round(sec_b_gcp_1yr, 2) if show_cud_1yr else None,
            "gcp_3yr_cud": round(sec_b_gcp_3yr, 2) if show_cud_3yr else None,
        },
        "grand_total": {
            "aws_cost": round(sec_a_aws + sec_b_aws, 2),
            "gcp_od": round(sec_a_gcp_od + sec_b_gcp_od, 2),
            "gcp_1yr_cud": round(sec_a_gcp_1yr + sec_b_gcp_1yr, 2) if show_cud_1yr else None,
            "gcp_3yr_cud": round(sec_a_gcp_3yr + sec_b_gcp_3yr, 2) if show_cud_3yr else None,
        },
        "data_gap_warnings": gap_warnings,
        "cards": cards,
    }


def _attach_facets_logo(ws, cell_ref="A1"):
    """Embed the Facets.cloud logo PNG at the top of an openpyxl worksheet with a link to www.facets.cloud."""
    from openpyxl.styles import Font

    cell = ws[cell_ref]
    cell.value = "https://www.facets.cloud/"
    cell.hyperlink = "https://www.facets.cloud/"
    cell.font = Font(name="Arial", size=8, color="FFFFFF")

    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "facets-logo-full.png")
    if not os.path.exists(logo_path):
        return False
    try:
        from openpyxl.drawing.image import Image as XLImage
        img = XLImage(logo_path)
        img.width = 160
        img.height = 27
        ws.add_image(img, cell_ref)
        ws.row_dimensions[1].height = 28
        return True
    except Exception:
        return False


def _write_footer(ws, start_row, summary):
    """Write the Facets.cloud footer matching the HTML report."""
    from openpyxl.styles import Font

    link_cell = ws.cell(row=start_row, column=1, value="Generated by facets.cloud — Cloud Cost Intelligence Platform")
    link_cell.hyperlink = "https://www.facets.cloud/"
    link_cell.font = Font(name="Arial", size=9, bold=True, color="645DF6", underline="single")

    note_text = (
        f"Report generated {summary.get('generated_at', '')} UTC · "
        f"engine: {summary.get('engine', 'gemini-4-hydrogen-medium')} · "
        f"settings v: {summary.get('settings_version', '')} · "
        "Prices are estimates — verify with GCP Pricing Calculator before committing."
    )
    note_cell = ws.cell(row=start_row + 1, column=1, value=note_text)
    note_cell.font = Font(name="Arial", size=8, color="80868B")
    return start_row + 2


def _autofit_columns(ws):
    for col in ws.columns:
        max_len = 0
        for cell in col:
            val = cell.value
            if val is not None:
                # Skip wide merged banner/title cells so they don't bloat column A
                if cell.row <= 10 and len(str(val)) > 45:
                    continue
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[col[0].column_letter].width = max(min(max_len + 4, 48), 12)


def _write_summary_header(ws, summary, title_text="AWS → GCP Cloud Cost Analysis", include_cards=True):
    """Write Facets logo, title, metadata line, data gap warnings, and summary cards."""
    from openpyxl.styles import Alignment, Font, PatternFill

    _attach_facets_logo(ws, "A1")
    row_idx = 2

    title_cell = ws.cell(row=row_idx, column=1, value=title_text)
    title_cell.font = Font(bold=True, name="Arial", size=14, color="1F2937")
    row_idx += 1

    meta_line = (
        f"Customer: {summary['customer_name']}  ·  "
        f"Analysis Date: {summary['analysis_date']}  ·  "
        f"Line Items: {summary['line_items']:,}  ·  "
        f"Primary GCP Region: {summary['primary_gcp_region']}  ·  "
        f"Currency: {summary['currency']}"
    )
    meta_cell = ws.cell(row=row_idx, column=1, value=meta_line)
    meta_cell.font = Font(name="Arial", size=10, color="5F6368")
    row_idx += 1

    prov = get_provenance_stamp()
    prov_line = f"Provenance: Code SHA {prov['git_sha']}  ·  Catalog {prov['catalog_version']}  ·  Generated {prov['generated_at']}"
    prov_cell = ws.cell(row=row_idx, column=1, value=prov_line)
    prov_cell.font = Font(name="Arial", size=9, color="5F6368")
    row_idx += 1

    legend_line = "† AWS cost shown is amortized (actual spend); no public on-demand rate was available to reconstruct, so this row is not on-demand.  * Reconstructed on-demand estimate."
    legend_cell = ws.cell(row=row_idx, column=1, value=legend_line)
    legend_cell.font = Font(italic=True, name="Arial", size=9, color="5F6368")
    row_idx += 1

    for w_msg in summary.get("data_gap_warnings", []):
        row_idx += 1
        w_cell = ws.cell(row=row_idx, column=1, value=f"⚠ {w_msg}")
        w_cell.font = Font(bold=True, name="Arial", size=10, color="92400E")
        w_cell.fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")

    if include_cards:
        row_idx += 2
        card_hdr_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
        card_hdr_font = Font(bold=True, name="Arial", size=10, color="334155")
        card_val_font = Font(bold=True, name="Arial", size=11, color="0F172A")
        card_sub_font = Font(name="Arial", size=9, color="64748B")

        for ci, c in enumerate(summary.get("cards", []), 1):
            h_cell = ws.cell(row=row_idx, column=ci, value=c["label"])
            h_cell.font = card_hdr_font
            h_cell.fill = card_hdr_fill
            h_cell.alignment = Alignment(horizontal="center", vertical="center")

            v_cell = ws.cell(row=row_idx + 1, column=ci, value=c["value"])
            v_cell.font = card_val_font
            v_cell.number_format = f"{summary['curr_sym_str']}#,##0.00"
            v_cell.alignment = Alignment(horizontal="center", vertical="center")

            s_cell = ws.cell(row=row_idx + 2, column=ci, value=c["sub"])
            s_cell.font = card_sub_font
            s_cell.alignment = Alignment(horizontal="center", vertical="center")
        row_idx += 4
    else:
        row_idx += 2

    return row_idx


def _write_analysis_sheet(wb, title, headers, rows, summary):
    """Write GCP Cost Analysis sheet with Facets logo, summary cards, Section A, Section B, and Grand Total."""
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet(title)
    ri = _write_summary_header(ws, summary, title_text="AWS → GCP Cloud Cost Analysis", include_cards=True)

    header_fill = PatternFill(start_color="1A73E8", end_color="1A73E8", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    sec_fill = PatternFill(start_color="E8F0FE", end_color="E8F0FE", fill_type="solid")
    sec_font = Font(bold=True, color="174EA6", name="Arial", size=10)
    sub_fill = PatternFill(start_color="F1F3F4", end_color="F1F3F4", fill_type="solid")
    sub_font = Font(bold=True, color="202124", name="Arial", size=10)
    grand_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    grand_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    alt_fill = PatternFill(start_color="F8F9FA", end_color="F8F9FA", fill_type="solid")
    data_font = Font(name="Arial", size=10)

    od_basis_idx = headers.index("_od_basis") if "_od_basis" in headers else None
    aws_cost_idx = next((i for i, h in enumerate(headers) if h.startswith("AWS Cost")), None)
    row_is_fallback: dict[int, bool] = {}
    if od_basis_idx is not None:
        headers = [h for i, h in enumerate(headers) if i != od_basis_idx]
        cleaned_rows = []
        for r in rows:
            is_fb = (r[od_basis_idx] == "amortized_fallback")
            cr = tuple(v for i, v in enumerate(r) if i != od_basis_idx)
            row_is_fallback[id(cr)] = is_fb
            cleaned_rows.append(cr)
        rows = cleaned_rows

    sec_idx = headers.index("Section") if "Section" in headers else None
    sum_cols = [
        i for i, h in enumerate(headers)
        if any(k in h for k in ("AWS Cost", "AWS Instance Cost", "AWS License Cost", "GCP OD", "GCP 1yr CUD", "GCP 3yr CUD", "Diff", "instance_cost", "license_cost"))
    ]

    sec_a_rows = [r for r in rows if (sec_idx is None or r[sec_idx] == "A")]
    sec_b_rows = [r for r in rows if (sec_idx is not None and r[sec_idx] != "A")]

    def _write_table_headers(r_num):
        for ci, h in enumerate(headers, 1):
            cell = ws.cell(row=r_num, column=ci, value=h)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        return r_num + 1

    def _write_banner(r_num, label):
        for ci in range(1, len(headers) + 1):
            cell = ws.cell(row=r_num, column=ci, value=(label if ci == 1 else None))
            cell.fill = sec_fill
            cell.font = sec_font
        return r_num + 1

    def _write_data_rows(r_num, data_rows):
        curr_sym_str = summary.get("curr_sym_str", "$")
        for idx, row in enumerate(data_rows):
            fill = alt_fill if idx % 2 == 1 else None
            is_fb = row_is_fallback.get(id(row), False)
            for ci, val in enumerate(row, 1):
                cell = ws.cell(row=r_num, column=ci, value=val)
                cell.font = data_font
                if fill:
                    cell.fill = fill
                if is_fb and aws_cost_idx is not None and (ci - 1) == aws_cost_idx and isinstance(val, (int, float)):
                    cell.number_format = f'{curr_sym_str}#,##0.00"†"'
            r_num += 1
        return r_num

    def _sum_cols(data_rows):
        totals = {}
        for ci in sum_cols:
            s = 0.0
            for r in data_rows:
                v = r[ci]
                if isinstance(v, (int, float)):
                    s += float(v)
            totals[ci] = round(s, 2)
        return totals

    def _write_total_row(r_num, label, totals, is_grand=False):
        fill = grand_fill if is_grand else sub_fill
        font = grand_font if is_grand else sub_font
        for ci in range(1, len(headers) + 1):
            val = label if ci == 1 else totals.get(ci - 1, None)
            cell = ws.cell(row=r_num, column=ci, value=val)
            cell.fill = fill
            cell.font = font
        return r_num + 1

    ri = _write_table_headers(ri)
    ri = _write_banner(ri, "SECTION A — MAPPED (REAL GCP EQUIVALENT)")
    ri = _write_data_rows(ri, sec_a_rows)
    tot_a = _sum_cols(sec_a_rows)
    ri = _write_total_row(ri, "SUBTOTAL SECTION A (MAPPED WORKLOAD)", tot_a)

    ri += 1
    ri = _write_banner(ri, "SECTION B — PASSTHROUGH / NO DIRECT GCP EQUIVALENT (CARRIED 1:1)")
    ri = _write_data_rows(ri, sec_b_rows)
    tot_b = _sum_cols(sec_b_rows)
    ri = _write_total_row(ri, "SUBTOTAL SECTION B (PASSTHROUGH / NON-WORKLOAD / UNPRICED)", tot_b)

    tot_grand = {ci: round(tot_a.get(ci, 0.0) + tot_b.get(ci, 0.0), 2) for ci in sum_cols}
    ri += 1
    ri = _write_total_row(ri, "GRAND TOTAL (LIST PRICES)", tot_grand, is_grand=True)
    _write_footer(ws, ri + 2, summary)

    _autofit_columns(ws)
    return ws


def _write_per_instance_sheet(wb, title, headers, rows, summary):
    """Write Per-Instance Summary grouped service-wise with passthrough rows highlighted."""
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet(title)
    ri = _write_summary_header(ws, summary, title_text="Per-Instance Summary (Service-Wise)", include_cards=False)

    header_fill = PatternFill(start_color="1A73E8", end_color="1A73E8", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    svc_fill = PatternFill(start_color="E8F0FE", end_color="E8F0FE", fill_type="solid")
    svc_font = Font(bold=True, color="174EA6", name="Arial", size=10)
    pt_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    pt_font = Font(name="Arial", size=10, color="92400E")
    alt_fill = PatternFill(start_color="F8F9FA", end_color="F8F9FA", fill_type="solid")
    data_font = Font(name="Arial", size=10)

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=ri, column=ci, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ri += 1

    svc_idx = headers.index("AWS Service") if "AWS Service" in headers else None
    strat_idx = headers.index("Strategy") if "Strategy" in headers else None

    current_svc = None
    for idx, row in enumerate(rows):
        svc = row[svc_idx] if svc_idx is not None else None
        if svc_idx is not None and svc != current_svc:
            current_svc = svc
            for ci in range(1, len(headers) + 1):
                cell = ws.cell(row=ri, column=ci, value=(f"Service: {svc}" if ci == 1 else None))
                cell.fill = svc_fill
                cell.font = svc_font
            ri += 1

        strat = str(row[strat_idx] or "").lower() if strat_idx is not None else ""
        is_pt = strat in ("passthrough", "needs_reprice")
        fill = pt_fill if is_pt else (alt_fill if idx % 2 == 1 else None)
        font = pt_font if is_pt else data_font

        for ci, val in enumerate(row, 1):
            cell = ws.cell(row=ri, column=ci, value=val)
            cell.font = font
            if fill:
                cell.fill = fill
        ri += 1

    _write_footer(ws, ri + 2, summary)
    _autofit_columns(ws)
    return ws


def _write_sheet(wb, title, headers, rows):
    from openpyxl.styles import Alignment, Font, PatternFill

    ws = wb.create_sheet(title)

    header_fill = PatternFill(start_color="1A73E8", end_color="1A73E8", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    alt_fill = PatternFill(start_color="F8F9FA", end_color="F8F9FA", fill_type="solid")
    data_font = Font(name="Arial", size=10)

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=ci, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for ri, row in enumerate(rows, 2):
        fill = alt_fill if ri % 2 == 0 else None
        for ci, val in enumerate(row, 1):
            cell = ws.cell(row=ri, column=ci, value=val)
            cell.font = data_font
            if fill:
                cell.fill = fill

    for col in ws.columns:
        max_len = max(
            (len(str(cell.value)) if cell.value is not None else 0)
            for cell in col
        )
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 50)
    return ws


def main():
    fmt = "xlsx"
    out_path = None
    db_path = None
    by_instance = False
    by_discounts = False
    by_assumptions = False
    level = "summary"
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        if args[i] == "--format" and i + 1 < len(args):
            fmt = args[i + 1].lower()
            i += 2
        elif args[i] == "--out" and i + 1 < len(args):
            out_path = args[i + 1]
            i += 2
        elif args[i] == "--db" and i + 1 < len(args):
            db_path = args[i + 1]
            i += 2
        elif args[i] == "--level" and i + 1 < len(args):
            level = args[i + 1].lower()
            i += 2
        elif args[i] == "--by-instance":
            by_instance = True
            i += 1
        elif args[i] == "--by-discounts":
            by_discounts = True
            i += 1
        elif args[i] == "--by-assumptions":
            by_assumptions = True
            i += 1
        else:
            i += 1

    if not out_path:
        print(
            "Usage: export_report.py --format [xlsx|csv|json] --out <path> [--db <duckdb_path>] [--level summary|line-item] [--by-instance] [--by-discounts] [--by-assumptions]\n"
            "  --level          summary (default) or line-item\n"
            "  --by-instance    CSV: emit the per-instance-type rollup instead of raw line items.\n"
            "  --by-discounts   CSV: emit the discounts-by-service rollup instead of raw line items.\n"
            "                   XLSX: always included as an extra 'Discounts by Service' sheet.\n"
            "  --by-assumptions CSV: emit the assumptions table instead of raw line items.\n"
            "                   XLSX: always included as an extra 'Assumptions' sheet.",
            file=sys.stderr,
        )
        sys.exit(1)

    resolved_db_path = db_path
    if not resolved_db_path or not os.path.exists(resolved_db_path):
        candidates = [
            os.path.join(JOB_DIR, "projection-audit", "projection.duckdb"),
            os.path.join(JOB_DIR, "projection.duckdb"),
            DB_PATH,
        ]
        for c in candidates:
            if os.path.exists(c):
                resolved_db_path = c
                break
        if not resolved_db_path:
            resolved_db_path = DB_PATH

    conn = duckdb.connect(resolved_db_path, read_only=True)
    job_dir = JOB_DIR if os.path.exists(os.path.join(JOB_DIR, "projection-audit")) else os.path.dirname(os.path.dirname(os.path.abspath(resolved_db_path)))
    settings = load_report_settings(job_dir)
    currency_info = load_currency_info(job_dir, conn)
    curr_code = currency_info.get("currency", "USD")
    fx_rate = float(currency_info.get("fx_rate", 1.0))
    aws_fx_rate = float(currency_info.get("aws_fx_rate", 1.0))

    cur_sym = f" ({curr_code})" if curr_code != "USD" else " ($)"

    if level == "line-item":
        li_query = _build_query_line_item(fx_rate, curr_code, aws_fx_rate, conn=conn)
        li_result = conn.execute(li_query)
        headers = [d[0] for d in li_result.description]
        rows = li_result.fetchall()
        headers, rows = _augment_applied_directives(headers, rows, job_dir, conn)
        headers, rows = _filter_columns_by_settings(headers, rows, settings)
    else:
        query = _build_query(fx_rate, curr_code, aws_fx_rate, conn=conn)
        inst_query = _build_query_by_instance(fx_rate, curr_code, aws_fx_rate, conn=conn)
        disc_query = _build_query_discounts(curr_code, aws_fx_rate)

        result = conn.execute(query)
        headers = [d[0] for d in result.description]
        rows = result.fetchall()
        headers, rows = _augment_aws_license_split(headers, rows, cur_sym)
        headers, rows = _augment_applied_directives(headers, rows, job_dir, conn)
        headers, rows = _filter_columns_by_settings(headers, rows, settings)

        inst_result = conn.execute(inst_query)
        inst_headers = [d[0] for d in inst_result.description]
        inst_rows = inst_result.fetchall()
        inst_headers, inst_rows = _augment_aws_license_split(inst_headers, inst_rows, cur_sym)
        inst_headers, inst_rows = _augment_applied_directives(inst_headers, inst_rows, job_dir, conn)
        inst_headers, inst_rows = _filter_columns_by_settings(inst_headers, inst_rows, settings)

        try:
            disc_result = conn.execute(disc_query)
            disc_headers = [d[0] for d in disc_result.description]
            disc_rows = disc_result.fetchall()
        except Exception:
            disc_headers = ["#", "AWS Service", "Discount Type", "Line Items", f"Discount Amount{cur_sym}"]
            disc_rows = []

    curr_sym_str = currency_info.get("symbol") or ("$" if curr_code == "USD" else f"{curr_code} ")
    summary = _compute_report_summary(conn, job_dir, settings, curr_code, fx_rate, aws_fx_rate, curr_sym_str)
    assump_headers, assump_rows = _build_assumptions_table(job_dir, conn=conn)
    conn.close()

    if fmt == "csv":
        if by_assumptions:
            headers, rows = assump_headers, assump_rows
        elif level != "line-item":
            if by_instance:
                headers, rows = inst_headers, inst_rows
            elif by_discounts:
                headers, rows = disc_headers, disc_rows
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(headers)
            w.writerows(rows)
            if not by_assumptions and not by_discounts and level != "line-item" and not by_instance:
                w.writerow([])
                w.writerow(["SUMMARY", f"Customer: {summary['customer_name']}", f"Analysis Date: {summary['analysis_date']}", f"Line Items: {summary['line_items']}", f"Primary GCP Region: {summary['primary_gcp_region']}", f"Currency: {summary['currency']}"])
                for warn in summary.get("data_gap_warnings", []):
                    w.writerow(["WARNING", warn])
                for c in summary.get("cards", []):
                    w.writerow([c["label"], c["formatted"], c["sub"]])
                w.writerow(["SUBTOTAL SECTION A (MAPPED WORKLOAD)", f"AWS: {summary['section_a']['aws_cost']}", f"GCP OD: {summary['section_a']['gcp_od']}"])
                w.writerow(["SUBTOTAL SECTION B (PASSTHROUGH / NON-WORKLOAD / UNPRICED)", f"AWS: {summary['section_b']['aws_cost']}", f"GCP OD: {summary['section_b']['gcp_od']}"])
                w.writerow(["GRAND TOTAL (LIST PRICES)", f"AWS: {summary['grand_total']['aws_cost']}", f"GCP OD: {summary['grand_total']['gcp_od']}"])
                w.writerow(["FOOTER", "Generated by facets.cloud — Cloud Cost Intelligence Platform", "https://www.facets.cloud/", f"Report generated {summary['generated_at']} UTC · engine: {summary['engine']} · settings v: {summary['settings_version']} · Prices are estimates — verify with GCP Pricing Calculator before committing."])

    elif fmt == "json":
        items = [dict(zip(headers, r)) for r in rows]
        payload = {
            "level": level,
            "currency": curr_code,
            "metadata": {
                "customer": summary["customer_name"],
                "analysis_date": summary["analysis_date"],
                "line_items": summary["line_items"],
                "primary_gcp_region": summary["primary_gcp_region"],
                "currency": summary["currency"],
            },
            "summary": {
                "cards": summary["cards"],
                "aws_list_total": summary["aws_list_total"],
                "aws_net_bill": summary["aws_net_bill"],
                "aws_discounts": summary["aws_discounts"],
                "aws_mapped_cost": summary["aws_mapped_cost"],
                "gcp_on_demand": summary["gcp_on_demand"],
                **({"gcp_1yr_cud": summary["gcp_1yr_cud"]} if summary["show_cud_1yr"] else {}),
                **({"gcp_3yr_cud": summary["gcp_3yr_cud"]} if summary["show_cud_3yr"] else {}),
                "section_a": summary["section_a"],
                "section_b": summary["section_b"],
                "grand_total": summary["grand_total"],
            },
            "footer": {
                "brand": "Generated by facets.cloud — Cloud Cost Intelligence Platform",
                "url": "https://www.facets.cloud/",
                "note": f"Report generated {summary['generated_at']} UTC · engine: {summary['engine']} · settings v: {summary['settings_version']} · Prices are estimates — verify with GCP Pricing Calculator before committing.",
            },
            "rows_count": len(items),
            "data": items,
        }
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    elif fmt == "xlsx":
        import openpyxl

        wb = openpyxl.Workbook()
        wb.remove(wb.active)
        if level == "line-item":
            ws_li = _write_sheet(wb, "GCP Line Items", headers, rows)
            ws_li.insert_rows(1, 2)
            _attach_facets_logo(ws_li, "A1")
            _write_footer(ws_li, len(rows) + 5, summary)
        else:
            _write_analysis_sheet(wb, "GCP Cost Analysis", headers, rows, summary)
            _write_per_instance_sheet(wb, "Per-Instance Summary", inst_headers, inst_rows, summary)
            if disc_rows:
                _write_sheet(wb, "Discounts by Service", disc_headers, disc_rows)
        _write_sheet(wb, "Assumptions", assump_headers, assump_rows)
        wb.save(out_path)

    else:
        print(f"Unknown format: {fmt}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
