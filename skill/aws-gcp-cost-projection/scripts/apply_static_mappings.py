#!/usr/bin/env python3
from __future__ import annotations
"""
apply_static_mappings.py — Deterministic mappings for flat_hourly, object_storage,
per_request, block_storage, and data_transfer groups. Zero LLM tokens spent.

Usage:
    python3 apply_static_mappings.py <projection.duckdb>

Writes one <group>_mappings.json per handled group into projection-audit/mappings/.
These groups map by fixed rules (volume type, storage class, transfer direction),
so they are resolved here rather than by the LLM — deterministic and variance-free.
"""

import gzip, json, os, re, sys
from datetime import datetime, timezone

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import duckdb

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from egress_rates import (
    EGRESS_SKUS,
    cdn_egress_rate,
    interzone_sku_for_region,
    dest_bucket_for_internet,
    internet_egress_rate,
    interregion_rate,
    region_to_continent,
)
from region_prefix import UT_PAIR_RE, UT_PREFIX_TO_GCP
from usage_type_parser import transfer_direction
from config_loader import load_data_config as _cfg, load_assumptions
try:
    from log_utils import get_logger
    log = get_logger("apply_static_mappings")
except Exception:
    import logging
    log = logging.getLogger("apply_static_mappings")
try:
    from aws_normalizer import canonical_service
except Exception:  # pragma: no cover
    canonical_service = lambda _p: None

try:
    from diagnostics import diag, ERROR, WARN
except ImportError:
    def diag(*a, **k): pass
    ERROR, WARN = "error", "warn"

_inst_cfg = _cfg("instance-specs")
_gcp_cfg  = _cfg("gcp-model-config")
_svc_cfg  = _cfg("service-classification")
_ASSUMPTIONS = load_assumptions()  # committed defaults; per-job overrides via load_assumptions(job_dir)


def _safe_path(base: str, *parts: str) -> str:
    """Resolve path and verify it stays within base (path traversal guard)."""
    p = os.path.realpath(os.path.join(base, *parts))
    if not p.startswith(os.path.realpath(base) + os.sep) and p != os.path.realpath(base):
        raise ValueError(f"Path escapes base directory: {p}")
    return p

GCS_NEARLINE            = "Nearline Storage"
GCS_STANDARD            = "Standard Storage"
GCS_ARCHIVE             = "Archive Storage"
GCS_COLDLINE            = "Coldline Storage"
GCP_COMPUTE_ENGINE      = "Compute Engine"
from unit_equivalence import GB_TO_GIB, GIBPS_TO_MIBPS, derive_multiplier  # Exact IEC 80000-13 constants


# CUD discount multipliers — single source of truth for the last-resort
# fallback used by both apply_rates.py and validate_fix.py when
# data/cud_pct.json (the real source of truth both scripts load first) is
# unavailable. Previously hand-copied into each file separately — harmless
# while the two copies matched, but nothing enforced that; a future edit to
# one (e.g. an updated AlloyDB rate) could silently drift from the other,
# producing inconsistent 1yr/3yr discounts between the pricing pass and the
# validator meant to catch pricing errors.
def _load_cud_fallback() -> dict:
    raw = _cfg("cud_pct")
    if raw:
        res = {}
        for k, v in raw.items():
            if k in ("_meta", "cud_eligible"):
                continue
            if isinstance(v, dict) and "1yr_multiplier" in v and "3yr_multiplier" in v:
                res[k] = (float(v["1yr_multiplier"]), float(v["3yr_multiplier"]))
            elif isinstance(v, (list, tuple)) and len(v) >= 2:
                res[k] = (float(v[0]), float(v[1]))
        if res:
            return res
    return {
        GCP_COMPUTE_ENGINE: (0.63, 0.45),
        "Compute Engine Memory Optimized": (0.59, 0.30),
        "Cloud SQL": (0.75, 0.48),
        "Cloud Spanner": (0.75, 0.60),
        "Cloud Bigtable": (0.75, 0.60),
        "Memorystore": (0.80, 0.60),
        "Cloud Memorystore": (0.80, 0.60),
        "Cloud Memorystore for Redis": (0.80, 0.60),
        "Cloud Memorystore for Memcached": (0.80, 0.60),
        "Memorystore for Valkey": (0.80, 0.60),
        "AlloyDB": (0.75, 0.60),
        "Cloud Run": (0.83, 0.67),
        "DEFAULT": (1.0, 1.0),
    }

CUD_PCT_FALLBACK = _load_cud_fallback()

# Both were wrong and, combined, made every SQS/SNS/Kinesis per_request row
# unresolvable regardless of desc_pattern: real catalog service_name is
# "Cloud Pub/Sub" (not "Pub/Sub" — services.json lookup by exact displayName
# silently failed, so resolve_sku returned None before ever reaching the SKU
# scan), and the real SKU is named "Message Delivery Basic" (billed per TiB,
# ~10 MiB/mo free then $40/TiB) — "Pub/Sub Message Delivery" never matched
# any real SKU description either. Confirmed via a live catalog sweep.
PUBSUB_MESSAGE_DELIVERY = "Message Delivery Basic"
GCP_PUBSUB              = "Cloud Pub/Sub"
GCP_BALANCED_PD         = "Balanced PD Capacity"
GCP_HYPERDISK_BALANCED  = "Hyperdisk Balanced Capacity"  # real catalog name, confirmed
# cheaper than classic Balanced PD Capacity in every region checked (e.g. $0.08 vs
# $0.10/GiBy.mo in us-east4) — used for gp3/io1/io2 capacity specifically, since those
# volume types also get a provisioned-IOPS/throughput fee priced against Hyperdisk
# Balanced IOPS/Throughput SKUs (a genuinely separate, non-interoperable product line
# from classic PD — classic Balanced PD has no standalone IOPS SKU at all, confirmed
# via find-sku.sh). Pairing classic-PD capacity with Hyperdisk-only performance
# add-ons on the same disk isn't purchasable on real GCP; Hyperdisk Balanced Capacity
# keeps the whole volume within one real, coherent product family.
GCP_CLOUD_ARMOR_ENTERPRISE_ENROLLMENT = "Networking Cloud Armor Enterprise Paygo: Enrollment"
# Real catalog SKU, confirmed: flat $200/mo, region 'global'. This is the actual
# GCP charge for the Enterprise tier that Bot Control/Fraud Control/Anti-DDoS
# managed-rule protection requires — previously these AWS fixed-fee rows had no
# dedicated branch at all (see map_flat_hourly below) and fell through to the
# "Other Hourly Charge" sentinel, which never resolves to a real SKU, forcing an
# unconditional passthrough even though a real GCP SKU for this exact feature exists.
GCP_STANDARD_PD         = "Storage PD Capacity"  # real catalog name (confirmed via find-sku.sh);
# the old "Standard Persistent Disk Capacity" string never matched any real SKU, so
# resolve_sku() always returned None here and every st1/sc1/standard/magnetic EBS row
# silently fell through to apply_rates.py's downstream word-overlap lazy-fill resolver
# instead — which then mismatched onto an unrelated, pricier "Hyperdisk Balanced Storage
# Pools Standard Capacity" SKU purely because it shared the generic words "Standard"/
# "Capacity", producing a real ~1.73x overprice on EBS Magnetic/st1/sc1 rows.
GCP_CLOUD_STORAGE       = "Cloud Storage"
GCP_CLOUD_SQL           = "Cloud SQL"
GCP_MEMORYSTORE         = "Cloud Memorystore for Redis"
GCP_MEMORYSTORE_MEMCACHED = "Cloud Memorystore for Memcached"
GCP_MEMORYSTORE_VALKEY  = "Memorystore for Valkey"

_MANAGED_AVAIL_CACHE = None


def is_managed_service_available(api_host, region):
    """True if the GCP managed service (by API host, e.g. 'memorystore.googleapis.com')
    is offered in `region`. Consults data/managed_service_availability.json — the
    managed-service analogue of verify_compute_availability.py's gate
    (WORKORDER_best_fit_target_selector §3.3). Never-break: a missing file or an
    un-curated host defaults to True (don't block a mapping on absent data); only a
    host that IS curated gates its unlisted regions."""
    global _MANAGED_AVAIL_CACHE
    if not region or region == "global":
        return True
    if _MANAGED_AVAIL_CACHE is None:
        try:
            with open(os.path.join(DATA_DIR, "managed_service_availability.json"),
                      encoding="utf-8") as _f:
                _MANAGED_AVAIL_CACHE = json.load(_f)
        except Exception:
            _MANAGED_AVAIL_CACHE = {}
    host_map = _MANAGED_AVAIL_CACHE.get(api_host)
    if not isinstance(host_map, dict):
        return True
    return bool(host_map.get(region, False))
GCP_FILESTORE_HDD       = "Filestore Capacity Basic HDD"
GCP_DATAPROC            = "Dataproc"

# Static mappers (map_object_storage, map_fsx, map_per_request, ...) deliberately
# passthrough certain charge types PERMANENTLY — e.g. S3 Early-Delete penalties,
# Glacier retrieval fees, Object Lambda, FSx ONTAP/OpenZFS — because there is no
# real GCP equivalent, not because nobody has mapped them yet. They stamp this
# intent into projection_note using this consistent phrasing (grep the mappers
# for "no G.*equivalent" to see all the call sites). Single source of truth so
# every downstream gate/repair script (auto_review.py, ensure_catalog_coverage.py,
# validate_fix.py) honors the same intentional-passthrough rows identically —
# a repair pass that doesn't check this will "fix" an intentional decision into
# a wrong, invented SKU (observed: S3 Glacier Early-Delete → ~50x under-projection,
# CloudWatch Log Storage → ~16x over-projection).
INTENTIONAL_PASSTHROUGH_NOTE_ILIKE = _svc_cfg.get("intentional_passthrough_note_ilike", [
    "%no GCS equivalent%",
    "%no GCP equivalent%",
    "%no direct GCP equivalent%",
    "%forced via assumption%",
])

STATIC_MAPPER_ROW_COLS = [
    "aws_li_key", "mechanic_group", "product", "usage_type", "unit",
    "aws_amortized_cost", "region", "gcp_region", "operation", "volume_type",
    "total_usage", "instance_type", "instance_ram_gb", "deployment_option", "database_engine",
    "pricing_model", "product_code", "instance_vcpus", "operating_system", "license_model", "line_item_type",
    "billing_month", "from_region", "to_region", "mechanic_rule",
]


def intentional_passthrough_exclude_clause(column):
    """SQL AND-clause excluding rows that are INTENTIONAL, permanent passthroughs.

    Primary test: the structured passthrough_reason column (kind='intentional').
    Fallback: the legacy projection_note ILIKE patterns, kept so job DBs created
    before passthrough_reason existed still behave correctly. Do not remove them.

    `column` is the fully-qualified projection_note reference, e.g.
    'm.projection_note'. The matching passthrough_reason column is derived from
    the same table alias.
    """
    note_clause = " AND ".join(
        f"COALESCE({column}, '') NOT ILIKE '{p}'" for p in INTENTIONAL_PASSTHROUGH_NOTE_ILIKE
    )
    alias = column.rsplit(".", 1)[0] + "." if "." in column else ""
    try:
        import passthrough_reasons as _pr
        intent_list = _pr.sql_in_list(_pr.INTENTIONAL_REASONS)
        reason_clause = (
            f"COALESCE({alias}passthrough_reason, '') NOT IN ({intent_list})"
        )
        return f"({reason_clause}) AND ({note_clause})"
    except Exception:
        return note_clause


class SKUMeta(str):
    """str subclass returned by resolve_sku().
    Existing callers that do `if sku:` or `entry["gcp_sku_id"] = sku` continue
    to work unchanged. New callers access .unit, .resource_group, and .display_quantity.
    """
    def __new__(cls, sku_id, unit=None, resource_group=None, display_quantity=1.0):
        obj = str.__new__(cls, sku_id or "")
        obj.unit = unit
        obj.resource_group = resource_group
        obj.display_quantity = float(display_quantity or 1.0)
        return obj

    def __bool__(self):
        return bool(str.__str__(self))

    @property
    def sku_id(self):
        return str.__str__(self) or None


def months_covered(rows):
    """How many distinct billing months this bill spans.

    Returns (count, known). `known` is False when no row carries a usable
    billing month -- ingest writes '' for bills with no date column, and ''
    is a single shared value, not a month. Callers must not treat an unknown
    month count as 1 real month without saying so.
    """
    months = {m for m in (r.get("billing_month") for r in rows) if m}
    if not months:
        return 1, False
    return len(months), True

# ---------------------------------------------------------------------------
# Lookup tables
# ---------------------------------------------------------------------------

# object_storage: S3 storage class → GCS storage class SKU family.
# SKU names must use current GCS catalog vocabulary ("Standard Storage <region>").
# The legacy name "Regional Storage" word-matched an Archive Storage SKU
# ($0.0015/GB vs Standard's $0.023/GB — a 15x underprojection on bill3).
# ---------------------------------------------------------------------------
# S3 → GCS routing
#
# Two-pass approach:
#   Pass 1: usage_type structural codes (authoritative, always present in CUR exports)
#   Pass 2: blob fallback for PDF/summary bills where usage_type is empty/generic
#   Pass 3 (in main): LLM for truly unknown rows
#
# Pass 1 — keyed on usage_type substrings (region prefix is stripped by lower()).
# None  = no GCP equivalent, passthrough at AWS cost.
# str   = GCS storage class name to map to.
# Order matters: more specific patterns must precede shorter ones they overlap with.
# ---------------------------------------------------------------------------
_S3_USAGE_TYPE_ROUTING = [
    # Intelligent-Tiering storage tiers (most specific first — must precede catch-alls)
    ("timedstorage-int-fa-bytehrs",       GCS_STANDARD),   # IT frequent access → Standard
    ("timedstorage-int-ia-bytehrs",       GCS_NEARLINE),   # IT infrequent access → Nearline
    ("timedstorage-int-aa-bytehrs",       GCS_COLDLINE),   # IT Archive Instant Access → Coldline ($0.005/GB)
    ("timedstorage-int-daa-bytehrs",      GCS_ARCHIVE),    # IT Deep Archive Access → Archive ($0.002/GB)
    # Glacier variants
    ("timedstorage-deeparchivebytehrs",   GCS_ARCHIVE),    # Glacier Deep Archive (compact form)
    ("timedstorage-glacierdeeparchive",   GCS_ARCHIVE),    # Glacier Deep Archive (expanded form)
    ("timedstorage-gda-bytehrs",          GCS_ARCHIVE),    # GDA alias
    ("timedstorage-glacierbytehrs",       GCS_COLDLINE),   # Glacier Flexible → Coldline (90-day minimum matches AWS's 90-day min; GCS Archive's 365-day minimum does not)
    ("timedstorage-gir-bytehrs",          GCS_COLDLINE),   # Glacier Instant Retrieval
    # IA variants
    ("timedstorage-sia-bytehrs",          GCS_NEARLINE),   # Standard-IA
    ("timedstorage-zia-bytehrs",          GCS_NEARLINE),   # One Zone-IA
    # Standard / RRS (catch-all last within timedStorage family)
    ("timedstorage-rrs-bytehrs",          GCS_STANDARD),   # Reduced Redundancy
    ("timedstorage-bytehrs",              GCS_STANDARD),   # Standard (also catches staging/glacier-staging)
    # Bare "TimedStorage" (no class suffix, older CUR format) is handled by the blob
    # fallback via operation-text keywords ("storage in Standard", etc.) — no catch-all
    # here because "timedstorage" as substring would prematurely match deeper keys.

    # IT monitoring fee: GCS Autoclass has no per-object monitoring charge — $0 on GCP
    ("monitoring-automation-int",         "ignore"),
    # S3 Storage Analytics: per-object analysis report; no GCS equivalent — passthrough
    ("storageanalytics",                  None),
    # Retrieval fees: GCS Nearline/Coldline/Archive have no explicit retrieval charge
    # (cost difference is baked into lower storage rates). Passthrough at AWS cost.
    ("retrieval",                         None),   # ZIA/SIA/Glacier retrieval — passthrough
    ("int-ret",                           None),   # IT retrieval — passthrough
    ("ret-bytehrs",                       None),   # Glacier retrieval — passthrough
    ("earlydelete",                       None),   # Early delete penalty
    ("obj-lambda",                        None),   # S3 Object Lambda (no GCP equivalent)
]

# Region prefix codes embedded in product/usage_type (e.g. "APS3-", "USE1-", "EUW1-")
_S3_REGION_PREFIX_RE = re.compile(r'^[a-z]{2,4}\d?-', re.IGNORECASE)

def _s3_extract_code_from_product(product: str) -> str:
    """For PDF/simplified CUR where usage_type is empty, the AWS usage_type code is
    often embedded as a suffix in the product field:
      'Amazon Simple Storage Service APS3-TimedStorage-ByteHrs' → 'timedstorage-bytehrs'
    Returns the extracted code (lowercased, region-prefix stripped), or ''.
    """
    # Strip the S3 service name prefix
    code = re.sub(r'^amazon\s+simple\s+storage\s+service\s*', '', product.strip(), flags=re.IGNORECASE)
    # Strip leading region prefix (APS3-, USE1-, EU-, etc.)
    code = _S3_REGION_PREFIX_RE.sub('', code)
    return code.lower().strip()


def _s3_route_usage_type(usage_type_lower: str):
    """Return GCS class name, None (passthrough), or sentinel 'unknown'."""
    for key, gcs_class in _S3_USAGE_TYPE_ROUTING:
        if key in usage_type_lower:
            return gcs_class  # str or None
    return "unknown"

# Pass 2 — blob fallback for PDF/summary bills where usage_type is unpopulated.
# Keyed on human-readable substrings that appear in operation/product/description.
_S3_BLOB_FALLBACK_MAP = {
    "glacier deep archive": GCS_ARCHIVE,
    "glacierdeeparchive":   GCS_ARCHIVE,
    "glacier instant":      GCS_COLDLINE,
    "glacierinstant":       GCS_COLDLINE,
    "glacier flexible":     GCS_COLDLINE,   # 90-day minimum matches AWS's 90-day min; Archive's 365-day minimum does not
    "glacierflexible":      GCS_COLDLINE,
    "archive instant":      GCS_COLDLINE,
    "standard-ia":          GCS_NEARLINE,
    "standardia":           GCS_NEARLINE,
    "onezone-ia":           GCS_NEARLINE,
    "intelligent":          GCS_STANDARD,   # IT frequent access is the dominant tier
    "standard":             GCS_STANDARD,
    # Old-format Glacier (operation says "Amazon Glacier" — pre-2021 naming for Glacier Flexible)
    "amazon glacier":       GCS_COLDLINE,
    # GCS Autoclass has no per-object monitoring fee → $0 on GCP
    "per 1,000 objects":         "ignore",
    "per 1000 objects":          "ignore",
    "monitoring and automation": "ignore",
    "monitoringautomation":      "ignore",
    # Plain "S3 Storage" operation text (very flat CUR format)
    "s3 storage":                GCS_STANDARD,
    # No GCS equivalent — passthrough at AWS cost
    "glacier requests":     None,   # Glacier transition/lifecycle requests
    "early delete":         None,
    "earlydelete":          None,
}

def _s3_route_blob(blob: str):
    """Blob fallback: longest key first to avoid 'standard' matching 'standard-ia'."""
    for key in sorted(_S3_BLOB_FALLBACK_MAP, key=len, reverse=True):
        if key in blob:
            return _S3_BLOB_FALLBACK_MAP[key]
    return "unknown"

# flat_hourly: usage_type/product/operation fragment → (GCP service, SKU description pattern, unit_multiplier)
# SKU IDs are resolved at runtime from the bundled GCP catalog — no hardcoding.
# sku_desc_pattern: regex matched against sku["description"] in the catalog file.
FLAT_HOURLY_MAP = [
    # ALB maps to Regional External Application Load Balancer Forwarding Rule Minimum
    (r"LoadBalancerUsage.*application|ALB|Application LoadBalancer",
     "Networking", r"Regional External Application Load Balancer Forwarding Rule Minimum", 1.0),
    # "Network Load Balancer Forwarding Rule Minimum" (the old pattern here)
    # never matches any real SKU verbatim — it's a SUBSTRING of several
    # Proxy NLB variants ("Regional External/Internal Proxy Network Load
    # Balancer Forwarding Rule Minimum...", confirmed via find-sku.sh), and
    # resolve_sku()'s substring search picked one of those by accident. AWS
    # NLB is a Layer-4 PASSTHROUGH load balancer — Proxy NLB is a genuinely
    # different, non-interoperable GCP product family (like the EBS
    # gp3/Hyperdisk mixing bug) and was also ~2.8x pricier ($0.028/h Proxy
    # vs $0.01/h Passthrough). Real correct target confirmed in catalog:
    # "Global External Passthrough Network Load Balancer Forwarding Rule".
    (r"LoadBalancerUsage.*network|NLB|Elastic Load Balancing - Network|Network LoadBalancer-hour",
     "Networking", r"Global External Passthrough Network Load Balancer Forwarding Rule", 1.0),
    # NOTE: AWS WAF WebACL/Rule fixed fees are handled by a DEDICATED branch
    # at the top of map_flat_hourly() instead of a plain table entry here —
    # different bill formats express this same charge with genuinely
    # different total_usage units (CUR "WebACL-Hour" in raw hours; PDF-format
    # "WebACLV2"/operation text like "web ACL created (prorated hourly)
    # (3.978 Month)" already gives total_usage in MONTHS) requiring different
    # unit_multiplier per format — a single fixed-multiplier tuple can't
    # express that. Confirmed real: a first attempt at a fixed-multiplier
    # entry here matched neither format's actual text at all (patterns were
    # narrower than the real bill phrasing), silently fell through to the
    # vague "Other Hourly Charge" default, and landed on an unrelated Static
    # IP Charge SKU — a ~99.8% underprice on a real customer job.
    # Bare "LoadBalancerUsage" is the CUR-format Classic-ELB token. PDF bills
    # instead spell this out as "Elastic Load Balancing - Classic" (usage_type)
    # / "LoadBalancer-hour (or partial hour)" (operation) with no Application/
    # Network qualifier — since those qualified variants are already claimed by
    # the two rules above, a bare "LoadBalancer-hour" or "- Classic" reaching
    # this point is unambiguously Classic ELB. Without this, PDF Classic-ELB
    # rows fell through to the generic Compute Engine "Other Hourly Charge"
    # default instead of pricing against a load-balancer SKU at all.
    # NB: the GCP catalog's actual SKU description for this legacy/generic
    # forwarding-rule charge is "Cloud Load Balancer Forwarding Rule Minimum" —
    # no "Classic" ever appears in a real catalog description. The previous
    # pattern here never matched anything, so every AWS Classic-ELB row fell
    # back to passthrough with a "no rate available" note despite a real,
    # priced GCP equivalent existing (confirmed: SKU BD15-114E-9273, $0.028/hr
    # in asia-southeast1).
    (r"LoadBalancerUsage|Elastic Load Balancing - Classic|LoadBalancer-hour",
     "Cloud Load Balancing", r"Cloud Load Balancer Forwarding Rule Minimum", 1.0),
    # P-15: Cloud NAT gateway hours are handled in map_flat_hourly directly with Public/Private
    # splitting, per-VM-hour modeling, and assumption metadata.
    # Transit Gateway → Network Connectivity Center (NCC) VPC Network Spoke ($0.10/hr).
    # AWS Transit Gateway is a hub-and-spoke cloud router; the faithful GCP rebuild is
    # NCC (hub is free + one spoke per VPC attachment), matching Google's architecture guide.
    (r"TransitGateway-Hours|TransitGateway|TGW",
     "Networking", r"Network Connectivity Center Spoke Hours VPC Network Spoke", 1.0),
    # EKS cluster management fee $0.10/hr → GKE cluster management fee $0.10/hr (parity).
    # Route to "Zonal Kubernetes Clusters" SKU; Regional EKS clusters are rare in CUR.
    (r"AmazonEKS|EKS.*Hours|EKSCluster|CreateOperation|Elastic Container Service for Kubernetes",
     "Kubernetes Engine", r"Zonal Kubernetes Clusters", 1.0),
    # VPC idle/allocated (but not in-use) public IPv4: CUR usage_type is
    # "PublicIPv4:IdleAddress" or operation is "AllocateAddressVPC".
    # Flat-CSV/PDF bills write "Idle public IPv4 address" in the operation field.
    # GCP equivalent is "Static IP Charge" ($0.010/hr in most regions).
    # MUST come before the in-use rule: both "Idle" and "InUse" operation texts
    # contain the substring "public IPv4 address", so in-use would match idle
    # rows first if ordered the other way.
    (r"PublicIPv4.*Idle|IdleAddress|AllocateAddress|[Ii]dle.*[Pp]ublic.*[Ii][Pp][Vv]4|[Ii]dle.*[Ii][Pp][Vv]4",
     GCP_COMPUTE_ENGINE, r"Static IP Charge", 1.0),
    # VPC in-use public IPv4: CUR usage_type is "PublicIPv4:InUseAddress";
    # older/simplified CUR may say "In-use public IPv4" or "ElasticIP".
    (r"In-use public IPv4|public IPv4 address|ElasticIP|EIP|PublicIPv4.*InUse|InUseAddress",
     GCP_COMPUTE_ENGINE, r"External IP Charge on a Standard VM", 1.0),
    (r"VPN",
     "Cloud VPN", r"Cloud VPN Tunnel", 1.0),
    # DirectConnect port hours (§4.16) are now handled by a dedicated speed-aware
    # branch in map_flat_hourly (parsing 1G/10G/100G/400G and hosted tiers), replacing
    # the flat 10G Dedicated circuit entry here.
    # Global Accelerator's per-hour FIXED FEE (accelerator provisioned,
    # independent of traffic volume) is a genuinely different charge from GA's
    # data-transfer/egress rows below it — the blanket "no SKU" rule used to
    # catch both under one regex, even though this specific fee has a real,
    # fair GCP equivalent: the anycast static-IP forwarding rule a Global
    # External ALB requires is billed the same way (a flat per-hour minimum,
    # independent of traffic), via "Cloud Load Balancer Forwarding Rule
    # Minimum Global" ($0.025/hr, global — confirmed via data/catalog.duckdb:
    # sku_id DEE3-C42E-3E4D). Must come before the broader GA/CloudFront
    # catch-all below so this specific fixed-fee shape is matched first.
    (r"(?:GlobalAccelerator|Global Accelerator).*fixed.?fee|fixed.?fee.*(?:GlobalAccelerator|Global Accelerator)",
     "Networking", r"Cloud Load Balancer Forwarding Rule Minimum Global", 1.0),
    # Global Accelerator / CloudFront (see PER_REQUEST_MAP below) intentionally
    # do NOT map to a resolved SKU. GCP has no per-GB "Cloud CDN cache egress"
    # charge the way AWS bills CloudFront/GA egress — Cloud CDN's only
    # CDN-specific line items are "Cache Fill" (origin-to-cache pull, the
    # opposite direction) and a subscription-based "Media CDN Cache Egress
    # Subscription" commitment product, neither of which is a fair pay-as-you-go
    # equivalent. Cache-served bytes actually bill as standard internet egress
    # in GCP's real pricing model, but guessing a specific egress tier/SKU here
    # risks a confidently wrong number; passthrough is the honest answer until
    # this needs a real architecture-review flag like OpenSearch/managed-DB do.
    (r"GlobalAccelerator|Global Accelerator",
     None, None, 1.0),
]
FLAT_HOURLY_DEFAULT_SERVICE = GCP_COMPUTE_ENGINE
FLAT_HOURLY_DEFAULT_DESC    = r"Other Hourly Charge"

# per_request: product/usage_type → GCP service + SKU family + unit_multiplier
# ORDER MATTERS — first match wins. Lambda GB-Second must precede generic Lambda
# so compute-time rows get CPU Allocation Time, not invocation pricing.
PER_REQUEST_MAP = [
    # Two separate, still-real bugs found and fixed here:
    # 1. Wrong GCP service entirely: AWS Lambda's real GCP-native equivalent is
    #    the "Cloud Run Functions" service, NOT plain "Cloud Run" (a different,
    #    sibling service in the catalog for container-based Cloud Run
    #    services/jobs) — confirmed via find-sku.sh: "Cloud Run" has no
    #    Lambda-relevant SKUs at all, so both rows below always resolved to
    #    nothing under the old service name.
    # 2. Real catalog descriptions are "Cloud Run functions Memory
    #    (Request-based billing)" and "Cloud Run Functions Invocations" — the
    #    old "Services CPU (Instance-based billing)"/"Cloud Run Requests"
    #    patterns never matched any real SKU description either, on top of
    #    the wrong service. Confirmed live: a PDF-format bill's Lambda rows
    #    landed in mechanic_group='misc' (pricing_unit didn't match the
    #    classify rule's CUR-format-only "Requests"/"Lambda-GB-Second" tokens)
    #    and got correctly priced by the Phase 2 LLM's own find-sku.sh search
    #    — but any CUR-format bill, where Lambda rows DO route through this
    #    deterministic per_request path, would have silently gotten zero SKU
    #    found from both of the old entries.
    # "SimpleQueue"/"SimpleNotification" (no space) never matched the real AWS
    # product name ("Amazon Simple Queue Service", with a space) — confirmed
    # real: these two rules never fired for standard CUR/PDF product text,
    # silently leaving every SQS/SNS row as an unpriced passthrough instead of
    # mapping to Pub/Sub. `\s*` allows the space AWS's real product name has.
    (r"SQS|Simple\s*Queue",    GCP_PUBSUB,         PUBSUB_MESSAGE_DELIVERY,              1.0),
    (r"SNS|Simple\s*Notification", GCP_PUBSUB,     PUBSUB_MESSAGE_DELIVERY,              1.0),
    (r"Kinesis",               GCP_PUBSUB,         PUBSUB_MESSAGE_DELIVERY,              1.0),
    # Was "Cloud Endpoints" — swept the real catalog before writing this: "Cloud
    # Endpoints" isn't even its own billed service in GCP's catalog at all (zero
    # SKUs, zero service entry), so that label was never going to resolve to
    # anything. GCP's actual direct product match is literally named "API
    # Gateway" — but its own catalog entry has ONLY network-egress SKUs (23 of
    # them, all GiBy-priced), no per-call/per-request SKU whatsoever — GCP's API
    # Gateway genuinely doesn't charge per call the way AWS does; the request
    # itself is free, cost comes from whatever backend (Cloud Run/Cloud
    # Functions) it invokes. Apigee has real per-call pricing but was
    # deliberately rejected as the mapping target: Apigee's pricing model is
    # flat platform-tier + call-package based, not a simple $/million-requests
    # rate, and came out ~5.7x off AWS's actual per-request cost when compared
    # directly. So this stays passthrough either way — but the label is now the
    # real matching product ("API Gateway"), not a non-existent placeholder.
    (r"ApiGateway|API Gateway","API Gateway", "API Gateway Requests",          1.0),
    (r"StepFunctions|Step Functions",
                               "Workflows",       "Workflow Steps",                1.0),
    (r"EventBridge|EventBus",  "Eventarc",        "Eventarc Events",               1.0),
    # CloudFront intentionally has NO entry here — see the Global Accelerator
    # comment in FLAT_HOURLY_MAP above for why. Falling through to this
    # function's "no known GCP equivalent" branch gives an honest passthrough
    # instead of a confidently wrong "Cache Egress" SKU that doesn't exist.
    (r"WAF",                   "Cloud Armor",     "Cloud Armor Requests",          1.0),
    # Route 53 DNS queries → Cloud DNS. Both charge $0.40/M for first 1B queries
    # and $0.20/M thereafter — cost parity. Hosted-zone fees are handled by the explicit
    # hosted-zone branch at the top of map_per_request() (FLAT_HOURLY_MAP has
    # no Route 53 entry, and zones bill per month, so an hourly mechanic could
    # never have caught them), leaving only per-query rows for this pattern.
    # Pattern matches catalog SKU "DNS Query (port 53)".
    # Negative lookahead excludes "Route 53 Application Recovery Controller"
    # (ARC) — a different, hourly-billed cluster/control-plane product that
    # only shares the "Route 53" brand name; classify_mechanics.py already
    # keeps ARC rows out of this mechanic_group entirely (see its own
    # comment), this is defense-in-depth for this generic pattern table.
    (r"Route.?53(?!.*Recovery Controller)", "Cloud DNS", "DNS Query",             1.0),
    # All five of these AI-service entries were broken the same way Pub/Sub
    # was: found while auditing every resolve_sku() service-name literal in
    # this file against the real services.json list. Every one of these
    # service names AND sku_name/desc_pattern strings was wrong — none
    # matched any real catalog entry, so Rekognition/Comprehend/Translate/
    # Polly/Transcribe rows always silently fell to passthrough regardless of
    # bill content, same as SQS/SNS/Kinesis did. Corrected to the real
    # service names below; SKU-level per-operation pricing (these AWS
    # services each have several billing dimensions — e.g. Rekognition splits
    # image vs. video analysis, Transcribe bills per-minute-of-audio, Polly
    # per-character) has NOT been individually verified unit-for-unit against
    # each GCP SKU, so `service == GCP_AI_SERVICES` forces honest passthrough
    # below rather than risk the same unit-mismatch class of bug caught for
    # Pub/Sub (request-count vs. data-volume) — a real SKU resolving
    # successfully is not proof the units actually match.
    (r"Rekognition",           "Cloud Vision API",       "Vision API Requests",     1.0),
    (r"Comprehend",            "Cloud Natural Language", "NL API Requests",         1.0),
    (r"Translate",             "Translate",              "Translation Characters",  1.0),
    (r"Polly",                 "Cloud Text-to-Speech API", "TTS Characters",        1.0),
    (r"Transcribe",            "Cloud Speech API",       "STT Audio",               1.0),
]
GCP_AI_SERVICES = frozenset({
    "Cloud Vision API", "Cloud Natural Language", "Translate",
    "Cloud Text-to-Speech API", "Cloud Speech API",
})

# block_storage: EBS volume_type → GCP Persistent Disk tier (desc_pattern searched
# in the Compute Engine catalog). RDS/managed-db storage rows that landed here map
# to Cloud SQL storage instead (branched on product in map_block_storage).
EBS_VOLUME_MAP = {
    # gp2 never gets a separate provisioned-IOPS/throughput fee (IOPS is bundled
    # into capacity, scaling with volume size) — unlike gp3/io1/io2, there is no
    # coupled Hyperdisk-only performance SKU forcing it to stay in that product
    # family. Hyperdisk Balanced also isn't attachable to every machine series
    # (notably not N2D, the default x86 target family for most EC2 fleets) —
    # defaulting gp2 to it produces disk/instance combinations that don't
    # actually deploy on GCP. Classic Balanced PD Capacity is a correct,
    # broadly-attachable standalone match with no such compatibility gap.
    "gp2": GCP_BALANCED_PD,
    # gp3 DOES get a separate provisioned-IOPS/throughput fee (priced against
    # Hyperdisk Balanced IOPS/Throughput elsewhere in this function) — must
    # stay on Hyperdisk Balanced Capacity for the same volume, not classic
    # Balanced PD (a different, non-interoperable product family with no
    # IOPS SKU of its own).
    "gp3": GCP_HYPERDISK_BALANCED,
    "io1": "Extreme PD Capacity",
    "io2": "Extreme PD Capacity",
    "st1": GCP_STANDARD_PD,
    "sc1": GCP_STANDARD_PD,
    "standard": GCP_STANDARD_PD,
    "magnetic": GCP_STANDARD_PD,
}
EBS_DEFAULT_DESC = GCP_HYPERDISK_BALANCED

# data_transfer: direction inferred from usage_type. Ingress is free on GCP → ignore.
# Inter-zone / inter-region / internet egress each map to their egress SKU family.
def _transfer_target(usage_type, operation, from_region=None, to_region=None):
    """Classify AWS data-transfer direction. Delegates to usage_type_parser.transfer_direction."""
    return transfer_direction({
        "usage_type": usage_type,
        "operation": operation,
        "from_region": from_region,
        "to_region": to_region,
    })


SKILL_DIR = os.environ.get("SKILL_DIR", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR  = os.path.join(SKILL_DIR, "data")
# Global SKU cache shared across all jobs — built once by prefetch_skus.py, appended on miss
RESOLVED_SKUS_FILE = os.path.join(DATA_DIR, "resolved_skus.json")

with open(os.path.join(DATA_DIR, "ec2-instance-types.json")) as _f:
    _EC2_TYPES_FOR_VCPU = json.load(_f)
_EC2_TYPES = _EC2_TYPES_FOR_VCPU

# AWS dense-storage families ship spinning HDD, not NVMe flash. GCP has no
# dense-HDD local-storage product at all, so this capacity must never be priced
# against the "SSD backed Local Storage" SKU (~$0.08/GiB-mo, ~10x too high).
_DENSE_HDD_FAMILIES = {"d2", "d3", "d3en", "h1"}


def _local_storage_media(itype, type_entry):
    """'hdd' | 'nvme' | None for an instance type.

    Prefers the storage_media field written by refresh_ec2_specs.py; falls back
    to the dense-HDD family list for catalogs generated before that field
    existed. Returns None when there is no local storage at all.
    """
    media = (type_entry or {}).get("storage_media")
    if media:
        return media
    fam = (itype or "").strip().lower().split(".")[0]
    if fam in _DENSE_HDD_FAMILIES:
        return "hdd"
    return "nvme" if (type_entry or {}).get("storage_gb") else None


_MAP_CONFIG_PATH = os.path.join(DATA_DIR, "family_map.json")
with open(_MAP_CONFIG_PATH) as _f_map:
    _cfg_family_map = json.load(_f_map)

_AWS_WORKLOAD = _cfg_family_map["aws_workload"]
_ARCH_SUFFIX = _cfg_family_map["arch_suffix"]
_GCP_FAMILIES = _cfg_family_map["gcp_families"]
_ARM_PREFIX = set(_cfg_family_map.get("arm_prefix", []))
_GPU_PROFILES_CFG = _cfg_family_map.get("gpu_profiles", {})

_ACCEL_CHIPS_CFG = _cfg("accelerator-chips")
_ACCEL_CHIPS = _ACCEL_CHIPS_CFG.get("chips", {}) if _ACCEL_CHIPS_CFG else {}
_TPU_RATES_CFG = _cfg("tpu-rates") or {}


def family_arch(family_token: str) -> tuple[str, str]:
    """Return (arch, workload) for an AWS instance/node family token.
    arch: 'arm', 'amd', or 'intel'
    workload: 'general', 'compute', 'memory', 'storage', 'burstable', 'accelerated', etc.
    Shared helper (AR-3 / Note) centralizing architecture and workload determination.
    """
    clean = (family_token or "").strip().lower()
    clean = re.sub(r'^(?:db\.|cache\.|kafka\.)', '', clean)
    fam = clean.split(".")[0]

    m = re.match(r'^([a-z]+[a-z0-9-]*?)(\d+)([a-z0-9-]*)$', fam)
    if m:
        prefix = m.group(1).rstrip("-")
        suffixes = m.group(3)
    else:
        prefix = fam.rstrip("-")
        suffixes = ""

    workload = _AWS_WORKLOAD.get(prefix, "general")

    if prefix in _ARM_PREFIX or suffixes.endswith("g") or bool(re.search(r'\d+g\b', fam)):
        arch = "arm"
    elif "a" in suffixes:
        arch = "amd"
    else:
        arch = "intel"

    return arch, workload


def _emit(
    aws_li_key: str,
    strategy: str,
    gcp_service: str,
    gcp_sku_id=None,
    gcp_sku_name=None,
    component="instance",
    unit_multiplier=1.0,
    gcp_region="global",
    projection_note="",
    mapping_confidence=0.8,
    is_workload=True,
    passthrough_reason=None,
    **extra
) -> dict:
    """Standardized row-builder for mapping dicts (AR-3 / Note). Enforces:
    - strategy='map' requires resolved gcp_sku_id; otherwise downgrades to passthrough.
    - extracts sku_unit from SKUMeta if available.
    - uniform schema fields with consistent types.
    """
    sku_id_val = str(gcp_sku_id) if gcp_sku_id else None
    if strategy == "map" and not sku_id_val:
        strategy = "passthrough"
        if not projection_note:
            projection_note = "no GCP SKU resolved — passthrough at cost parity"

    if strategy in ("passthrough", "needs_reprice") and not passthrough_reason:
        # Infer reason from projection_note using INTENTIONAL_PASSTHROUGH_NOTE_ILIKE
        note_lower = (projection_note or "").lower()
        is_intentional = False
        for p in INTENTIONAL_PASSTHROUGH_NOTE_ILIKE:
            clean = p.replace("%", "").lower()
            if clean in note_lower:
                is_intentional = True
                break
        passthrough_reason = "no_gcp_equivalent" if is_intentional else "unclassified"

    entry = {
        "aws_li_key": aws_li_key,
        "gcp_service": gcp_service,
        "gcp_sku_id": sku_id_val,
        "gcp_sku_name": gcp_sku_name,
        "component": component,
        "strategy": strategy,
        "unit_multiplier": unit_multiplier,
        "gcp_region": gcp_region,
        "projection_note": projection_note,
        "mapping_confidence": mapping_confidence,
        "is_workload": is_workload,
        "passthrough_reason": passthrough_reason,
        "decided_by": "apply_static_mappings.py",
    }
    if gcp_sku_id and hasattr(gcp_sku_id, "unit"):
        entry["gcp_sku_unit"] = gcp_sku_id.unit
    entry.update(extra)
    return entry


_SERVICES_CACHE = None


def _load_services():
    """Return {displayName: serviceId} from the bundled services.json.
    Cached — this file is read on nearly every SKU resolution call."""
    global _SERVICES_CACHE
    if _SERVICES_CACHE is not None:
        return _SERVICES_CACHE
    path = os.path.join(DATA_DIR, "services.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        _SERVICES_CACHE = {s["displayName"]: s["serviceId"] for s in json.load(f)}
    return _SERVICES_CACHE


_SKU_FILE_CACHE = {}


def _load_sku_file(sku_file):
    """Return the parsed SKU list for a bundled catalog file, cached by path.

    Every cost-comparison sweep (cheapest_in_scope, cheapest_gpu_in_scope) and
    every resolve_sku() call re-opened and re-json.load()'d the SAME catalog
    file from scratch — confirmed real cost: cheapest_in_scope() alone calls
    _family_hourly_rate() up to ~40 times per compute row (20 candidate
    families x core+ram), each a fresh 0.3s parse of the 31,728-SKU Compute
    Engine catalog — over a third of a real job's total measured runtime was
    traced to this exact pattern. The parsed content never changes within a
    single pipeline run, so caching by file path is always safe.
    """
    if sku_file not in _SKU_FILE_CACHE:
        with gzip.open(sku_file, "rt") as f:
            _SKU_FILE_CACHE[sku_file] = json.load(f)
    return _SKU_FILE_CACHE[sku_file]


def _no_rate_suffix(sku_id, gcp_region):
    """Return "" if sku_id resolved, else an explicit caveat to append to a
    fixed projection_note string. A row can end up strategy='passthrough'
    purely because resolve_sku() found no SKU for its target service/region —
    but a note like "Redshift RA3 ManagedStorage -> BigQuery Active Storage"
    reads identically whether or not that actually happened, so a customer has
    no way to tell "this was priced" from "this was carried through unpriced
    because no rate exists." Every fixed (non-conditional) projection_note in
    this file must go through this so silently-unpriced rows are never
    described the same way as successfully-priced ones."""
    if sku_id:
        return ""
    return (f" [no GCP rate found in {gcp_region} for this SKU — carried through at AWS cost as a "
            f"placeholder pending a real rate; treat this row's GCP figure as unverified, not a priced estimate]")


_FAMILY_RATE_CACHE = {}


def _family_hourly_rate(gcp_service, desc_pattern, gcp_region):
    """Return the USD unit rate for the first exact-region (or GLOBAL) SKU
    matching desc_pattern, or None if no such SKU exists in this region.

    Used for mapping-TIME cost comparisons between candidate GCP machine
    families (e.g. burstable E2 vs sustained-performance N4D for the same
    vCPU/RAM spec). apply_rates.py's rate table (gcp_sku_rates) doesn't exist
    yet at this point in the pipeline — Phase 2 (this file) runs before
    Phase 4 (apply_rates.py) — so this reads the raw bundled SKU JSON
    directly rather than depending on that later stage.

    Result-cached by (service, desc_pattern, region): a cost sweep re-checks
    the same ~20 candidate families for every compute row, and many rows in
    the same job share the same region — without this, each call re-scans
    the entire ~31,728-SKU catalog list with a regex match per SKU, even
    though the underlying file is already cached. Caching the resolved rate
    turns repeat lookups (extremely common — same region, same family) into
    a dict hit instead of a fresh O(n) scan.
    """
    cache_key = (gcp_service, desc_pattern, gcp_region)
    if cache_key in _FAMILY_RATE_CACHE:
        return _FAMILY_RATE_CACHE[cache_key]

    rate = _family_hourly_rate_uncached(gcp_service, desc_pattern, gcp_region)
    _FAMILY_RATE_CACHE[cache_key] = rate
    return rate


def _cheapest_same_tier_sku(gcp_service, candidate_desc_patterns, gcp_region):
    """Sweep several desc_patterns that all represent the SAME performance tier
    (e.g. GCP's legacy "Extreme PD ..." vs current-generation "Hyperdisk
    Extreme ..." SKUs — same guarantee, different product line/pricing) and
    return the (desc_pattern, sku_id, rate) for whichever is cheapest AND
    actually available in this exact region.

    This exists because hardcoding one name is unsafe: a live sweep across all
    regions found Hyperdisk Extreme IOPS is cheaper than legacy Extreme PD IOPS
    in every one of 36 regions checked, but for Extreme Capacity the two are
    genuinely mixed (13 regions Hyperdisk-cheaper, 7 legacy-cheaper, 16 tied) —
    no static preference is correct for both. Never silently substitutes a
    DIFFERENT (lower) performance tier here — every candidate passed in must
    already be pre-verified to match the required tier by the caller; this
    function only picks among same-tier alternatives, the same restriction
    cheapest_in_scope() applies to compute family candidates.

    Returns (None, None, None) if no candidate has a resolvable rate.
    """
    best = None  # (rate, desc_pattern)
    for desc_pattern in candidate_desc_patterns:
        rate = _family_hourly_rate(gcp_service, desc_pattern, gcp_region)
        # A real disk-capacity/IOPS/throughput SKU is never legitimately priced
        # at exactly $0 — that pattern only ever shows up for contract/
        # negotiated-pricing SKUs the public Billing Catalog can't price
        # (confirmed for Cloud Armor Enterprise elsewhere), never for Compute
        # Engine disk performance SKUs. Treat it as unresolved rather than a
        # real (and misleadingly "free") rate.
        if rate is None or rate <= 0:
            continue
        if best is None or rate < best[0]:
            best = (rate, desc_pattern)
    if best is None:
        return LookupResult(None, None, None, 1.0)
    rate, desc_pattern = best
    sku_id = resolve_sku(gcp_service, desc_pattern, gcp_region)
    return desc_pattern, sku_id, rate


# Confirmed real, reviewable exceptions where the Cloud Billing Catalog lists
# a priced SKU for a (family, region) pair that Compute Engine will not
# actually let you deploy — the Billing Catalog and the real machine-type-
# availability check are two different GCP systems that don't always agree,
# and nothing in this pipeline can tell them apart from billing data alone
# (no live Compute Engine "regions/machineTypes" cross-check is wired in).
# Confirmed case: N4D has a real, priced "N4D Instance Core/Ram running in
# Delhi" SKU (present in both the 2026-04-30 and 2026-07-27 catalog
# snapshots) for asia-south2 — but the actual GCP Console VM-creation wizard
# rejects N4D there ("'N4D' isn't available in asia-south2", confirmed via
# screenshot from a customer's own console session, 2026-07-24). Any sweep
# that would otherwise price N4D in this region must treat it as unavailable,
# same as if the catalog had no SKU for it at all — this is a manually
# curated list, not something derivable from the catalog itself, so add an
# entry here (with the evidence that proved it, same as this one) whenever a
# new phantom-availability case is confirmed. Never remove an entry just
# because the catalog later adds/keeps pricing for it — the catalog's
# presence is exactly what's proven unreliable here.
_KNOWN_PHANTOM_AVAILABILITY = {
    tuple(pair) for pair in _gcp_cfg.get("known_phantom_availability", [
        ["N4D Instance Core", "asia-south2"],
        ["N4D Instance Ram", "asia-south2"],
    ])
}
# UPDATE: this specific N4D/asia-south2 entry is now itself confirmed STALE —
# queried the real machineTypes.aggregatedList API directly on 2026-10-04 and
# n4d-standard-8 (and the rest of the N4D family) is genuinely creatable in
# asia-south2-a/b/c today. It was correct when added (2026-07-24 screenshot)
# and is kept here, un-deleted, as the exact worked example of why this list
# can silently go stale in either direction with no way to know — which is
# the reason _live_compute_family_available() below exists: when live data is
# present for a (family, region), it now takes precedence over this table
# entirely, so this stale entry is already harmless in practice. It's left in
# place only as a documented fallback for installs that haven't run
# scripts/verify_compute_availability.py (no probe-project credentials) and
# as the historical record of the bug class, not because it's still believed
# true.


_LIVE_AVAILABILITY_CACHE = None
_LIVE_AVAILABILITY_LOADED = False
# Machine-type rollouts change over weeks/months, not days -- same staleness
# philosophy as CATALOG_META.json's 7-day Billing Catalog check, but longer
# since this data changes far less often than prices do. Only used for the
# fallback file below, never for a fresh live fetch (which is always current
# by definition).
_LIVE_AVAILABILITY_MAX_AGE_DAYS = 45

_AVAILABILITY_TOKEN_CACHE = None
_AVAILABILITY_TOKEN_CACHE_SET = False


def _gcp_availability_token():
    """OAuth2 bearer token for the Compute Engine machineTypes API.

    Deliberately separate from _gcp_token()/_gcp_token_uncached() above
    (which serve the Billing Catalog's SKUs endpoint): that endpoint accepts
    a bare API key for a public-data read, but reading a PROJECT's own
    Compute Engine resources is an IAM-authorized call that needs a real
    identity -- an API key alone doesn't carry one. So GOOGLE_CLOUD_API_KEY/
    GCP_API_KEY (checked by _gcp_token()) does not work here at all; this
    needs GOOGLE_CLOUD_AVAILABILITY_TOKEN (a pre-provisioned OAuth token) or,
    opt-in only, the same gated `gcloud auth print-access-token` fallback
    used elsewhere in this file (AGY_ALLOW_GCLOUD_LIVE_FETCH=1 -- confirmed
    real: this can hang indefinitely on Windows even with an active gcloud
    session, so it is never attempted automatically).

    Cached for the remainder of this process, same reasoning as _gcp_token().
    """
    global _AVAILABILITY_TOKEN_CACHE, _AVAILABILITY_TOKEN_CACHE_SET
    if _AVAILABILITY_TOKEN_CACHE_SET:
        return _AVAILABILITY_TOKEN_CACHE
    _AVAILABILITY_TOKEN_CACHE_SET = True

    env_token = os.environ.get("GOOGLE_CLOUD_AVAILABILITY_TOKEN")
    if env_token:
        _AVAILABILITY_TOKEN_CACHE = env_token
        return env_token

    if os.environ.get("AGY_ALLOW_GCLOUD_LIVE_FETCH") == "1":
        import shutil, subprocess
        gcloud_bin = shutil.which("gcloud")
        if gcloud_bin:
            try:
                tok = subprocess.check_output(
                    [gcloud_bin, "auth", "print-access-token"], text=True,
                    stderr=subprocess.DEVNULL, timeout=10,
                ).strip()
                if tok:
                    _AVAILABILITY_TOKEN_CACHE = tok
                    return tok
            except Exception:
                pass

    _AVAILABILITY_TOKEN_CACHE = None
    return None


def _fetch_live_compute_regions(project, token):
    """One-shot live fetch of every Compute Engine machine type across every
    zone in `project`, rolled up to {region: {family_prefix: True}} (only
    prefixes actually SEEN are present -- absence is handled by the caller
    the same way a False entry would be, since this is a single process-
    lifetime fetch, not a persisted ground truth that needs an explicit
    negative record the way the maintainer-refreshed file does).

    Reuses verify_compute_availability.py's fetch/rollup helpers rather than
    duplicating them -- that script remains runnable standalone (as a
    maintainer step to refresh the fallback file this same function falls
    back to when no live credentials are available for a given job), but the
    actual fetch logic lives in one place.
    """
    import verify_compute_availability as _vca
    items, unreachable_zones = _vca._fetch_all_machine_types(project, token)
    # rollup_regions() explicitly drops any region touched by an unreachable
    # zone this fetch, rather than recording a confident False for families
    # it simply failed to check there -- see its docstring. Shared with
    # verify_compute_availability.py's own file-writing path so both apply
    # the exact same correctness rule.
    return _vca.rollup_regions(items, unreachable_zones)


def _live_compute_availability():
    """Return {region: {family_prefix: bool}} Compute Engine machine-type
    availability, or None if no signal is available at all (callers must
    treat None as "fall back to catalog + _KNOWN_PHANTOM_AVAILABILITY",
    never as "everything is available").

    Resolution order (cached for the remainder of this process -- one fetch
    attempt per job, not per row):
      1. A LIVE fetch against GOOGLE_CLOUD_AVAILABILITY_PROJECT, straight
         from the Compute Engine API -- always current by construction, this
         is the primary path now, not an occasional refresh.
      2. If no credentials/project are configured, or the live fetch fails
         for any reason (network, quota, API not enabled) -- fall back to
         the maintainer-refreshed data/compute_family_availability.json
         (scripts/verify_compute_availability.py), if present and not too
         stale, so a job never regresses below today's behavior just
         because live credentials aren't configured in this environment.
      3. Neither available -- None; caller falls back further to
         _KNOWN_PHANTOM_AVAILABILITY and plain catalog pricing, exactly as
         before this feature existed. A live job is never blocked or slowed
         by a missing/failed availability check.
    """
    global _LIVE_AVAILABILITY_CACHE, _LIVE_AVAILABILITY_LOADED
    if _LIVE_AVAILABILITY_LOADED:
        return _LIVE_AVAILABILITY_CACHE
    _LIVE_AVAILABILITY_LOADED = True

    project = os.environ.get("GOOGLE_CLOUD_AVAILABILITY_PROJECT")
    if project:
        token = _gcp_availability_token()
        if token:
            try:
                regions = _fetch_live_compute_regions(project, token)
                if regions:
                    print(f"  live Compute Engine availability check: {len(regions)} regions "
                          f"from {project!r}", file=sys.stderr)
                    _LIVE_AVAILABILITY_CACHE = regions
                    return regions
            except Exception as e:
                print(f"  live compute-availability fetch failed ({e}); "
                      f"falling back to cached file if present", file=sys.stderr)

    path = os.path.join(DATA_DIR, "compute_family_availability.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            fetched_at = data.get("fetched_at")
            stale = False
            if fetched_at:
                age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(fetched_at)).days
                stale = age_days > _LIVE_AVAILABILITY_MAX_AGE_DAYS
            if not stale:
                _LIVE_AVAILABILITY_CACHE = data.get("regions") or None
                return _LIVE_AVAILABILITY_CACHE
        except Exception:
            pass

    _LIVE_AVAILABILITY_CACHE = None
    return None


# Services confirmed (live, 2026-10-04) to implement the standard "list
# every location visible to this project" API pattern (Google's AIP-142) and
# return a COMPLETE enumeration of operating regions -- so a region absent
# from the list is a real, confident "this service doesn't operate here"
# fact, the same kind of complete-enumeration signal Compute Engine's
# aggregatedList gives for machine types. Checked directly with curl against
# a real project (with the target API actually enabled there -- a 404 from a
# disabled API is a different, inconclusive signal and was not treated as a
# "doesn't exist" result) before adding each entry here, not assumed from docs:
#   file.googleapis.com/v1/projects/{p}/locations               -> HTTP 200
#   redis.googleapis.com/v1/projects/{p}/locations               -> HTTP 200
#   memcache.googleapis.com/v1/projects/{p}/locations            -> HTTP 200
#   bigqueryreservation.googleapis.com/v1/projects/{p}/locations -> HTTP 200
#   firestore.googleapis.com/v1/projects/{p}/locations           -> HTTP 200
# Confirmed NOT implementing this pattern, API enabled, still 404/wrong shape:
# container.googleapis.com (GKE), sqladmin.googleapis.com (Cloud SQL),
# bigquery.googleapis.com (base BigQuery -- BigQuery Reservation API above is
# a separate service and DOES support it), pubsub.googleapis.com (arguably
# not even a meaningful question for Pub/Sub, a global service). GKE is
# handled differently below (serverConfig); the rest are left as documented,
# honest gaps (no clean per-region availability API exists, and this
# pipeline obviously can't safely probe by attempting to create a real
# resource). Dataproc and Cloud Composer are UNTESTED, not confirmed either
# way -- enabling their APIs requires billing linked to a project, which
# wasn't available when this was checked; don't assume they lack the pattern
# just because they're absent from this table.
_LOCATIONS_LIST_SERVICES = {
    "Cloud Filestore": "file.googleapis.com",
    GCP_MEMORYSTORE: "redis.googleapis.com",
    GCP_MEMORYSTORE_MEMCACHED: "memcache.googleapis.com",
    "BigQuery Reservation API": "bigqueryreservation.googleapis.com",
    "Firestore": "firestore.googleapis.com",
}

_LIVE_SERVICE_REGIONS_CACHE: dict = {}


def _live_service_regions(gcp_service):
    """Return the set of regions `gcp_service` genuinely operates in (one
    live locations.list call, cached per service for the remainder of this
    process), or None if this service has no adapter, no credentials are
    configured, or the call failed -- callers must treat None as "no live
    signal, fall back to catalog + _KNOWN_PHANTOM_AVAILABILITY", never as
    "available everywhere"."""
    if gcp_service in _LIVE_SERVICE_REGIONS_CACHE:
        return _LIVE_SERVICE_REGIONS_CACHE[gcp_service]
    host = _LOCATIONS_LIST_SERVICES.get(gcp_service)
    project = os.environ.get("GOOGLE_CLOUD_AVAILABILITY_PROJECT")
    token = _gcp_availability_token() if (host and project) else None
    if not (host and project and token):
        _LIVE_SERVICE_REGIONS_CACHE[gcp_service] = None
        return None
    try:
        import urllib.request, urllib.parse
        regions = set()
        page_token = ""
        while True:
            url = f"https://{host}/v1/projects/{project}/locations"
            if page_token:
                url += f"?pageToken={urllib.parse.quote(page_token)}"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read())
            for loc in data.get("locations", []):
                loc_id = loc.get("locationId") or loc.get("name", "").rsplit("/", 1)[-1]
                # Filestore's listing mixes zone entries ("africa-south1-a")
                # in with region entries ("africa-south1") -- a zone ID ends
                # in a single lowercase letter after the region's trailing
                # digit. Redis/Memcached/BigQuery Reservation only ever list
                # region-shaped IDs, so this filter is a harmless no-op there.
                if re.search(r"-[a-z]$", loc_id):
                    continue
                regions.add(loc_id)
            page_token = data.get("nextPageToken", "")
            if not page_token:
                break
        print(f"  live {gcp_service} region check: {len(regions)} regions", file=sys.stderr)
        _LIVE_SERVICE_REGIONS_CACHE[gcp_service] = regions
        return regions
    except Exception as e:
        print(f"  live {gcp_service} region check failed ({e}); falling back", file=sys.stderr)
        _LIVE_SERVICE_REGIONS_CACHE[gcp_service] = None
        return None


_GKE_SERVERCONFIG_CACHE: dict = {}


def _live_gke_region_available(gcp_region):
    """GKE/Container doesn't implement locations.list (confirmed 404 live)
    -- the per-region serverConfig endpoint is the closest real signal: a
    200 response means GKE genuinely operates there. A non-200 is
    ambiguous (confirmed live: an invalid region returns 403 "Permission
    denied... or it may not exist", not a clean 404 -- can't reliably tell
    "doesn't exist" from a transient/permission issue from the status code
    alone), so this only ever returns True or None, NEVER a confident
    False -- it can add a positive signal but must never force something
    unavailable on a flaky/ambiguous response."""
    if gcp_region in _GKE_SERVERCONFIG_CACHE:
        return _GKE_SERVERCONFIG_CACHE[gcp_region]
    project = os.environ.get("GOOGLE_CLOUD_AVAILABILITY_PROJECT")
    token = _gcp_availability_token() if project else None
    if not (project and token):
        return None
    result = None
    try:
        import urllib.request
        url = f"https://container.googleapis.com/v1/projects/{project}/locations/{gcp_region}/serverConfig"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status == 200:
                result = True
    except Exception:
        pass
    _GKE_SERVERCONFIG_CACHE[gcp_region] = result
    return result


_COMPOSER_ENVIRONMENTS_CACHE: dict = {}


def _live_composer_region_available(gcp_region):
    """Cloud Composer doesn't implement locations.list either (confirmed 404
    live, API enabled). Unlike GKE, its per-region environments.list endpoint
    gives an UNAMBIGUOUS signal: a real supported region returns HTTP 200
    (confirmed live, e.g. us-central1/asia-south2: `{}`), and a genuinely
    unsupported one returns a specific, clean HTTP 400 with message
    "Unexpected location: <region>" (confirmed live against a made-up
    region) -- not a generic/ambiguous error the way GKE's invalid-region
    403 was. So this adapter CAN return a confident False, not just a
    positive-only signal like GKE's -- any other failure shape (network,
    auth, a different error message) is treated as unknown (None), never as
    a confident answer in either direction."""
    if gcp_region in _COMPOSER_ENVIRONMENTS_CACHE:
        return _COMPOSER_ENVIRONMENTS_CACHE[gcp_region]
    project = os.environ.get("GOOGLE_CLOUD_AVAILABILITY_PROJECT")
    token = _gcp_availability_token() if project else None
    if not (project and token):
        return None
    result = None
    try:
        import urllib.request, urllib.error
        url = f"https://composer.googleapis.com/v1/projects/{project}/locations/{gcp_region}/environments"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status == 200:
                    result = True
        except urllib.error.HTTPError as e:
            if e.code == 400:
                body = json.loads(e.read())
                msg = (body.get("error") or {}).get("message", "")
                if msg.startswith("Unexpected location:"):
                    result = False
    except Exception:
        pass
    _COMPOSER_ENVIRONMENTS_CACHE[gcp_region] = result
    return result


def _family_phantom_unavailable(gcp_service, desc_pattern, gcp_region):
    """True if (gcp_service, desc_pattern, gcp_region) should be treated as
    unavailable, checking live GCP API data FIRST (per-service, see the
    adapters above) and falling back to the hand-curated
    _KNOWN_PHANTOM_AVAILABILITY table only when no live signal exists for
    this exact (service, family, region). Live data always wins when
    present -- including by saying something IS available that the
    hardcoded table claims isn't (see the N4D/asia-south2 case documented
    above)."""
    if gcp_service == GCP_COMPUTE_ENGINE:
        regions = _live_compute_availability()
        if regions and gcp_region in regions:
            m = re.match(r"[A-Za-z0-9]+", desc_pattern)
            prefix = m.group(0).lower() if m else None
            if prefix and prefix in regions[gcp_region]:
                return not regions[gcp_region][prefix]
    elif gcp_service in _LOCATIONS_LIST_SERVICES:
        regions = _live_service_regions(gcp_service)
        if regions is not None:
            return gcp_region not in regions
    elif gcp_service == "Kubernetes Engine":
        if _live_gke_region_available(gcp_region) is True:
            return False
    elif gcp_service == "Cloud Composer":
        live = _live_composer_region_available(gcp_region)
        if live is not None:
            return not live
    return (desc_pattern, gcp_region) in _KNOWN_PHANTOM_AVAILABILITY

# Qualifiers that make a SKU a more-specific or differently-priced variant of
# whatever plain SKU a desc_pattern is actually asking for. Shared by both
# lookup_sku_in_catalog() (which SKU ID a caller gets) and
# _family_hourly_rate_uncached() (what rate a cost SWEEP compares) — these two
# functions used to carry independent, drifted exclusion lists, which is
# exactly the "fix one path, miss the sibling path" bug this file's own
# comments repeatedly warn about. Confirmed real: _cheapest_same_tier_sku()'s
# rate sweep for "Hyperdisk Extreme Capacity" matched "Asynchronous Replication
# Protection - Hyperdisk Extreme Capacity in Mumbai" ($0.052/GiBy-mo) because
# _family_hourly_rate_uncached() had no noise filter at all, while
# resolve_sku() (via lookup_sku_in_catalog(), which DID already exclude that
# qualifier) correctly resolved the plain SKU ($0.13/GiBy-mo) — the compared
# rate and the resolved SKU ID silently belonged to two different products.
_NOISE_QUALIFIERS = ["autoclass", "early delete", "dual-region", "multi-region", "regional",
                     "asynchronous replication protection", "confidential mode",
                     # Cloud SQL / AlloyDB edition and support tiers. These are
                     # separately-priced variants of the same vCPU/RAM unit, so a
                     # pattern that doesn't name one must not resolve to it: the
                     # 2026-10-23 catalog refresh added "Enterprise Plus C4" SKUs
                     # and a generic "Cloud SQL.*Regional.*vCPU" began matching
                     # SQL Server Enterprise Plus instead of the plain PostgreSQL
                     # SKU it had resolved to for months. Note "c4"/"c4a" are
                     # deliberately NOT listed — those substrings appear in
                     # Compute Engine machine-family descriptions.
                     "enterprise plus", "performance optimized", "extended support",
                     # Spot variants are a different commercial mechanism (and renamed
                     # from Preemptible by GCP) — OD-vs-OD headline policy requires
                     # comparing on-demand to on-demand. A generic pattern must never
                     # resolve to a Spot SKU.
                     "spot"]


# Legacy Cloud SQL "N vCPU + MGB RAM" SKUs price a WHOLE INSTANCE hour, not a
# vCPU-hour or a GiB-hour. They nevertheless substring-match a per-unit pattern
# like "Zonal.*vCPU" or "Zonal.*RAM", and resolving one for a per-unit quantity
# multiplies the bill by the bundle's size (a 16-vCPU bundle rate applied to a
# per-vCPU quantity over-projects ~16x). Only a pattern that asks for a bundle
# — one containing a literal "+" — may resolve to one.
_BUNDLED_INSTANCE_RE = re.compile(r"\d+\s*vCPU\s*\+", re.IGNORECASE)


def _is_noise_variant(desc_pattern, sku_desc):
    """True if sku_desc carries a _NOISE_QUALIFIERS term the caller's own
    desc_pattern didn't ask for (so it's a different, not-requested variant),
    or is a bundled whole-instance SKU the pattern didn't ask for."""
    desc_lower = sku_desc.lower()
    pattern_lower = desc_pattern.lower()
    if _BUNDLED_INSTANCE_RE.search(sku_desc) and "+" not in desc_pattern:
        return True
    return any(q in desc_lower and q not in pattern_lower for q in _NOISE_QUALIFIERS)


def _family_hourly_rate_uncached(gcp_service, desc_pattern, gcp_region):
    if _family_phantom_unavailable(gcp_service, desc_pattern, gcp_region):
        return None
    services = _load_services()
    service_id = services.get(gcp_service)
    if not service_id:
        return None
    sku_file = os.path.join(DATA_DIR, "skus", f"{service_id}.json.gz")
    if not os.path.exists(sku_file):
        return None
    skus = _load_sku_file(sku_file)
    for sku in skus:
        desc = sku.get("description", "")
        if not re.search(desc_pattern, desc, re.IGNORECASE):
            continue
        desc_lower = desc.lower()
        # Reserved/Commitment/DWS-attached variants are a different commercial
        # mechanism (paid upfront/committed, not incremental on-demand) and can
        # carry a genuinely $0 or non-representative per-hour rate — confirmed
        # live: "Reserved Nvidia Tesla A100 80GB GPU in Virginia" substring-
        # matches a plain GPU desc_pattern and prices at exactly $0/hr, which
        # would make it look like the cheapest option in any sweep that hits it.
        if any(q in desc_lower for q in ("preemptible", "reserved", "commitment", "dws defined duration")):
            continue
        if _is_noise_variant(desc_pattern, desc):
            continue
        geo = sku.get("geoTaxonomy", {})
        regions = sku.get("serviceRegions", [])
        if geo.get("type") != "GLOBAL" and gcp_region not in regions:
            continue
        pricing = sku.get("pricingInfo", [])
        if not pricing:
            continue
        rate = pricing[0].get("pricingExpression", {}).get("tieredRates", [{}])[0].get("unitPrice", {})
        try:
            return int(rate.get("units", 0)) + rate.get("nanos", 0) / 1e9
        except (TypeError, ValueError):
            continue
    return None


# Single source of truth for every general-purpose Compute Engine family this
# pipeline is willing to consider as a cost-optimization candidate. Verified
# directly against the bundled catalog (data/skus/*.json.gz), not guessed.
#
# This replaces the old per-default hardcoded alternatives dict, which was a
# recurring bug pattern: E2's list only checked N4D and missed that N2D AMD/
# T2D AMD are frequently cheaper still (asia-south1: N2D AMD $0.018151/vCPU
# vs N4D $0.022124/vCPU); a later t4g-specific fix only checked C4A against
# that same incomplete E2 sweep and could pick something MORE expensive than
# what was already there. Both were "fixed" by hand-editing one list at a
# time — exactly the niche, doesn't-generalize approach to avoid. Adding a
# family here ONCE makes it a candidate at every call site automatically;
# there is no per-caller list left to fall out of sync.
#
# tier: 'burstable' (AWS CPU-credit-style pricing) or 'sustained' (flat-rate,
# no credit model). arch: 'x86' or 'arm'. workload: 'general' | 'compute' |
# 'memory' — GCP's own product-line split (N-series vs C-series vs M-series),
# mirroring AWS's own m/c/r family split. This axis exists because of a real
# bug found in family_map.json: its "compute" workload correctly targets C3
# (compute-optimized) for modern-gen Intel sources, but its *pre-gen-6
# fallback* was hardcoded to "N2" — a GENERAL-purpose family — for every
# workload uniformly, silently crossing from compute-optimized into
# general-purpose for older c4/c5 instances (confirmed real: C2D AMD is
# ~48.6% cheaper than N2 for the same vCPU/RAM in Mumbai, and is the
# same-tier match — crossing to N2 was never validated as safe). Per the
# Performance-Tier Safety Rule, a compute-optimized AWS source must stay
# within the compute-optimized workload pool, same as sustained can't cross
# into burstable. Every family below is verified against the real bundled
# catalog (data/skus/*.json.gz) — not a hand-picked shortlist. Deliberately
# excluded: A2/A3/A3Plus/A3Ultra/G2/G4/H3/H4D (GPU/HPC — different class
# entirely) and Spot/Preemptible variants (different commercial mechanism,
# handled elsewhere).
# tier/arch/workload classification for every REAL family the catalog scan
# below discovers. This table is NOT the candidate list — it cannot add or
# remove a candidate on its own, it only labels one once the scan has found
# it. GCP's SKU description text has no machine-readable field for "is this
# burstable" or "is this compute-optimized", so *some* small manual mapping
# from family name to (tier, workload) is unavoidable — but unlike the old
# design, an unclassified-but-real family is never silently dropped: it's
# surfaced as a warning (see _discover_gp_families) so a newly-added GCP
# family gets noticed and classified, not invisibly missing from every sweep.
_GP_FAMILY_TIER         = _gcp_cfg.get("gp_family_tier",         {"E2": "burstable", "T2A Arm": "burstable"})
_GP_FAMILY_ARCH         = _gcp_cfg.get("gp_family_arch",         {"T2A Arm": "arm", "C4A Arm": "arm", "N4A": "arm"})
_GP_FAMILY_WORKLOAD     = _gcp_cfg.get("gp_family_workload",     {
    "E2": "general", "N1 Predefined": "general", "N2": "general",
    "N2D AMD": "general", "T2D AMD": "general", "N4": "general",
    "N4D": "general", "N4A": "general", "T2A Arm": "general",
    "C2D AMD": "compute", "C3": "compute", "C3D": "compute", "C4": "compute",
    "C4D": "compute", "C4N": "compute", "C4A Arm": "compute",
    "M3 Memory-optimized": "memory", "M4": "memory", "M4Ultramem224": "memory",
    "Z3": "storage",
})
_GP_FAMILY_NETWORK_TIER = _gcp_cfg.get("gp_family_network_tier", {"E2": "standard", "T2A Arm": "standard"})
# Hardware generation per family — used by cheapest_in_scope()'s generation
# floor below. Confirmed real bug this fixes: cheapest_in_scope() swept every
# family in-tier/workload for the lowest $/vCPU with NO regard for generation
# at all, so a modern gen-6+ AWS source (m6a/r6a/c6a) whose default target is
# N4D/C4D (4th-gen, per family_map.json) was routinely "cost-tier switched"
# down to N2D AMD/C2D AMD (2nd-gen) whenever the older, slower hardware
# happened to be cheaper per vCPU in that region (confirmed live: asia-south1
# N2D AMD $0.018151/vCPU vs N4D $0.022124/vCPU) — silently trading current-gen
# hardware for legacy hardware for a cost delta the customer never asked to
# make, the same class of problem the tier/workload Performance-Tier Safety
# Rule already exists to prevent, just on the generation axis instead.
_GP_FAMILY_GENERATION = _gcp_cfg.get("gp_family_generation", {
    "N1 Predefined": 1, "E2": 2, "N2": 2, "N2D AMD": 2, "C2D AMD": 2,
    "T2D AMD": 3, "C3": 3, "C3D": 3, "M3 Memory-optimized": 3, "Z3": 3,
    "N4": 4, "N4D": 4, "N4A": 4, "T2A Arm": 4, "C4A Arm": 4,
    "C4": 4, "C4D": 4, "C4N": 4, "M4": 4, "M4Ultramem224": 4,
})

# Structural noise patterns in the catalog's "<Family> Instance Core/Ram"
# descriptions that are NOT selectable families in their own right — Sole
# Tenancy/Custom/Custom Extended pricing variants of a family already
# discovered under its plain name, CUD/overcommit premium line items, and
# generic unlabeled "Compute optimized"/"Memory-optimized"/"Confidential
# Computing"/"Flex"/"Sole Tenancy" entries with no specific family attached.
# GPU/accelerator families (A2/A3/A3Plus/A3Ultra/G2/G4/H3/H4D) are excluded
# here deliberately — they belong to the separate GPU price-sweep
# (_discover_gpu_families below), not this general/compute/memory/storage pool,
# since GPU selection needs a different safety floor (GPU-class adequacy, not
# vCPU/RAM tier) than a simple cheapest-of-equivalent-CPU-VMs comparison.
_GP_FAMILY_NOISE_RE = re.compile(
    r"Sole Tenancy|Custom|Committed Use Discount Premium|Overcommit Premium|"
    r"Memory Optimized Upgrade Premium|Security Command Center|"
    r"DWS Calendar Mode|Organization Level|^Confidential Computing|^Flex$|"
    r"^Spot Preemptible|^Compute optimized$|^Memory-optimized$",
    re.IGNORECASE,
)
_GPU_FAMILY_NAMES = {"A2", "A3", "A3Plus", "A3Ultra", "G2", "G4", "H3", "H4D"}

_GP_FAMILIES_CACHE = None


def _discover_gp_families():
    """Scan the REAL bundled Compute Engine catalog for every distinct
    "<Family> Instance Core"/"<Family> Instance Ram" pair and return the
    candidate list dynamically — this is the actual fix for the pattern this
    file used to repeat: a hand-typed family list that quietly went stale
    whenever GCP added a new family (confirmed real misses this session: Z3
    storage-optimized was never in the old hand-typed list at all). The
    candidate SET now comes from the catalog itself; only the tier/arch/
    workload label per family is a (small, necessary) manual lookup.

    A family whose name isn't in the classification tables above is still
    surfaced — with a loud warning, not silently dropped — so a future GCP
    catalog update that introduces a genuinely new family gets noticed
    immediately instead of quietly missing from every cost comparison.
    """
    global _GP_FAMILIES_CACHE
    if _GP_FAMILIES_CACHE is not None:
        return _GP_FAMILIES_CACHE

    families = {}
    try:
        services = _load_services()
        service_id = services.get(GCP_COMPUTE_ENGINE)
        sku_file = os.path.join(DATA_DIR, "skus", f"{service_id}.json.gz") if service_id else None
        if sku_file and os.path.exists(sku_file):
            skus = _load_sku_file(sku_file)
            # Real descriptions always carry a trailing region suffix, e.g.
            # "E2 Instance Core running in Paris" — anchoring to end-of-string
            # right after Core/Ram (no trailing text allowed) matched nothing
            # at all against the real catalog; must allow anything after.
            pat = re.compile(r"^(.*?)\s+Instance (Core|Ram)\b")
            for sku in skus:
                desc = (sku.get("description") or "").strip()
                m = pat.match(desc)
                if not m:
                    continue
                fam = m.group(1).strip()
                if fam in _GPU_FAMILY_NAMES or _GP_FAMILY_NOISE_RE.search(fam):
                    continue
                families.setdefault(fam, set()).add(m.group(2))
    except Exception as e:
        print(f"WARNING: _discover_gp_families catalog scan failed ({e}); "
              f"falling back to empty candidate set — cost sweeps will find nothing", file=sys.stderr)

    result = []
    for fam, comps in families.items():
        if comps != {"Core", "Ram"}:
            continue  # need both halves priced to be a usable candidate
        workload = _GP_FAMILY_WORKLOAD.get(fam)
        if workload is None:
            print(f"WARNING: catalog family {fam!r} has no tier/workload classification — "
                  f"add it to _GP_FAMILY_TIER/_GP_FAMILY_ARCH/_GP_FAMILY_WORKLOAD or it will "
                  f"never be considered in any cost sweep", file=sys.stderr)
            continue
        tier = _GP_FAMILY_TIER.get(fam, "sustained")
        arch = _GP_FAMILY_ARCH.get(fam, "x86")
        network_tier = _GP_FAMILY_NETWORK_TIER.get(fam, "high")
        # Use the catalog's own family name verbatim as the label — no case
        # transformation. Callers must pass this exact string as
        # `default_label` (e.g. "C4A Arm", not "C4A ARM") for the
        # switched-family comparison to work correctly.
        label = fam
        result.append((label, f"{fam} Instance Core", f"{fam} Instance Ram", arch, tier, workload, network_tier))

    _GP_FAMILIES_CACHE = result
    return result


class _GPFamiliesProxy:
    """Lazy list-like wrapper so `_GP_FAMILIES` still works as a plain
    iterable everywhere it's referenced, without forcing the catalog scan
    at import time (some environments — tests, offline dev — may not have
    the bundled catalog available yet when this module is first imported)."""
    def __iter__(self):
        return iter(_discover_gp_families())

    def __len__(self):
        return len(_discover_gp_families())


_GP_FAMILIES = _GPFamiliesProxy()


def _gp_family_by_label(label):
    for f in _discover_gp_families():
        if f[0] == label:
            return f
    return None


def _arm_workloads():
    """Every workload tag present among currently-discovered arch='arm'
    families (e.g. {'general', 'compute', 'memory'} today from N4A/T2A Arm/
    C4A Arm) — derived from the catalog scan itself, not a hand-maintained
    tuple. GCP's ARM lineup doesn't split by workload as granularly as x86
    does, so a Graviton row's cheapest_in_scope() sweep should consider every
    ARM family regardless of which workload tag it happens to carry — this
    keeps that scope self-updating if a new ARM family with a different
    workload tag is ever added to the catalog, instead of silently excluding
    it because a hardcoded tuple here wasn't also updated."""
    return tuple({f[5] for f in _discover_gp_families() if f[3] == "arm"})


def cheapest_in_scope(default_label, vcpu, ram_gib, region, archs, tiers, workloads=("general",), min_network_tier="standard", min_generation=None):
    """Price every family in `_GP_FAMILIES` whose (arch, tier, workload) is
    allowed by `archs`/`tiers`/`workloads` for this region/spec, and return
    the genuinely cheapest. `archs`/`tiers` define what's SAFE to compare per
    the Performance-Tier Safety Rule (CLAUDE.md §8) — e.g. a sustained AWS
    source passes tiers=['sustained'] only, so a cheaper-but-burstable GCP
    family can never be silently substituted; a burstable AWS source may pass
    tiers=['burstable','sustained'] since that direction is always a pure win.
    `workloads` applies the same rule across GCP's product-line split
    (general/compute/memory) — a compute-optimized AWS source (c4/c5/c6g/...)
    passes workloads=['compute'] only, so it can never silently cross into a
    cheaper general-purpose family; defaults to ['general'] since that's what
    every pre-existing caller in this file compares against.
    `min_network_tier` applies the same rule to GCP's networking axis — an
    AWS source placed in an EFA-enabled cluster for HPC/tightly-coupled
    distributed training must pass "high" so a standard-tier family (E2/T2A)
    can never be silently substituted even if cheaper; defaults to
    "standard" (no restriction) since that's what every pre-existing caller
    already implicitly allowed.
    `min_generation` overrides the generation floor described below when the
    caller's own `default_label` generation is lower than the floor it
    actually wants enforced — e.g. a burstable source (E2, gen 2) whose
    sustained-alternative candidates must still never fall below gen 4
    (N4D/C4D/C4A), not merely same-or-newer than E2 itself. `default_label`'s
    own family is always left in the candidate pool regardless of this floor
    (it's the tier-native match, never itself rejected on generation), but
    every OTHER family must clear `min_generation` (or `default_label`'s own
    generation, if `min_generation` is unset) to be considered for a pure
    cost-tier switch. Confirmed real bug this fixes: without it, burstable
    rows floored purely against E2 (gen 2) let N2D AMD (also gen 2) win on
    price alone — the exact legacy-hardware substitution the generation floor
    exists to prevent, just reached through the burstable path instead of the
    sustained one.
    Which SPECIFIC families exist to consider is entirely driven by
    `_GP_FAMILIES` — callers never hardcode a candidate list.
    Returns (label, core_desc, ram_desc, switched, reason) — same shape as
    the old cheapest_family(), so callers only need to change what they pass
    in, not how they use what comes back. reason is 'cheaper' (default was
    priced here but something else undercut it) or 'unavailable' (default has
    no rate in this region at all) — kept distinct because a fallback picked
    for lack of any alternative isn't a cost optimization and must not read
    like one."""
    _NETWORK_RANK = {"standard": 0, "high": 1}
    min_rank = _NETWORK_RANK.get(min_network_tier, 0)

    default_entry = _gp_family_by_label(default_label)
    default_rate = None
    if default_entry:
        _, dcore, dram, _, _, _, _ = default_entry
        dcr = _family_hourly_rate(GCP_COMPUTE_ENGINE, dcore, region)
        drr = _family_hourly_rate(GCP_COMPUTE_ENGINE, dram, region)
        if dcr is not None and drr is not None:
            default_rate = vcpu * dcr + ram_gib * drr
    default_gen = _GP_FAMILY_GENERATION.get(default_label, 0)
    floor_gen = min_generation if min_generation is not None else default_gen

    priced = []          # same-or-newer generation than the floor (or the
                          # default_label itself) — the only pool a pure
                          # cost-tier switch is allowed to pick from
    priced_any_gen = []   # every generation — last-resort fallback only when the
                          # default's own generation has NOTHING priced in-region
    for label, core_desc, ram_desc, arch, tier, workload, network_tier in _GP_FAMILIES:
        if arch not in archs or tier not in tiers or workload not in workloads:
            continue
        if _NETWORK_RANK.get(network_tier, 0) < min_rank:
            continue
        core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, core_desc, region)
        ram_rate  = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, region)
        if core_rate is None or ram_rate is None:
            continue
        entry = (vcpu * core_rate + ram_gib * ram_rate, label, core_desc, ram_desc)
        priced_any_gen.append(entry)
        # Generation floor (see _GP_FAMILY_GENERATION comment above): a pure
        # cost-tier switch may only move to a same-or-newer-generation family
        # (relative to `floor_gen`, not necessarily `default_gen` — see
        # `min_generation` above), never trade current-gen hardware for
        # older/cheaper hardware. `default_label`'s own family is always a
        # legitimate candidate (the tier-native match), regardless of floor.
        if label == default_label or _GP_FAMILY_GENERATION.get(label, 0) >= floor_gen:
            priced.append(entry)

    if not priced_any_gen:
        dcore = default_entry[1] if default_entry else None
        dram  = default_entry[2] if default_entry else None
        return default_label, dcore, dram, False, None
    if not priced:
        # Default's own generation has no priced candidate in-region at all
        # (e.g. a genuinely unavailable modern family) — fall back to any
        # generation rather than hard-failing; this is the "unavailable"
        # path, not a cost optimization, so the generation floor doesn't
        # apply here.
        priced = priced_any_gen

    priced.sort(key=lambda x: x[0])
    _, best_label, best_core, best_ram = priced[0]
    switched = best_label != default_label
    reason = None
    if switched:
        reason = "cheaper" if default_rate is not None else "unavailable"
    return best_label, best_core, best_ram, switched, reason


def cheapest_family(default_label, default_core_desc, default_ram_desc,
                     vcpu, ram_gib, region):
    """Deprecated shim over `cheapest_in_scope()` — kept only so any
    not-yet-migrated caller keeps working during the transition. New callers
    should call `cheapest_in_scope()` directly with explicit `archs`/`tiers`
    instead of relying on this function's old default-derived tier guess."""
    entry = _gp_family_by_label(default_label)
    if entry:
        tiers = ["burstable", "sustained"] if entry[4] == "burstable" else ["sustained"]
        archs = [entry[3]]
    else:
        tiers, archs = ["sustained"], ["x86"]
    return cheapest_in_scope(default_label, vcpu, ram_gib, region, archs, tiers)


# ---------------------------------------------------------------------------
# GPU family/model discovery (mirrors _discover_gp_families() above)
# ---------------------------------------------------------------------------
#
# Which GCP GPU models exist and what they cost is discovered from the real
# catalog, same as compute families. Only two things can't be read off the
# catalog's own text and stay as small manual tables: which GCE machine
# family a given GPU model attaches to (GCP's product catalog fact, not
# derivable from SKU text), and a same-or-better capability ordering
# (VRAM + a training/inference class rank) so a cheaper GPU can never be
# silently substituted for a worse one — the GPU equivalent of CLAUDE.md
# §8's Performance-Tier Safety Rule.
_GPU_MODEL_PAIRED_FAMILY = _gcp_cfg.get("gpu_model_paired_family", {
    "T4": "N1 Predefined", "P100": "N1 Predefined", "P4": "N1 Predefined",
    "V100": "N1 Predefined", "L4": "G2", "A100": "A2", "H100": "A3",
})
_GPU_VRAM_GB_FALLBACK = _gcp_cfg.get("gpu_vram_gb_fallback", {
    "T4": 16, "L4": 24, "P100": 16, "P4": 8, "V100": 16, "A100": 40,
})
_GPU_CLASS_RANK = _gcp_cfg.get("gpu_class_rank", {
    "P4": 0, "T4": 1, "P100": 2, "V100": 3, "L4": 3, "A100": 4, "H100": 5,
})
_GPU_COUNT_PER_INSTANCE = _gcp_cfg.get("gpu_count_per_instance", {})

_GPU_MODELS_CACHE = None


def _discover_gpu_models():
    """Scan the real bundled Compute Engine catalog for every attachable
    Nvidia GPU accelerator SKU (e.g. "Nvidia Tesla T4 GPU running in ..."),
    filtering out the AI Platform/Vertex "Batch Prediction"/"Online
    Prediction" managed-service variants (different product, not a raw
    Compute Engine attachment) and Preemptible/Sole-Tenancy/Commitment
    variants (different commercial mechanism, not a comparable candidate).

    Returns a list of (model, vram_gb, desc_pattern, paired_family, class_rank).
    A (model, vram_gb) pair is a distinct candidate — e.g. A100 40GB and
    A100 80GB are different real SKUs at different prices, not the same row.
    """
    global _GPU_MODELS_CACHE
    if _GPU_MODELS_CACHE is not None:
        return _GPU_MODELS_CACHE

    pat = re.compile(r"^Nvidia\s+(?:Tesla\s+)?([A-Za-z0-9]+)(?:\s+(\d+)GB)?\s+GPU\b")
    found = {}
    try:
        services = _load_services()
        service_id = services.get(GCP_COMPUTE_ENGINE)
        sku_file = os.path.join(DATA_DIR, "skus", f"{service_id}.json.gz") if service_id else None
        if sku_file and os.path.exists(sku_file):
            skus = _load_sku_file(sku_file)
            for sku in skus:
                desc = (sku.get("description") or "").strip()
                m = pat.match(desc)
                if not m:
                    continue
                desc_lower = desc.lower()
                if any(q in desc_lower for q in ("preemptible", "sole tenancy", "commitment")):
                    continue
                model = m.group(1).upper()
                vram = int(m.group(2)) if m.group(2) else _GPU_VRAM_GB_FALLBACK.get(model)
                paired = _GPU_MODEL_PAIRED_FAMILY.get(model)
                class_rank = _GPU_CLASS_RANK.get(model)
                if paired is None or class_rank is None or vram is None:
                    print(f"WARNING: catalog GPU model {model!r} has no paired_family/class_rank/"
                          f"vram classification — add it to _GPU_MODEL_PAIRED_FAMILY/_GPU_VRAM_GB_"
                          f"FALLBACK/_GPU_CLASS_RANK or it will never be considered in any GPU sweep",
                          file=sys.stderr)
                    continue
                key = (model, vram)
                # desc_pattern must match the real catalog text without hardcoding a full
                # literal string — mechanically derived from the model token this scan found.
                gb_part = rf"\s+{vram}GB" if m.group(2) else ""
                desc_pattern = rf"^Nvidia\s+(?:Tesla\s+)?{re.escape(model)}{gb_part}\s+GPU\b"
                # m.group(0) is the exact matched prefix ("Nvidia Tesla A100 80GB GPU") —
                # real catalog text, not a hand-typed display string.
                display_desc = m.group(0)
                if key not in found:
                    found[key] = (model, vram, desc_pattern, paired, class_rank, display_desc)
    except Exception as e:
        print(f"WARNING: _discover_gpu_models catalog scan failed ({e}); falling back to empty "
              f"candidate set — GPU cost sweeps will find nothing", file=sys.stderr)

    _GPU_MODELS_CACHE = list(found.values())
    return _GPU_MODELS_CACHE


def cheapest_gpu_in_scope(default_model, default_vram_gb, required_count, vcpu, ram_gib, region):
    """Price every real GPU model discovered in the catalog that meets or
    exceeds `default_model`'s class rank and VRAM, at the given GPU count,
    combined with its paired machine family's core+RAM cost for this
    row's vcpu/ram — and return the genuinely cheapest. Mirrors
    `cheapest_in_scope()`'s shape but for the GPU axis: never substitutes a
    lower-class or lower-VRAM GPU even if cheaper, only ever equal-or-better
    (same Performance-Tier Safety Rule as CLAUDE.md §8, applied to GPU class
    instead of compute tier).

    Returns (model, vram_gb, core_desc, ram_desc, gpu_desc, gpu_display_desc, switched, reason).
    gpu_desc is the regex pattern for resolve_sku(); gpu_display_desc is the
    clean, real catalog text for customer-facing SKU name/notes.
    """
    models = _discover_gpu_models()
    default_rank = _GPU_CLASS_RANK.get(default_model, 0)

    def _paired_core_ram_descs(family):
        # A2/A3/G2 are deliberately excluded from _discover_gp_families()'s
        # general pool (they're GPU-paired families, not standalone general-
        # purpose candidates) — build their Core/Ram desc strings directly,
        # same convention _discover_gp_families() itself uses internally.
        return f"{family} Instance Core", f"{family} Instance Ram"

    default_entry = next((m for m in models if m[0] == default_model and m[1] == default_vram_gb), None)
    default_rate = None
    if default_entry:
        _, _, ddesc, dpaired, _, _ = default_entry
        dcore_desc, dram_desc = _paired_core_ram_descs(dpaired)
        dgpu_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ddesc, region)
        dcr = _family_hourly_rate(GCP_COMPUTE_ENGINE, dcore_desc, region)
        drr = _family_hourly_rate(GCP_COMPUTE_ENGINE, dram_desc, region)
        if dgpu_rate is not None and dcr is not None and drr is not None:
            default_rate = vcpu * dcr + ram_gib * drr + required_count * dgpu_rate

    priced = []
    for model, vram, desc_pattern, paired, class_rank, display_desc in models:
        if class_rank < default_rank or vram < default_vram_gb:
            continue
        core_desc, ram_desc = _paired_core_ram_descs(paired)
        gpu_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, desc_pattern, region)
        core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, core_desc, region)
        ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, region)
        if gpu_rate is None or core_rate is None or ram_rate is None:
            continue
        total = vcpu * core_rate + ram_gib * ram_rate + required_count * gpu_rate
        priced.append((total, model, vram, core_desc, ram_desc, desc_pattern, display_desc))

    if not priced:
        dcore_desc, dram_desc = _paired_core_ram_descs(default_entry[3]) if default_entry else (None, None)
        return (default_model, default_vram_gb, dcore_desc, dram_desc,
                default_entry[2] if default_entry else None,
                default_entry[5] if default_entry else None, False, None)

    priced.sort(key=lambda x: x[0])
    _, best_model, best_vram, best_core, best_ram, best_gpu_desc, best_display_desc = priced[0]
    switched = (best_model, best_vram) != (default_model, default_vram_gb)
    reason = None
    if switched:
        reason = "cheaper" if default_rate is not None else "unavailable"
    return best_model, best_vram, best_core, best_ram, best_gpu_desc, best_display_desc, switched, reason


class LookupResult(tuple):
    """3-tuple subclass returned by lookup_sku_in_catalog().
    Unpacks as (sku_id, unit, resource_group) for backwards compatibility.
    Provides .display_quantity attribute for SKU granularity (L2).
    """
    def __new__(cls, sku_id, unit, resource_group, display_quantity=1.0):
        return super().__new__(cls, (sku_id, unit, resource_group))

    def __init__(self, sku_id, unit, resource_group, display_quantity=1.0):
        self.sku_id = sku_id
        self.unit = unit
        self.resource_group = resource_group
        self.display_quantity = float(display_quantity or 1.0)


def _sku_meta(sku):
    """Extract (sku_id, unit, resource_group, display_quantity) from a catalog SKU dict."""
    unit = None
    display_quantity = 1.0
    pricing = sku.get("pricingInfo", [])
    if pricing:
        expr = pricing[0].get("pricingExpression", {})
        unit = expr.get("usageUnit")
        display_quantity = float(expr.get("displayQuantity") or 1.0)
    resource_group = sku.get("category", {}).get("resourceGroup")
    return LookupResult(sku["skuId"], unit, resource_group, display_quantity)


def _sku_rate(sku):
    """Extract primary tiered rate float from SKU pricingInfo, or None if unpriced/malformed."""
    pricing = sku.get("pricingInfo", [])
    if not pricing:
        return None
    rates = pricing[0].get("pricingExpression", {}).get("tieredRates", [])
    if not rates:
        return None
    rate = rates[0].get("unitPrice", {})
    try:
        r = int(rate.get("units", 0) or 0) + (rate.get("nanos", 0) or 0) / 1e9
        if r == 0 and len(rates) > 1:
            r1_up = rates[1].get("unitPrice", {})
            r1 = int(r1_up.get("units", 0) or 0) + (r1_up.get("nanos", 0) or 0) / 1e9
            if r1 > 0:
                return r1
        return r
    except (TypeError, ValueError):
        return None


def _description_extra_tokens(desc_pattern, sku_desc):
    """Count description tokens not present in desc_pattern.
    Fewer extra tokens indicates a closer match to intent.
    """
    pattern_tokens = set(re.findall(r"[a-z0-9]+", (desc_pattern or "").lower()))
    desc_tokens = re.findall(r"[a-z0-9]+", (sku_desc or "").lower())
    return sum(1 for t in desc_tokens if t not in pattern_tokens)


def lookup_sku_in_catalog(gcp_service, desc_pattern, gcp_region, allow_continent_fallback=False, prefer_single_region=False):
    """
    Search the bundled GCP catalog for the first SKU whose description matches
    desc_pattern (regex) and whose serviceRegions include gcp_region (or is GLOBAL).
    Returns (sku_id, unit, resource_group) tuple, or (None, None, None).

    prefer_single_region: opt-in. When True, a SKU that genuinely serves gcp_region as
    a single region is chosen over MULTI_REGIONAL/GLOBAL SKUs that merely also cover it
    (kills the nam5-over-Iowa 2x trap for Firestore §4.18). Off by default so GCP's
    multi-region-by-default services (snapshots, GCS) keep their intentional mappings.
    """
    # See _family_phantom_unavailable() above _family_hourly_rate_uncached:
    # some (family, region) pairs have a real, priced billing-catalog SKU
    # that Compute Engine won't actually deploy (checked against live
    # machineTypes data first, falling back to the hand-curated
    # _KNOWN_PHANTOM_AVAILABILITY table) — this direct SKU-ID resolution path
    # must refuse them too, not just the cost-comparison sweep, or a caller
    # that resolves a SKU without going through cheapest_in_scope first would
    # still get handed the phantom SKU ID.
    if _family_phantom_unavailable(gcp_service, desc_pattern, gcp_region):
        return LookupResult(None, None, None, 1.0)
    # Some user-facing GCP service names differ from the billing catalog display name.
    _CATALOG_SERVICE_ALIASES = {
        "Cloud VPN": "Networking",
        "Cloud DNS": "Networking",
        "Cloud NAT": "Networking",
        "Cloud Load Balancing": "Networking",
        # Cloud Armor billing SKUs live under the Networking service in the
        # GCP catalog (the service_name in the SKU JSON is "Networking", not
        # "Cloud Armor"). Without this alias, resolve_sku("Cloud Armor", ...)
        # falls through with no service_id and returns None for every WAF row.
        "Cloud Armor": "Networking",
        # Cloud KMS billing SKUs live under "Cloud Key Management Service (KMS)" in services.json
        "Cloud KMS": "Cloud Key Management Service (KMS)",
        "Cloud Key Management Service": "Cloud Key Management Service (KMS)",
    }
    services = _load_services()
    service_id = services.get(gcp_service) or services.get(_CATALOG_SERVICE_ALIASES.get(gcp_service, ""))
    if not service_id:
        return LookupResult(None, None, None, 1.0)

    sku_file = os.path.join(DATA_DIR, "skus", f"{service_id}.json.gz")
    if not os.path.exists(sku_file):
        return LookupResult(None, None, None, 1.0)

    skus = _load_sku_file(sku_file)

    _CONTINENT = {
        "asia": ["asia-east1","asia-east2","asia-northeast1","asia-northeast2","asia-northeast3",
                 "asia-south1","asia-south2","asia-southeast1","asia-southeast2"],
        "europe": ["europe-west1","europe-west2","europe-west3","europe-west4","europe-west6",
                   "europe-north1","europe-central2","europe-southwest1"],
        "us":     ["us-central1","us-east1","us-east4","us-east5","us-south1","us-west1","us-west2","us-west3","us-west4"],
    }

    def _exact_region_match(sku):
        geo = sku.get("geoTaxonomy", {})
        if geo.get("type") == "GLOBAL":
            return True
        regions = sku.get("serviceRegions", [])
        if gcp_region and gcp_region in regions:
            return True
        # Some services (confirmed: Cloud Firestore) set serviceRegions=["global"]
        # on every SKU regardless of where it's actually priced, and put the real
        # per-region/per-multi-region split in geoTaxonomy.regions instead
        # (geoTaxonomy.type is "REGIONAL"/"MULTI_REGIONAL", not "GLOBAL", so the
        # branch above doesn't fire either). Without this, resolve_sku() can
        # never find a match for ANY region on these services — not a one-region
        # gap, every region fails region-matching identically, silently forcing
        # passthrough for the entire service regardless of desc_pattern.
        geo_regions = geo.get("regions", [])
        return bool(gcp_region and gcp_region in geo_regions)

    def _continent_region_match(sku):
        # Some families (T2A, newer/niche SKUs) are only sold in a subset of a
        # continent's regions. Used ONLY as a fallback when explicitly opted in
        # (allow_continent_fallback=True) — never by default.
        regions = sku.get("serviceRegions", [])
        for continent_regions in _CONTINENT.values():
            if gcp_region in continent_regions and any(r in continent_regions for r in regions):
                return True
        return False

    # Qualifiers that make a SKU a more-specific or differently-priced variant.
    # When desc_pattern doesn't mention them, these variants must be excluded —
    # "Nearline Storage" must not resolve to "Autoclass Nearline Storage" or
    # "Nearline Storage Dual-region". The same rule applies to all GCP services.
    def _has_noise(sku_desc):
        return _is_noise_variant(desc_pattern, sku_desc)

    desc_matches = [sku for sku in skus
                    if re.search(desc_pattern, sku.get("description", ""), re.IGNORECASE)]

    def _is_true_regional(sku):
        # A SKU that is genuinely single-region AND explicitly serves gcp_region
        # (not merely a MULTI_REGIONAL/GLOBAL SKU that also happens to cover it).
        geo = sku.get("geoTaxonomy", {}) or {}
        if (geo.get("type") or "").upper() != "REGIONAL":
            return False
        if not gcp_region:
            return False
        return gcp_region in (sku.get("serviceRegions", []) or []) \
            or gcp_region in (geo.get("regions", []) or [])

    def _geo_rank(sku):
        # SYSTEMIC multi-region fix: when several SKUs match the SAME desc_pattern
        # AND the SAME region (e.g. generic "Cloud Firestore Read Ops" matches both
        # the single-region "Iowa" SKU and the MULTI_REGIONAL "North America 5"/"Nam7"
        # SKU, whose us-central1 is a member region), the multi-region SKU is a
        # DIFFERENT product priced ~2x higher. A single-region workload must resolve
        # to the single-region SKU. '_select' returns the first candidate in file
        # order, which is non-deterministic between the two → the nam5-over-Iowa 2x
        # over-projection trap (caught in DynamoDB→Firestore §4.18, then generalized
        # here). Promote a SKU that genuinely serves gcp_region as a single region;
        # everything else (MULTI_REGIONAL, and GLOBAL-typed city SKUs that cover any
        # region) keeps its original file order. This changes selection ONLY where a
        # true single-region SKU exists for the target region, so regions that have
        # no single-region SKU (the generic multi-region/global rate is the best
        # available) are left exactly as before.
        return 0 if _is_true_regional(sku) else 1

    def _select(candidates):
        if not candidates:
            return None

        # Pass 1: non-Preemptible, non-noise (the ideal match)
        pass1 = [s for s in candidates
                 if "preemptible" not in s.get("description", "").lower()
                 and not _has_noise(s.get("description", ""))]
        # Pass 2: non-Preemptible but allow noise (e.g. if only Autoclass SKU exists)
        pass2 = [s for s in candidates
                 if "preemptible" not in s.get("description", "").lower()]
        # Pass 3: accept Preemptible as last resort
        pass3 = list(candidates)

        surviving = pass1 if pass1 else (pass2 if pass2 else pass3)
        if not surviving:
            return None

        def _sort_key(sku):
            geo_key = _geo_rank(sku) if prefer_single_region else 0
            spec_key = _description_extra_tokens(desc_pattern, sku.get("description", ""))
            rate = _sku_rate(sku)
            rate_key = float("inf") if rate is None else rate
            sku_id = sku.get("skuId", "")
            return (geo_key, spec_key, rate_key, sku_id)

        sorted_candidates = sorted(surviving, key=_sort_key)
        chosen = sorted_candidates[0]

        # Part C: diagnostic on ambiguous resolution
        # When a pass has >1 surviving candidate with >=2 DISTINCT rates
        if prefer_single_region:
            best_geo = min(_geo_rank(s) for s in surviving)
            active_pool = [s for s in surviving if _geo_rank(s) == best_geo]
        else:
            active_pool = surviving

        distinct_rates = {r for r in (_sku_rate(s) for s in active_pool) if r is not None}
        if len(active_pool) > 1 and len(distinct_rates) >= 2:
            chosen_id, chosen_unit, chosen_rg = _sku_meta(chosen)
            chosen_rate = _sku_rate(chosen)
            chosen_rate_str = f"{chosen_rate}" if chosen_rate is not None else "unpriced"
            other_candidates = [s for s in active_pool if s.get("skuId") != chosen_id]
            other_ids_rates = ", ".join(
                f"{s.get('skuId')} (${_sku_rate(s) if _sku_rate(s) is not None else 'unpriced'})"
                for s in other_candidates
            )
            n = len(active_pool)
            diag(
                WARN,
                "ambiguous_sku_resolution",
                "apply_static_mappings.py",
                f"{gcp_service} / {desc_pattern!r} @ {gcp_region}: {n} priced variants, "
                f"picked {chosen_id} (${chosen_rate_str}); others: {other_ids_rates}",
                detail={
                    "gcp_service": gcp_service,
                    "desc_pattern": desc_pattern,
                    "gcp_region": gcp_region,
                    "chosen_sku_id": chosen_id,
                    "chosen_rate": chosen_rate,
                    "candidate_count": n,
                    "distinct_rates": sorted(list(distinct_rates)),
                    "other_candidates": [
                        {
                            "sku_id": s.get("skuId"),
                            "description": s.get("description"),
                            "rate": _sku_rate(s),
                        }
                        for s in other_candidates
                    ],
                },
            )

        return _sku_meta(chosen)

    # Exact-region (or GLOBAL) candidates always take priority.
    exact = [sku for sku in desc_matches if _exact_region_match(sku)]
    result = _select(exact)
    if result:
        return result

    # AR-1: Opt-in only to continent fallback for continent-restricted SKUs
    if allow_continent_fallback:
        continent = [sku for sku in desc_matches if _continent_region_match(sku)]
        result = _select(continent)
        if result:
            return result

    return LookupResult(None, None, None, 1.0)


_TOKEN_CACHE = None
_TOKEN_CACHE_SET = False


def _gcp_token():
    """Return (kind, value) auth token, or None.

    Cached for the remainder of this process — a live job can hit this once
    per missing SKU, and re-running the `gcloud auth print-access-token`
    subprocess (and its own real startup cost) that many times for a value
    that can't change mid-run is pure waste, on top of the per-call timeout
    below. `_TOKEN_CACHE_SET` (not `_TOKEN_CACHE is not None`) distinguishes
    "genuinely no credentials available" from "not checked yet" so a real
    negative is cached too, not re-attempted on every subsequent miss.
    """
    global _TOKEN_CACHE, _TOKEN_CACHE_SET
    if _TOKEN_CACHE_SET:
        return _TOKEN_CACHE
    _TOKEN_CACHE_SET = True
    _TOKEN_CACHE = _gcp_token_uncached()
    return _TOKEN_CACHE


def _gcp_token_uncached():
    import subprocess
    import shutil
    api_key = os.environ.get("GOOGLE_CLOUD_API_KEY") or os.environ.get("GCP_API_KEY")
    if api_key:
        return ("key", api_key)
    try:
        # subprocess.check_output(["gcloud", ...]) fails on Windows even when
        # gcloud is on PATH and the user is logged in — confirmed real bug:
        # the installed binary is "gcloud.cmd" (a batch shim), and Windows'
        # CreateProcess (what the list-argument form of subprocess uses) does
        # NOT search PATHEXT for a bare "gcloud" the way a shell would, so it
        # raises FileNotFoundError even with a valid PATH entry — silently
        # falling through to "no credentials found" and disabling the live
        # API fallback entirely on every Windows dev machine. shutil.which()
        # performs the same PATHEXT-aware search a shell does, so it resolves
        # to the real "gcloud.cmd" path CreateProcess can actually launch.
        #
        # Opt-in only (AGY_ALLOW_GCLOUD_LIVE_FETCH=1), NOT attempted by
        # default. Confirmed real, severe bug this works around: a
        # `timeout=` on subprocess.check_output does NOT reliably bound this
        # call on Windows — gcloud.cmd is a batch shim that spawns its own
        # child process (Java/Python), and Python's subprocess timeout only
        # reliably kills the immediate cmd.exe shell it launched, not that
        # grandchild; if the grandchild keeps the pipe open, communicate()
        # can hang well past the requested timeout (verified directly: a
        # timeout=10 call here ran past 120s with no return). A live job
        # that hits this for even one missing SKU can stall indefinitely
        # with no way to tell it apart from genuine progress — far worse
        # than just skipping the live-catalog lookup and passing the row
        # through. GOOGLE_CLOUD_API_KEY/GCP_API_KEY (checked above, a plain
        # HTTP call with a real bounded timeout, no subprocess) remains the
        # safe way to opt into live lookups; this gcloud path is now an
        # explicit opt-in for anyone who has verified it doesn't hang on
        # their machine, not the default for everyone.
        if os.environ.get("AGY_ALLOW_GCLOUD_LIVE_FETCH") != "1":
            return None
        gcloud_bin = shutil.which("gcloud")
        if not gcloud_bin:
            return None
        tok = subprocess.check_output(
            [gcloud_bin, "auth", "print-access-token"], text=True, stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
        if tok:
            return ("bearer", tok)
    except Exception:
        pass
    return None


_LIVE_SKU_LIST_CACHE = {}  # svc_id -> list[sku dict], or None for a fetch that failed


def _live_sku_list(svc_id):
    """Fetch (and cache, for the remainder of this process) every SKU for
    one GCP service from the live Cloud Billing Catalog API, across all
    pages.

    Confirmed real bug this fixes: _live_sku_fetch() used to run this full
    paginated fetch fresh for EVERY (service, desc_pattern, region) miss —
    a bill with several uncatalogued SKUs for the same service (e.g.
    multiple Compute Engine storage SKUs) repeated the entire multi-page
    fetch once per missing SKU instead of once per service, multiplying an
    already-slow live-API path by however many distinct SKUs were missing.
    Caching the raw page results here means the regex/region filtering in
    _live_sku_fetch() below can just re-scan the same in-memory list.
    """
    if svc_id in _LIVE_SKU_LIST_CACHE:
        return _LIVE_SKU_LIST_CACHE[svc_id]

    import urllib.request, urllib.parse

    token_info = _gcp_token()
    if not token_info:
        _LIVE_SKU_LIST_CACHE[svc_id] = None
        return None
    kind, value = token_info

    skus = []
    page_token = ""
    while True:
        url = f"https://cloudbilling.googleapis.com/v1/services/{svc_id}/skus?pageSize=5000"
        if page_token:
            url += f"&pageToken={urllib.parse.quote(page_token)}"
        if kind == "key":
            url += f"&key={value}"
            req = urllib.request.Request(url)
        else:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {value}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
        except Exception as e:
            print(f"  live fetch failed: {e}")
            _LIVE_SKU_LIST_CACHE[svc_id] = None
            return None

        skus.extend(data.get("skus", []))
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break

    _LIVE_SKU_LIST_CACHE[svc_id] = skus
    return skus


def _live_sku_fetch(gcp_service, desc_pattern, gcp_region):
    """Last-resort live fetch from GCP Cloud Billing Catalog API. Append result to cache."""
    services_file = os.path.join(DATA_DIR, "services.json")
    if not os.path.exists(services_file):
        return None
    with open(services_file) as f:
        svc_map = {s["displayName"]: s["serviceId"] for s in json.load(f)}
    svc_id = svc_map.get(gcp_service)
    if not svc_id:
        return None

    skus = _live_sku_list(svc_id)
    if skus is None:
        return None

    for sku in skus:
        if not re.search(desc_pattern, sku.get("description", ""), re.IGNORECASE):
            continue
        geo = sku.get("geoTaxonomy", {})
        if geo.get("type") == "GLOBAL" or gcp_region in sku.get("serviceRegions", []):
            return sku["skuId"]
    return None


_RUNTIME_SKU_CACHE = {}


def resolve_sku(gcp_service, desc_pattern, gcp_region, allow_continent_fallback=False, prefer_single_region=False):
    """
    Return the GCP SKU ID for (service, desc_pattern, region).

    prefer_single_region (opt-in): prefer a true single-region SKU for gcp_region over
    MULTI_REGIONAL/GLOBAL matches — see lookup_sku_in_catalog. Used by Firestore (§4.18)
    to avoid the 2x multi-region (nam5) over-projection on single-region workloads.

    AR-1: Strict exact-region (or genuine GLOBAL) matching is the DEFAULT
    (allow_continent_fallback=False). Only callers that explicitly pass
    allow_continent_fallback=True (continent-restricted niche families like T2A)
    opt into same-continent fallbacks.
    AR-2: Read-only against frozen cache (data/resolved_skus.json) and bundled catalog.
    Never executes live network or gcloud subprocess calls mid-job.
    """
    if _family_phantom_unavailable(gcp_service, desc_pattern, gcp_region):
        return SKUMeta(None, None, None)

    catalog_version = _catalog_version()
    key = f"{gcp_service}|{desc_pattern}|{gcp_region or ''}|{allow_continent_fallback}"
    if prefer_single_region:
        key += "|psr"

    if key in _RUNTIME_SKU_CACHE:
        v = _RUNTIME_SKU_CACHE[key]
        if v.get("sku_id") is not None or v.get("catalog_version") == catalog_version:
            return SKUMeta(v.get("sku_id"), v.get("unit"), v.get("resource_group"), v.get("display_quantity", 1.0))

    cache = {}
    if os.path.exists(RESOLVED_SKUS_FILE):
        try:
            with open(RESOLVED_SKUS_FILE) as f:
                cache = json.load(f)
        except Exception:
            cache = {}

    # Exact cache key or legacy 3-part key. A prefer_single_region call must NOT fall
    # back to the legacy 3-part key — that entry holds the un-flagged (possibly
    # multi-region) resolution, which would defeat the flag.
    if prefer_single_region:
        cache_key = key
    else:
        cache_key = key if key in cache else f"{gcp_service}|{desc_pattern}|{gcp_region or ''}"
    if cache_key in cache:
        v = cache[cache_key]
        cached_sku_id = v.get("sku_id") if isinstance(v, dict) else v
        if cached_sku_id is not None:
            if isinstance(v, dict):
                return SKUMeta(v.get("sku_id"), v.get("unit"), v.get("resource_group"), v.get("display_quantity", 1.0))
            return SKUMeta(v)
        if isinstance(v, dict) and v.get("catalog_version") == catalog_version:
            return SKUMeta(None, None, None)

    # Bundled catalog lookup (strict by default)
    res = lookup_sku_in_catalog(
        gcp_service, desc_pattern, gcp_region, allow_continent_fallback=allow_continent_fallback,
        prefer_single_region=prefer_single_region,
    )
    sku_id, unit, resource_group = res[0], res[1], res[2]
    display_quantity = getattr(res, "display_quantity", 1.0)

    if sku_id:
        print(f"  resolved SKU: {gcp_service} / {desc_pattern!r} → {sku_id}")
    else:
        # AR-2: No inline live API fetch during pricing run
        unit = None
        resource_group = None
        display_quantity = 1.0

    _RUNTIME_SKU_CACHE[key] = {
        "sku_id": sku_id, "unit": unit, "resource_group": resource_group,
        "display_quantity": display_quantity,
        "catalog_version": catalog_version if sku_id is None else None,
    }

    return SKUMeta(sku_id, unit, resource_group, display_quantity)


# AR-1: resolve_sku is strict by default. Keep _strict_resolve_sku as alias with hourly rate check.
def _strict_resolve_sku(gcp_service, desc_pattern, gcp_region, *args, **kwargs):
    if _family_hourly_rate(gcp_service, desc_pattern, gcp_region) is None:
        return None
    return resolve_sku(gcp_service, desc_pattern, gcp_region, *args, **kwargs)


def resolve_sku_with_fallback(candidates, gcp_region, prefer_single_region=False):
    """Try each (gcp_service, desc_pattern, display_name) in order (cheapest first)
    until one resolves in gcp_region.  Returns:
        (sku_id, display_name, fallback_used, original_display_name)
    where fallback_used is True when the first candidate failed and a later one
    was substituted.  If no candidate resolves, returns (None, original, False, original)
    — the caller should set strategy='passthrough' or emit a no-rate note.

    Use this wherever a single resolve_sku() call is made and there is a known
    ordered list of cheaper-to-more-expensive equivalents (e.g. GCS storage
    classes: Archive → Coldline → Nearline → Standard).
    """
    if not candidates:
        return None, None, False, None
    original_name = candidates[0][2]
    for idx, (gcp_service, desc_pattern, display_name) in enumerate(candidates):
        sku_id = resolve_sku(gcp_service, desc_pattern, gcp_region, prefer_single_region=prefer_single_region)
        if sku_id:
            return sku_id, display_name, idx > 0, original_name
    return None, original_name, False, original_name


def _catalog_version():
    """Cached fetched_at timestamp from data/CATALOG_META.json, or '' if absent.
    Used to version-tag cached SKU-resolution misses so they invalidate on
    the next catalog refresh instead of staying wrong forever."""
    global _CATALOG_VERSION_CACHE
    if _CATALOG_VERSION_CACHE is None:
        meta_path = os.path.join(DATA_DIR, "CATALOG_META.json")
        try:
            with open(meta_path) as f:
                _CATALOG_VERSION_CACHE = json.load(f).get("fetched_at", "")
        except Exception:
            _CATALOG_VERSION_CACHE = ""
    return _CATALOG_VERSION_CACHE


_CATALOG_VERSION_CACHE = None


def _match(usage_type, product, table, operation=None):
    combined = f"{usage_type or ''} {product or ''} {operation or ''}"
    for pattern, *values in table:
        if re.search(pattern, combined, re.IGNORECASE):
            return values
    return None


# GCS storage-class fallback chains ordered cheapest → most expensive.
# Each entry is (gcp_service, desc_pattern, display_name).
# Used by resolve_sku_with_fallback() so that if Archive isn't in the catalog
# for the target region, the mapper automatically tries Coldline, then Nearline,
# then Standard, rather than silently emitting a map row with no SKU ID.
_GCS_CLASS_FALLBACKS = {
    GCS_ARCHIVE:  [
        (GCP_CLOUD_STORAGE, GCS_ARCHIVE,  GCS_ARCHIVE),
        (GCP_CLOUD_STORAGE, GCS_COLDLINE, GCS_COLDLINE),
        (GCP_CLOUD_STORAGE, GCS_NEARLINE, GCS_NEARLINE),
        (GCP_CLOUD_STORAGE, GCS_STANDARD, GCS_STANDARD),
    ],
    GCS_COLDLINE: [
        (GCP_CLOUD_STORAGE, GCS_COLDLINE, GCS_COLDLINE),
        (GCP_CLOUD_STORAGE, GCS_NEARLINE, GCS_NEARLINE),
        (GCP_CLOUD_STORAGE, GCS_STANDARD, GCS_STANDARD),
    ],
    GCS_NEARLINE: [
        (GCP_CLOUD_STORAGE, GCS_NEARLINE, GCS_NEARLINE),
        (GCP_CLOUD_STORAGE, GCS_STANDARD, GCS_STANDARD),
    ],
    GCS_STANDARD: [
        (GCP_CLOUD_STORAGE, GCS_STANDARD, GCS_STANDARD),
    ],
}


# Caveats appended to projection_note for cold storage classes.
# Retrieval fees are separate line items — not included in storage cost.
_S3_COLD_CLASS_CAVEAT = {
    GCS_COLDLINE: (
        " [retrieval fee: GCP Coldline $0.05/GiB retrieved — check if retrieval "
        "volume is significant; 90-day minimum storage duration applies]"
    ),
    GCS_ARCHIVE: (
        " [retrieval fee: GCP Archive $0.05/GiB retrieved (vs AWS Glacier ~$0.0025-0.03/GB) "
        "— flag if workload retrieves frequently; 365-day minimum storage duration "
        "(AWS Glacier Flexible/Deep Archive minimum is shorter — verify data lifecycle)]"
    ),
}


def map_object_storage(rows):
    """Map S3 storage rows to GCS.

    Three-pass routing (most reliable first):
      Pass 1: usage_type structural codes — authoritative AWS billing keys
      Pass 2: blob fallback — for PDF/summary bills with unpopulated usage_type
      Pass 3: LLM — truly unknown usage_type; injected into misc by main()

    Returns (mapped_rows, llm_rows). main() writes mapped_rows to the mappings
    file and injects llm_rows into the manifest misc group for Phase 2 LLM.
    """
    mapped = []
    llm_rows = []

    for r in rows:
        gcp_region = r.get("gcp_region")
        usage_type_lower = (r.get("usage_type") or "").lower()

        # Infer gcp_region from a usage_type/product region-prefix when ingest
        # left it as 'global'/blank — the same defensive fallback every other
        # static mapper already has (map_block_storage, map_msk, map_flat_hourly).
        # Without it, a PDF/simplified-CUR S3 row (blank aws_region/usage_type,
        # region only embedded as a prefix on `product`, e.g. "Amazon Simple
        # Storage Service EUW3-TimedStorage-ByteHrs") rides through unpriced-region
        # all the way to the report still tagged "global" — this mapper was the
        # one place that pattern wasn't caught, even though _s3_extract_code_from_
        # product() already strips this exact prefix off (it just discarded it
        # instead of resolving it).
        if not gcp_region or gcp_region == "global":
            m = _UT_PREFIX_RE.match(r.get("usage_type") or "")
            if not m:
                # _s3_extract_code_from_product() strips this same prefix off
                # before returning, so match against the pre-strip product text
                # (S3 service name removed) instead of calling it here.
                m = _UT_PREFIX_RE.match(
                    re.sub(r'^amazon\s+simple\s+storage\s+service\s*', '',
                           (r.get("product") or "").strip(), flags=re.IGNORECASE)
                )
            if m:
                gcp_region = _UT_PREFIX_TO_GCP.get(m.group(1).lower(), gcp_region)

        # D3: Amazon ECR repository storage (TimedStorage-ByteHrs) -> Artifact Registry Storage ($0.10/GiB-mo)
        _prod_str = (r.get("product") or "").lower()
        if ("container registry" in _prod_str or "ec2containerregistry" in _prod_str or canonical_service(r.get("product"), r.get("product_code")) == "ecr"):
            _ar_sku_name = "Artifact Registry Storage"
            _ar_sku = resolve_sku("Artifact Registry", _ar_sku_name, gcp_region)
            _ar_entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Artifact Registry",
                "gcp_sku_id":         _ar_sku if _ar_sku else None,
                "gcp_sku_name":       _ar_sku_name,
                "component":          "storage",
                "strategy":           "map" if _ar_sku else "passthrough",
                "unit_multiplier":    GB_TO_GIB,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    f"Amazon ECR repository storage -> {_ar_sku_name} ($0.10/GiB-mo parity; "
                    f"source: https://cloud.google.com/artifact-registry/pricing)"
                    + _no_rate_suffix(_ar_sku, gcp_region)
                ),
                "mapping_confidence": 0.90 if _ar_sku else 0.60,
            }
            if _ar_sku:
                _ar_entry["gcp_sku_unit"] = _ar_sku.unit
            else:
                _ar_entry["passthrough_reason"] = "no_rate_in_region"
            mapped.append(_ar_entry)
            continue

        # ── Pass 1: structured usage_type code lookup ────────────────────────
        result = _s3_route_usage_type(usage_type_lower)

        if result != "unknown":
            if result == "ignore":
                # Fee that GCP doesn't charge (e.g. IT per-object monitoring — GCS Autoclass is free)
                mapped.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "ignore",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (f"S3 fee with no GCS equivalent — $0 on GCP "
                                          f"(usage_type={r.get('usage_type')!r})"),
                    "mapping_confidence": 0.90,
                })
            elif result is None:
                # Known fee type with no GCP equivalent — passthrough at AWS cost
                mapped.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (f"S3 fee with no GCS equivalent "
                                          f"(usage_type={r.get('usage_type')!r}) — "
                                          f"passthrough at cost parity"),
                    "mapping_confidence": 0.40,
                })
            else:
                # Known storage class — resolve SKU with fallback chain so that
                # if Archive/Coldline isn't available in this region we automatically
                # step up to the next cheapest available class instead of emitting
                # a map row with no SKU ID.
                candidates = _GCS_CLASS_FALLBACKS.get(result, [(GCP_CLOUD_STORAGE, result, result)])
                sku_id, resolved_name, fell_back, orig_name = resolve_sku_with_fallback(candidates, gcp_region, prefer_single_region=True)
                sku_name = resolved_name or result
                note = f"S3 usage_type routing → {sku_name}"
                if fell_back:
                    note = (f"S3 usage_type routing → {orig_name} "
                            f"(not available in {gcp_region}; using {sku_name} as next available class)")
                note += _S3_COLD_CLASS_CAVEAT.get(sku_name, "")
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       sku_name,
                    "component":          "storage",
                    "strategy":           "map",
                    # 1 GiB = 1.073741824 GB -> GB_TO_GIB converts AWS decimal GB-Mo to GCP binary GiBy-Mo.
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": 0.90 if fell_back else 0.95,
                }
                if sku_id:
                    entry["gcp_sku_id"] = sku_id
                    entry["gcp_sku_unit"] = sku_id.unit
                mapped.append(entry)
            continue

        # ── Pass 1.5: extract usage_type code from product (PDF/simplified CUR) ──
        # PDF bills often leave usage_type empty but embed the AWS code in the product
        # field: "Amazon Simple Storage Service APS3-TimedStorage-INT-DAA-ByteHrs".
        # Stripping the service name and region prefix recovers the routing key.
        if not usage_type_lower.strip():
            extracted = _s3_extract_code_from_product(r.get("product") or "")
            if extracted:
                result = _s3_route_usage_type(extracted)
                if result != "unknown":
                    # Emit using the same logic as pass 1 (reuse the block below by
                    # jumping to the pass-1 emit path via a synthetic continue).
                    _r = result  # capture before overwrite
                    if _r == "ignore":
                        mapped.append({
                            "aws_li_key": r["aws_li_key"], "gcp_service": GCP_CLOUD_STORAGE,
                            "gcp_sku_name": None, "component": "storage", "strategy": "ignore",
                            "unit_multiplier": 1.0, "gcp_region": gcp_region,
                            "projection_note": f"S3 fee — $0 on GCP (product code: {extracted!r})",
                            "mapping_confidence": 0.90,
                        })
                    elif _r is None:
                        mapped.append({
                            "aws_li_key": r["aws_li_key"], "gcp_service": GCP_CLOUD_STORAGE,
                            "gcp_sku_name": None, "component": "storage", "strategy": "passthrough", "passthrough_reason": "no_gcp_equivalent",
                            "unit_multiplier": 1.0, "gcp_region": gcp_region,
                            "projection_note": f"S3 fee with no GCS equivalent (product code: {extracted!r}) — passthrough",
                            "mapping_confidence": 0.40,
                        })
                    else:
                        candidates = _GCS_CLASS_FALLBACKS.get(_r, [(GCP_CLOUD_STORAGE, _r, _r)])
                        sku_id, resolved_name, fell_back, orig_name = resolve_sku_with_fallback(candidates, gcp_region, prefer_single_region=True)
                        sku_name = resolved_name or _r
                        note = f"S3 product-code routing → {sku_name} (extracted from product)"
                        if fell_back:
                            note = (f"S3 product-code routing → {orig_name} "
                                    f"(not available in {gcp_region}; using {sku_name}) (extracted from product)")
                        note += _S3_COLD_CLASS_CAVEAT.get(sku_name, "")
                        entry = {
                            "aws_li_key": r["aws_li_key"], "gcp_service": GCP_CLOUD_STORAGE,
                            "gcp_sku_name": sku_name, "component": "storage", "strategy": "map",
                            "unit_multiplier": GB_TO_GIB,
                            "gcp_region": gcp_region,
                            "projection_note": note,
                            "mapping_confidence": 0.85 if fell_back else 0.90,
                        }
                        if sku_id:
                            entry["gcp_sku_id"] = sku_id
                            entry["gcp_sku_unit"] = sku_id.unit
                        mapped.append(entry)
                    continue

        # ── Pass 2: blob fallback for PDF/summary bills ──────────────────────
        blob = (f"{usage_type_lower} {(r.get('operation') or '').lower()} "
                f"{(r.get('product') or '').lower()}")
        result_blob = _s3_route_blob(blob)

        if result_blob != "unknown":
            if result_blob == "ignore":
                mapped.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "ignore",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    "S3 fee with no GCS equivalent — $0 on GCP (blob match)",
                    "mapping_confidence": 0.85,
                })
            elif result_blob is None:
                mapped.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    "S3 fee with no GCS equivalent (blob match) — passthrough at cost parity",
                    "mapping_confidence": 0.40,
                })
            else:
                candidates = _GCS_CLASS_FALLBACKS.get(result_blob, [(GCP_CLOUD_STORAGE, result_blob, result_blob)])
                sku_id, resolved_name, fell_back, orig_name = resolve_sku_with_fallback(candidates, gcp_region, prefer_single_region=True)
                sku_name = resolved_name or result_blob
                note = f"S3 blob fallback → {sku_name}"
                if fell_back:
                    note = (f"S3 blob fallback → {orig_name} "
                            f"(not available in {gcp_region}; using {sku_name})")
                note += _S3_COLD_CLASS_CAVEAT.get(sku_name, "")
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_STORAGE,
                    "gcp_sku_name":       sku_name,
                    "component":          "storage",
                    "strategy":           "map",
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": 0.70 if fell_back else 0.75,
                }
                if sku_id:
                    entry["gcp_sku_id"] = sku_id
                    entry["gcp_sku_unit"] = sku_id.unit
                mapped.append(entry)
            continue

        # ── Pass 3: truly unknown — send to LLM ─────────────────────────────
        llm_rows.append(r)

    return mapped, llm_rows


# Some flat_hourly mappings are genuine 1:1 rate parity (verified against the
# catalog — e.g. NAT Gateway, Transit Gateway) and deserve the default high
# confidence + a plain note. Others are acknowledged approximations because
# the AWS and GCP billing models don't line up dimension-for-dimension:
#   - ALB/NLB LCU-hours: AWS's LCU meters new-connections + active-connections +
#     bandwidth + rule-evaluations as ONE blended unit; GCP prices forwarding
#     rules and data processing as separate line items.
#   - CloudFront -> Cloud CDN: cache egress cost depends heavily on cache-hit
#     ratio and destination geography, neither of which the CUR/PDF bill
#     exposes.
# Cross-checked against an independent reference report on the same bill: this
# approximation already lands on the same dollar figure the reference does
# (ALB/NLB LCU and CloudFront rows matched to the cent) — so this is NOT a
# confidence problem, the estimate is empirically accurate. What the reference
# report does better is explain the estimate inline (exact formula, alternate
# rate considered, computed ratio) instead of a bare "mapped to X". Match that
# transparency here: keep confidence as-is, richen the note.
# Keyed by a substring of the resolved sku_name (post regex-strip), so this
# doesn't require restructuring FLAT_HOURLY_MAP's tuple shape.
_FLAT_HOURLY_APPROXIMATE_NOTE = {
    "Application Load Balancer Forwarding Rule Minimum":
        " [estimate: ALB LCU-hours bundle connections+bandwidth+rule-evals into one AWS meter; "
        "GCP prices forwarding rules and data processing separately — this SKU covers the base "
        "forwarding-rule charge only, not the full LCU bundle. "
        "IMPORTANT: the forwarding-rule base charge shown here may already exceed the AWS ALB-hour "
        "rate in this region; GCP data-processing (~$0.008/GiB) and rule-evaluation charges are "
        "NOT captured in this line — treat the GCP figure as a lower bound, actual GCP ALB cost "
        "will be higher]",
    "Passthrough Network Load Balancer Forwarding Rule":
        " [estimate: NLB LCU-hours bundle connections+bandwidth into one AWS meter; "
        "GCP prices forwarding rules and data processing separately — this SKU covers the base "
        "forwarding-rule charge only, not the full LCU bundle]",
}


def _estimate_vms_per_gateway(compute_instance_hours, n_gateways, period_hours=730.0):
    """Estimate average concurrent VM instances behind each public NAT gateway.

    Cloud NAT bills per VM-hour (capped at 32 VMs/gateway → $0.044/hr), whereas
    AWS bills a flat per-gateway hour — so the faithful GCP figure needs how many
    VMs sit behind each gateway. The CUR carries no VM resource-id, so we ESTIMATE
    average concurrent instances = Σ(compute instance-hours) / hours-in-period,
    split across the gateways. Returns None when there is nothing to derive from
    (caller then falls back to the committed nat_vms_per_gateway default).

    NOT a distinct-instance-TYPE count (a 500-VM fleet of one type is 500 VMs, not
    1) — that was the prior proxy's bug.
    """
    try:
        hrs = float(compute_instance_hours or 0.0)
        ng = max(1, int(n_gateways or 1))
        ph = float(period_hours) if period_hours else 730.0
    except (TypeError, ValueError):
        return None
    if hrs <= 0 or ph <= 0:
        return None
    concurrent_vms = hrs / ph               # avg instances running at once
    return max(1.0, concurrent_vms / ng)


def map_flat_hourly(rows):
    out = []
    # Bill-derived VMs-per-gateway for public NAT (P-15). nat_vms_per_gateway is a
    # BILL_CALIBRATED assumption; honor that by estimating concurrent VMs from the
    # bill's compute instance-hours, falling back to the committed default when no
    # job DB or no compute rows are available (topology genuinely not in the CUR).
    nat_gw_rows = [
        r for r in rows
        if re.search(r"NatGateway-Hours|NatGateway", f"{r.get('usage_type') or ''} {r.get('operation') or ''}", re.IGNORECASE)
        and not re.search(r"NatGateway-Bytes|Data Processed|GB Data", f"{r.get('usage_type') or ''} {r.get('operation') or ''}", re.IGNORECASE)
    ]
    tot_nat_hours = sum(float(r.get("total_usage") or 0.0) for r in nat_gw_rows)
    n_gateways = max(1, round(tot_nat_hours / 730.0))
    vms_per_gw = None
    vms_derived = False

    db_candidate = sys.argv[1] if len(sys.argv) > 1 and os.path.exists(sys.argv[1]) else None
    if db_candidate:
        try:
            con_vm = duckdb.connect(db_candidate, read_only=True)
            res = con_vm.execute("""
                SELECT COALESCE(SUM(total_usage), 0.0)
                FROM aws_li_catalog
                WHERE mechanic_group IN ('compute_breakdown', 'compute_windows', 'compute_arm', 'compute_burstable')
                  AND total_usage > 0
            """).fetchone()
            con_vm.close()
            est = _estimate_vms_per_gateway(res[0] if res else 0.0, n_gateways)
            if est is not None:
                vms_per_gw = est
                vms_derived = True
        except Exception:
            pass

    # AWS bills Bot Control managed-rule-group enablement, Fraud Control, and
    # Anti-DDoS each as their OWN fixed monthly fee (separate CUR line items).
    # GCP bundles all of that Enterprise-tier functionality behind a SINGLE
    # account-level enrollment fee (real SKU, confirmed: "Cloud Armor Enterprise
    # Paygo: Enrollment", $200/mo flat). Pricing every AWS row at the full $200
    # would multiply the same real-world charge N times for one bill — this set
    # ensures each billing month carries the $200 once, and any subsequent rows
    # within the same month are zeroed with a note pointing at it, mirroring
    # map_shield.
    enterprise_enrollment_priced_months = set()
    _, months_known = months_covered(rows)
    for r in rows:
        # S3.3: AWS Transfer Family (SFTP/FTPS/FTP) has no managed GCP equivalent.
        _prod_low = (r.get("product") or "").lower()
        if "transfer family" in _prod_low or "awstransfer" in _prod_low:
            _msh_cfg = _cfg("managed_vs_self_hosted_policy") or {}
            _tf_pol = (_msh_cfg.get("services") or {}).get("AWSTransfer") or {}
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        _tf_pol.get("gcp_service", "Manual Review"),
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "hourly",
                "strategy":           _tf_pol.get("policy", "passthrough"),
                "passthrough_reason": _tf_pol.get("passthrough_reason", "no_gcp_equivalent"),
                "unit_multiplier":    1.0,
                "gcp_region":         r.get("gcp_region") or "global",
                "projection_note":    _tf_pol.get("note", "AWS Transfer Family has no managed GCP equivalent; passthrough at AWS cost."),
                "mapping_confidence": 0.60,
            })
            continue

        # AWS WAF WebACL/Rule fixed fees — dedicated branch (not a plain
        # FLAT_HOURLY_MAP entry) because total_usage's real unit varies by
        # bill format: CUR-format "WebACL-Hour"/"Rule-Hour" usage_type tokens
        # give total_usage in raw HOURS; PDF-format bills (product like
        # "APS3-WebACLV2", operation like "web ACL created (prorated hourly)
        # (3.978 Month)") give total_usage ALREADY IN MONTHS. Applying the
        # same hours→month conversion to both would be wrong for the latter
        # (confirmed real: total_usage=3.978 for a $19.89 AWS row exactly
        # matches the "(3.978 Month)" figure in the operation text — it's
        # already month-denominated, not hours). Detect which format this
        # row is and pick the multiplier accordingly.
        waf_blob = f"{r.get('product') or ''} {r.get('usage_type') or ''} {r.get('operation') or ''}"
        is_webacl = bool(re.search(r"WebACLV2|WebACL-Hour|Web ACL", waf_blob, re.IGNORECASE))
        is_waf_rule = bool(re.search(r"\bRuleV2\b|Rule-Hour|WAF Rule", waf_blob, re.IGNORECASE)) and "waf" in waf_blob.lower()
        if is_webacl or is_waf_rule:
            # Flat-CSV/PDF bills ("prorated hourly", WebACLV2/RuleV2 without -Hour)
            # already report total_usage in months; raw CUR *-Hour tokens are in hours.
            # Verified: cloud.google.com/armor/pricing ($5/policy-mo, $1/rule-mo).
            already_in_months = bool(re.search(r"\bMonth\b|prorated hourly", waf_blob, re.IGNORECASE)) or (
                ("webaclv2" in waf_blob.lower() or "rulev2" in waf_blob.lower()) and "-hour" not in waf_blob.lower()
            )
            desc = "Networking Cloud Armor Policy" if is_webacl else "Networking Cloud Armor Rule"
            mult = 1.0 if already_in_months else (1.0 / 730.0)
            gcp_region = r.get("gcp_region") or "global"
            sku_id = resolve_sku("Networking", desc, gcp_region)
            entry = {
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      "Networking",
                "gcp_sku_id":       sku_id if sku_id else None,
                "gcp_sku_name":     desc,
                "component":        "hourly",
                "strategy":         "map" if sku_id else "passthrough",
                "unit_multiplier":  mult,
                "gcp_region":       gcp_region,
                "projection_note":  (f"AWS WAF {'WebACL' if is_webacl else 'Rule'} fixed fee → {desc} "
                                     f"(flat $/month per cloud.google.com/armor/pricing; total_usage detected as "
                                     f"{'month-denominated' if already_in_months else 'raw hours, converted via /730'})"),
                "mapping_confidence": 0.80,
            }
            if not sku_id:
                entry["passthrough_reason"] = (
                    "no_rate_in_region" if gcp_region and gcp_region != "global" else "unresolved_sku"
                )
            out.append(entry)
            continue

        # AWS WAF Bot Control managed-rule-group / Fraud Control / Anti-DDoS fixed
        # monthly fees — these enable Enterprise-tier protection, which on GCP is
        # gated behind the Cloud Armor Enterprise Paygo enrollment fee (see the
        # GCP_CLOUD_ARMOR_ENTERPRISE_ENROLLMENT constant above). NOT the same AWS
        # line items as WebACL/Rule (handled above) or the per-request Bot
        # Control/Anti-DDoS charges (handled in map_per_request — those get a
        # per-request Cloud Armor evaluation rate, a separate real charge).
        is_waf_enterprise_feature = bool(re.search(
            r"Bot Control managed rule group|AMR-BotControl(?!-Targeted)(?!.*Request)|"
            r"AMR-AntiDDoS(?!.*Request)|Fraud Control managed rule group|AMR-FraudControl(?!.*Request)",
            waf_blob, re.IGNORECASE
        )) and not (is_webacl or is_waf_rule)
        if is_waf_enterprise_feature:
            gcp_region = r.get("gcp_region") or "global"
            already_in_months = bool(re.search(r"\bMonth\b", waf_blob, re.IGNORECASE))
            mult = 1.0 if already_in_months else (1.0 / 730.0)
            billing_month = r.get("billing_month") or "default"
            if billing_month not in enterprise_enrollment_priced_months:
                sku_id = resolve_sku("Networking", GCP_CLOUD_ARMOR_ENTERPRISE_ENROLLMENT, gcp_region)
                note = (
                    "AWS WAF Bot Control/Fraud Control/Anti-DDoS managed-rule "
                    "enablement fee -> Cloud Armor Enterprise Paygo enrollment "
                    "($200/mo flat, real SKU). This is ONE account-level fee that "
                    "covers all such Enterprise-tier features combined -- priced "
                    "once here; any other Bot Control/Fraud Control/Anti-DDoS "
                    "fixed-fee rows on this bill are zeroed to avoid counting the "
                    "same $200/mo enrollment multiple times."
                )
                if not months_known:
                    note += (
                        " [month unknown: this bill carries no billing period, so a monthly fee is "
                        "priced once; if the bill spans multiple months this is understated]"
                    )
                out.append({
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      "Networking",
                    "gcp_sku_id":       sku_id if sku_id else None,
                    "gcp_sku_name":     GCP_CLOUD_ARMOR_ENTERPRISE_ENROLLMENT,
                    "component":        "hourly",
                    "strategy":         "map" if sku_id else "passthrough",
                    "unit_multiplier":  mult,
                    "gcp_region":       gcp_region,
                    "projection_note":  note,
                    "mapping_confidence": 0.65,
                })
                if sku_id:
                    enterprise_enrollment_priced_months.add(billing_month)
            else:
                out.append({
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      "Networking",
                    "gcp_sku_name":     None,
                    "component":        "hourly",
                    "strategy":         "ignore",
                    "unit_multiplier":  0.0,
                    "gcp_region":       gcp_region,
                    "projection_note":  (
                        f"AWS WAF Bot Control/Fraud Control/Anti-DDoS enrollment fee already "
                        f"priced for month {billing_month} -> $0 dedup"
                    ),
                    "mapping_confidence": 0.65,
                })
            continue

        # VPC IP Address Manager (IPAM) Advanced Tier per-active-IP-hour fee
        # ("APS3-IPAddressManager-IP-Hours" / operation "IPAM-Active-IP") —
        # CONFIRMED REAL BUG: no entry in FLAT_HOURLY_MAP matches "IPAM" or
        # "IPAddressManager" at all, so every one of these rows fell through
        # to the FLAT_HOURLY_DEFAULT_DESC ("Other Hourly Charge") sentinel,
        # which resolve_sku() then substring/word-overlap-matched onto
        # "Static Ip Charge" (SKU 66A2-68EA-56BE) — a coincidental match with
        # no semantic relationship to IPAM: Static Ip Charge bills a reserved-
        # but-unattached external IP address, not per-IP inventory tracking.
        # That SKU is also only sold in us-central1/us-east1/us-west1/
        # asia-east1/europe-west1 in the catalog — never asia-south1 — so
        # applying it here additionally cross-region-substituted a price from
        # a region this job isn't even in. Verified against AWS's own pricing
        # page: IPAM Advanced Tier bills $0.00027/active-IP-hour (this row's
        # own rate: $546.58 / 2,024,354.99 hours = $0.00027 exactly, confirming
        # the AWS side is genuinely IPAM, not a per-instance IP charge).
        # Verified GCP has no billed equivalent: Google Cloud's IP inventory
        # tooling (Internal Range API, VPC subnet/CIDR reservation) is a free
        # building-block feature of VPC networking, not a separately metered
        # IPAM product the way AWS Advanced Tier is — there is no real SKU to
        # map to. The wrong "Static Ip Charge" mapping inflated this one row
        # 37x ($546.58 AWS → $20,243.54 GCP) and was the single largest
        # distortion in the entire report before this fix.
        if re.search(r"IPAddressManager|IPAM", f"{r.get('usage_type') or ''} {r.get('operation') or ''}", re.IGNORECASE):
            out.append({
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      None,
                "gcp_sku_id":       None,
                "gcp_sku_name":     None,
                "component":        "hourly",
                "strategy":         "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  ("VPC IPAM Advanced Tier per-active-IP-hour fee — no GCP "
                                     "equivalent (Google Cloud's IP inventory/reservation tooling "
                                     "is a free VPC building-block feature, not a separately "
                                     "metered IPAM product); passthrough at cost parity"),
                "mapping_confidence": 0.85,
            })
            continue

        # §A: NAT Gateway per-GB data processed -> Cloud NAT Data Processing (NOT Uptime!)
        combined_nat = f"{r.get('usage_type') or ''} {r.get('product') or ''} {r.get('operation') or ''}"
        ut_op_lower = f"{r.get('usage_type') or ''} {r.get('operation') or ''}".lower()
        is_nat_bytes = (
            "natgateway-bytes" in ut_op_lower
            or (
                "natgateway" in combined_nat.lower()
                and any(tok in (r.get("operation") or "").lower() for tok in ("data processed", "gb data", "per gb"))
            )
        )
        if is_nat_bytes:
            is_private = bool(re.search(r"PrivateNat|\bPrivate\b", ut_op_lower, re.IGNORECASE))
            gcp_region = r.get("gcp_region")
            if not gcp_region or gcp_region == "global":
                ut_str = r.get("usage_type") or ""
                m_reg = _UT_PREFIX_RE.match(ut_str)
                if m_reg:
                    gcp_region = _UT_PREFIX_TO_GCP.get(m_reg.group(1).lower(), gcp_region)
            _nat_desc = "Networking Private Nat Data Processing" if is_private else "Networking Cloud Nat Data Processing"
            _nat_sku = resolve_sku("Networking", _nat_desc, gcp_region)
            _nat_entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Networking",
                "gcp_sku_id":         _nat_sku if _nat_sku else None,
                "gcp_sku_name":       _nat_desc,
                "component":          "transfer",
                "strategy":           "map" if _nat_sku else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    f"NAT Gateway data processed -> {_nat_desc}. "
                    "Source: https://cloud.google.com/nat/pricing (verified 2026-12-10)"
                    + _no_rate_suffix(_nat_sku, gcp_region)
                ),
                "mapping_confidence": 0.90 if _nat_sku else 0.60,
            }
            if _nat_sku:
                _nat_entry["gcp_sku_unit"] = _nat_sku.unit
            else:
                _nat_entry["passthrough_reason"] = "no_rate_in_region"
            out.append(_nat_entry)
            continue

        # §C: EKS ExtendedSupport -> GKE Extended Period Kubernetes Clusters (never silent base GKE fee)
        if ("eks" in combined_nat.lower() or "kubernetes" in combined_nat.lower()) and "extended" in combined_nat.lower() and "support" in combined_nat.lower():
            _eks_cts = (_cfg("service_specs") or {}).get("eks", {}).get("charge_types", [])
            _eks_gt = next((c.get("gcp_target", {}) for c in _eks_cts if c.get("id") == "eks_extended_support"), {})
            _gke_svc = _eks_gt.get("service", "Kubernetes Engine")
            _gke_sku_name = _eks_gt.get("sku_name", "Extended Period Kubernetes Clusters")
            _gke_src = _eks_gt.get("source", "https://cloud.google.com/kubernetes-engine/pricing")
            gcp_region = r.get("gcp_region")
            _gke_sku = resolve_sku(_gke_svc, _gke_sku_name, gcp_region)
            if _gke_sku:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        _gke_svc,
                    "gcp_sku_id":         _gke_sku,
                    "gcp_sku_name":       _gke_sku_name,
                    "component":          "hourly",
                    "strategy":           "map",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "gcp_sku_unit":       _gke_sku.unit,
                    "projection_note":    f"EKS ExtendedSupport -> {_gke_sku_name}. Source: {_gke_src}",
                    "mapping_confidence": 0.90,
                })
            else:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        _gke_svc,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "hourly",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    f"EKS ExtendedSupport -> no reachable GKE extended-support SKU in {gcp_region}; passthrough ({_gke_src})",
                    "mapping_confidence": 0.60,
                })
            continue

        # P-15: NAT Gateway — split Public vs Private and model Cloud NAT per-VM
        if re.search(r"NatGateway-Hours|NatGateway", combined_nat, re.IGNORECASE):
            ut_op = f"{r.get('usage_type') or ''} {r.get('operation') or ''}"
            is_private = bool(re.search(r"PrivateNat|\bPrivate\b", ut_op, re.IGNORECASE))
            gcp_region = r.get("gcp_region")
            if not gcp_region or gcp_region == "global":
                ut = r.get("usage_type") or ""
                m = _UT_PREFIX_RE.match(ut)
                if m:
                    gcp_region = _UT_PREFIX_TO_GCP.get(m.group(1).lower(), gcp_region)

            if is_private:
                desc = "Networking Private Nat Gateway Uptime"
                sku_id = resolve_sku("Networking", desc, gcp_region)
                entry = {
                    "aws_li_key": r["aws_li_key"],
                    "gcp_service": "Networking",
                    "gcp_sku_id": sku_id if sku_id else None,
                    "gcp_sku_name": desc,
                    "component": "hourly",
                    "strategy": "map" if sku_id else "passthrough",
                    "unit_multiplier": 1.0,
                    "gcp_region": gcp_region,
                    "projection_note": f"Private NAT gateway hours → {desc}" + _no_rate_suffix(sku_id, gcp_region),
                    "mapping_confidence": 0.90,
                }
                if sku_id:
                    entry["gcp_sku_id"] = sku_id
                    entry["gcp_sku_unit"] = sku_id.unit
                else:
                    entry["passthrough_reason"] = "no_rate_in_region"
                out.append(entry)
                continue
            else:
                desc = "Networking Cloud Nat Gateway Uptime"
                sku_id = resolve_sku("Networking", desc, gcp_region)
                # Prefer the bill-derived concurrent-VM estimate (BILL_CALIBRATED);
                # fall back to the committed nat_vms_per_gateway default (topology
                # not in the CUR). Verified rate (cloud.google.com/nat/pricing,
                # 2026-11-19): $0.0014/VM-hr, capped at 32 VMs → $0.044/hr flat.
                if vms_derived and vms_per_gw:
                    nat_vms = float(vms_per_gw)
                    nat_vms_basis = "bill-derived (Σ compute instance-hours / period / gateways)"
                else:
                    nat_vms = float(_ASSUMPTIONS.get("nat_vms_per_gateway", 32.0))
                    nat_vms_basis = "committed default (topology not in CUR)"
                # GCP Cloud NAT hourly caps at 32 VMs: beyond 32 there is no extra
                # per-hour charge (https://cloud.google.com/nat/pricing). Clamp so
                # the multiplier never scales past the cap. <32 scales down linearly.
                nat_vms_billable = min(max(nat_vms, 0.0), 32.0)
                base_mult = round(0.044 / 0.0014, 8) if (sku_id and getattr(sku_id, 'rate', None) == 0.0014) else 31.42857143
                mult = round((nat_vms_billable / 32.0) * base_mult, 8)
                note_text = (
                    f"Cloud NAT gateway modeled at nat_vms_per_gateway={nat_vms:g} [{nat_vms_basis}] "
                    f"(GCP bills per-VM-hour at ~$0.0014/hr, capped at 32 VMs = $0.044/hr AWS parity)."
                ) + _no_rate_suffix(sku_id, gcp_region)
                entry = {
                    "aws_li_key": r["aws_li_key"],
                    "gcp_service": "Networking",
                    "gcp_sku_id": sku_id if sku_id else None,
                    "gcp_sku_name": desc,
                    "component": "hourly",
                    "strategy": "map" if sku_id else "passthrough",
                    "unit_multiplier": mult,
                    "gcp_region": gcp_region,
                    "projection_note": note_text,
                    "mapping_confidence": 0.85,
                    "is_assumption": True,
                    "assumption": f"Cloud NAT per-VM-hour ($0.0014, 32-VM cap = $0.044/hr); nat_vms_per_gateway={nat_vms:g} [{nat_vms_basis}]",
                }
                if sku_id:
                    entry["gcp_sku_id"] = sku_id
                    entry["gcp_sku_unit"] = sku_id.unit
                else:
                    entry["passthrough_reason"] = "no_rate_in_region"
                out.append(entry)
                continue

        # Gateway Load Balancer (GWLB) — dedicated passthrough branch with NSI disclosure.
        # Must run BEFORE _match() / FLAT_HOURLY_MAP so GWLB rows don't match the
        # generic LoadBalancerUsage rule and mis-map to ALB/NLB/CLB forwarding-rule SKUs.
        gwlb_blob = f"{r.get('product') or ''} {r.get('usage_type') or ''} {r.get('operation') or ''}"
        if re.search(r"GatewayLoadBalancer|GWLB|Gateway LoadBalancer", gwlb_blob, re.IGNORECASE):
            is_gwlb_endpoint = bool(re.search(r"Endpoint|GWLBE", gwlb_blob, re.IGNORECASE))
            if is_gwlb_endpoint:
                gwlb_note = (
                    "Gateway Load Balancer Endpoint (GWLBE) — route to PrivateLink/Private Service Connect (PSC) "
                    "endpoint; passthrough at AWS cost pending PSC endpoint mapping."
                )
            else:
                gwlb_note = (
                    "GCP analogue is Network Security Integration (NSI, GENEVE-based appliance insertion) "
                    "or ILB-as-next-hop; cost = NSI endpoint + internal passthrough NLB + appliance VMs "
                    "(architecture-dependent) — passthrough at AWS cost pending arch input. "
                    "Source: docs.cloud.google.com/network-security-integration/docs/nsi-overview."
                )
            out.append({
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      None,
                "gcp_sku_id":       None,
                "gcp_sku_name":     None,
                # component='gwlb' (not 'hourly') so GWLB passthrough rows are exempt from the
                # egress_strategy_invariant gate — same mechanism NAT ('nat') and CDN ('cdn') use.
                # GWLB has no GCP egress/processing SKU (NSI is architecture-dependent), so passthrough
                # is legitimate here and must not be forced to map/ignore like real egress.
                "component":        "gwlb",
                "strategy":         "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  gwlb_note,
                "mapping_confidence": 0.70,
            })
            continue

        # Direct Connect (DX) port hours (§4.16) — parse port speed and connection type:
        # Dedicated 10G/100G/400G → Cloud Interconnect Dedicated circuit
        # Dedicated 1G → Cloud Interconnect 1Gbps Partner VLAN attachment ($0.2778/hr; no 1G dedicated circuit exists on GCP)
        # Hosted (50M…10G) → Cloud Interconnect <tier> VLAN attachment via Google partner
        # Speed unparsed → Cloud Interconnect 10Gbps Dedicated circuit ($2.328/hr; explicit assumption, conf 0.55, architecture review)
        dx_blob = f"{r.get('product') or ''} {r.get('usage_type') or ''} {r.get('operation') or ''}"
        is_dx_hourly = (
            (r.get("product_code") or "").lower() == "awsdirectconnect"
            or "directconnect" in (r.get("product") or "").lower()
            or "direct connect" in (r.get("product") or "").lower()
            or bool(re.search(r"DirectConnect|Direct Connect|HostedConnection", dx_blob, re.IGNORECASE))
            or bool(re.search(r"\bDX\b", r.get("usage_type") or "", re.IGNORECASE))
        )
        if is_dx_hourly:
            is_hosted = bool(re.search(r"HostedConnection|Hosted", dx_blob, re.IGNORECASE))
            m_mbps = re.search(r"\b(500|400|300|200|100|50)\s*(?:M|Mbps)\b", dx_blob, re.IGNORECASE)
            m_gbps = re.search(r"\b(400|100|50|25|20|10|5|2|1)\s*(?:G|Gbps)\b", dx_blob, re.IGNORECASE)

            gcp_region = r.get("gcp_region") or "us-central1"
            is_assump = False
            assump_text = None
            conf = 0.90

            if m_mbps:
                speed_str = m_mbps.group(1) + "Mbps"
                sku_desc = f"Cloud Interconnect - {speed_str} VLAN attachment via Google partner"
                note = f"Direct Connect Hosted {speed_str} connection → {sku_desc}"
            elif m_gbps:
                speed_num = int(m_gbps.group(1))
                if speed_num == 400:
                    sku_desc = "Cloud Interconnect - 400Gbps Dedicated circuit"
                    note = f"Direct Connect Dedicated 400Gbps port → {sku_desc}"
                elif speed_num == 100:
                    sku_desc = "Cloud Interconnect - 100Gbps Dedicated circuit"
                    note = f"Direct Connect Dedicated 100Gbps port → {sku_desc}"
                elif speed_num == 10:
                    if is_hosted:
                        sku_desc = "Cloud Interconnect - 10Gbps VLAN attachment via Google partner"
                        note = f"Direct Connect Hosted 10Gbps connection → {sku_desc}"
                    else:
                        sku_desc = "Cloud Interconnect - 10Gbps Dedicated circuit"
                        note = f"Direct Connect Dedicated 10Gbps port → {sku_desc}"
                elif speed_num == 1:
                    sku_desc = "Cloud Interconnect - 1Gbps VLAN attachment via Google partner"
                    conf = 0.85
                    if is_hosted:
                        note = f"Direct Connect Hosted 1Gbps connection → {sku_desc} ($0.2778/hr)"
                    else:
                        note = (f"Direct Connect Dedicated 1Gbps port → {sku_desc} ($0.2778/hr; "
                                f"GCP has no 1Gbps Dedicated circuit, Partner Interconnect is the closest parity analogue)")
                elif speed_num in (2, 5, 20, 50):
                    sku_desc = f"Cloud Interconnect - {speed_num}Gbps VLAN attachment via Google partner"
                    note = f"Direct Connect Hosted {speed_num}Gbps connection → {sku_desc}"
                elif speed_num == 25:
                    sku_desc = "Cloud Interconnect - 20Gbps VLAN attachment via Google partner"
                    note = (f"Direct Connect Hosted 25Gbps connection → {sku_desc} "
                            f"(GCP partner tier nearest 25G is 20Gbps $3.61/hr or 50Gbps $9.02/hr; mapped to 20G tier)")
                    conf = 0.80
                else:
                    sku_desc = "Cloud Interconnect - 10Gbps Dedicated circuit"
                    note = f"Direct Connect port → {sku_desc}"
            else:
                sku_desc = "Cloud Interconnect - 10Gbps Dedicated circuit"
                conf = 0.55
                is_assump = True
                assump_text = (
                    "DirectConnect port speed unknown — 10Gbps Dedicated circuit assumed ($2.328/hr); "
                    "architecture review recommended (1G would be ~7.7x over, 100G ~10x under)"
                )
                note = (
                    f"Direct Connect port hours → {sku_desc} [architecture review recommended: "
                    f"AWS DirectConnect line items don't reliably state the actual port bandwidth (1/10/50/100Gbps) in CUR — "
                    f"this assumes the 10Gbps baseline tier; a 1Gbps port would be over-projected ~7.7x, "
                    f"a 100Gbps port under-projected ~10x — verify the real port speed with customer before finalizing]"
                )

            sku_id = resolve_sku(GCP_COMPUTE_ENGINE, sku_desc, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       sku_desc,
                "component":          "hourly",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": conf if sku_id else 0.50,
                "is_assumption":      is_assump,
                "assumption":         assump_text,
            }
            if sku_id:
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        match = _match(r.get("usage_type"), r.get("product"), FLAT_HOURLY_MAP, r.get("operation"))
        if not match:
            out.append({
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      None,
                "gcp_sku_id":       None,
                "gcp_sku_name":     None,
                "component":        "hourly",
                "strategy":         "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  "unrecognized hourly charge — no GCP SKU match",
                "mapping_confidence": 0.30,
            })
            continue

        service, desc_pattern, mult = match

        # (service=None, desc=None) marks a deliberate "no honest SKU exists"
        # entry (see Global Accelerator above) — passthrough rather than guess.
        if service is None and desc_pattern is None:
            out.append({
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      None,
                "gcp_sku_name":     None,
                "component":        "hourly",
                "strategy":         "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  ("No fair per-GB GCP equivalent: Cloud CDN's only CDN-specific "
                                     "charges are Cache Fill (origin-pull, opposite direction) and a "
                                     "subscription-based Media CDN product — cache-served egress "
                                     "actually bills as standard internet egress but guessing a "
                                     "specific tier/SKU risks a confidently wrong number"),
                "mapping_confidence": 0.90,
            })
            continue

        gcp_region = r.get("gcp_region")
        # PDF/flat-CSV bills often land gcp_region='global'. For services whose SKUs
        # are region-specific (Cloud VPN, Transit Gateway), fall back to parsing the
        # region prefix from usage_type (e.g. "APS5-TransitGateway-Hours" → asia-south2).
        if not gcp_region or gcp_region == "global":
            ut = r.get("usage_type") or ""
            m = _UT_PREFIX_RE.match(ut)
            if m:
                gcp_region = _UT_PREFIX_TO_GCP.get(m.group(1).lower(), gcp_region)

        sku_id = resolve_sku(service, desc_pattern, gcp_region)

        # Use the matched description pattern as a human-readable name (strip regex chars)
        sku_name = re.sub(r'[\\^$.*+?()[\]{}|]', '', desc_pattern).strip()

        caveat = next((note for key, note in _FLAT_HOURLY_APPROXIMATE_NOTE.items() if key in sku_name), "")

        # Direct Connect / Transit Gateway: CUR genuinely doesn't carry the
        # signal needed to pick correctly here (true port bandwidth, true
        # traffic topology) — silently assuming one number papers over a real
        # evidence gap. Same precedent as OpenSearch's 70% confidence ceiling
        # (CLAUDE.md §6): cap confidence and say plainly what's unknown,
        # rather than a silent point estimate that reads as more certain than
        # it is. Checked against the row's own text, not the resolved
        # sku_name, since "Cloud VPN Tunnel" also legitimately matches plain
        # VPN rows that have no such uncertainty.
        combined = f"{r.get('usage_type') or ''} {r.get('product') or ''} {r.get('operation') or ''}"
        confidence = 0.90
        review_note = ""
        if re.search(r"TransitGateway|TGW", combined, re.IGNORECASE):
            confidence = 0.75
            review_note = (" [architecture review recommended: Network Connectivity Center (NCC) VPC Spoke "
                            "is assumed ($0.10/hr per VPC spoke vs AWS $0.05/attachment-hr) — VPN-attachment or "
                            "on-prem-heavy topologies may instead fit Cloud VPN or Interconnect; CUR alone doesn't "
                            "indicate on-prem vs intra-region vs cross-region traffic patterns; verify with customer]")

        entry = {
            "aws_li_key":       r["aws_li_key"],
            "gcp_service":      service,
            "gcp_sku_id":       sku_id if sku_id else None,
            "gcp_sku_name":     sku_name,
            "component":        "hourly",
            "strategy":         "map" if sku_id else "passthrough",
            "unit_multiplier":  mult,
            "gcp_region":       gcp_region,
            "projection_note":  f"flat_hourly lookup → {sku_name}{caveat}{review_note}" + _no_rate_suffix(sku_id, gcp_region),
            "mapping_confidence": confidence,
        }
        if sku_id:
            entry["gcp_sku_id"] = sku_id
            entry["gcp_sku_unit"] = sku_id.unit
        else:
            entry["passthrough_reason"] = "no_rate_in_region"
        out.append(entry)
    return out


def map_per_request(rows):
    out = []
    for r in rows:
        product = (r.get("product") or "").lower()
        gcp_region = r.get("gcp_region")
        ut_raw = (r.get("usage_type") or "").lower()

        # CloudTrail / spec-declared per_request with gcp_target (e.g. Cloud Logging ingestion)
        try:
            from spec_dispatch import dispatch as _spec_dispatch
            _sd = _spec_dispatch(r)
        except Exception:
            _sd = None
        if _sd and isinstance(_sd.get("gcp_target"), dict) and _sd["gcp_target"].get("sku_name"):
            _gt = _sd["gcp_target"]
            _svc = _gt.get("service", "Cloud Logging")
            _skn = _gt.get("sku_name")
            _src = _gt.get("source") or _sd.get("source") or ""
            _sku = _strict_resolve_sku(_svc, f"^{re.escape(_skn)}$", gcp_region) or resolve_sku(_svc, _skn, gcp_region)
            _mult = GB_TO_GIB if _gt.get("unit") == "GiBy" else 1.0
            _entry = {
                "aws_li_key": r["aws_li_key"],
                "gcp_service": _svc,
                "gcp_sku_id": _sku if _sku else None,
                "gcp_sku_name": _skn,
                "component": "logging" if "Logging" in _svc else "requests",
                "strategy": "map" if _sku else "passthrough",
                "unit_multiplier": _mult if _sku else 1.0,
                "gcp_region": gcp_region,
                "projection_note": (
                    f"{r.get('product') or _sd.get('service')} -> {_svc} ({_skn}). "
                    + (f"Source: {_src}" if _src else "")
                    + _no_rate_suffix(_sku, gcp_region)
                ).strip(),
                "mapping_confidence": 0.80 if _sku else 0.55,
            }
            if _sku:
                _entry["gcp_sku_unit"] = _sku.unit
            else:
                _entry["passthrough_reason"] = "no_rate_in_region"
            out.append(_entry)
            continue

        # AWS Lambda rows routed into per_request -> map_lambda
        if "lambda" in product or "lambda" in ut_raw or canonical_service(r.get("product"), r.get("product_code")) == "lambda":
            out.extend(map_lambda([r]))
            continue

        # CloudFront Origin Shield — per-request fee for requests passing through the
        # intermediate caching tier between edge PoPs and the origin.
        # CRITICAL DISAMBIGUATION: "Origin Shield" ≠ "AWS Shield" (DDoS protection).
        # "OriginShield" under CloudFront = CDN caching tier → $0 on GCP.
        # "AWS Shield Standard/Advanced" = security product → maps to Cloud Armor (elsewhere).
        # GCP Cloud CDN has no separate Origin Shield tier or charge — Google's
        # network backbone consolidates PoP-to-origin traffic without billing it separately.
        # This line item therefore maps to $0 (strategy='ignore') on GCP.
        # The forwarding savings are already captured in the Cloud CDN bandwidth mapping.
        _os_blob = f"{product} {(r.get('usage_type') or '').lower()} {(r.get('operation') or '').lower()}"
        if "cloudfront" in product and re.search(r"origin.?shield|originshield", _os_blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud CDN",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "requests",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    "CloudFront Origin Shield (CDN caching tier, not AWS Shield DDoS) → "
                    "$0 on GCP: Cloud CDN has no separate Origin Shield charge; "
                    "Google's network backbone consolidates PoP-to-origin traffic without "
                    "billing it separately — 100% savings on this line item"
                ),
                "mapping_confidence": 0.95,
            })
            continue

        # ---- AWS KMS ------------------------------------------------------
        # Two distinct charge types that must NOT share one rate:
        #   * key-months  — AWS $1.00/key/mo. The GCP counterpart for an
        #     ordinary customer-managed key is "Active software symmetric key
        #     versions" at $0.06/mo. Mapping these at AWS cost (the old
        #     service_map mode="review" passthrough) over-projects 16.7x.
        #     GCP's $1.00/mo SKU is the *HSM* tier — only correct for an AWS
        #     custom key store, which is detected below.
        #   * requests    — AWS $0.03/10k = GCP $0.03/10k. Genuine parity, so
        #     the mapping exists to make the row deterministic, not to change
        #     the number.
        # Descriptions are anchored (^...$) because the catalog contains many
        # near-identical names ("HSM symmetric cryptographic operations",
        # "External symmetric cryptographic operations") that an unanchored
        # pattern resolves to at random.
        _kms_row = ("key management" in product or "kms" in product
                    or canonical_service(r.get("product"), r.get("product_code")) == "kms")
        if _kms_row:
            _kms_blob = f"{product} {ut_raw} {(r.get('operation') or '').lower()}"
            _unit = (r.get("unit") or "").lower()
            _is_requests = ("request" in ut_raw or "operation" in _kms_blob
                            or "request" in _unit or "count" in _unit)
            _is_keys = (re.search(r"key[-\s]?month|\bkeys?\b", _kms_blob) is not None
                        or _unit in ("keys", "key-mo", "key-months"))
            if _is_requests or _is_keys:
                if _is_requests:
                    desc, component, note = (
                        "^Cryptographic operations with a software symmetric key$",
                        "requests",
                        "KMS API requests → Cloud KMS software symmetric operations "
                        "($0.03/10k both sides — parity)",
                    )
                elif re.search(r"external[-_ ]?key[-_ ]?store|\bxks\b", _kms_blob):
                    desc, component, note = (
                        "^Active external symmetric key versions$", "keys",
                        "KMS external key store → Cloud KMS external key versions "
                        "($3.00/mo — external key stores cost MORE on GCP, not less)",
                    )
                elif re.search(r"custom[-_ ]?key[-_ ]?store|cloudhsm|\bhsm\b", _kms_blob):
                    desc, component, note = (
                        "^Active HSM symmetric key versions$", "keys",
                        "KMS custom key store (HSM-backed) → Cloud KMS HSM key versions "
                        "($1.00/mo — parity with AWS; NOT the $0.06 software rate)",
                    )
                else:
                    desc, component, note = (
                        "^Active software symmetric key versions$", "keys",
                        "KMS customer-managed key-months → Cloud KMS software symmetric "
                        "key versions ($0.06/mo vs AWS $1.00 — assumes an ordinary "
                        "software-backed CMK; an HSM custom key store would be $1.00)",
                    )
                sku = resolve_sku("Cloud KMS", desc, gcp_region or "global")
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud KMS",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       desc.strip("^$"),
                    "component":          component,
                    "strategy":           "map" if sku else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    note + _no_rate_suffix(sku, gcp_region),
                    "mapping_confidence": 0.90,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)
                continue

        # Route 53 billing dimensions. These MUST be caught before the generic
        # PER_REQUEST_MAP table below, whose "Route.?53" pattern would price a
        # per-month zone/health-check charge against the per-query SKU — the same fabricated
        # number that the ARC rows used to produce. AWS charges $0.50/zone/mo;
        # Cloud DNS "ManagedZone" is $0.20/mo.
        if re.search(r"route.?53|route53", f"{product} {ut_raw}") and not re.search(r"recovery controller", product):
            r53_blob = f"{ut_raw} {(r.get('operation') or '').lower()}"

            # 1. Health checks → MAP to Cloud DNS routing-policy health-check SKUs
            # (External fast 4D2F-E662-295E $2.00/mo; External premium 9284-9C28-65BE $4.00/mo).
            if re.search(r"health.?check|healthcheck", r53_blob):
                is_premium = bool(
                    re.search(r"https|string|content|match|premium", r53_blob)
                    and "fast" not in r53_blob
                )
                if is_premium:
                    desc_pat = "Cloud DNS Routing Policy Internet Premium Health Check"
                    label = "Premium Health Check"
                    rate_str = "$4.00"
                else:
                    desc_pat = "Cloud DNS Routing Policy Internet Fast Health Check"
                    label = "Fast Health Check"
                    rate_str = "$2.00"

                sku = resolve_sku("Networking", desc_pat, gcp_region or "global")
                note = (
                    f"Route 53 health check → Cloud DNS {label} "
                    f"({rate_str}/check/mo vs AWS $0.50-$2.00; cloud.google.com/dns/pricing)"
                )
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Networking",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       desc_pat if sku else None,
                    "component":          "healthcheck",
                    "strategy":           "map" if sku else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region or "global",
                    "projection_note":    note + _no_rate_suffix(sku, gcp_region or "global"),
                    "mapping_confidence": 0.85 if sku else 0.70,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)
                continue

            # 2. Traffic Flow policy records ($50.00/policy-record/mo)
            if re.search(r"traffic.?flow|trafficflow|policy.?record|traffic.?policy", r53_blob):
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        None,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "traffic_flow",
                    "strategy":           "passthrough",
                    # Intentional: GCP has no flat per-policy-record fee. Declare the reason
                    # explicitly so it isn't defaulted to 'unclassified' (a DEFECT reason that
                    # counts against the 5% defect budget) on a Traffic-Flow-heavy bill.
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "Route 53 Traffic Flow policy records ($50.00/policy-record/mo) — "
                        "GCP Cloud DNS has no flat per-policy-record fee (routing policies are "
                        "configured directly on record sets and surcharged on queries at $0.70/M instead); "
                        "passthrough at AWS cost. Source: aws.amazon.com/route53/pricing, cloud.google.com/dns/pricing"
                    ),
                    "mapping_confidence": 0.80,
                }
                out.append(entry)
                continue

            # 3. DNS Firewall
            if re.search(r"dns.?firewall|dnsfirewall|firewall", r53_blob):
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        None,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "security",
                    "strategy":           "passthrough",
                    # Intentional: GCP DNS Armor is per-workload-unit, incompatible with AWS
                    # per-query DNS Firewall — no unit-compatible equivalent to map to.
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "Route 53 DNS Firewall — GCP analogue is DNS Armor (advanced threat detection), "
                        "billed per-workload-unit ($0.01/$0.005/$0.0024/unit) vs AWS per-query/rule-group; "
                        "incompatible billing units, passthrough at AWS cost. Source: cloud.google.com/dns/pricing"
                    ),
                    "mapping_confidence": 0.75,
                }
                out.append(entry)
                continue

            # 4. Resolver endpoints and queries
            if re.search(r"resolver", r53_blob):
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        None,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "resolver",
                    "strategy":           "passthrough",
                    # Intentional: GCP Cloud DNS outbound endpoint is free in Preview (GA 2027-01-25)
                    # and has no per-ENI fee today — no comparable billed SKU to map to.
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "Route 53 Resolver — GCP Cloud DNS outbound endpoint is $182.50/mo ($0.25/hr ≈ AWS 2×$0.125), "
                        "free in Public Preview, charge takes effect at GA 2027-01-25; "
                        "passthrough at AWS cost with architecture review recommended. Source: cloud.google.com/dns/pricing"
                    ),
                    "mapping_confidence": 0.70,
                }
                out.append(entry)
                continue

            # 5. Records >10,000 per zone fee ($0.0015/record/mo)
            if re.search(r"record.*(?:tier|over|10000|10k)|over.*(?:10k|10000)|record.*fee", r53_blob):
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        None,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "records",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "Route 53 records >10,000 per zone fee ($0.0015/record/mo) — Cloud DNS includes all records "
                        "in the managed zone fee with no per-record surcharge ($0 on GCP). Source: cloud.google.com/dns/pricing"
                    ),
                    "mapping_confidence": 0.90,
                }
                out.append(entry)
                continue

            # 6. Hosted zones
            if re.search(r"hosted.?zone|hostedzone", r53_blob):
                sku = resolve_sku("Cloud DNS", "^ManagedZone$", gcp_region or "global")
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud DNS",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       "ManagedZone",
                    "component":          "zones",
                    "strategy":           "map" if sku else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "Route 53 hosted zones → Cloud DNS ManagedZone "
                        "($0.20/zone/mo vs AWS $0.50)" + _no_rate_suffix(sku, gcp_region)
                    ),
                    "mapping_confidence": 0.90,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)
                continue

            # 7. Routing-policy queries (latency/geo/IP)
            if re.search(r"latency|geo|geoproximity|ip.?based|routing.?policy", r53_blob):
                sku = resolve_sku("Cloud DNS", "^DNS Query", gcp_region or "global")
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud DNS",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       "DNS Query (Routing Policy)",
                    "component":          "queries",
                    "strategy":           "map" if sku else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region or "global",
                    "projection_note":    (
                        "Route 53 routing-policy queries (latency/geo/IP) → Cloud DNS DNS Query "
                        "(GCP surcharges routing-policy queries at $0.70/M first 1B, $0.35/M over vs AWS $0.60–0.80/M; "
                        "cloud.google.com/dns/pricing)" + _no_rate_suffix(sku, gcp_region or "global")
                    ),
                    "mapping_confidence": 0.85 if sku else 0.70,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)
                continue

        # ---- AWS Secrets Manager ------------------------------------------
        # AWS Secrets Manager has two primary billing dimensions:
        #   * Secret storage: AWS .40/secret/mo. GCP Secret Manager charges
        #     .06/active secret version/mo (pinned SKU: 7756-ADEF-84F4).
        #   * API access operations: AWS .05/10k API requests. GCP Secret
        #     Manager charges .03/10k secret access operations (pinned SKU: EBA7-264F-2D2C).
        _secrets_row = ("secrets manager" in product or "secretsmanager" in product
                        or canonical_service(r.get("product"), r.get("product_code")) in ("secretsmanager", "secrets_manager"))
        if _secrets_row:
            _sec_blob = f"{product} {ut_raw} {(r.get('operation') or '').lower()}"
            _unit = (r.get("unit") or "").lower()
            _is_requests = ("request" in ut_raw or "operation" in _sec_blob
                            or "api" in _sec_blob or "request" in _unit or "count" in _unit)
            if _is_requests:
                desc = "Secret access operations"
                pinned_sku = "EBA7-264F-2D2C"
                component = "requests"
                note = "Secrets Manager API requests → Secret Manager access operations (.03/10k vs AWS .05/10k — parity)"
            else:
                desc = "Active secret version"
                pinned_sku = "7756-ADEF-84F4"
                component = "secrets"
                note = "Secrets Manager secret-months → Secret Manager active secret version (.06/mo vs AWS .40)"

            sku = resolve_sku("Secret Manager", desc, gcp_region or "global")
            sku_id = sku if sku else pinned_sku
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Secret Manager",
                "gcp_sku_id":         sku_id,
                "gcp_sku_name":       desc,
                "component":          component,
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku, gcp_region),
                "mapping_confidence": 0.90,
            }
            if hasattr(sku, "unit") and sku.unit:
                entry["gcp_sku_unit"] = sku.unit
            elif not _is_requests:
                entry["gcp_sku_unit"] = "mo"
            else:
                entry["gcp_sku_unit"] = "count"
            out.append(entry)
            continue

        # AWS Backup per-resource backup-CREATION fee (e.g. "$0.11 per Namespace
        # for Backup-Creation-EKS-Namespace") — a control-plane/orchestration fee
        # charged per backup job actually run, independent of storage (that part
        # is priced separately by map_block_storage's WarmStorage-ByteHrs
        # handling). Swept the real GCP catalog before deciding this: "Backup for
        # GKE" is the correct target service, but its pricing model is a FLAT
        # $/month management fee PER PROTECTED CLUSTER (e.g. $10.35/mo in
        # asia-south1), completely independent of how many backups are actually
        # created — there is no per-backup-job SKU on the GCP side at all. AWS's
        # per-event count (this row's total_usage, e.g. 2844 namespace-backups)
        # can't be converted into "number of protected clusters" from this CUR
        # row alone, so an honest passthrough with the correct GCP service name
        # is the right call here — not a fabricated per-event rate.
        if "backup" in product and "backup-creation" in (r.get("usage_type") or "").lower():
            resource = (r.get("usage_type") or "").rsplit("-", 1)[-1]
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Backup for GKE",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "requests",
                "strategy":           "passthrough",
                "passthrough_reason": "unit_model_mismatch",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    f"AWS Backup {resource} backup-creation fee (per-backup-event, "
                    f"$/backup) → Backup for GKE bills a flat $/month management fee "
                    f"PER PROTECTED CLUSTER instead (e.g. ~$10.35/mo in asia-south1), "
                    f"independent of how many backups run — fundamentally different "
                    f"billing unit (per-event vs. flat-per-cluster); this row's event "
                    f"count can't be converted to a cluster count without more context, "
                    f"so passthrough at AWS cost is the honest choice here"
                ),
                "mapping_confidence": 0.45,
            })
            continue

        # Fargate vCPU-Hours / GB-Hours → GKE Autopilot pod resources.
        # Fargate is per-task (vCPU + memory billed separately). GKE Autopilot is the
        # closest equivalent: per-pod mCPU-hour + GiBy.h (no cluster management fee).
        # unit_multiplier=1000 converts vCPU → mCPU (GKE Autopilot bills in mCPU).
        ut_lower = (r.get("usage_type") or "").lower()
        # PDF bills embed usage info in product (e.g. "... APS3-Fargate-GB-Hours");
        # CUR bills put it in usage_type. Combine both for detection.
        fargate_blob = product + " " + ut_lower
        if "fargate" in fargate_blob:
            # Fargate ephemeral storage (task storage beyond the 20 GiB free tier)
            # is a STORAGE charge, not pod memory — but its usage_type carries
            # "GB-Hours", which the is_memory heuristic below reads as memory and
            # prices against Autopilot Pod Memory (~$0.0049/GiB-h) — roughly 90×
            # the real ephemeral-storage rate. Route it to Autopilot's dedicated
            # ephemeral-storage SKU instead. Rate verified vs official page
            # (cloud.google.com/kubernetes-engine/pricing, us-central1):
            # Autopilot Pod Ephemeral Storage $0.0000548/GiB-h.
            if "ephemeral" in fargate_blob:
                eph_desc = "Autopilot Pod Ephemeral Storage Requests"
                eph_sku = (_strict_resolve_sku("Kubernetes Engine", eph_desc, gcp_region)
                           or resolve_sku("Kubernetes Engine", eph_desc, gcp_region))
                eph_entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Kubernetes Engine",
                    "gcp_sku_id":         eph_sku if eph_sku else None,
                    "gcp_sku_name":       eph_desc,
                    "component":          "storage",
                    "strategy":           "map" if eph_sku else "passthrough",
                    "unit_multiplier":    GB_TO_GIB,  # AWS GB-Hours → GCP GiBy.h
                    "gcp_region":         gcp_region,
                    "projection_note":    ("Fargate ephemeral storage (GB-Hours beyond the 20 GiB free tier) "
                                           "→ GKE Autopilot Pod Ephemeral Storage ($0.0000548/GiB-h, "
                                           "cloud.google.com/kubernetes-engine/pricing) — NOT pod memory"),
                    "mapping_confidence": 0.85 if eph_sku else 0.50,
                }
                if eph_sku:
                    eph_entry["gcp_sku_unit"] = eph_sku.unit
                else:
                    eph_entry["passthrough_reason"] = "unresolved_sku"
                out.append(eph_entry)
                continue
            is_arm = "arm" in fargate_blob
            is_memory = "gb-hours" in fargate_blob or "memory" in fargate_blob
            component = "memory" if is_memory else "vcpu"

            # GKE Autopilot has FOUR real compute classes, each separately
            # priced (confirmed via find-sku.sh): General Purpose, Balanced,
            # Scale-Out x86, and Scale-Out Arm. The old code hardcoded a
            # single class ("Autopilot Pod mCPU Requests" for x86, "Autopilot
            # Arm Pod CPU" for arm) and never compared against the others —
            # so even after adding the self-managed-Compute-Engine disclosure,
            # ECS rows still weren't getting the "sweep every real GCP option"
            # treatment the rest of this codebase applies. Fixed to sweep all
            # real classes for the row's own architecture and pick whichever
            # is genuinely cheapest per-region.
            #
            # CRITICAL unit-mismatch bug found while building this sweep:
            # "Autopilot Arm Pod CPU" (the OLD hardcoded ARM target) has a
            # DIFFERENT real billing granularity than every other class.
            # Checked the raw catalog SKU JSON directly (pricingExpression.
            # displayQuantity): every "...Pod mCPU Requests"-named class
            # (General Purpose x86, Balanced, Scale-Out x86, Scale-Out Arm)
            # is displayQuantity=1000 (price is per 1000 mCPU = per vCPU,
            # confirmed empirically consistent with this pipeline's existing
            # mult=1000 vCPU→mCPU conversion). "Autopilot Arm Pod CPU" is
            # displayQuantity=1 (its listed rate, $0.03216/h in one region, is
            # ALREADY a flat per-vCPU-hour price) — applying the same
            # mult=1000 to it would have silently produced a ~1000x overprice
            # ($32.16/vCPU-hr — implausible on its face, more than any GPU
            # instance rate) for any real ARM Fargate row in a region where
            # this specific SKU resolves (us-central1, us-east1, europe-west4,
            # us-west1, us-east7, asia-southeast4 all have it). Never caught
            # before now because no job audited today happened to have an ARM
            # Fargate row in one of those specific regions — pure luck, not
            # correctness. Fixed by excluding this one mismatched-unit class
            # from the sweep entirely (Scale-Out Arm remains as the correctly-
            # metered native-ARM option) rather than risk reintroducing this
            # bug via a per-candidate mult that's easy to get wrong again.
            #
            # All memory-side SKUs (checked the same way) are consistently
            # displayQuantity=1 regardless of class or architecture, so
            # mult=1.0 for memory is correct across the board — no equivalent
            # exclusion needed there.
            _AUTOPILOT_CPU_CLASSES = [
                ("General Purpose", "Autopilot Pod mCPU Requests", ("x86",)),
                ("Balanced", "Autopilot Balanced Pod mCPU Requests", ("x86",)),
                ("Scale-Out x86", "Autopilot Scale-Out x86 Pod mCPU Requests", ("x86",)),
                ("Scale-Out Arm", "Autopilot Scale-Out Arm Pod mCPU Requests", ("arm",)),
            ]
            _AUTOPILOT_MEM_CLASSES = [
                ("General Purpose", "Autopilot Pod Memory Requests", ("x86",)),
                ("Balanced", "Autopilot Balanced Pod Memory Requests", ("x86",)),
                ("Scale-Out x86", "Autopilot Scale-Out x86 Pod Memory Requests", ("x86",)),
                # NB: the legacy "Autopilot Arm Pod Memory" SKU ($0.00352/GiB-h in
                # us-central1) was REMOVED from this sweep. It is NOT on the official
                # GKE pricing page (cloud.google.com/kubernetes-engine/pricing),
                # which lists Arm memory only as Scale-Out Arm ($0.003938/GiB-h) —
                # Arm Autopilot workloads run on the Scale-Out (Tau T2A) compute
                # class, there is no separate general-purpose Arm class. Keeping the
                # phantom cheaper SKU made the "pick cheapest" sweep under-project
                # Arm Fargate memory. Mirrors the CPU side, which already uses
                # Scale-Out Arm as the only Arm class (official-page tiebreaker,
                # AGENTS.md). Verified 2026-11-20.
                ("Scale-Out Arm", "Autopilot Scale-Out Arm Pod Memory Requests", ("arm",)),
            ]
            classes = _AUTOPILOT_MEM_CLASSES if is_memory else _AUTOPILOT_CPU_CLASSES
            mult = GB_TO_GIB if is_memory else 1000.0  # AWS GB-Hours → GCP GiBy.h (1 GiB = 1.074 GB)
            want_arch = "arm" if is_arm else "x86"

            best_label, best_desc, best_rate = None, None, None
            for label, desc, archs in classes:
                if want_arch not in archs:
                    continue
                rate = _family_hourly_rate("Kubernetes Engine", desc, gcp_region)
                if rate is None:
                    continue
                if best_rate is None or rate < best_rate:
                    best_label, best_desc, best_rate = label, desc, rate

            if best_desc:
                autopilot_desc = best_desc
                # _strict_resolve_sku, not resolve_sku — best_desc was chosen by
                # a strict exact-region _family_hourly_rate() sweep above; a
                # plain resolve_sku() could still continent-fallback to a
                # different region's SKU/price for this same class.
                autopilot_sku_id = _strict_resolve_sku("Kubernetes Engine", best_desc, gcp_region)
                fallback_note = ""
            elif is_arm:
                # No real ARM class available in this region at all — fall
                # back to the cheapest x86 class instead (same "try native,
                # fall back" pattern used everywhere else for this crossing).
                for label, desc, archs in classes:
                    if "x86" not in archs:
                        continue
                    rate = _family_hourly_rate("Kubernetes Engine", desc, gcp_region)
                    if rate is None:
                        continue
                    if best_rate is None or rate < best_rate:
                        best_label, best_desc, best_rate = label, desc, rate
                autopilot_desc = best_desc
                autopilot_sku_id = _strict_resolve_sku("Kubernetes Engine", best_desc, gcp_region) if best_desc else None
                fallback_note = (f" (no Arm Autopilot class available in {gcp_region} — x86 "
                                 f"{best_label or ''} pricing used instead; real cost may differ)")
            else:
                autopilot_desc = None
                autopilot_sku_id = None
                fallback_note = ""

            # GKE Autopilot's rate is per-mCPU (component="vcpu") or per-GiBy
            # (component="memory"); `mult` (1000 for vcpu, 1 for memory) is
            # the SAME conversion already used to turn AWS's vCPU quantity
            # into Autopilot's mCPU billing unit — applying it here puts
            # Autopilot's rate into $/real-vCPU-hr or $/real-GiB-hr, the same
            # unit Cloud Run and Compute Engine are naturally priced in, so
            # all three can be compared on equal footing below.
            autopilot_rate = None
            if autopilot_sku_id:
                _raw = _family_hourly_rate("Kubernetes Engine", autopilot_desc, gcp_region)
                autopilot_rate = _raw * mult if _raw is not None else None

            # Cloud Run Services (instance-based billing, always-on) — the
            # OTHER real fully-managed, no-node-management GCP target for
            # ECS Fargate (confirmed real gap: this function only ever
            # considered GKE Autopilot, never compared it against Cloud Run,
            # even though both are the same operational tier — Google runs
            # the compute either way, no cluster/node to manage — so per the
            # Performance-Tier Safety Rule this comparison is always safe to
            # auto-pick the cheaper of the two, unlike the Compute Engine
            # comparison below which DOES cross into self-managed and must
            # stay disclosure-only). Cloud Run has no separate ARM SKU
            # tier — same rate applies regardless of the AWS source's
            # architecture. Catalog rate is $/vCPU-second or $/GiB-second
            # (not $/hr like every other candidate here), hence the *3600.
            # cr_desc is the regex pattern for resolve_sku(); cr_display_desc
            # is the clean, real catalog text (no escaping) for the
            # customer-facing gcp_sku_name/note — same convention as
            # cheapest_gpu_in_scope()'s gpu_desc/gpu_display_desc split.
            is_vcpu = component == "vcpu"
            cr_desc = (r"Services CPU \(Instance-based billing\)" if is_vcpu
                       else r"Services Memory \(Instance-based billing\)")
            cr_display_desc = ("Services CPU (Instance-based billing)" if is_vcpu
                                else "Services Memory (Instance-based billing)")
            cr_rate = None
            cr_sku_id = _strict_resolve_sku("Cloud Run", cr_desc, gcp_region)
            if cr_sku_id:
                _cr_raw = _family_hourly_rate("Cloud Run", cr_desc, gcp_region)
                cr_rate = _cr_raw * 3600 if _cr_raw is not None else None

            # Pick the cheaper of whichever managed candidates actually
            # priced in this exact region — never picks Compute Engine here,
            # that stays a disclosed-only option below.
            managed_candidates = []
            if autopilot_rate is not None and autopilot_sku_id:
                managed_candidates.append(
                    ("Kubernetes Engine", autopilot_desc, autopilot_sku_id, autopilot_rate, mult,
                     f"GKE Autopilot ({best_label})"))
            if cr_rate is not None and cr_sku_id:
                managed_candidates.append(
                    ("Cloud Run", cr_display_desc, cr_sku_id, cr_rate, 1.0,
                     "Cloud Run Services (always-on, instance-based billing)"))
            managed_candidates.sort(key=lambda c: c[3])

            if managed_candidates:
                gcp_service, sku_desc, sku_id, chosen_rate, mult, chosen_label = managed_candidates[0]
                platform_note = ""
                if len(managed_candidates) > 1:
                    _, _, _, other_rate, _, other_label = managed_candidates[1]
                    if other_rate > chosen_rate:
                        pct = round((1 - chosen_rate / other_rate) * 100)
                        platform_note = (f" [cost-tier: {chosen_label} chosen over {other_label} — "
                                         f"~{pct}% cheaper here, same operational tier — Google runs the "
                                         "compute either way, no cluster/node to manage on either side]")

                # GKE Autopilot/Cloud Run's managed-platform premium over raw
                # self-managed Compute Engine was never disclosed as a cost
                # tradeoff before — confirmed real, substantial gap via real
                # catalog rates: Autopilot Pod mCPU Requests ($0.0534/vCPU-hr
                # in asia-south1) is itself ~25% pricier than AWS Fargate
                # ($0.04256/vCPU-hr), and raw Compute Engine (N2D AMD,
                # $0.018151/vCPU-hr) is under half of AWS Fargate's own rate.
                # A bare Compute Engine VM or GKE Standard node pool is
                # self-managed — a real operational tradeoff, disclosed here
                # rather than silently switched to, since a customer who
                # chose Fargate may have specifically wanted to avoid
                # managing nodes.
                ce_arch = ("arm",) if is_arm else ("x86",)
                ce_default = "C4A Arm" if is_arm else "N4D"
                vcpu_arg, ram_arg = (1.0, 0.0) if component == "vcpu" else (0.0, 1.0)
                ce_label, ce_core, ce_ram, _, _ = cheapest_in_scope(
                    ce_default, vcpu_arg, ram_arg, gcp_region, archs=ce_arch, tiers=("sustained",),
                    workloads=_arm_workloads() if is_arm else ("general",))
                ce_desc = ce_core if component == "vcpu" else ce_ram
                ce_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ce_desc, gcp_region) if ce_desc else None
                self_managed_note = ""
                if ce_rate is not None and ce_rate < chosen_rate:
                    pct = round((1 - ce_rate / chosen_rate) * 100)
                    self_managed_note = (f" [architecture review recommended: self-managed GKE Standard "
                                         f"node pools ({ce_label}, ~${ce_rate:.5f} vs {chosen_label}'s "
                                         f"~${chosen_rate:.5f} per unit here) would be ~{pct}% cheaper "
                                         "for this component, but shifts node provisioning/scaling/patching "
                                         "onto the customer — not switched automatically since Fargate's "
                                         "own appeal is avoiding that; confirm with customer whether "
                                         "self-managed nodes are acceptable]")
                note = f"Fargate → {chosen_label}; {sku_desc} (unit_multiplier={mult}){fallback_note}{platform_note}{self_managed_note}"
                confidence = 0.78 if not fallback_note else 0.6
            else:
                # Neither Autopilot SKU (Arm or x86) resolved anywhere — not even
                # via resolve_sku's own live-API fallback. Last resort: price it
                # as a raw, self-managed Compute Engine VM instead of giving up.
                # Compute Engine core/RAM rates are the most universally-available
                # SKUs in the entire catalog — they exist in nearly every region,
                # unlike Autopilot's narrower SKU set — so this is a genuinely
                # useful fallback rather than an unpriced passthrough.
                #
                # UNLIKE the ARM->x86 Autopilot swap above, this is NOT a quiet
                # same-tier cost-tier note: Autopilot is a managed product (Google
                # runs node provisioning/scaling); a bare Compute Engine VM is
                # self-managed (the customer would run their own Kubernetes/
                # container layer on it). That's a real operational-model change,
                # not just a cheaper price for the same guarantee — per this
                # project's performance-tier rule (CLAUDE.md §8), a cross-tier
                # substitution like this must always be flagged loudly, never
                # silently swapped in the way a same-tier swap is.
                gce_desc = "C4A Arm Instance Core" if (is_arm and component == "vcpu") else \
                           "C4A Arm Instance Ram" if is_arm else \
                           None
                # _strict_resolve_sku (not resolve_sku) — a plain resolve_sku()
                # call here would go through lookup_sku_in_catalog()'s continent
                # fallback and could silently substitute a different region's
                # C4A Arm SKU/price instead of correctly falling through to the
                # N2D AMD branch below (same bug class as the Delhi->Taiwan
                # case fixed elsewhere in this file).
                fallback_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, gce_desc, gcp_region) if is_arm else None
                if not fallback_sku:
                    # C4A ARM either isn't the source architecture or isn't sold
                    # in this region (confirmed to happen for real — C4A is
                    # unavailable in asia-south2/Delhi in this catalog, same gap
                    # every other ARM mapper in this file already falls back
                    # from). Chain into the same sustained-family comparison
                    # used everywhere else rather than dead-ending here.
                    vcpu_arg, ram_arg = (1.0, 0.0) if component == "vcpu" else (0.0, 1.0)
                    _label, core_desc, ram_desc, _sw, _reason = cheapest_in_scope(
                        "N4D", vcpu_arg, ram_arg, gcp_region, archs=("x86",), tiers=("sustained",))
                    gce_desc = core_desc if component == "vcpu" else ram_desc
                    fallback_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, gce_desc, gcp_region)

                if fallback_sku:
                    gcp_service = GCP_COMPUTE_ENGINE
                    sku_id = fallback_sku
                    sku_desc = gce_desc
                    mult = GB_TO_GIB if is_memory else 1.0  # AWS GB-Hours → GCP GiBy.h; vCPU-hours match 1:1
                    note = (f"⚠ SERVICE MODEL CHANGE: no GKE Autopilot pod pricing (Arm or x86) available "
                            f"in {gcp_region} — falling back to self-managed Compute Engine {gce_desc} as "
                            f"the nearest priced equivalent. This is NOT the same operational model as "
                            f"Fargate/Autopilot (no managed node provisioning/autoscaling) — verify this "
                            f"fits before finalizing.")
                    confidence = 0.45
                else:
                    # Be explicit that this is an UNPRICED passthrough, not a real
                    # GKE Autopilot cost estimate — the previous note here read
                    # "Fargate -> GKE Autopilot pod capacity" regardless of whether
                    # resolve_sku actually found a rate, which misrepresented a raw
                    # AWS-cost carry-forward as if it were a priced GCP estimate.
                    note = (f"Fargate → GKE Autopilot: no Autopilot pod SKU (Arm or x86) found in "
                            f"{gcp_region}, and no Compute Engine fallback rate either — carried "
                            f"through at AWS cost as a placeholder pending a real rate; treat this "
                            f"row's GCP figure as unverified, not a priced estimate")
                    confidence = 0.3

            strategy = "map" if sku_id else "passthrough"
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        gcp_service,
                "gcp_sku_id":         sku_id,
                "gcp_sku_name":       sku_desc if sku_id else None,
                "component":          component,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": confidence,
            })
            continue

        # S3 per-request charges → GCS Class A / Class B Operations.
        # S3 Tier 1 (PUT/COPY/POST/LIST) = $0.005/1,000  ≈ GCS Class A $0.005/1,000 (all storage classes)
        # S3 Tier 2 (GET/HEAD/others):
        #   Standard/IA         → GCS Standard Class B $0.004/10k  (parity)
        #   Glacier Instant (GIR) → GCS Coldline Class B $0.05/10k  (AWS charges a 25× premium vs
        #                           GCS standard reads; Coldline is the correct tier, not Standard)
        #   Glacier Flexible/Deep → GCS Archive  Class B $0.10/10k  (parity with AWS rate)
        # Unit is raw request count on both sides; unit_multiplier=1.0.
        # Lifecycle, replication, and bucket-level charges have no GCS equivalent — passthrough.
        # NB: do NOT use bare "s3" — it false-matches region codes like "APS3"
        # in a product name (same lesson already documented in outlier_gate.py's
        # _STORAGE_OK). Confirmed real: an SQS row ("Amazon Simple Queue Service
        # APS3-Requests-Tier1") was silently misrouted here and priced as GCS
        # Class A Operations instead of Pub/Sub, because "APS3" contains "s3".
        # AWS's real S3 product name always contains "simple storage" anyway,
        # so the bare "s3" check added collision risk with no real coverage gain.
        #
        # Some bills carry `product` as AWS's raw ProductCode ("AmazonS3") rather
        # than the friendly name ("Amazon Simple Storage Service") — confirmed
        # real on a live customer bill, where ingest.py's own product-name
        # extraction can miss it depending on the bill's export shape. Falling
        # back to canonical_service() (Layer 1, aws_normalizer.py's alias table)
        # catches that raw code too, without reintroducing the bare-"s3"
        # collision risk above: canonical_service is exact-alias-keyed, not a
        # substring match, so "Amazon Simple Queue Service APS3-..." still
        # resolves to "sqs", never "s3".
        if "simple storage" in product or canonical_service(product, r.get("product_code")) == "s3":
            ut = (r.get("usage_type") or "").lower()
            op = (r.get("operation") or "").lower()
            blob = ut + " " + op

            reason = None  # passthrough_reason, set per branch when strat == passthrough
            if "storagelens" in blob or "generalpurposebuckets" in blob:
                # Storage Lens and bucket-count fees: $0 on GCP
                strat, sku_desc, note, conf = (
                    "ignore", None,
                    "S3 Storage Lens / bucket fee — no GCS equivalent; $0 on GCP", 0.90
                )
            elif "monitoring" in blob:
                # S3 Intelligent-Tiering per-object monitoring/automation fee. GCS
                # Autoclass (the IT analogue) has NO monitoring charge → $0 on GCP.
                # map_object_storage routes this to 'ignore' too, but IT-monitoring
                # rows are billed per-object (unit=Objects/Count), so spec_dispatch
                # sends them to per_request, not object_storage — this branch is the
                # one that actually fires for them. Without it they fell to the
                # 'else' catch-all and passed through at AWS cost (over-projection).
                strat, sku_desc, note, conf = (
                    "ignore", None,
                    "S3 Intelligent-Tiering monitoring/automation fee — GCS Autoclass has no monitoring charge; $0 on GCP",
                    0.90,
                )
            elif re.search(r"lifecycle|transition|replicat|replication", blob):
                # Lifecycle transitions and replication requests: no unit-compatible GCS SKU
                strat, sku_desc, note, conf = (
                    "passthrough", None,
                    "S3 lifecycle/replication request — no GCS equivalent; passthrough at cost parity", 0.45
                )
                reason = "no_gcp_equivalent"
            elif re.search(r"tier1|tier2|get|head|select|put|copy|post|list", blob):
                # S3 requests (Tier 1 / Tier 2): unit models incompatible ($/1k vs $/10k class ops),
                # causing ~770x underestimation on Tier 2. Passthrough at cost parity per AGENTS.md
                # and WORKORDER_charge_type_misrouting_fix.md (FIX 3).
                strat, sku_desc, note, conf = (
                    "passthrough", None,
                    "S3 per-request charge (Tier 1/2) — unit models incompatible ($/1k vs $/10k class ops); passthrough at cost parity",
                    0.85,
                )
                reason = "unit_model_mismatch"
            else:
                strat, sku_desc, note, conf = (
                    "passthrough", None,
                    "S3 per-request charge — tier unknown; passthrough at cost parity", 0.40
                )
                reason = "unit_model_mismatch"

            sku_id = resolve_sku(GCP_CLOUD_STORAGE, sku_desc, gcp_region) if sku_desc else None
            _final_strat = strat if sku_id or strat != "map" else "passthrough"
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       sku_desc,
                "component":          "requests",
                "strategy":           _final_strat,
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": conf,
            }
            if _final_strat == "passthrough" and reason:
                entry["passthrough_reason"] = reason
            out.append(entry)
            continue
        else:
            # CloudFront per-HTTPS-request charges have no GCP equivalent: Cloud CDN
            # bills only for cache egress (data transfer), not per request. Setting
            # strategy=ignore shows the real $0 GCP cost for this line item.
            #
            # The "cloudfront" signal must come from `product` alone, not the whole
            # blob — confirmed real bug: AWS WAF's own operation text for a
            # CloudFront-scoped WebACL literally reads "...Request Processed in
            # CloudFront" (e.g. "AWS WAF Global-AMR-AntiDDoS-Request", $21.37),
            # which matched this branch's old combined-blob check and got silently
            # ignored as a CloudFront request charge — when it's actually a WAF
            # per-request charge that belongs on the Cloud Armor Requests mapping
            # below, same as its sibling WAF per-request rows (BotControl-Targeted-
            # Request, RequestV2-Tier1) correctly are.
            _cf_req_blob = f"{r.get('usage_type') or ''} {r.get('operation') or ''}".lower()
            if "cloudfront" in (r.get("product") or "").lower() and re.search(
                r"requests?|tier.*https?|https?.*tier|invalidat", _cf_req_blob
            ):
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud CDN",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "requests",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         r.get("gcp_region"),
                    "projection_note":    (
                        "CloudFront per-HTTPS-request charge → $0 on GCP "
                        "(Cloud CDN bills data transfer only, no per-request fee)"
                    ),
                    "mapping_confidence": 0.90,
                })
                continue
            match = _match(r.get("usage_type"), r.get("product"), PER_REQUEST_MAP)
            if match:
                service, sku_name, mult = match
                strategy, confidence = "map", 0.85
                note = f"per_request lookup → {sku_name}"
                if service == GCP_PUBSUB:
                    # SQS/SNS/Kinesis rows reach here with total_usage = a
                    # REQUEST COUNT (AWS bills $/million API calls). The real
                    # Cloud Pub/Sub SKU this now correctly resolves to
                    # ("Message Delivery Basic") bills by DATA VOLUME instead
                    # ($/TiB delivered) — Pub/Sub has no per-request-count SKU
                    # at all. Multiplying a raw request count by a $/TiB rate
                    # with unit_multiplier=1.0 would be a catastrophic
                    # unit-mismatch overprice (a real request count run through
                    # a per-byte rate), not an honest projection — caught while
                    # fixing the service-name/SKU-name bug above, which had
                    # been masking this because resolve_sku always returned
                    # None before (wrong service name), so it silently never
                    # got this far to matter. Keep the correct service label,
                    # but force honest passthrough — same "unit models differ
                    # too much to convert" call already made for Kinesis
                    # shard-hours elsewhere in this file.
                    strategy, confidence = "passthrough", 0.55
                    note = (
                        f"per_request → {GCP_PUBSUB} (correct target service), but its "
                        f"'{sku_name}' SKU bills by data volume ($/TiB delivered) while this "
                        f"row is a request COUNT (AWS bills $/million API calls) — Pub/Sub has "
                        f"no per-request-count SKU; converting would require knowing average "
                        f"message size, which isn't in the CUR. Passthrough at AWS cost, not a "
                        f"guessed byte-volume conversion"
                    )
                elif service in GCP_AI_SERVICES:
                    # Service name is now correct, but the SKU each AWS service
                    # actually needs (Rekognition splits image/video analysis,
                    # Transcribe bills per-minute-of-audio, Polly per-character,
                    # Comprehend has several NLP operation types, Translate
                    # bills per-character) hasn't been individually verified
                    # against the right GCP SKU/unit for each — resolving to
                    # SOME real SKU under the right service is not proof it's
                    # the right SKU or the right unit. Honest passthrough with
                    # the correct service label until each is checked
                    # individually, same caution as the Pub/Sub case above.
                    strategy, confidence = "passthrough", 0.50
                    note = (
                        f"per_request → {service} (correct target service, corrected from a "
                        f"previously-wrong service/SKU name that never resolved at all) — but "
                        f"the specific SKU/unit for this AWS operation type hasn't been "
                        f"individually verified yet; passthrough at AWS cost until confirmed"
                    )
                elif service == "Cloud Armor":
                    # Cloud Armor request pricing ($0.60/M) is component-based; multi-component (web ACL/hr + rule/mo + requests/M).
                    # Mapping to a generic catalog SKU (e.g. Media CDN at 7.5e-07) zeros the cost.
                    # Passthrough at AWS cost parity until a dedicated per-component pricer is built.
                    strategy, sku_name, confidence = "passthrough", None, 0.78
                    note = "[Security] WAF -> Cloud Armor; multi-component (web ACL/hr + rule/mo + requests/M). Pricing model differs; passthrough baseline until per-component pricer built."
                    waf_blob = f"{r.get('product') or ''} {r.get('usage_type') or ''} {r.get('operation') or ''}".lower()
                    if re.search(r"botcontrol.targeted|bot.control.targeted", waf_blob):
                        note += (
                            " [WAF Bot Control Targeted → Cloud Armor request evaluation "
                            "with Adaptive Protection ML bot detection; AWS $10/M vs GCP "
                            "~$0.75/M — GCP ~13x cheaper for infrastructure-layer bot "
                            "blocking. Note: reCAPTCHA Enterprise ($1/1,000) is a separate "
                            "CAPTCHA-challenge product and does NOT apply to this line item "
                            "unless the app explicitly issues challenge tokens to end users]"
                        )
                        confidence = 0.72
                    elif re.search(r"botcontrol|bot control|fraudcontrol|fraud control", waf_blob):
                        note += (" [architecture review recommended: this bill shows AWS WAF Bot "
                                 "Control/Fraud Control usage — the equivalent Cloud Armor bot/fraud "
                                 "protection requires the Enterprise tier, which carries a substantial "
                                 "fixed enrollment cost ($200-3000/mo) not modeled here; verify actual "
                                 "tier requirements with customer before finalizing]")
                        confidence = 0.5
                elif service == "API Gateway":
                    # GCP's own "API Gateway" product is the correct direct match
                    # (not Apigee — rejected, ~5.7x off on pricing model; not
                    # "Cloud Endpoints" — not even a real billed catalog service).
                    # But API Gateway's own catalog entry has no per-call SKU at
                    # all — only network-egress SKUs — meaning GCP genuinely
                    # doesn't charge per request the way AWS does here.
                    note = (
                        "AWS API Gateway per-request charge → GCP API Gateway (the real, direct "
                        "product match — not Apigee, whose flat platform-tier + call-package pricing "
                        "came out ~5.7x off AWS's per-request cost when compared; not \"Cloud "
                        "Endpoints\", which isn't a separately billed GCP service at all). GCP's API "
                        "Gateway itself has no per-call charge in the catalog (only network-egress "
                        "SKUs) — the request layer is free; cost comes from whichever backend "
                        "(Cloud Run/Cloud Functions) it invokes. Passthrough at AWS cost as the "
                        "honest baseline until that backend cost is separately modeled"
                    )
                    confidence = 0.55
            else:
                # No known GCP equivalent — passthrough at cost parity rather than
                # silently mapping to Cloud Run (which would be wrong for most unmatched
                # services like GuardDuty, Security Hub, unrecognized ML services, etc.).
                service, sku_name, mult = None, None, 1.0
                strategy, confidence = "passthrough", 0.40
                note = (f"per_request: no GCP equivalent found for "
                        f"product={r.get('product')!r} — passthrough at cost parity")
        # Resolve the GCP SKU ID so merge_mappings can compute gcp_cost.
        sku_id = None
        if strategy == "map" and service and sku_name:
            sku_meta = resolve_sku(service, sku_name, r.get("gcp_region"))
            sku_id = sku_meta.sku_id if sku_meta else None
            if not sku_id:
                strategy = "passthrough"
        entry = {
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        service,
            "gcp_sku_id":         sku_id,
            "gcp_sku_name":       sku_name,
            "component":          "requests",
            "strategy":           strategy,
            "unit_multiplier":    mult,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    note,
            "mapping_confidence": confidence,
        }
        if strategy == "passthrough":
            if service in (GCP_PUBSUB, "Cloud Armor") or service in GCP_AI_SERVICES:
                entry["passthrough_reason"] = "unit_model_mismatch"
            elif service == "API Gateway" or not service:
                entry["passthrough_reason"] = "no_gcp_equivalent"
            elif sku_name and not sku_id:
                entry["passthrough_reason"] = "no_rate_in_region"
            else:
                entry["passthrough_reason"] = "no_gcp_equivalent"
        out.append(entry)
    return out


def map_block_storage(rows):
    """EBS volumes → Persistent Disk; RDS/managed-db storage → Cloud SQL storage."""
    out = []
    for r in rows:
        product = (r.get("product") or "").lower()
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        vol = (r.get("volume_type") or "").lower().strip()
        gcp_region = r.get("gcp_region")
        blob = f"{ut} {op} {product}"

        # Infer gcp_region from usage_type prefix when ingest left it as 'global'/blank.
        # PDF/flat-CSV bills omit the aws_region column; the usage_type prefix encodes it
        # (e.g. "APS3-EBS:VolumeUsage.gp3" → asia-south1 / Mumbai).
        if not gcp_region or gcp_region == "global":
            m = _UT_PREFIX_RE.match(r.get("usage_type") or "")
            if m:
                gcp_region = _UT_PREFIX_TO_GCP.get(m.group(1).lower(), gcp_region)

        # Safety guard: RDS InstanceUsage and RDS Proxy hour rows end up in block_storage
        # when pricing_unit is blank (managed_db rule requires a unit in ('Hrs','hours',...)).
        # Pricing them as storage (total_usage_hours × $/GiBy.mo) produces 10-20x errors.
        # Detect and passthrough these so they're at least honest rather than wildly wrong.
        is_managed_db_hours = (
            re.search(r"instanceusage|rds:proxy", ut, re.IGNORECASE)
            and any(k in product for k in ("rds", "relational", "aurora"))
        )
        if is_managed_db_hours:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud SQL",
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("RDS instance/proxy hour row in block_storage (blank pricing_unit) — "
                                       "would mis-price as $/GiBy.mo; passthrough at cost parity"),
                "mapping_confidence": 0.65,
            })
            continue

        # MSK (Kafka) broker storage → Managed Service for Apache Kafka Local Storage
        if any(k in product for k in ("kafka", "msk", "managed streaming for apache kafka")) or "kafka" in blob or re.search(r'\bmsk\b', blob):
            sku_id = "KAFKA-LOCAL-STORAGE"
            sku_name = "Managed Service for Apache Kafka: Local Storage"
            is_monthly = any(u in (r.get("unit") or "").lower() for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"]) or (r.get("unit") or "").lower() in ("", "gb")
            mult = GB_TO_GIB if is_monthly else (GB_TO_GIB / 730.0)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Managed Service for Apache Kafka",
                "gcp_sku_id":         sku_id,
                "gcp_sku_name":       sku_name,
                "gcp_sku_unit":       "GiBy.mo",
                "component":          "storage",
                "strategy":           "map",
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region or "global",
                "projection_note":    (f"MSK broker storage → Managed Service for Apache Kafka Local Storage ({sku_id}); "
                                       f"$0.17/GiB-mo (cloud.google.com/managed-service-for-apache-kafka/pricing); "
                                       f"unit_multiplier={mult:.4f}"),
                "mapping_confidence": 0.85,
            })
            continue
        # PDF/summary bills leave the product/volumetype column blank, so fall
        # back to inferring the volume type and snapshot flag from the free text
        # (usage_type + operation + product description).
        if not vol:
            mvol = re.search(r'\b(gp3|gp2|io2|io1|st1|sc1|standard|magnetic)\b', blob)
            if mvol:
                vol = mvol.group(1)
        is_snapshot = (
            ("snapshot" in ut)
            or ("snapshot" in op)
            or ("snapshot" in blob)
            or ("snapshot" in str(r.get("mechanic_rule") or "").lower())
        )
        # gp3/io2 provisioned-IOPS and throughput (MiBps) fees have no separate
        # GCP charge — pd-balanced bundles performance with capacity. Pricing
        # them per-GB against a capacity SKU produced nonsense rows; drop them
        # with an explicit note instead.
        # VolumeP-IOPS usage_type signals a provisioned-IOPS row in the billing API.
        # The IOPS row's pricing_unit may be "GB-Mo" (not "IOPS-Mo") in PDF/flat CSV
        # bills, so we need to detect it from the usage_type pattern.
        # RDS's own native identifiers for this charge are "StorageIOPS" /
        # "Storage IOPS - million I/O requests" — neither contains "provisioned"
        # or "iops-mo", so the original regex (written for EBS's VolumeP-IOPS
        # phrasing) silently missed every RDS-native IOPS row, letting it fall
        # through to a generic storage-capacity mapping that mis-prices it.
        # Small-dollar rows like this never cross outlier_gate.py's hard
        # thresholds (ratio>50x AND >$25, or abs>$10k), so nothing downstream
        # caught it either — this regex is the only real gate for this class
        # of row and it has to match every phrasing AWS actually uses.
        # Aurora's own native identifier for this same per-I/O-request charge is
        # "StorageIOUsage" (distinct from RDS's "StorageIOPS") — confirmed still
        # missing a real customer bill (Aquilai.io, APS5-Aurora:StorageIOUsage,
        # $39.81 AWS row silently priced as $0.18 GB-mo of SSD storage capacity
        # instead of being ignored like every other RDS/Aurora per-IO variant).
        # "provisioned.?iops" is meant to catch genuine IOPS-RATE billing phrases
        # ("provisioned IOPS-month of gp3", "VolumeP-IOPS.piops") — but io1/io2's
        # own AWS product name is literally "Provisioned IOPS SSD", so a plain
        # CAPACITY row ("GB-month of Provisioned IOPS SSD (io1) provisioned
        # storage") false-matched and got misrouted to the IOPS-rate branch,
        # pricing a capacity charge as a passthrough IOPS fee instead of the
        # correct capacity SKU. Confirmed real: an io1 GB-month row in a PDF
        # bill hit this exact false match. "...IOPS SSD" is always the volume
        # type's product name, never how a genuine rate charge is phrased, so
        # excluding that specific sequence disambiguates safely.
        #
        # Same bug class, different volume type: st1's own AWS product name is
        # "Throughput Optimized HDD" — the bare "throughput" check below would
        # equally false-match a plain st1 CAPACITY row ("GB-month of Throughput
        # Optimized HDD (st1) provisioned storage") and misroute it to the
        # IOPS/throughput branch instead of Standard PD capacity. "Throughput
        # Optimized HDD" is always the volume type's product name, never how a
        # genuine throughput-RATE charge is phrased (those say "provisioned
        # throughput" or "MiBps"), so exclude that specific sequence too.
        is_iops_or_throughput = re.search(
            r"iops-mo|provisioned.?iops(?!\s*ssd)|storageiops|storage.?iops|storageiousage|replicatedwriteio|"
            r"serverlessv2ioop|serverlessv2iooptimized|"
            r"mibps|throughput(?!\s*optimized)|volumep.iops|volumep-iops|million i.?o requests",
            blob, re.IGNORECASE)
        if is_iops_or_throughput:
            # canonical_service() fallback catches raw ProductCode forms that
            # don't contain any of the friendly-name fragments below — confirmed
            # real: "AmazonDocDB" (DocumentDB's actual raw code) contains
            # neither "documentdb" nor any other keyword here, same class of
            # gap already fixed for S3/EFS/RDS/VPC elsewhere in this pipeline.
            is_managed_db = (
                any(k in product for k in
                    ("rds", "relational", "aurora", "documentdb", "memorydb", "elasticache"))
                or canonical_service(product, r.get("product_code")) in ("rds", "aurora", "documentdb", "memorydb", "elasticache")
            )
            gp3_like = "gp3" in blob.lower() or "gp2" in blob.lower()
            
            if is_managed_db:
                is_io_iops = "io1" in blob.lower() or "io2" in blob.lower() or ("piops" in blob.lower() and not gp3_like)
                if is_io_iops:
                    strategy = "passthrough"
                    note = "RDS io1/io2 Provisioned IOPS — high-IOPS provisioned tier requiring dedicated IOPS allocation in Cloud SQL Enterprise Plus; passthrough at AWS cost. Source: https://cloud.google.com/sql/pricing"
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_CLOUD_SQL,
                        "gcp_sku_name":     None,
                        "component":        "iops",
                        "strategy":         strategy,
                        "unit_multiplier":  1.0,
                        "gcp_region":       gcp_region,
                        "projection_note":  note,
                        "mapping_confidence": 0.70,
                        "is_assumption":    False,
                        "assumption":       None,
                    })
                    continue

                rds_iops_included = float(_ASSUMPTIONS.get("rds_iops_included_in_storage", 1.0)) >= 0.5
                if rds_iops_included:
                    strategy = "ignore"
                    note = "RDS GP3 Provisioned IOPS/throughput fee — performance scaling is included in Cloud SQL storage tier (rds_iops_included_in_storage=1). Source: https://cloud.google.com/sql/pricing"
                    assumption = "rds_iops_included_in_storage=1"
                else:
                    strategy = "passthrough"
                    note = "RDS Provisioned IOPS/throughput fee — unbundled passthrough at AWS cost (rds_iops_included_in_storage=0)"
                    assumption = "rds_iops_included_in_storage=0"

                out.append({
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      GCP_CLOUD_SQL,
                    "gcp_sku_name":     None,
                    "component":        "storage",
                    "strategy":         strategy,
                    "unit_multiplier":  1.0,
                    "gcp_region":       gcp_region,
                    "projection_note":  note,
                    "mapping_confidence": 0.90 if strategy == "ignore" else 0.70,
                    "is_assumption":    True,
                    "assumption":       assumption,
                })
            else:
                # gp3 provisioned IOPS: map to Hyperdisk Balanced IOPS (same unit: IOPS-month).
                # Rate parity: AWS $0.006/IOPS-mo ≈ GCP $0.005–0.008/IOPS-mo by region.
                # Previously ignored on the assumption pd-balanced bundles IOPS — Hyperdisk
                # Balanced is the gp3 equivalent and *does* charge IOPS separately.
                is_iops = re.search(r"iops", blob, re.IGNORECASE) and not re.search(r"mibps|throughput", blob, re.IGNORECASE)
                # Hyperdisk Balanced has a real, published absolute ceiling regardless
                # of disk capacity (160,000 IOPS / 2,400 MiB/s) — a provisioned value
                # above the ceiling for a SINGLE volume is escalated to Hyperdisk
                # Extreme (already the target used for io1/io2 below) instead of
                # silently under-provisioning a real performance shortfall.
                #
                # This ceiling check must never fire for gp3, though: AWS itself caps
                # gp3 provisioned IOPS at 16,000 per volume (a hard AWS limit, well
                # under Hyperdisk Balanced's 160,000 per-volume ceiling), so a real
                # single gp3 volume can never legitimately need Extreme. `total_usage`
                # here is IOPS-Mo — this pipeline ingests flat/deduplicated Cost
                # Explorer exports, not per-resource CUR, so a >160,000 total is an
                # ACCOUNT-WIDE SUM across many volumes, not one disk's rate. Comparing
                # that aggregate against a per-disk ceiling was a category error —
                # confirmed real (a genuine account total of 227,326 IOPS-Mo escalated
                # a linear, correctly-priceable gp3 aggregate to a passthrough-priced
                # Extreme SKU, ~14x more expensive than the real Hyperdisk Balanced
                # rate for the same total IOPS). Hyperdisk Balanced's rate is linear
                # per IOPS regardless of how many disks the total spans, so gp3 always
                # prices correctly against it. io1/io2 (AWS max 64,000/volume, still
                # under Balanced's ceiling) use a separate existing Extreme path below
                # and are unaffected by this gp3-only exclusion.
                _HYPERDISK_BALANCED_MAX_IOPS = 160000
                _HYPERDISK_BALANCED_MAX_MIBPS = 2400
                provisioned = r.get("total_usage") or 0
                if (not gp3_like) and is_iops and provisioned > _HYPERDISK_BALANCED_MAX_IOPS:
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_COMPUTE_ENGINE,
                        "gcp_sku_name":     "Extreme PD IOPS",
                        "component":        "iops",
                        "strategy":         "passthrough",
                        "passthrough_reason": "no_rate_in_region",
                        "unit_multiplier":  1.0,
                        "gcp_region":       gcp_region,
                        "projection_note":  (f"EBS gp3 provisioned IOPS ({provisioned:.0f}) exceeds Hyperdisk "
                                             f"Balanced's published ceiling ({_HYPERDISK_BALANCED_MAX_IOPS} IOPS) — "
                                             "escalated to Hyperdisk Extreme rather than silently under-provisioning; "
                                             "passthrough at cost parity (no direct Extreme IOPS rate match)"),
                        "mapping_confidence": 0.55,
                    })
                elif gp3_like and is_iops:
                    iops_sku = resolve_sku(GCP_COMPUTE_ENGINE,
                                          "Hyperdisk Balanced IOPS", gcp_region)
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_COMPUTE_ENGINE,
                        "gcp_sku_id":       iops_sku,
                        "gcp_sku_name":     "Hyperdisk Balanced IOPS",
                        "component":        "iops",
                        "strategy":         "map" if iops_sku else "passthrough",
                        "unit_multiplier":  1.0,
                        "gcp_region":       gcp_region,
                        "projection_note":  ("EBS gp3 provisioned IOPS → Hyperdisk Balanced IOPS "
                                             f"($0.006/IOPS-mo parity); region={gcp_region}"),
                        "mapping_confidence": 0.88,
                    })
                elif (not gp3_like) and (not is_iops) and provisioned * 1024.0 > _HYPERDISK_BALANCED_MAX_MIBPS:
                    # NB: `not is_iops` guard is load-bearing — without it an io1/io2
                    # provisioned-IOPS row (provisioned = thousands of IOPS) satisfies
                    # `provisioned*1024 > 2400 MiBps` and gets misrouted here to the
                    # throughput-ceiling escalation (Extreme PD Throughput, ×1024),
                    # instead of falling through to the correct Hyperdisk Extreme IOPS
                    # handler below. This branch is throughput-only.
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_COMPUTE_ENGINE,
                        "gcp_sku_name":     "Extreme PD Throughput",
                        "component":        "throughput",
                        "strategy":         "passthrough",
                        "passthrough_reason": "no_rate_in_region",
                        "unit_multiplier":  GIBPS_TO_MIBPS,
                        "gcp_region":       gcp_region,
                        "projection_note":  (f"EBS provisioned throughput ({provisioned:.0f} MiBps) exceeds "
                                             f"Hyperdisk Balanced's published ceiling ({_HYPERDISK_BALANCED_MAX_MIBPS} MiBps) — "
                                             "escalated to Hyperdisk Extreme rather than silently under-provisioning; "
                                             "passthrough at cost parity (no direct Extreme throughput rate match)"),
                        "mapping_confidence": 0.55,
                    })
                elif gp3_like:
                    # gp3 provisioned throughput → Hyperdisk Balanced Throughput.
                    # AWS CUR stores throughput in GiBps-month (total_usage=1.038 for
                    # 1.038 GiBps-month). GCP bills at $/MiBps-month. The multiplier
                    # must be 1024 (GiBps→MiBps) so that:
                    #   1.038 GiBps × 1024 × $0.049/MiBps = $52.08  (vs AWS $51.02)
                    # unit_multiplier=1.0 would compute 1.038 × $0.049 = $0.05 — wrong.
                    tp_sku = resolve_sku(GCP_COMPUTE_ENGINE,
                                        "Hyperdisk Balanced Throughput", gcp_region)
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_COMPUTE_ENGINE,
                        "gcp_sku_id":       tp_sku,
                        "gcp_sku_name":     "Hyperdisk Balanced Throughput",
                        "component":        "throughput",
                        "strategy":         "map" if tp_sku else "passthrough",
                        "unit_multiplier":  GIBPS_TO_MIBPS,
                        "gcp_region":       gcp_region,
                        "projection_note":  ("EBS gp3 provisioned throughput → Hyperdisk Balanced Throughput "
                                             "(AWS CUR stores GiBps-month; ×1024 converts to MiBps-month for GCP rate)"),
                        "mapping_confidence": 0.92,
                    })
                else:
                    # io1/io2 provisioned IOPS: unlike gp3's Hyperdisk Balanced IOPS
                    # above, this branch used to hardcode passthrough on the claim
                    # "no direct Hyperdisk Extreme rate match" WITHOUT ever calling
                    # resolve_sku() to check. Confirmed false for the IOPS case: a
                    # genuine $5,113.65 io2 IOPS row on a real customer bill sat as
                    # an unpriced passthrough because of this.
                    #
                    # GCP has TWO SKU generations at the SAME (Extreme) performance
                    # tier for IOPS: legacy "Extreme PD IOPS" and current-generation
                    # "Hyperdisk Extreme IOPS" — a live sweep across 36 regions found
                    # Hyperdisk cheaper in every single one, but this is checked
                    # dynamically per region rather than hardcoded, since the
                    # analogous Capacity SKU pair is NOT uniformly one-sided (mixed
                    # 13/7/16 across the same 36 regions) — no static preference is
                    # safe in general, so every region-scoped call re-verifies both.
                    # Throughput genuinely has no Extreme-tier SKU of either name
                    # anywhere in the catalog (checked: zero matches across all
                    # regions), so only attempt resolution for the IOPS case —
                    # throughput keeps an honest passthrough, same as before.
                    if is_iops:
                        iops_desc, iops_sku, iops_rate = _cheapest_same_tier_sku(
                            GCP_COMPUTE_ENGINE,
                            ["Hyperdisk Extreme IOPS", "Extreme PD IOPS"],
                            gcp_region,
                        )
                    else:
                        iops_desc, iops_sku, iops_rate = None, SKUMeta(None), None
                    gcp_sku_name = iops_desc or "Extreme PD IOPS"
                    out.append({
                        "aws_li_key":       r["aws_li_key"],
                        "gcp_service":      GCP_COMPUTE_ENGINE,
                        "gcp_sku_id":       iops_sku,
                        "gcp_sku_name":     gcp_sku_name,
                        "component":        "iops" if is_iops else "storage",
                        "strategy":         "map" if iops_sku else "passthrough",
                        "unit_multiplier":  1.0,
                        "gcp_region":       gcp_region,
                        "projection_note":  (
                            f"EBS io1/io2 provisioned IOPS → {gcp_sku_name} (${iops_rate:.4f}/IOPS-mo, cheapest of "
                            f"Hyperdisk Extreme / legacy Extreme PD in this region); region={gcp_region}"
                            if iops_sku else
                            "EBS io1/io2 provisioned IOPS/throughput fee — maps to PD Extreme; passthrough at cost parity"
                            + ("" if is_iops else " (no Extreme-tier throughput SKU exists in the catalog)")
                        ),
                        "mapping_confidence": 0.80 if iops_sku else 0.60,
                    })
            continue
        # canonical_service() fallback catches raw ProductCode forms with no
        # friendly-name fragment (e.g. "AmazonDocDB") — see comment on the
        # sibling is_managed_db check above.
        is_managed_db = (
            any(k in product for k in
                ("rds", "relational", "aurora", "documentdb", "memorydb", "elasticache"))
            or canonical_service(product, r.get("product_code")) in ("rds", "aurora", "documentdb", "memorydb", "elasticache")
        )

        # Aurora/RDS per-I/O request charges: billed as "N million I/O requests".
        # Cloud SQL includes I/O in the storage price — no separate per-I/O charge.
        # These rows MUST be ignored: total_usage is an I/O count (e.g. 22,477,180
        # IOs), but storage SKU rates are in $/GiBy.mo — multiplying them inflates
        # cost by >1,000,000x (22M IOs × $0.41/GiBy.mo = $9M from a $5 AWS row).
        if is_managed_db and re.search(r"i/o request|million i/o|million io|\bio request", blob, re.IGNORECASE):
            out.append({
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      GCP_CLOUD_SQL,
                "gcp_sku_name":     None,
                "component":        "storage",
                "strategy":         "ignore",
                "unit_multiplier":  1.0,
                "gcp_region":       gcp_region,
                "projection_note":  "Aurora/RDS per-I/O request fee — Cloud SQL storage pricing includes I/O; no separate per-I/O charge on GCP",
                "mapping_confidence": 0.95,
            })
            continue

        _extreme_capacity_override = None
        if is_managed_db:
            service = GCP_CLOUD_SQL
            if "backup" in ut or "backup" in op:
                tier_desc = "Backups"
            elif vol in ("st1", "sc1", "standard", "magnetic"):
                # "HDD storage" never matches any real Cloud SQL SKU name at
                # all (confirmed via find-sku.sh — Cloud SQL storage tiers
                # are literally named "Standard storage"/"Low cost storage",
                # not "SSD"/"HDD") — every non-backup managed-DB storage row
                # was silently falling through resolve_sku()'s exact-pattern
                # match and landing on apply_rates.py's word-overlap fallback
                # instead, the same fragile fallback path that already
                # produced the confirmed Backups mis-price bug (a real
                # storage row priced against an unrelated compute SKU). The
                # fallback happens to score correctly most of the time for
                # storage specifically (shared "storage"/tier words usually
                # beat vCPU/RAM SKUs), but it's unverified and one catalog
                # change away from silently reproducing that bug for the
                # majority of RDS/Aurora storage rows.
                tier_desc = "Low cost storage"
            else:
                # gp2/gp3 SSD → Hyperdisk Balanced Capacity (Cloud SQL Enterprise):
                # newer storage type with guaranteed IOPS+throughput (same model as gp3),
                # and cheaper than legacy Standard storage ($0.161 vs $0.238/GiBy.mo).
                tier_desc = "Enterprise Storage Hyperdisk Balanced Capacity"

            # Engine + Multi-AZ→Regional tier disambiguation (mirrors
            # apply_rates.py::fix_managed_db_storage_rows() — that function only
            # fires when a row was first mis-mapped to a vCPU/RAM SKU; rows that
            # come straight through this primary branch need the same engine/tier
            # logic or resolve_sku() non-deterministically picks whichever Cloud
            # SQL "SSD storage" SKU sorts first for the region (wrong engine
            # and/or a silent HA-tier downgrade, which CLAUDE.md §8 forbids).
            # deployment_option is the real CUR column (mirrors family_mapper.py's
            # map_db_row is_ha check); operation carries the same signal as free
            # text on PDF/flat-CSV bills where deployment_option is blank. Same for
            # database_engine — product is always the generic AWS service name
            # ("Amazon Relational Database Service"), never the engine; the engine
            # only appears in database_engine or the operation free text.
            is_multi_az = ((r.get("deployment_option") or "").strip().lower() == "multi-az"
                           or "multi-az" in ut or "multi-az" in op)
            ha_tier = "Regional" if is_multi_az else "Zonal"
            engine = (r.get("database_engine") or "").strip().lower()
            engine_blob = f"{engine} {op}"
            engine_note = ""
            if tier_desc == "Backups":
                # Real catalog has exactly ONE flat "Cloud SQL: Backups in
                # <region>" SKU (confirmed via find-sku.sh) — no per-engine or
                # per-tier (Zonal/Regional) variant exists at all. Building the
                # desc pattern as "Cloud SQL: Zonal - Backups" (like every
                # other tier_desc here) added a spurious "Zonal -" that never
                # matches any real SKU at the initial resolve_sku() call, so
                # gcp_sku_id stayed NULL and the row fell to the downstream
                # lazy-fill word-overlap resolver (apply_rates.py) — which
                # then picked an unrelated vCPU-hour compute SKU purely
                # because its description ALSO happened to contain "Zonal -",
                # scoring higher than the real (tier-less) Backups SKU on raw
                # word overlap despite missing the actual "backups" concept
                # entirely. Confirmed real: a $26.71 AWS backup-storage row
                # got priced against a $0.0648/h compute rate.
                desc = "Cloud SQL: Backups"
            elif "postgresql" in engine_blob or "aurora" in engine_blob:
                desc = f"Cloud SQL for PostgreSQL: {ha_tier} - {tier_desc}"
            elif "mariadb" in engine_blob:
                desc = f"Cloud SQL for MySQL: {ha_tier} - {tier_desc}"
                engine_note = " [engine substitution: Cloud SQL has no native MariaDB offering; priced as MySQL]"
            elif "mysql" in engine_blob:
                desc = f"Cloud SQL for MySQL: {ha_tier} - {tier_desc}"
            else:
                desc = f"Cloud SQL: {ha_tier} - {tier_desc}"
            note = (f"managed-db storage ({vol or 'default'}) → {desc}"
                    + (" (Multi-AZ→Regional tier)" if is_multi_az else "") + engine_note)
        else:
            service = GCP_COMPUTE_ENGINE
            if is_snapshot:
                # Discriminate EBS snapshot tier: Standard vs Archive.
                # Standard EBS snapshot -> Storage PD Snapshot (~$0.05-0.083/GiB per region).
                # Archive EBS snapshot -> Regional Archive Snapshot Data Storage (~$0.019-0.0234/GiB).
                # Verified against official GCP pricing: https://cloud.google.com/compute/disks-image-pricing#persistentdisk_snapshots
                # AWS pricing: https://aws.amazon.com/ebs/pricing/
                rule = str(r.get("mechanic_rule") or "").lower()
                is_archive_snapshot = (
                    "archive" in ut.lower()
                    or "archive" in op.lower()
                    or "archive" in blob.lower()
                    or "ebs_snapshot_archive" in rule
                )
                if is_archive_snapshot:
                    desc = "Regional Archive Snapshot Data Storage"
                else:
                    desc = "Storage PD Snapshot"
            elif vol in ("io1", "io2") and "block express" not in blob:
                # io1 and standard io2 (non-"Block Express") cap at 64,000
                # IOPS / 1,000 MB/s per volume — both well under Hyperdisk
                # Balanced's published per-volume ceiling (160,000 IOPS /
                # 2,400 MiB/s, the same constant this function's IOPS-fee
                # branch already uses to decide when Balanced can't keep up).
                # The old EBS_VOLUME_MAP hardcoded io1/io2 capacity straight
                # to Extreme PD Capacity ($0.125/GiBy.mo) unconditionally,
                # even though the overwhelming majority of real io1/io2
                # volumes fit safely under Balanced's ceiling and Balanced PD
                # Capacity ($0.10/GiBy.mo) is genuinely cheaper at the same
                # guarantee. Only io2 "Block Express" (AWS's own distinct
                # billing term, up to 256,000 IOPS / 4,000 MB/s) can actually
                # exceed the Balanced ceiling — keep that one case on Extreme.
                # Target is Hyperdisk Balanced Capacity, not classic Balanced
                # PD — a same-region io1/io2 volume under this ceiling can
                # still carry a provisioned-IOPS fee row (priced against
                # Extreme PD IOPS elsewhere in this function); classic
                # Balanced PD has no IOPS SKU of its own, so staying within
                # the Hyperdisk product family keeps capacity+performance on
                # one real, purchasable disk type.
                desc = GCP_HYPERDISK_BALANCED
            else:
                desc = EBS_VOLUME_MAP.get(vol, EBS_DEFAULT_DESC)
                # io2 Block Express (the only io1/io2 case that reaches this
                # EBS_VOLUME_MAP fallback — the standard-tier case above routes
                # to Hyperdisk Balanced instead): GCP publishes the same
                # Extreme performance guarantee under two SKU generations,
                # legacy "Extreme PD Capacity" and current "Hyperdisk Extreme
                # Capacity". Unlike Extreme IOPS (Hyperdisk cheaper in every
                # one of 36 regions swept), a live sweep of Capacity across
                # the same 36 regions found this pair genuinely mixed (13
                # regions Hyperdisk-cheaper, 7 legacy-cheaper, 16 tied) — no
                # static preference is safe, so re-check both per region.
                if vol in ("io1", "io2") and desc == EBS_VOLUME_MAP.get(vol):
                    cap_desc, cap_sku, cap_rate = _cheapest_same_tier_sku(
                        service, ["Hyperdisk Extreme Capacity", "Extreme PD Capacity"], gcp_region)
                    if cap_desc:
                        _extreme_capacity_override = (cap_desc, cap_sku, cap_rate)
            note = f"EBS {vol or 'volume'}{' snapshot' if is_snapshot else ''} → {desc}"
            if vol in ("io1", "io2") and desc == GCP_HYPERDISK_BALANCED:
                note += (" (io1/io2 standard tier caps at 64,000 IOPS/1,000 MB/s, within "
                         "Hyperdisk Balanced's per-volume ceiling — cheaper than Extreme "
                         "at the same performance guarantee)")
            if desc == GCP_HYPERDISK_BALANCED:
                note += (" [Hyperdisk disks require specific compatible machine "
                         "series/zones in GCP, unlike classic Persistent Disk's broader "
                         "attachment support — verify VM type compatibility with customer]")

        if _extreme_capacity_override:
            desc, sku_id, cap_rate = _extreme_capacity_override
            note = (f"EBS {vol or 'volume'} (Block Express) → {desc} "
                     f"(${cap_rate:.4f}/GiBy-mo, cheapest of Hyperdisk Extreme / legacy Extreme PD "
                     f"Capacity in this region)")
        else:
            sku_id = resolve_sku(service, desc, gcp_region, prefer_single_region=is_snapshot)
        entry = {
            "aws_li_key":       r["aws_li_key"],
            "gcp_service":      service,
            "gcp_sku_name":     desc,
            "component":        "storage",
            "strategy":         "map",
            "unit_multiplier":  GB_TO_GIB,
            "gcp_region":       gcp_region,
            "projection_note":  note,
            "mapping_confidence": 0.90,
        }
        if sku_id:
            entry["gcp_sku_id"] = sku_id
            entry["gcp_sku_unit"] = sku_id.unit
        else:
            entry["passthrough_reason"] = "no_rate_in_region"
        out.append(entry)
    return out


_CF_BW_RE = re.compile(r'^([A-Z]{2,3})-DataTransfer-Out-Bytes$', re.IGNORECASE)
# CloudFront destination prefix → CDN bucket key in CDN_EGRESS_TIERS.
# Covers all documented CloudFront destination codes; unknown codes fall back to "apac".
_CF_DEST_TO_BUCKET = {
    "US": "americas", "EU": "emea",  "IN": "apac",  "AP": "apac",
    "AU": "apac_au",  "SA": "americas", "ME": "emea", "AF": "emea",
    "CN": "china",
}


def _dx_local_dt_sku_name(gcp_region: str | None) -> str:
    """Return the Cloud Interconnect Local Data Transfer SKU description for region (§4.16)."""
    reg = (gcp_region or "us-central1").lower()
    if reg.startswith("europe-") or reg.startswith("eu-"):
        geo = "Europe"
    elif reg.startswith("northamerica-northeast") or "canada" in reg:
        geo = "Canada"
    elif reg.startswith("asia-south") or "india" in reg:
        geo = "India"
    elif "indonesia" in reg or reg == "asia-southeast2":
        geo = "Indonesia"
    elif reg.startswith("australia-"):
        geo = "Australia"
    elif reg.startswith("southamerica-"):
        geo = "SouthAmerica"
    elif reg.startswith("me-"):
        geo = "MiddleEast"
    elif reg.startswith("africa-"):
        geo = "Africa"
    elif reg.startswith("asia-"):
        geo = "Asia"
    else:
        geo = "UnitedStates"
    return f"Cloud Interconnect - Local Data Transfer in {geo}"


def map_data_transfer(rows):
    """Classify transfer direction deterministically and pin the canonical egress
    SKU + rate (no fuzzy catalog matching — see egress_rates.py). Ingress → ignore."""
    # Pre-pass: sum CloudFront bandwidth GB per destination bucket and internet egress
    # bandwidth GB per destination continent so tier selection uses total monthly volume.
    _cf_bucket_totals = {}
    _internet_bucket_totals = {}
    for _r in rows:
        _p = (_r.get("product") or "").lower()
        if "cloudfront" in _p:
            _m = _CF_BW_RE.match(_r.get("usage_type") or "")
            if _m:
                _bucket = _CF_DEST_TO_BUCKET.get(_m.group(1).upper(), "apac")
                _cf_bucket_totals[_bucket] = (
                    _cf_bucket_totals.get(_bucket, 0.0) + float(_r.get("total_usage") or 0.0)
                )
        elif "natgateway" not in _p:
            _strat, _dir, _ = transfer_direction(_r)
            if _strat == "map" and _dir == "internet":
                _b = dest_bucket_for_internet(_r)
                _internet_bucket_totals[_b] = (
                    _internet_bucket_totals.get(_b, 0.0) + float(_r.get("total_usage") or 0.0)
                )

    out = []
    for r in rows:
        ut = f"{r.get('usage_type') or ''} {r.get('operation') or ''}".lower()
        product_lower = (r.get("product") or "").lower()

        # CUR bills have "NatGateway-Bytes" / "NatGateway-Hours" in usage_type.
        # Flat-CSV/PDF bills have blank usage_type; the GB/hours signal lives in
        # the operation field. Route bytes → Cloud NAT Data Processing and hours
        # → Private Nat Gateway Uptime, matching the FLAT_HOURLY_MAP entry.
        op_lower = (r.get("operation") or "").lower()
        _nat_bytes = (
            "natgateway-bytes" in ut
            or ("natgateway" in product_lower
                and ("per gb" in op_lower or "data processed" in op_lower
                     or "gb data" in op_lower))
        )
        _nat_hours = (
            "natgateway" in product_lower
            and not _nat_bytes
            and "hour" in op_lower
        )

        if "natgateway" in product_lower and not _nat_bytes and not _nat_hours:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud NAT",
                "gcp_sku_name":       None,
                "component":          "nat",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         r.get("gcp_region"),
                "projection_note":    ("NAT Gateway (PDF bill — usage_type blank, operation "
                                       "gives no GB/hours signal; cannot distinguish "
                                       "gateway-hours from data-processed); passthrough"),
                "mapping_confidence": 0.60,
            })
            continue

        if _nat_hours:
            # Flat-CSV/PDF NatGateway hourly fee → Private Nat Gateway Uptime ($0.045/hr)
            service = "Networking"
            desc_pattern = "Private Nat Gateway Uptime"
            sku_id = resolve_sku(service, desc_pattern, r.get("gcp_region"))
            entry = {
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      "Cloud NAT",
                "gcp_sku_name":     "Private Nat Gateway Uptime",
                "component":        "nat",
                "strategy":         "map",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  "NAT Gateway hourly fee → Private NAT Gateway Uptime",
                "mapping_confidence": 0.90,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        if _nat_bytes:
            # GCP service is "Networking" in billing catalog (not "Cloud NAT").
            service = "Networking"
            desc_pattern = "Cloud Nat Data Processing"
            sku_id = resolve_sku(service, desc_pattern, r.get("gcp_region"))
            entry = {
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      "Cloud NAT",
                "gcp_sku_name":     "Cloud Nat Data Processing",
                "component":        "transfer",
                "strategy":         "map",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  "NAT Gateway processed bytes → Cloud NAT Data Processing",
                "mapping_confidence": 0.90,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue
            
        if "transitgateway-bytes" in ut or "tgw-bytes" in ut:
            # Transit Gateway data processed → Network Connectivity Center (NCC) Advanced Data Networking
            # ($0.02/GiB, exact parity with AWS TGW $0.02/GB; cloud.google.com/network-connectivity/pricing).
            # SKU: 418E-2917-ADB1 ("Networking Data Transfer for advanced data networking").
            service = "Networking"
            desc_pattern = "Data Transfer for advanced data networking"
            sku_id = resolve_sku(service, desc_pattern, r.get("gcp_region"))
            entry = {
                "aws_li_key":       r["aws_li_key"],
                "gcp_service":      "Networking",
                "gcp_sku_name":     desc_pattern,
                "component":        "transfer",
                "strategy":         "map" if sku_id else "passthrough",
                "unit_multiplier":  1.0,
                "gcp_region":       r.get("gcp_region"),
                "projection_note":  (
                    "Transit Gateway data processing → NCC Advanced Data Networking ($0.02/GiB, AWS parity; "
                    "cloud.google.com/network-connectivity/pricing)" + _no_rate_suffix(sku_id, r.get("gcp_region"))
                ),
                "mapping_confidence": 0.85 if sku_id else 0.70,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        # Direct Connect Data Transfer (§4.16):
        # Ingress is free ($0.00) on both AWS and GCP.
        # Egress (Data Transfer Out) maps to Cloud Interconnect Local Data Transfer in <Geo>
        # ($0.02/GiB in US/EU; cloud.google.com/interconnect).
        is_dx_transfer = (
            "directconnect" in product_lower
            or "direct connect" in product_lower
            or (r.get("product_code") or "").lower() == "awsdirectconnect"
            or bool(re.search(r"DirectConnect|Direct-Connect", ut, re.IGNORECASE))
        )
        if is_dx_transfer:
            is_in = bool(re.search(r"in-bytes|dataxfer-in|datatransfer-in|\bin\b", ut, re.IGNORECASE))
            if is_in:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_COMPUTE_ENGINE,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "transfer",
                    "strategy":           "ignore",
                    "unit_multiplier":    1.0,
                    "gcp_region":         r.get("gcp_region"),
                    "projection_note":    "Direct Connect Data Transfer In is free on GCP ($0.00; cloud.google.com/interconnect)",
                    "mapping_confidence": 0.95,
                })
                continue
            else:
                gcp_region = r.get("gcp_region") or "us-central1"
                desc = _dx_local_dt_sku_name(gcp_region)
                sku_id = resolve_sku(GCP_COMPUTE_ENGINE, desc, gcp_region)
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_COMPUTE_ENGINE,
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       desc,
                    "component":          "transfer",
                    "strategy":           "map" if sku_id else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        f"Direct Connect Data Transfer Out → {desc} ($0.02/GiB in US; cloud.google.com/interconnect)"
                        + _no_rate_suffix(sku_id, gcp_region)
                    ),
                    "mapping_confidence": 0.90 if sku_id else 0.70,
                }
                if sku_id:
                    entry["gcp_sku_unit"] = sku_id.unit
                else:
                    entry["passthrough_reason"] = "no_rate_in_region"
                out.append(entry)
                continue

        # "lcu"/"loadbalancer-bytes" catches CUR-format usage_type tokens; PDF bills
        # spell this out in `operation` as "...capacity unit-hour (or partial hour)"
        # with no "lcu" substring anywhere. GWLB / GLCU / GWLBE tokens are also handled here.
        #
        # LCU-hours CAN be mapped to GCP data-processing rates using the AWS
        # approximation: 1 LCU-hr ≈ 1 GB processed when throughput (bytes) is the
        # dominant LCU dimension — true for most HTTP web workloads. The bytes-to-LCU
        # ratio holds because AWS defines 1 LCU as the MAX of {1 GB/min, 25 new-conn/s,
        # 3000 active-conn, 1000 rule-evals}, and bandwidth dominates for typical HTTP
        # traffic. unit_multiplier = 1/1.074 converts GB → GiB (GCP bills in GiB).
        # AWS: $0.008/LCU-hr ≈ $0.008/GB. GCP: $0.008/GiB ≈ $0.00745/GB — GCP ~7%
        # cheaper, same GiB/GB relationship as CloudWatch log ingestion.
        # Flag: connection-heavy workloads (WebSockets, long-lived TCP) may have
        # actual GB < LCU-hrs, making this an over-estimate of GCP cost.
        if "lcu" in ut or "loadbalancer-bytes" in ut or "capacity unit-hour" in ut or "gatewayloadbalancer" in ut or "gwlb" in ut or "glcu" in ut:
            lcu_blob = f"{ut} {product_lower} {op_lower}"
            is_gwlb_lcu = bool(re.search(r"gwlb|glcu|gatewayloadbalancer|gateway.{0,20}load.?balanc", lcu_blob))
            if is_gwlb_lcu:
                is_endpoint = bool(re.search(r"endpoint|gwlbe", lcu_blob))
                if is_endpoint:
                    note = (
                        "GWLB Endpoint (GWLBE) data processing — route to PrivateLink/Private Service Connect (PSC) "
                        "endpoint; passthrough at AWS cost pending PSC endpoint mapping."
                    )
                else:
                    note = (
                        "GWLB GLCU-Hours — GCP analogue is Network Security Integration (NSI) "
                        "data processing / ILB passthrough; cost is architecture-dependent — "
                        "passthrough at AWS cost pending arch input. "
                        "Source: docs.cloud.google.com/network-security-integration/docs/nsi-overview."
                    )
                entry = {
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      None,
                    "gcp_sku_id":       None,
                    "gcp_sku_name":     None,
                    # component='gwlb' (NOT 'transfer'): GWLB GLCU / GWLB-Bytes / GWLBE-Bytes are
                    # appliance-LB processing charges with no GCP egress SKU (NSI is architecture-
                    # dependent), so passthrough is legitimate. 'transfer' would trip the
                    # egress_strategy_invariant gate (data-transfer rows must be map/ignore) and fail
                    # every bill carrying these rows. 'gwlb' is exempt from that gate, like 'nat'/'cdn'.
                    "component":        "gwlb",
                    "strategy":         "passthrough",
                    "passthrough_reason": "service_policy_review",
                    "unit_multiplier":  1.0,
                    "gcp_region":       r.get("gcp_region"),
                    "projection_note":  note,
                    "mapping_confidence": 0.70,
                }
                out.append(entry)
                continue

            is_alb_lcu = bool(re.search(r"\balb\b|application.{0,20}load.?balanc|load.?balanc.{0,20}application|loadbalancerusage.*application", lcu_blob))
            is_nlb_lcu = bool(re.search(r"\bnlb\b|network.{0,20}load.?balanc|load.?balanc.{0,20}network|loadbalancerusage.*network", lcu_blob))

            if is_alb_lcu:
                # Real catalog description requires "Inbound" — confirmed via
                # direct catalog scan: "Regional External Application Load
                # Balancer Data Processing" (no direction word) matches no real
                # SKU at all, forcing every ALB LCU row to passthrough despite
                # a real, priced SKU existing. AWS's LCU-hour is a single
                # blended metric with no inbound/outbound split; GCP prices
                # each direction separately (and outbound is typically cheaper),
                # so "Inbound" is the conservative (upper-bound) choice — same
                # spirit as the LCU≈GB approximation already documented above.
                lcu_sku_desc = r"Regional External Application Load Balancer Inbound Data Processing"
                lcu_lb_label = "ALB"
            elif is_nlb_lcu:
                # Matches both Regional and Global External Passthrough NLB Inbound Data Processing
                # (e.g. Regional in us-central1/Iowa, Global in us-east4/London).
                lcu_sku_desc = r"External Passthrough Network Load Balancer Inbound Data Processing"
                lcu_lb_label = "NLB"
            else:
                lcu_sku_desc = None
                lcu_lb_label = None

            if lcu_sku_desc:
                _lcu_sku_id = resolve_sku("Networking", lcu_sku_desc, r.get("gcp_region"))
                _lcu_sku_name = re.sub(r'[\\^$.*+?()[\]{}|]', '', lcu_sku_desc).strip()
                _lcu_strategy = "map" if _lcu_sku_id else "passthrough"
                # unit_multiplier = 1/1.074: treat 1 LCU-hr as 1 GB (bytes-dominant
                # approximation), then convert GB → GiB for GCP's $/GiBy rate.
                if is_nlb_lcu:
                    note = (
                        f"NLB LCU-Hrs (NLCU) → {_lcu_sku_name} "
                        f"[estimate: 1 NLCU-hr ≈ 1 GB processed; AWS NLCU $0.006/hr < GCP $0.008/GiB, "
                        f"so this data-processing leg slightly over-projects NLB; "
                        f"÷1.074 converts GB→GiB for GCP $/GiBy rate; cloud.google.com/vpc/network-pricing]"
                    )
                else:
                    note = (
                        f"{lcu_lb_label} LCU-Hrs → {_lcu_sku_name} "
                        f"[estimate: 1 LCU-hr ≈ 1 GB when bandwidth dominates (typical HTTP); "
                        f"÷1.074 converts GB→GiB for GCP $/GiBy rate; AWS $0.008/LCU-hr ≈ GCP "
                        f"$0.008/GiBy — near cost parity, GCP ~7% cheaper; "
                        f"over-estimates GCP cost if workload is connection-heavy (WebSockets, long-lived TCP)]"
                    )
                entry = {
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      "Networking",
                    "gcp_sku_name":     _lcu_sku_name,
                    "component":        "transfer",
                    "strategy":         _lcu_strategy,
                    "unit_multiplier":  GB_TO_GIB if _lcu_sku_id else 1.0,
                    "gcp_region":       r.get("gcp_region"),
                    "projection_note":  note + _no_rate_suffix(_lcu_sku_id, r.get("gcp_region")),
                    "mapping_confidence": 0.65,
                }
                if _lcu_sku_id:
                    entry["gcp_sku_id"] = _lcu_sku_id
                    entry["gcp_sku_unit"] = _lcu_sku_id.unit
            else:
                # Can't identify ALB vs NLB — passthrough rather than guess wrong SKU.
                entry = {
                    "aws_li_key":       r["aws_li_key"],
                    "gcp_service":      "Networking",
                    "gcp_sku_id":       None,
                    "gcp_sku_name":     None,
                    "component":        "transfer",
                    "strategy":         "passthrough",
                    "passthrough_reason": "service_policy_review",
                    "unit_multiplier":  1.0,
                    "gcp_region":       r.get("gcp_region"),
                    "projection_note":  (
                        "Load Balancer Capacity Units (LCU-Hrs) — could not identify ALB vs NLB "
                        "from available fields; passthrough at AWS cost pending identification"
                    ),
                    "mapping_confidence": 0.45,
                }
            out.append(entry)
            continue

        # CloudFront bandwidth → Cloud CDN Cache Egress.
        # usage_type format: <DEST>-DataTransfer-Out-Bytes (e.g. IN-DataTransfer-Out-Bytes)
        # Tier is selected dynamically from total monthly GB per destination bucket
        # (summed in the pre-pass above) so multiple AWS tier-band rows for the same
        # destination all land in the correct single GCP tier — not hardcoded to any band.
        _cf_m = _CF_BW_RE.match(r.get("usage_type") or "")
        if "cloudfront" in product_lower and _cf_m:
            _bucket = _CF_DEST_TO_BUCKET.get(_cf_m.group(1).upper(), "apac")
            _total_gb = _cf_bucket_totals.get(_bucket, float(r.get("total_usage") or 0))
            _sku_id, _sku_name, _rate = cdn_egress_rate(_bucket, _total_gb)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud CDN",
                "gcp_sku_id":         _sku_id,
                "gcp_sku_name":       _sku_name,
                "component":          "transfer",
                "strategy":           "map",
                "unit_multiplier":    1.0,
                "gcp_region":         r.get("gcp_region"),
                "projection_note":    (
                    f"CloudFront cache egress → {_sku_name} "
                    f"(total monthly {_bucket} volume: {_total_gb:,.0f} GB → "
                    f"${_rate:.4f}/GB tier; verify current GCP CDN rates at "
                    f"cloud.google.com/cdn/pricing — Media CDN excluded: "
                    f"requires Google account-team approval)"
                ),
                "mapping_confidence": 0.80,
            })
            continue

        strategy, direction, note = transfer_direction(r)
        entry = {
            "aws_li_key":       r["aws_li_key"],
            "gcp_service":      GCP_COMPUTE_ENGINE,
            "component":        "transfer",
            "strategy":         strategy,
            "unit_multiplier":  1.0,
            "gcp_region":       r.get("gcp_region"),
            "projection_note":  f"data_transfer: {note}",
            "mapping_confidence": 0.85,
        }
        if strategy == "map" and direction is not None:
            if direction == "interzone":
                sku_id, sku_name, _rate = interzone_sku_for_region(r.get("gcp_region"))
                note = f"inter-zone egress ($0.01/GiB; paid SKU DE9E-AFBC-A15A; cloud.google.com/vpc/network-pricing)"
            elif direction == "internet":
                _b = dest_bucket_for_internet(r)
                _tot_gb = _internet_bucket_totals.get(_b, float(r.get("total_usage") or 0.0))
                sku_id, sku_name, _rate = internet_egress_rate(_b, _tot_gb)
                note = f"internet egress → {sku_name} (dest: {_b}, monthly volume: {_tot_gb:,.1f} GB @ ${_rate:.4f}/GiB; cloud.google.com/vpc/network-pricing)"
            elif direction == "interregion":
                from_reg = r.get("from_region")
                to_reg = r.get("to_region")
                if not (from_reg and to_reg):
                    _pm = UT_PAIR_RE.search(r.get("usage_type") or "")
                    if _pm:
                        from_reg = from_reg or UT_PREFIX_TO_GCP.get(_pm.group(1).lower())
                        to_reg = to_reg or UT_PREFIX_TO_GCP.get(_pm.group(2).lower())
                from_reg = from_reg or r.get("gcp_region") or "us-central1"
                to_reg = to_reg or "europe-west1"
                sku_id, sku_name, _rate = interregion_rate(from_reg, to_reg)
                from_c = region_to_continent(from_reg)
                to_c = region_to_continent(to_reg)
                note = f"inter-region egress ({from_reg} [{from_c}] → {to_reg} [{to_c}]) → {sku_name} (${_rate:.4f}/GiB; cloud.google.com/vpc/network-pricing)"
            elif direction in EGRESS_SKUS:
                sku_id, sku_name, _rate = EGRESS_SKUS[direction]
            else:
                sku_id = sku_name = None

            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = None
                entry["gcp_sku_name"] = sku_name
                entry["strategy"] = "map"
                entry["projection_note"] = f"data_transfer: {note}"
            else:
                entry["gcp_sku_id"] = None
                entry["gcp_sku_name"] = None
                entry["strategy"] = "passthrough"
        else:
            entry["gcp_sku_id"] = None
            entry["gcp_sku_name"] = None
        out.append(entry)
    return out


def _cf_bw_bucket_from_desc(desc):
    """Infer CloudFront destination bucket from free-text description (PDF bills).

    PDF-ingested rows have NULL usage_type so _CF_BW_RE cannot be used. The
    operation/description field carries the destination region as a parenthetical
    or keyword. Returns one of the CDN_EGRESS_TIERS bucket keys.
    """
    d = desc.lower()
    if any(x in d for x in ("india", "(in)", "aps3", "ap-south")):
        return "apac"
    if any(x in d for x in ("australia", "(au)", "ap-southeast-2")):
        return "apac_au"
    if any(x in d for x in ("china", "(cn)")):
        return "china"
    if any(x in d for x in ("europe", "(eu)", "eu-")):
        return "emea"
    # No explicit region label → assume US/Americas (most common CloudFront default)
    return "americas"


def _is_cf_bw_row(product, desc):
    """True when a row looks like a CloudFront bandwidth row from a PDF bill."""
    return "cloudfront" in product and (
        "data transfer out" in desc or "datatransfer-out" in desc
    )


def map_ignore(rows):
    """Map rows classified as 'ignore' (e.g. aurora_io via service_specs.json,
    or verified $0-GCP-equivalent usage types via gcp_free_usage_types.json) deterministically."""
    out = []
    free_entries = (_cfg("gcp_free_usage_types") or {}).get("entries") or []
    try:
        from spec_dispatch import dispatch as _spec_dispatch
    except Exception:
        _spec_dispatch = None

    for r in rows:
        ut = r.get("usage_type") or ""
        free_match = next(
            (e for e in free_entries if e.get("usage_type_re") and re.search(e["usage_type_re"], ut)),
            None,
        )
        if free_match:
            out.append({
                "aws_li_key": r["aws_li_key"],
                "gcp_service": free_match.get("gcp_service") or "No GCP Charge",
                "gcp_sku_id": None,
                "gcp_sku_name": None,
                "component": free_match.get("component") or "no_gcp_charge",
                "strategy": "ignore",
                "unit_multiplier": 0.0,
                "gcp_region": r.get("gcp_region"),
                "projection_note": free_match.get("note") or f"{ut} -> $0 [no GCP charge]. Source: {free_match.get('source_url', '')}",
                "mapping_confidence": 0.95,
            })
            continue
        sd = _spec_dispatch(r) if _spec_dispatch else None
        src = (sd or {}).get("source") or "cloud.google.com"
        ct = (sd or {}).get("charge_type") or "bundled"
        gt = (sd or {}).get("gcp_target")
        svc = gt.get("service") if isinstance(gt, dict) else (gt or "Cloud SQL")
        out.append({
            "aws_li_key": r["aws_li_key"],
            "gcp_service": svc,
            "gcp_sku_id": None,
            "gcp_sku_name": None,
            "component": ct,
            "strategy": "ignore",
            "unit_multiplier": 0.0,
            "gcp_region": r.get("gcp_region"),
            "projection_note": f"{r.get('product') or ''} ({ct}) -> $0 (bundled/included on GCP). Source: {src}".strip(),
            "mapping_confidence": 0.95,
        })
    return out


def map_passthrough(rows):
    """Map rows classified as 'passthrough' via service_specs.json with their declared reason."""
    out = []
    try:
        from spec_dispatch import dispatch as _spec_dispatch
    except Exception:
        _spec_dispatch = None

    for r in rows:
        sd = _spec_dispatch(r) if _spec_dispatch else None
        gt = (sd or {}).get("gcp_target")
        svc = gt.get("service") if isinstance(gt, dict) else (gt or f"{r.get('product') or 'AWS Service'} (Passthrough)")
        reason = (sd or {}).get("passthrough_reason") or "no_gcp_equivalent"
        src = (gt.get("source") if isinstance(gt, dict) else None) or (sd or {}).get("source") or ""
        note = f"{r.get('product') or ''} -> {svc} (passthrough at AWS cost; {reason})."
        if src:
            note += f" Source: {src}"
        out.append({
            "aws_li_key": r["aws_li_key"],
            "gcp_service": svc,
            "gcp_sku_id": None,
            "gcp_sku_name": None,
            "component": "passthrough",
            "strategy": "passthrough",
            "passthrough_reason": reason,
            "unit_multiplier": 1.0,
            "gcp_region": r.get("gcp_region"),
            "projection_note": note,
            "mapping_confidence": 0.60,
        })
    return out


def map_non_workload(rows):
    # Pre-pass: sum CloudFront bandwidth GB per destination bucket for correct
    # GCP CDN tier placement. PDF-ingested rows land here (usage_type is NULL
    # so _CF_BW_RE in map_data_transfer never fires). We detect them by
    # description text and aggregate before the main loop.
    _cf_bucket_totals = {}
    for _r in rows:
        _p = (_r.get("product") or "").lower()
        _d = (_r.get("operation") or "").lower()
        if not _is_cf_bw_row(_p, _d):
            continue
        _b = _cf_bw_bucket_from_desc(_d)
        _cf_bucket_totals[_b] = (
            _cf_bucket_totals.get(_b, 0.0) + float(_r.get("total_usage") or 0)
        )

    out = []
    for r in rows:
        product = (r.get("product") or "").lower()
        desc = (r.get("operation") or "").lower()

        # CloudFront bandwidth from PDF bill: usage_type is NULL so the regex
        # in map_data_transfer didn't match and the row fell through to here.
        # Map it properly to Cloud CDN Cache Egress using description-text region
        # detection and the sibling-summed total for correct tier placement.
        if _is_cf_bw_row(product, desc):
            _bucket = _cf_bw_bucket_from_desc(desc)
            _total_gb = _cf_bucket_totals.get(_bucket, float(r.get("total_usage") or 0))
            _sku_id, _sku_name, _rate = cdn_egress_rate(_bucket, _total_gb)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud CDN",
                "gcp_sku_id":         _sku_id,
                "gcp_sku_name":       _sku_name,
                "component":          "transfer",
                "strategy":           "map",
                "unit_multiplier":    1.0,
                "gcp_region":         r.get("gcp_region"),
                "projection_note":    (
                    f"CloudFront cache egress (PDF bill — usage_type blank, region inferred "
                    f"from description) → {_sku_name} "
                    f"(total monthly {_bucket} volume: {_total_gb:,.0f} GB → "
                    f"${_rate:.4f}/GB tier; verify current GCP CDN rates at "
                    f"cloud.google.com/cdn/pricing)"
                ),
                "mapping_confidence": 0.75,
            })
            continue

        # EC2 burstable CPU credits (T2/T3/T3a/T4g): genuinely $0 on GCP, not
        # cost-parity passthrough — no GCP burstable/general-purpose family
        # (E2, T2A, N4D used as a burstable target) has a credit-billing
        # concept at all, ever. Confirmed real bug this fixes: classify_
        # mechanics.py's own comment already says these rows should be
        # "ignore[d] rather than mismap[ped]", but this function fell
        # through them into the generic passthrough-at-AWS-cost branch
        # below regardless — carrying the full AWS charge onto the GCP
        # side for a charge type GCP structurally cannot ever bill.
        if re.search(r"CPUCredits?", f"{product} {desc}", re.IGNORECASE):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Compute Engine",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "cpu-credits",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         r.get("gcp_region"),
                "projection_note":    (
                    "AWS burstable-instance CPU credits → $0 on GCP: no GCP "
                    "burstable/general-purpose family bills a separate CPU-credit "
                    "charge (AWS-only billing concept, genuine migration saving)"
                ),
                "mapping_confidence": 0.95,
            })
            continue

        if "marketplace" in product or "marketplace" in desc:
            gcp_service = "AWS Marketplace (Passthrough)"
            note = "AWS Marketplace subscription — passthrough at cost parity; not core workload"
        elif "support" in product or "support" in desc:
            gcp_service = "AWS Support (Passthrough)"
            note = "AWS Support plan — passthrough at cost parity; not core workload"
        else:
            gcp_service = "AWS Non-Workload (Passthrough)"
            note = "AWS Non-workload item — passthrough at cost parity"

        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        gcp_service,
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "passthrough",
            "strategy":           "passthrough",
            "passthrough_reason": "service_policy_review",
            "unit_multiplier":    1.0,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    note,
            "mapping_confidence": 1.0,
        })
    return out


def map_commitment_discount(rows):
    """RI fees, Savings Plan recurring fees, and EdpDiscount rows → ignore ($0).

    These rows are AWS commitment/amortization artifacts:
      - RIFee / SavingsPlanRecurringFee: the upfront/recurring commitment charge;
        the actual usage is captured in DiscountedUsage / SavingsPlanCoveredUsage
        rows at the amortized rate. Counting both double-bills the instance cost.
      - EdpDiscount: AWS negotiated discount; GCP equivalent is committed-use
        discounts (CUDs) applied directly to instance pricing — no separate line.
      - Compute Savings Plans: amortized plan fee already reflected in
        SavingsPlanCoveredUsage instance rows at their blended rate.

    All these rows must be ignored so they don't inflate the AWS baseline or
    cause the passthrough total to exceed the 5% guard.
    """
    out = []
    llm_rows = []
    _COMMITMENT_TOKENS = (
        "rifee", "savingsplanrecurringfee", "savingsplannegation",
        "edpdiscount", "credit", "discount", "savingsplan",
        "bundlediscount", "upfrontvalue", "recurringfee", "heavyfee"
    )
    for r in rows:
        product = (r.get("product") or "Unknown")
        line_type = (r.get("line_item_type") or "")
        ut = (r.get("usage_type") or "")
        cost = float(r.get("aws_amortized_cost") or 0.0)
        blob = f"{line_type} {ut} {product}".lower()

        is_commitment = (
            any(tok in blob for tok in _COMMITMENT_TOKENS)
            or cost < 0
        )
        if not is_commitment:
            print(
                f"WARNING: map_commitment_discount received non-commitment row: {r.get('aws_li_key')} ({line_type}: {product}) — routing to LLM/passthrough",
                file=sys.stderr,
            )
            llm_rows.append(r)
            continue

        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "N/A (commitment amortization)",
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "commitment",
            "strategy":           "ignore",
            "unit_multiplier":    1.0,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    (f"AWS commitment artifact ({line_type}: {product}) — "
                                   "already reflected in amortized instance costs; ignore to avoid double-billing"),
            "mapping_confidence": 1.0,
        })
    return out, llm_rows


def map_guardduty(rows):
    """GuardDuty and Security Hub → Security Command Center passthrough.

    Both services are priced on incompatible models (GuardDuty: $/GB-analyzed;
    SCC Premium: $/asset/mo) so a rate-based mapping is not feasible. We carry
    the AWS cost as an honest passthrough with the correct GCP service label
    so the report says "Security Command Center" rather than "Unmapped".
    """
    out = []
    for r in rows:
        product = (r.get("product") or "").lower()
        if "security hub" in product or "securityhub" in product:
            note = ("AWS Security Hub → Security Command Center Standard; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        else:
            note = ("Amazon GuardDuty → Security Command Center Premium; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Security Command Center",
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "security",
            "strategy":           "passthrough",
            "passthrough_reason": "unit_model_mismatch",
            "unit_multiplier":    1.0,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    note,
            "mapping_confidence": 0.60,
        })
    return out


# AWS Shield Advanced's flat $3,000/mo subscription. The prior version of
# service_map.json's "shield" rule swept only the "Networking"-service Cloud
# Armor Enterprise SKUs (Security Policy / Security Policy Rule / Requests —
# all real but rate_usd=0.0, negotiated/contract pricing not exposed via the
# public catalog) and concluded no priced GCP SKU exists, forcing passthrough.
# Re-swept the FULL catalog (not just "Networking") before writing this mapper
# — the Annual Subscription base fee SKU lives under the "Compute Engine"
# service instead, and IS priced: $3,000.00/mo flat, global, exact dollar
# parity with AWS's list price. That's the real per-tier match (AWS Shield
# Advanced also requires a 1-year commitment, same as Cloud Armor Enterprise's
# Annual tier — not the Paygo tier, which has a different fee structure).
GCP_CLOUD_ARMOR_ENTERPRISE_SKU_SERVICE = GCP_COMPUTE_ENGINE
GCP_CLOUD_ARMOR_ENTERPRISE_SUB_DESC = r"Monthly Fee for Cloud Armor Enterprise Annual Subscription"


def map_shield(rows):
    out = []
    enterprise_sub_priced_months = set()
    _, months_known = months_covered(rows)
    for r in rows:
        gcp_region = r.get("gcp_region")
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        prod = (r.get("product") or "").lower()
        blob = f"{prod} {ut} {op}"
        cost = float(r.get("aws_amortized_cost") or 0.0)
        billing_month = r.get("billing_month") or "default"

        # 1. Shield Standard / $0 rows -> strategy="ignore" ($0, free on both clouds)
        if "standard" in blob or cost == 0.0:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Armor",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "protection",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    "AWS Shield Standard / $0 protection line — free on both clouds → $0",
                "mapping_confidence": 1.0,
            })
            continue

        # 2. DTO / data-processing rows -> passthrough at cost parity (data-transfer treatment)
        if any(tok in blob for tok in ("datatransfer", "data-transfer", "dto", "bytes", "out-bytes", "in-bytes", "dataprocessed", "data-processed")):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Networking",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "data_transfer",
                "strategy":           "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    "Shield Advanced data-transfer charge — passthrough at cost parity",
                "mapping_confidence": 0.70,
            })
            continue

        # 3. Monthly Advanced subscription fee row -> $3,000/mo Cloud Armor Enterprise Annual Subscription
        # M-1: Dedup per billing-month rather than across the whole multi-month bill
        is_sub = any(tok in blob for tok in ("monthly", "subscription", "adv-fee")) or (
            "fee" in ut or "fee" in op or ("fee" in blob and "advanced" in blob)
        )
        if is_sub:
            if billing_month not in enterprise_sub_priced_months:
                sku_id = resolve_sku(GCP_CLOUD_ARMOR_ENTERPRISE_SKU_SERVICE, GCP_CLOUD_ARMOR_ENTERPRISE_SUB_DESC, gcp_region)
                note = (
                    "AWS Shield Advanced monthly subscription → Cloud Armor Enterprise Annual "
                    "Subscription (real catalog SKU, $3,000/mo flat, global — exact list-price "
                    "parity, both require a 1-year commitment tier)"
                ) + _no_rate_suffix(sku_id, gcp_region)
                if not months_known:
                    note += (
                        " [month unknown: this bill carries no billing period, so a monthly fee is "
                        "priced once; if the bill spans multiple months this is understated]"
                    )
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Armor Enterprise",
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Cloud Armor Enterprise Annual Subscription",
                    "component":          "subscription",
                    "strategy":           "map" if sku_id else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": 0.90 if sku_id else 0.60,
                })
                if sku_id:
                    enterprise_sub_priced_months.add(billing_month)
            else:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Armor Enterprise",
                    "gcp_sku_name":       None,
                    "component":          "subscription",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    f"AWS Shield Advanced subscription already priced for month {billing_month} → $0 dedup",
                    "mapping_confidence": 1.0,
                })
            continue

        # 4. Fallback for other Shield line items
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Cloud Armor",
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "shield_other",
            "strategy":           "passthrough",
            "passthrough_reason": "service_policy_review",
            "unit_multiplier":    1.0,
            "gcp_region":         gcp_region,
            "projection_note":    "Shield line item — passthrough at cost parity",
            "mapping_confidence": 0.50,
        })
    return out


# DynamoDB storage (standard + PITR backup) -> Firestore storage. Swept the
# real catalog before writing this: Cloud Firestore publishes region-specific
# "Cloud Firestore Storage {region}" and "Cloud Firestore Point-in-time
# Recovery Storage {region}" SKUs (both GiBy.mo, both with a real free-tier
# threshold) that are a direct, non-workload-dependent match for DynamoDB's
# TimedStorage-ByteHrs/TimedPITRStorage-ByteHrs rows — unlike RCU/WCU
# (Firestore bills per-operation, not per-provisioned-capacity, so that part
# genuinely needs workload judgment and stays LLM-guided, per the pricing
# matrix). Desc patterns explicitly ask for "(with free tier)" and anchor on
# the non-Enterprise wording, or the catalog's Enterprise-edition variants
# (a different, differently-priced Firestore product) or the flat-rate
# no-free-tier variants would be an equally valid regex match by accident.
# Firestore single-region vs multi-region mapping:
# A single-region DynamoDB table must map to single-region Firestore ($0.30M reads / $0.90M writes
# in us-central1 Iowa). Multi-region nam5 ($0.60M reads / $1.80M writes) is correct only for
# Global Tables (replication writes). Mapping GCP regions to Firestore city names ensures
# resolve_sku never accidentally prefers multi-region nam5/Europe 3 for single-region tables.
_GCP_REGION_TO_FIRESTORE_CITY = {
    "us-central1": "Iowa",
    "us-east1": "South Carolina",
    "us-east4": "Northern Virginia",
    "us-east5": "Columbus",
    "us-south1": "Dallas",
    "us-west1": "Oregon",
    "us-west2": "Los Angeles",
    "us-west3": "Salt Lake City",
    "us-west4": "Las Vegas",
    "us-west8": "Phoenix",
    "northamerica-northeast1": "Montreal",
    "northamerica-northeast2": "Toronto",
    "northamerica-south1": "Mexico",
    "southamerica-east1": "Sao Paulo",
    "southamerica-west1": "Santiago",
    "europe-west1": "Belgium",
    "europe-west2": "London",
    "europe-west3": "Frankfurt",
    "europe-west4": "Netherlands",
    "europe-west6": "Zurich",
    "europe-west8": "Milan",
    "europe-west9": "Paris",
    "europe-west10": "Berlin",
    "europe-west12": "Turin",
    "europe-central2": "Warsaw",
    "europe-north1": "Finland",
    "europe-southwest1": "Madrid",
    "asia-east1": "Taiwan",
    "asia-east2": "Hong Kong",
    "asia-northeast1": "Tokyo",
    "asia-northeast2": "Osaka",
    "asia-northeast3": "Seoul",
    "asia-south1": "Mumbai",
    "asia-south2": "Delhi",
    "asia-southeast1": "Singapore",
    "asia-southeast2": "Jakarta",
    "asia-southeast3": "Bangkok",
    "australia-southeast1": "Sydney",
    "australia-southeast2": "Melbourne",
    "me-central1": "Doha",
    "me-central2": "Dammam",
    "me-west1": "Tel Aviv",
    "africa-south1": "Johannesburg",
}


def _firestore_city_for_region(gcp_region: str | None) -> str:
    """Return single-region Firestore city name for a GCP region, defaulting to Iowa."""
    reg = (gcp_region or "").lower().strip()
    return _GCP_REGION_TO_FIRESTORE_CITY.get(reg, "Iowa")


_DYNAMODB_STORAGE_SKU_DESC = r"^Cloud Firestore Storage .*\(with free tier\)$"
_DYNAMODB_PITR_SKU_DESC = r"^Cloud Firestore Point-in-time Recovery Storage .*\(with free tier\)$"


def map_dynamodb_storage(rows):
    out = []
    for r in rows:
        gcp_region = r.get("gcp_region")
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        blob = f"{ut} {op}"
        is_pitr = "pitr" in blob or "timedpitrstorage" in blob
        city = _firestore_city_for_region(gcp_region)
        if is_pitr:
            desc_pattern = rf"^Cloud Firestore Point-in-time Recovery Storage .*{re.escape(city)}"
            sku_name = f"Cloud Firestore Point-in-time Recovery Storage {city}"
        else:
            desc_pattern = rf"^Cloud Firestore Storage .*{re.escape(city)}"
            sku_name = f"Cloud Firestore Storage {city}"
        component = "pitr-storage" if is_pitr else "storage"
        sku_id = resolve_sku("Cloud Firestore", desc_pattern, gcp_region)
        if not sku_id:
            # Fallback to bare pattern if city not matched
            sku_id = resolve_sku(
                "Cloud Firestore",
                _DYNAMODB_PITR_SKU_DESC if is_pitr else _DYNAMODB_STORAGE_SKU_DESC,
                gcp_region,
            )
        strategy = "map" if sku_id else "passthrough"
        note = (
            ("DynamoDB PITR backup storage → Cloud Firestore Point-in-time Recovery Storage"
             if is_pitr else
             "DynamoDB table storage → Cloud Firestore Storage")
            + " (same GiB-month unit, real single-region rate + free tier; Bigtable/Spanner alternative)"
        ) + _no_rate_suffix(sku_id, gcp_region)
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Cloud Firestore",
            "gcp_sku_id":         sku_id if sku_id else None,
            "gcp_sku_name":       sku_name if sku_id else None,
            "component":          component,
            "strategy":           strategy,
            "passthrough_reason": None if strategy == "map" else "unresolved_sku",
            "unit_multiplier":    GB_TO_GIB,
            "gcp_region":         gcp_region,
            "projection_note":    note,
            "mapping_confidence": 0.85 if sku_id else 0.55,
        })
    return out


# MWAA -> Cloud Composer. Swept the real catalog before writing this: Cloud
# Composer has real, priced SKUs (vCPU-hour, SQL vCPU-hour for the metadata
# DB, storage GiB-month, network egress GiB — all region-specific, e.g.
# $0.088/vCPU-hr in asia-south1). But MWAA bills per Environment-class and
# Worker-class FLAT hourly rate (mw1.micro/small/medium/large), not raw vCPU-
# hours — converting requires AWS's own published vCPU/RAM-per-class spec,
# which (unlike Glue's "1 DPU = 4 vCPU + 16 GiB" or MSK's "1 MCU = 1 vCPU +
# 4 GiB") isn't a single number I could verify against anything in this
# offline environment. Honest passthrough with the correct target service,
# not a guessed conversion table.

def map_dynamodb_capacity(rows):
    """DynamoDB Provisioned (RCU/WCU) or On-Demand Throughput → Cloud Firestore Ops.

    Billed in AWS as RCU-hours / WCU-hours (provisioned capacity) or
    ReadRequestUnits / WriteRequestUnits (on-demand).
    Converted via declared assumptions:
      dynamodb_rcu_to_reads_sec: reads/sec per provisioned RCU (default 1.0 -> 3600 reads/hr)
      dynamodb_wcu_to_writes_sec: writes/sec per provisioned WCU (default 1.0 -> 3600 writes/hr)
    """
    out = []
    raw_rcu = float(_ASSUMPTIONS.get("dynamodb_rcu_to_reads_sec", 1.0) or 1.0)
    raw_wcu = float(_ASSUMPTIONS.get("dynamodb_wcu_to_writes_sec", 1.0) or 1.0)
    # Default to 1.0 (conservative 100% utilization upper bound) if non-positive
    rcu_factor = raw_rcu if raw_rcu > 0 else 1.0
    wcu_factor = raw_wcu if raw_wcu > 0 else 1.0

    _alt_disclosure = " Alternative targets: Cloud Bigtable for high-throughput provisioned (>10k ops/sec); Cloud Spanner for global ACID transactions."

    for r in rows:
        gcp_region = r.get("gcp_region") or "us-central1"
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        blob = f"{ut} {op}"

        is_write = "write" in blob or "wcu" in blob
        is_provisioned = "capacityunit" in blob or "rcu" in blob or "wcu" in blob
        is_replication = "repl" in blob or "replication" in blob or "globaltable" in blob or "rread" in blob or "rwrite" in blob

        city = _firestore_city_for_region(gcp_region)

        if is_replication:
            # Global Tables replication writes are multi-region deployments → nam5 / Europe 3
            mr_name = "Europe 3" if (gcp_region or "").startswith("europe-") else "North America 5"
            sku_name = f"Cloud Firestore Entity Writes {mr_name}"
            pattern = rf"^Cloud Firestore Entity Writes {re.escape(mr_name)}$"
            sku_id = resolve_sku("Cloud Firestore", pattern, gcp_region)
            mult = (wcu_factor * 3600.0) if is_provisioned else 1.0
            strategy = "map" if sku_id else "passthrough"
            note = (
                f"DynamoDB Global Tables replication writes → Cloud Firestore Entity Writes ({mr_name} multi-region)"
                + _alt_disclosure
            )
            assumption = f"dynamodb_wcu_to_writes_sec={wcu_factor:g}" if is_provisioned else None
        elif is_write:
            sku_name = f"Cloud Firestore Entity Writes {city}"
            pattern = rf"^Cloud Firestore Entity Writes {re.escape(city)}$"
            sku_id = resolve_sku("Cloud Firestore", pattern, gcp_region)
            if not sku_id:
                # Fallback to general writes pattern if specific city not resolved.
                # prefer_single_region=True: the generic pattern matches BOTH the Iowa
                # single-region SKU and the North America 5 / Nam7 multi-region SKU
                # (priced 2x) — a single-region table must not land on multi-region.
                sku_id = resolve_sku("Cloud Firestore", r"^Cloud Firestore Entity Writes\b", gcp_region, prefer_single_region=True)
            if is_provisioned:
                mult = wcu_factor * 3600.0
                strategy = "map" if sku_id else "passthrough"
                note = (
                    f"DynamoDB provisioned WCU-hours → Cloud Firestore Entity Writes ({city} single-region) "
                    f"via assumption dynamodb_wcu_to_writes_sec={wcu_factor:g} (1 WCU = {wcu_factor:g} write/s = {mult:g} writes/hr); "
                    f"assumption-based, verify."
                    + _alt_disclosure
                )
                assumption = f"dynamodb_wcu_to_writes_sec={wcu_factor:g}"
            else:
                mult = 1.0
                strategy = "map" if sku_id else "passthrough"
                note = (
                    f"DynamoDB on-demand WriteRequestUnits → Cloud Firestore Entity Writes ({city} single-region, 1:1 write operation parity)"
                    + _alt_disclosure
                )
                assumption = None
        else:
            sku_name = f"Cloud Firestore Read Ops {city}"
            pattern = rf"^Cloud Firestore Read Ops {re.escape(city)}$"
            sku_id = resolve_sku("Cloud Firestore", pattern, gcp_region)
            if not sku_id:
                # Fallback to general read ops pattern if specific city not resolved.
                # prefer_single_region=True: the generic pattern matches BOTH the Iowa
                # single-region SKU and the North America 5 / Nam7 multi-region SKU
                # (priced 2x) — a single-region table must not land on multi-region.
                sku_id = resolve_sku("Cloud Firestore", r"^Cloud Firestore Read Ops\b", gcp_region, prefer_single_region=True)
            if is_provisioned:
                mult = rcu_factor * 3600.0
                strategy = "map" if sku_id else "passthrough"
                note = (
                    f"DynamoDB provisioned RCU-hours → Cloud Firestore Read Ops ({city} single-region) "
                    f"via assumption dynamodb_rcu_to_reads_sec={rcu_factor:g} (1 RCU = {rcu_factor:g} read/s = {mult:g} reads/hr); "
                    f"assumption-based, verify."
                    + _alt_disclosure
                )
                assumption = f"dynamodb_rcu_to_reads_sec={rcu_factor:g}"
            else:
                mult = 1.0
                strategy = "map" if sku_id else "passthrough"
                note = (
                    f"DynamoDB on-demand ReadRequestUnits → Cloud Firestore Read Ops ({city} single-region, 1:1 read operation parity)"
                    + _alt_disclosure
                )
                assumption = None

        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Cloud Firestore",
            "gcp_sku_id":         sku_id if sku_id else None,
            "gcp_sku_name":       sku_name if sku_id else None,
            "component":          "writes" if is_write else "reads",
            "strategy":           strategy,
            "passthrough_reason": None if strategy == "map" else "unresolved_sku",
            "unit_multiplier":    mult,
            "gcp_region":         gcp_region,
            "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
            "mapping_confidence": 0.55 if strategy == "map" else 0.50,
            "is_assumption":      bool(assumption),
            "assumption":         assumption,
        })
    return out


GCP_COMPOSER = "Cloud Composer"

# MWAA (Amazon Managed Workflows for Apache Airflow) class specification
# Official AWS docs: docs.aws.amazon.com/mwaa/latest/userguide/environment-class.md
# Verified 2026-11-18. Fargate + Aurora PostgreSQL backing.
# Per component (vCPU, GiB):
_MWAA_CLASS_SPEC = {
    "mw1.micro": {
        "webserver": (1.0, 3.0),
        "worker": (1.0, 3.0),      # worker+scheduler shared
        "scheduler": (1.0, 3.0),   # shared with worker, no separate sched
        "database": (2.0, 4.0),    # DB compute covered by Composer env fee
        "base_vcpu": 2.0,          # 1 webserver (1) + 1 worker/sched (1)
        "base_gib": 6.0,           # 3 + 3
    },
    "mw1.small": {
        "webserver": (1.0, 2.0),
        "worker": (1.0, 2.0),
        "scheduler": (1.0, 2.0),
        "database": (2.0, 4.0),
        "base_vcpu": 4.0,          # 1 webserver (1) + 1 worker (1) + 2 schedulers (2*1)
        "base_gib": 8.0,           # 2 + 2 + 2*2
    },
    "mw1.medium": {
        "webserver": (1.0, 2.0),
        "worker": (2.0, 4.0),
        "scheduler": (2.0, 4.0),
        "database": (2.0, 8.0),
        "base_vcpu": 7.0,          # 1 webserver (1) + 1 worker (2) + 2 schedulers (2*2)
        "base_gib": 14.0,          # 2 + 4 + 2*4
    },
    "mw1.large": {
        "webserver": (2.0, 4.0),
        "worker": (4.0, 8.0),
        "scheduler": (4.0, 8.0),
        "database": (2.0, 8.0),
        "base_vcpu": 14.0,         # 1 webserver (2) + 1 worker (4) + 2 schedulers (2*4)
        "base_gib": 28.0,          # 4 + 8 + 2*8
    },
    "mw1.xlarge": {
        "webserver": (4.0, 12.0),
        "worker": (8.0, 24.0),
        "scheduler": (8.0, 24.0),
        "database": (4.0, 32.0),
        "base_vcpu": 28.0,         # 1 webserver (4) + 1 worker (8) + 2 schedulers (2*8)
        "base_gib": 84.0,          # 12 + 24 + 2*24
    },
    "mw1.2xlarge": {
        "webserver": (8.0, 24.0),
        "worker": (16.0, 48.0),
        "scheduler": (16.0, 48.0),
        "database": (8.0, 64.0),
        "base_vcpu": 56.0,         # 1 webserver (8) + 1 worker (16) + 2 schedulers (2*16)
        "base_gib": 168.0,         # 24 + 48 + 2*48
    },
}

_MWAA_CLASS_TO_COMPOSER_SIZE = {
    "mw1.micro": "Small",
    "mw1.small": "Small",
    "mw1.medium": "Medium",
    "mw1.large": "Large",
    "mw1.xlarge": "Large",     # Composer 2 env fee caps at Large
    "mw1.2xlarge": "Large",   # Composer 2 env fee caps at Large
}

_COMPOSER_COMPUTE_MCPU_SKU = r"^Cloud Composer Compute mCPUs"
_COMPOSER_COMPUTE_MEMORY_SKU = r"^Cloud Composer Compute Memory"
_COMPOSER_DB_STORAGE_SKU = r"^Cloud Composer Database Storage"


def _make_mwaa_entry(aws_li_key, gcp_region, sku, sku_name, component, unit_mult, note, is_breakdown, assumption=None):
    is_mapped = bool(sku)
    sku_id = str(sku) if is_mapped else None
    sku_unit = getattr(sku, "unit", None) if is_mapped else None
    return {
        "aws_li_key":         aws_li_key,
        "gcp_service":        GCP_COMPOSER,
        "gcp_sku_id":         sku_id,
        "gcp_sku_name":       sku_name if is_mapped else None,
        "gcp_sku_unit":       sku_unit,
        "component":          component,
        "strategy":           "map" if is_mapped else "passthrough",
        "unit_multiplier":    unit_mult if is_mapped else 1.0,
        "gcp_region":         gcp_region,
        "projection_note":    note if is_mapped else (note + f" [passthrough: SKU unresolvable in {gcp_region}]"),
        "mapping_confidence": 0.85 if is_mapped else 0.40,
        "is_workload":        True,
        "break_down":         is_breakdown,
        "passthrough_reason": None if is_mapped else "no_rate_in_region",
        "is_assumption":      bool(assumption),
        "assumption":         assumption,
    }


def map_mwaa(rows):
    """Deterministic mapper for MWAA (Amazon Managed Workflows for Apache Airflow) -> Cloud Composer Gen 2.

    Official AWS docs: docs.aws.amazon.com/mwaa/latest/userguide/environment-class.md
    Official GCP docs: cloud.google.com/composer/pricing (Gen 2 explicit resource SKUs).
    Verified 2026-11-18 (§4.20).

    Base environment:
      - Compute mCPUs (base vCPU * 1000 milli-CPUs)
      - Compute Memory (base RAM in GiB)
      - Environment Fee (Small / Medium / Large $/hr, non-HA)
      (DB vCPU is not mapped as Compute mCPUs; covered by Environment Fee).
    Additional workers / schedulers / webservers:
      - Compute mCPUs (component vCPU * 1000 milli-CPUs)
      - Compute Memory (component RAM in GiB)
    Metadata DB Storage:
      - Database Storage ($0.17/GiB-mo, 1:1 match to Aurora PostgreSQL DB storage).
    """
    out = []
    for r in rows:
        aws_key = r["aws_li_key"]
        gcp_region = r.get("gcp_region")
        ut = r.get("usage_type") or ""
        op = r.get("operation") or ""
        prod = r.get("product") or ""
        blob = f"{prod} {ut} {op}".lower()

        # Extract environment class (mw1.micro .. mw1.2xlarge)
        m_class = re.search(r"mw1\.(micro|small|medium|large|xlarge|2xlarge)", blob)
        if m_class:
            env_class = m_class.group(0)
            class_assumed = False
        else:
            env_class = "mw1.small"
            class_assumed = True

        spec = _MWAA_CLASS_SPEC.get(env_class, _MWAA_CLASS_SPEC["mw1.small"])
        composer_size = _MWAA_CLASS_TO_COMPOSER_SIZE.get(env_class, "Small")
        assump_note = " [assumed mw1.small: class not specified in CUR]" if class_assumed else ""
        assump_dict = {"mwaa_default_class": "mw1.small"} if class_assumed else None

        # Determine charge component
        is_storage = bool(re.search(r"database|metered|storage|dbstorage", blob))
        is_worker = bool(re.search(r"worker", blob))
        is_scheduler = bool(re.search(r"scheduler", blob))
        is_webserver = bool(re.search(r"webserver", blob))
        is_environment = bool(re.search(r"environment", blob))

        if is_storage:
            sku = resolve_sku(GCP_COMPOSER, _COMPOSER_DB_STORAGE_SKU, gcp_region)
            note = (
                f"MWAA {env_class} metadata DB storage → Cloud Composer Gen 2 Database Storage "
                f"($0.17/GiB-mo; direct match to Aurora PostgreSQL metadata DB storage){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku, "Cloud Composer Database Storage",
                "database-storage", 1.0, note, False, assump_dict
            ))

        elif is_worker or is_scheduler or is_webserver:
            comp_name = "worker" if is_worker else ("scheduler" if is_scheduler else "webserver")
            comp_vcpu, comp_gib = spec[comp_name]

            # 1. Compute mCPUs
            mcpu_mult = comp_vcpu * 1000.0
            sku_mcpu = resolve_sku(GCP_COMPOSER, _COMPOSER_COMPUTE_MCPU_SKU, gcp_region)
            note_mcpu = (
                f"MWAA {env_class} {comp_name} → Cloud Composer Gen 2 Compute mCPUs "
                f"({comp_name} vCPU={comp_vcpu:g} × 1000 milli-CPUs; Gen 3 DCU is current-gen alternative){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku_mcpu, "Cloud Composer Compute mCPUs",
                "compute", mcpu_mult, note_mcpu, True, assump_dict
            ))

            # 2. Compute Memory
            mem_mult = comp_gib
            sku_mem = resolve_sku(GCP_COMPOSER, _COMPOSER_COMPUTE_MEMORY_SKU, gcp_region)
            note_mem = (
                f"MWAA {env_class} {comp_name} → Cloud Composer Gen 2 Compute Memory "
                f"({comp_name} RAM={comp_gib:g} GiB; Gen 3 DCU is current-gen alternative){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku_mem, "Cloud Composer Compute Memory",
                "memory", mem_mult, note_mem, True, assump_dict
            ))

        elif is_environment or "hrs" in (r.get("unit") or "").lower():
            base_vcpu = spec["base_vcpu"]
            base_gib = spec["base_gib"]

            # Cap note for xlarge / 2xlarge environment fee
            cap_note = " (Composer 2 env fee caps at Large)" if env_class in ("mw1.xlarge", "mw1.2xlarge") else ""

            # 1. Compute mCPUs (base)
            mcpu_mult = base_vcpu * 1000.0
            sku_mcpu = resolve_sku(GCP_COMPOSER, _COMPOSER_COMPUTE_MCPU_SKU, gcp_region)
            note_mcpu = (
                f"MWAA {env_class} environment → Cloud Composer Gen 2 Compute mCPUs "
                f"(base vCPU={base_vcpu:g} × 1000 milli-CPUs across 1 webserver + 1 worker + 2 schedulers; "
                f"DB compute covered by Composer env fee; Gen 3 DCU is current-gen alternative){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku_mcpu, "Cloud Composer Compute mCPUs",
                "compute", mcpu_mult, note_mcpu, True, assump_dict
            ))

            # 2. Compute Memory (base)
            mem_mult = base_gib
            sku_mem = resolve_sku(GCP_COMPOSER, _COMPOSER_COMPUTE_MEMORY_SKU, gcp_region)
            note_mem = (
                f"MWAA {env_class} environment → Cloud Composer Gen 2 Compute Memory "
                f"(base RAM={base_gib:g} GiB across 1 webserver + 1 worker + 2 schedulers; "
                f"Gen 3 DCU is current-gen alternative){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku_mem, "Cloud Composer Compute Memory",
                "memory", mem_mult, note_mem, True, assump_dict
            ))

            # 3. Environment Fee (by size)
            fee_pat = rf"^{composer_size}\s+Cloud Composer Environment Fee"
            sku_fee = resolve_sku(GCP_COMPOSER, fee_pat, gcp_region)
            note_fee = (
                f"MWAA {env_class} environment → Cloud Composer Gen 2 {composer_size} Environment Fee "
                f"($/hr tier covering managed Cloud SQL DB + core orchestration infra{cap_note}; "
                f"Gen 3 DCU is current-gen alternative){assump_note}"
            )
            out.append(_make_mwaa_entry(
                aws_key, gcp_region, sku_fee, f"{composer_size} Cloud Composer Environment Fee",
                "environment-fee", 1.0, note_fee, True, assump_dict
            ))

        else:
            # Unmodeled MWAA charge
            out.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_COMPOSER,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "gcp_sku_unit":       None,
                "component":          "other",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"MWAA unrecognized component ({ut}) — not modeled; passthrough pending review (Cloud Composer Gen 2 is the target service)",
                "mapping_confidence": 0.40,
                "is_workload":        True,
                "break_down":         False,
                "passthrough_reason": "service_policy_review",
                "is_assumption":      False,
                "assumption":         None,
            })
    return out


# AWS Systems Manager Parameter Store -> Secret Manager. Swept the local
# catalog before writing this: it has NO "Secret Manager" service entry at
# all (unlike API Gateway, where sibling egress SKUs proved the service is
# actively tracked and simply has no per-call SKU — here there's nothing to
# cross-check against, so this reads as a real gap in this catalog snapshot,
# not evidence Secret Manager is free). Honest passthrough with the correct
# label and AWS's own published rate for context, not a resolved SKU.
def map_ssm_parameter_store(rows):
    out = []
    for r in rows:
        gcp_region = r.get("gcp_region")
        ut = r.get("usage_type") or ""
        is_advanced = "advanced" in ut.lower()
        tier_label = "Advanced" if is_advanced else "Standard"
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Secret Manager",
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "api-requests",
            "strategy":           "passthrough",
            "passthrough_reason": "unresolved_sku",
            "unit_multiplier":    1.0,
            "gcp_region":         gcp_region,
            "projection_note":    (
                f"SSM Parameter Store ({tier_label} tier) API requests → Secret Manager, "
                f"the architecturally closest GCP service for API-accessed config/secret "
                f"values (AWS rate: $0.05/10,000 API requests for this tier). No Secret "
                f"Manager SKU found in the local catalog to resolve a real GCP rate against — "
                f"this catalog snapshot appears to be missing the service entirely (Secret "
                f"Manager is a real, priced GCP product), not evidence it's free — "
                f"passthrough at AWS cost until the catalog is refreshed or a rate is "
                f"confirmed directly"
            ),
            "mapping_confidence": 0.45,
        })
    return out


def map_inspector(rows):
    """Amazon Inspector → Security Command Center Premium passthrough.

    Inspector bills per-resource-scanned per month (usage_type strings like
    "Inspector-ECR-ImageScanning", "Inspector-EC2-Scanning", "Inspector-Lambda-
    FunctionScanning" — one line per scanned asset type). SCC Premium bills
    per-asset-under-management/mo across a different, broader asset inventory
    model (not just scan targets). The two are the same *shape* (both roughly
    per-resource/mo) but not the same *inventory* — Inspector's "resource" and
    SCC's "asset" are counted differently enough (e.g. an ECR image scanned
    once vs an asset continuously monitored) that inventing a 1:1 multiplier
    would be fabricated precision. Same treatment as map_guardduty above:
    honest passthrough with the correct GCP service label instead of an
    invented rate.
    """
    out = []
    for r in rows:
        ut = (r.get("usage_type") or "").lower()
        if re.search(r"ecr|image.?scan", ut):
            note = ("Amazon Inspector (ECR image scanning) → Security Command Center Premium; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        elif re.search(r"lambda", ut):
            note = ("Amazon Inspector (Lambda function scanning) → Security Command Center Premium; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        elif re.search(r"ec2|instance", ut):
            note = ("Amazon Inspector (EC2 instance scanning) → Security Command Center Premium; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        else:
            note = ("Amazon Inspector → Security Command Center Premium; "
                    "SCC is workload/quote-priced; parity is a placeholder — verify with a GCP quote")
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Security Command Center",
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "security",
            "strategy":           "passthrough",
            "passthrough_reason": "unit_model_mismatch",
            "unit_multiplier":    1.0,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    note,
            "mapping_confidence": 0.60,
        })
    return out


def map_marketplace_thirdparty(rows):
    """AWS Marketplace / third-party SaaS (billed through AWS, not AWS-owned)
    → no GCP equivalent.

    classify_mechanics.py routes any row here whose product name isn't
    AWS-branded ("Amazon "/"AWS " prefix) and wasn't caught by a more
    specific rule above it — Kiro today, any other Marketplace vendor billed
    the same way tomorrow, without needing a new mapper per vendor. These are
    third-party products with no Google-owned counterpart to map to at all,
    unlike GuardDuty/Inspector (real AWS services with a GCP product that
    covers similar ground, just metered differently). Honest passthrough at
    cost parity, labeled with the actual product name from the row, is the
    only correct treatment — there is no "equivalent" to price against.
    """
    out = []
    for r in rows:
        product = r.get("product") or "third-party product"
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        None,
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "saas",
            "strategy":           "passthrough",
            "passthrough_reason": "no_gcp_equivalent",
            "unit_multiplier":    1.0,
            "gcp_region":         r.get("gcp_region"),
            "projection_note":    f"{product} (AWS Marketplace/third-party SaaS) — no GCP equivalent; passthrough at cost parity",
            "mapping_confidence": 0.90,
        })
    return out


# QuickSight → Looker Studio Pro per-user rate.
# $9/user/mo is Looker Studio Pro's published list price (cloud.google.com/looker-studio/pricing,
# checked against the "Pro" per-user tier) — not present in the bundled GCP catalog (Looker Studio
# is a SaaS product billed outside standard Cloud Billing SKUs), so it is injected as a canonical
# rate in apply_rates.py the same way egress_rates.EGRESS_SKUS injects rates the catalog can't
# resolve reliably. sku_id is a synthetic id, not a real catalog SKU.
GCP_LOOKER_STUDIO_PRO_SKU = "GCP-LOOKER-STUDIO-PRO-USER"
GCP_LOOKER_STUDIO_PRO_NAME = "Looker Studio Pro (per user)"
GCP_LOOKER_STUDIO_PRO_RATE = _ASSUMPTIONS.get("looker_studio_pro_seat_usd", 9.0)  # USD / user / month


def map_quicksight(rows):
    """QuickSight → Looker Studio Pro.

    AWS QuickSight CUR usage_type strings directly encode role + edition, e.g.:
      - "QS-Author-Pro", "APN1-Author-Pro-Fee"        → Author seat (named user)
      - "QS-Reader-Pro-Session", "APN1-Reader-Pro-Session" → Reader (pay-per-session, capped)
      - "APN1-Q-Topic-Refresh", "Q-Search-*"          → Q / natural-language-query add-on
    and — this is standard, documented AWS billing behavior, not an inference —
    the CUR quantity (total_usage) for Author usage types IS the number of
    author-months billed. That makes Author seats a real, defensible per-unit
    conversion: Author seat-months × $9/user/mo (Looker Studio Pro list price).

    Reader/session rows are NOT mapped to the same $9 rate: QuickSight Reader
    is pay-per-session (capped monthly), a fundamentally different metering
    model from a flat per-user seat, and Looker Studio's free/viewer tier has
    no direct paid equivalent to size against. Passthrough (carry AWS cost)
    rather than either fabricating a per-session Looker rate or claiming $0 —
    both would misstate the real migration cost more than passthrough does.

    Q/Q-Topic (natural-language query) rows also passthrough: Looker has no
    directly equivalent NLQ feature to price against.
    """
    out = []
    for r in rows:
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        blob = f"{ut} {op}"
        gcp_region = r.get("gcp_region")

        if re.search(r"q-?topic|q-?search|amazon-q-qs|\bq\b.*question|nlq", blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Looker Studio Pro",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "bi",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("QuickSight Q (natural-language query) → Looker has no direct "
                                       "NLQ equivalent; passthrough at cost parity"),
                "mapping_confidence": 0.55,
            })
        elif (
            re.search(r"author", blob)
            # AWS also bills named-user QuickSight seats under a phrasing that
            # never says "author" at all — confirmed real on a live customer
            # bill: usage_type "QS-User-Enterprise-Month" (no "Author"
            # substring), total_usage=19.82 (~20 named users), aws cost
            # $475.70 -> effective rate $24.00/user/mo exactly. The "-Month"
            # suffix on a "User" (not "Session"/"Reader") usage_type is the
            # same per-named-user-per-month billing shape this branch already
            # depends on for Author rows (CUR quantity = seat-months), just a
            # different AWS phrasing for the same named-user subscription —
            # not a Reader (pay-per-session) charge, which AWS always phrases
            # with "Session"/"Reader" explicitly, never "-Month". Excluding
            # "session"/"reader" here keeps this from ever double-matching
            # what the elif below already owns.
            or (re.search(r"user.*-?month\b", blob) and not re.search(r"session|reader", blob))
        ):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Looker Studio Pro",
                "gcp_sku_id":         GCP_LOOKER_STUDIO_PRO_SKU,
                "gcp_sku_name":       GCP_LOOKER_STUDIO_PRO_NAME,
                "gcp_sku_unit":       "user",
                "component":          "bi",
                "strategy":           "map",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    (f"QuickSight Author/named-user seat → Looker Studio Pro at "
                                       f"${GCP_LOOKER_STUDIO_PRO_RATE:.0f}/user/mo (published list price; "
                                       f"CUR quantity for Author/named-user usage types is the per-user-month seat count)"),
                "mapping_confidence": 0.80,
            })
        elif re.search(r"reader|session", blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Looker Studio Pro",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "bi",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("QuickSight Reader (pay-per-session, capped) → Looker Studio has no "
                                       "paid per-session viewer tier to size against; passthrough at cost parity"),
                "mapping_confidence": 0.55,
            })
        else:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Looker Studio Pro",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "bi",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"QuickSight row (usage_type={r.get('usage_type')!r}) not Author/Reader/Q — passthrough at cost parity",
                "mapping_confidence": 0.50,
            })
    return out


# ---------------------------------------------------------------------------
# Managed DB (RDS/Aurora instance-hours) → Cloud SQL instance SKU
# ---------------------------------------------------------------------------
# RDS instance type → (vCPU, RAM_GiB).  Only instance-hour rows land here;
# storage/IO/snapshot rows are handled by map_block_storage.
_RDS_SPECS: dict[str, tuple[int, float]] = {
    # T-family (burstable)
    "db.t2.micro": (1, 1.0),   "db.t2.small": (1, 2.0),   "db.t2.medium": (2, 4.0),
    "db.t2.large": (2, 8.0),   "db.t2.xlarge": (4, 16.0),  "db.t2.2xlarge": (8, 32.0),
    "db.t3.micro": (2, 1.0),   "db.t3.small": (2, 2.0),   "db.t3.medium": (2, 4.0),
    "db.t3.large": (2, 8.0),   "db.t3.xlarge": (4, 16.0),  "db.t3.2xlarge": (8, 32.0),
    "db.t4g.micro": (2, 1.0),  "db.t4g.small": (2, 2.0),  "db.t4g.medium": (2, 4.0),
    "db.t4g.large": (2, 8.0),  "db.t4g.xlarge": (4, 16.0), "db.t4g.2xlarge": (8, 32.0),
    # M-family (general purpose)
    "db.m5.large": (2, 8.0),   "db.m5.xlarge": (4, 16.0),  "db.m5.2xlarge": (8, 32.0),
    "db.m5.4xlarge": (16, 64.0),"db.m5.8xlarge": (32, 128.0),"db.m5.12xlarge": (48, 192.0),
    "db.m5.16xlarge": (64, 256.0),"db.m5.24xlarge": (96, 384.0),
    "db.m6g.large": (2, 8.0),  "db.m6g.xlarge": (4, 16.0), "db.m6g.2xlarge": (8, 32.0),
    "db.m6g.4xlarge": (16, 64.0),"db.m6g.8xlarge": (32, 128.0),"db.m6g.12xlarge": (48, 192.0),
    "db.m6g.16xlarge": (64, 256.0),
    "db.m6i.large": (2, 8.0),  "db.m6i.xlarge": (4, 16.0), "db.m6i.2xlarge": (8, 32.0),
    "db.m6i.4xlarge": (16, 64.0),"db.m6i.8xlarge": (32, 128.0),"db.m6i.12xlarge": (48, 192.0),
    "db.m6i.16xlarge": (64, 256.0),"db.m6i.24xlarge": (96, 384.0),"db.m6i.32xlarge": (128, 512.0),
    "db.m7g.large": (2, 8.0),  "db.m7g.xlarge": (4, 16.0), "db.m7g.2xlarge": (8, 32.0),
    "db.m7g.4xlarge": (16, 64.0),"db.m7g.8xlarge": (32, 128.0),"db.m7g.12xlarge": (48, 192.0),
    "db.m7g.16xlarge": (64, 256.0),
    # R-family (memory optimized)
    "db.r5.large": (2, 16.0),  "db.r5.xlarge": (4, 32.0),  "db.r5.2xlarge": (8, 64.0),
    "db.r5.4xlarge": (16, 128.0),"db.r5.8xlarge": (32, 256.0),"db.r5.12xlarge": (48, 384.0),
    "db.r5.16xlarge": (64, 512.0),"db.r5.24xlarge": (96, 768.0),
    "db.r6g.large": (2, 16.0), "db.r6g.xlarge": (4, 32.0), "db.r6g.2xlarge": (8, 64.0),
    "db.r6g.4xlarge": (16, 128.0),"db.r6g.8xlarge": (32, 256.0),"db.r6g.12xlarge": (48, 384.0),
    "db.r6g.16xlarge": (64, 512.0),
    "db.r6i.large": (2, 16.0), "db.r6i.xlarge": (4, 32.0), "db.r6i.2xlarge": (8, 64.0),
    "db.r6i.4xlarge": (16, 128.0),"db.r6i.8xlarge": (32, 256.0),"db.r6i.12xlarge": (48, 384.0),
    "db.r6i.16xlarge": (64, 512.0),"db.r6i.24xlarge": (96, 768.0),"db.r6i.32xlarge": (128, 1024.0),
    "db.r7g.large": (2, 16.0), "db.r7g.xlarge": (4, 32.0), "db.r7g.2xlarge": (8, 64.0),
    "db.r7g.4xlarge": (16, 128.0),"db.r7g.8xlarge": (32, 256.0),"db.r7g.12xlarge": (48, 384.0),
    "db.r7g.16xlarge": (64, 512.0),
    # X-family (extreme memory)
    "db.x2g.large": (4, 32.0), "db.x2g.xlarge": (8, 64.0), "db.x2g.2xlarge": (16, 128.0),
    "db.x2g.4xlarge": (32, 256.0),"db.x2g.8xlarge": (64, 512.0),"db.x2g.12xlarge": (96, 768.0),
    "db.x2g.16xlarge": (128, 1024.0),
}

_DB_ITYPE_RE = re.compile(r"InstanceUsage:(db\.[a-z0-9]+\.[a-z0-9]+)", re.IGNORECASE)
# ACU = Aurora Capacity Unit: 1 ACU ≈ 2 GiB RAM + ~0.25 vCPU
# (empirical: 16 ACU ≈ 32 GiB/4 vCPU ≈ db.r5.xlarge; AWS does not expose a
#  custom vCPU for Serverless v2 — memory is the anchor, CPU follows)
# Flat-CSV/PDF bills write "Serverless v2" (space + lowercase v) in the
# operation field rather than the CUR token "ServerlessV2". ":ACU" covers
# CUR usage_type like "ServerlessV2:ACU"; "Capacity Unit hour" covers the
# PDF operation text "per Aurora Capacity Unit hour running Aurora PostgreSQL
# Serverless v2". Both forms must match so the row reaches map_managed_db()
# instead of falling silently to misc/LLM with no GCP price.
_ACU_RE = re.compile(
    r"ServerlessV2|Serverless\s+v2|:ACU|Capacity\s+Unit\s+hour",
    re.IGNORECASE,
)


# RDS Extended Support (AWS charges a per-vCPU-hour surcharge for running an
# engine version past its community EOL date — usage_type looks like
# "ExtendedSupport:Yr1-Yr2:MySQL8.0" or "ExtendedSupport:Yr3-Yr5:PostgreSQL11").
#
# Swept the real Cloud SQL SKU catalog (data/catalog.duckdb) before writing this
# mapper, per the "check GCP's actual catalog before deciding map vs ignore"
# methodology — GCP genuinely publishes its own Extended Support surcharge SKUs,
# billed the same way AWS does (a flat $/vCPU-hour rate, independent of instance
# shape: "Cloud SQL for MySQL: Zonal - Extended support vCPU v56 in Mumbai"),
# in every region including asia-south1. But that catalog only has entries for
# MySQL 5.6/5.7 and PostgreSQL 9.6-13 (v-codes below) — there is no MySQL 8.0
# entry at all, in any region, as of this catalog snapshot. So a blanket
# "GCP has no equivalent surcharge, it disappears entirely" (the old
# service_map.json reasoning this replaces) is FALSE for 5.6/5.7 engines, where
# a real priced SKU exists and should be mapped — and only PROVISIONALLY true
# for 8.0, pending GCP publishing its own Extended Support tier for it (AWS's
# and GCP's EOL timelines for the same engine version don't move in lockstep).
_EXTENDED_SUPPORT_RE = re.compile(
    r"ExtendedSupport:(?:Yr\d(?:-Yr\d)?):(MySQL|PostgreSQL)\s*([\d.]+)",
    re.IGNORECASE,
)

# AWS version string -> GCP catalog's v-code suffix (confirmed present in the
# swept catalog; anything absent from this map has no matching GCP SKU today).
_EXT_SUPPORT_GCP_VCODE = {
    "mysql": {"5.6": "56", "5.7": "57"},
    "postgresql": {"9.6": "96", "10": "10", "11": "11", "12": "12", "13": "13"},
}

# Engine versions with NO catalog SKU yet, but whose GCP extended-support start
# date is officially published (docs.cloud.google.com/sql/docs/mysql/db-versions,
# checked 2026-09-30) — so the $0 today is a dated, verifiable fact, not an
# open-ended "GCP hasn't built this" gap the way the generic fallback note
# implies. MySQL 8.0's own extended-support window starts 2027-01-01 (charged
# from that date on) — before then, $0 is genuinely correct; after, it isn't.
_EXT_SUPPORT_FUTURE_START = {
    ("mysql", "8.0"): "2027-01-01",
}


def map_rds_extended_support(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        ut = r.get("usage_type") or ""
        m = _EXTENDED_SUPPORT_RE.search(ut)
        gcp_region = r.get("gcp_region")
        engine = (m.group(1) if m else "").lower()
        version = (m.group(2) if m else "").strip()
        vcode = _EXT_SUPPORT_GCP_VCODE.get(engine, {}).get(version)
        engine_label = "MySQL" if engine == "mysql" else "PostgreSQL" if engine == "postgresql" else (m.group(1) if m else "the engine")
        # Multi-AZ AWS deployment -> Regional Cloud SQL tier (HA); Single-AZ -> Zonal.
        tier = "Regional" if "multi-az" in (r.get("deployment_option") or "").lower() else "Zonal"

        if vcode:
            desc_pattern = (
                rf"Cloud SQL for {engine_label}: {tier} - Extended support vCPU v{vcode}\b"
            )
            sku_id = resolve_sku(GCP_CLOUD_SQL, desc_pattern, gcp_region)
            note = (
                f"RDS Extended Support ({engine_label} {version}, {tier.lower()}) → Cloud SQL "
                f"for {engine_label}'s own Extended Support vCPU-hour surcharge (same billing "
                f"unit as AWS — $/vCPU-hour, independent of instance shape)"
            ) + _no_rate_suffix(sku_id, gcp_region)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_CLOUD_SQL,
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       f"Cloud SQL for {engine_label}: {tier} - Extended support vCPU",
                "component":          "extended-support",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": 0.85 if sku_id else 0.55,
            })
        else:
            engine_desc = f"{m.group(1)} {version}" if m else (ut or "unknown engine")
            future_start = _EXT_SUPPORT_FUTURE_START.get((engine, version))
            if future_start:
                note = (
                    f"RDS Extended Support ({engine_desc}) → $0 on GCP is currently correct, but "
                    f"not because GCP has no equivalent: Cloud SQL's own {engine_label} {version} "
                    f"extended-support billing window starts {future_start} (docs.cloud.google.com/"
                    f"sql/docs/mysql/db-versions, checked 2026-09-30) — before that date this is a "
                    f"genuine $0; from that date on it becomes a real per-vCPU-hour charge and this "
                    f"row must be re-priced. Flag for re-verification if the projection period "
                    f"extends past {future_start}"
                )
            else:
                note = (
                    f"RDS Extended Support ({engine_desc}) — no matching Cloud SQL Extended Support "
                    f"SKU found for this engine version (GCP currently publishes this surcharge only "
                    f"for MySQL 5.6/5.7 and PostgreSQL 9.6-13); treated as $0 on GCP for now — "
                    f"re-verify once GCP extends Extended Support pricing to this version, since AWS "
                    f"and GCP EOL timelines for the same engine differ"
                )
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_CLOUD_SQL,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "extended-support",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": 0.55,
            })
    return out


def map_managed_db(rows: list[dict]):
    """Aurora Serverless v2 ACU-hours → Cloud SQL bundled instance SKU.
    Non-ACU rows map via map_db_row. Returns (out, llm_rows) so unmapped
    rows can be handled by LLM.
    """
    out = []
    llm_rows = []
    for r in rows:
        ut = r.get("usage_type") or ""
        region = r.get("gcp_region") or "global"

        # Aurora Serverless v2 ACU-hours: 1 ACU ≈ 2 GiB RAM + ~0.25 vCPU (empirical)
        # classify_mechanics.py routes ACU-billed rows here via pricing_unit
        # (ACU-Hrs/ACU-hours) alone on PDF bills with blank usage_type — check
        # unit and operation too, or such a row reaches this function, fails
        # the usage_type-only check, and silently gets no mapping at all
        # (family_mapper.py only handles instance-typed rows, not ACU billing).
        acu_blob = f"{ut} {r.get('operation') or ''}"
        unit_str = (r.get("unit") or "").lower()
        if (
            _ACU_RE.search(acu_blob)
            or unit_str in ("acu-hr", "acu-hrs", "acu-hours")
            or "serverless" in ut.lower()
        ):
            product_blob = f"{r.get('product') or ''} {r.get('operation') or ''}".lower()
            acu_assumption = (
                f"1 ACU ≈ {_ACU_VCPU:g} vCPU + {_ACU_RAM_GIB:g} GiB "
                f"(1:{_ACU_RAM_GIB/_ACU_VCPU:g} vCPU:RAM memory-optimized shape, "
                f"Aurora R-class lineage on Cloud SQL N4)"
            )
            # Aurora Serverless v2 has no bundled Cloud SQL SKU for PostgreSQL —
            # the real catalog only has unbundled per-vCPU/per-GB PostgreSQL SKUs
            # (confirmed via find-sku.sh), unlike MySQL's bundled-instance sizes.
            # Forcing Postgres through _cloud_sql_sku_for() (MySQL-only bundles)
            # silently mispriced/mislabeled it as MySQL.
            if "postgres" in product_blob:
                core_desc = "Cloud SQL for PostgreSQL: Zonal - vCPU"
                # Aurora Serverless v2 ACU Ratio Rationale (RV-D2):
                # Shape = 2 vCPU + 16 GiB per ACU, a memory-optimized 1:8 vCPU:RAM
                # (8 GiB per vCPU) shape — the Aurora R-class lineage Serverless v2
                # actually runs on, and the right profile for data-heavy/analytical
                # DBs (cache/RAM-bound). The per-ACU values are pricing coefficients
                # averaged over many ACU-hours, not one provisioned machine, so a
                # large/fractional shape is valid.
                # Why not AWS's literal "1 ACU ≈ 2 GiB + ~0.25 vCPU": pricing Cloud
                # SQL at that shape under-projects Serverless v2 I/O-Optimized ~8x
                # (EaseBuzz: $6,783 AWS -> $825 GCP). The I/O-Opt ACU premium exists
                # because AWS bundles storage-I/O into the ACU rate; Cloud SQL charges
                # $0 for I/O, so part of that gap is real savings, but the honest
                # anchor for the machine itself is the R-class 8:1 memory shape, which
                # prices the I/O-Opt rows within ~3% of AWS list (ratio ~0.97).
                # Fits GCP Cloud SQL N4 custom (supports up to 8 GB/vCPU; 2 vCPU : 16 GiB)
                # (https://cloud.google.com/sql/docs/mysql/machine-series-overview).
                ram_desc = "Cloud SQL for PostgreSQL: Zonal - RAM"
                core_sku = resolve_sku(GCP_CLOUD_SQL, core_desc, region)
                ram_sku = resolve_sku(GCP_CLOUD_SQL, ram_desc, region)
                base_note = f"Aurora Serverless v2 ACU-hrs → Cloud SQL for PostgreSQL unbundled vCPU+RAM (1 ACU = {_ACU_VCPU:g} vCPU + {_ACU_RAM_GIB:g} GiB [1:{_ACU_RAM_GIB/_ACU_VCPU:g} memory-optimized shape]; AWS docs / Cloud SQL docs)"
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_SQL,
                    "gcp_sku_id":         str(core_sku) if core_sku else None,
                    "gcp_sku_name":       core_desc,
                    "component":          "core",
                    "strategy":           "map" if core_sku else "passthrough",
                    "unit_multiplier":    _ACU_VCPU,
                    "gcp_region":         region,
                    "projection_note":    base_note,
                    "mapping_confidence": 0.65,
                    "is_assumption":      True,
                    "assumption":         acu_assumption,
                })
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_SQL,
                    "gcp_sku_id":         str(ram_sku) if ram_sku else None,
                    "gcp_sku_name":       ram_desc,
                    "component":          "ram",
                    "strategy":           "map" if ram_sku else "passthrough",
                    "unit_multiplier":    _ACU_RAM_GIB,
                    "gcp_region":         region,
                    "projection_note":    base_note,
                    "mapping_confidence": 0.65,
                    "is_assumption":      True,
                    "assumption":         acu_assumption,
                })
            else:
                # Previously bin-packed into the fixed legacy bundled-instance
                # size table (_cloud_sql_sku_for), which picks the SMALLEST
                # bundle >= the requested vCPU/RAM — for a 1-ACU (2vCPU+4GiB)
                # row, no exact-fit bundle exists, so it over-provisioned to
                # the next size up ("Zonal - 2 vCPU + 7.5GB RAM", $0.1351/h).
                # The unbundled per-unit MySQL SKUs (confirmed real via
                # resolve_sku, same SKUs the family_mapper.py instance-hour
                # path already uses) give an exact-fit 2 vCPU + 4 GiB at
                # $0.1106/h — cheaper AND not over-provisioned, at the same
                # Cloud SQL Zonal guarantee. Matches the treatment the
                # PostgreSQL branch above already gets; MySQL's bundled-size
                # code path just never received the same fix.
                engine_note = ""
                if "mariadb" in product_blob:
                    engine_note = " [engine substitution: Cloud SQL has no native MariaDB offering; priced as MySQL]"
                core_desc = "Cloud SQL for MySQL: Zonal - vCPU"
                ram_desc = "Cloud SQL for MySQL: Zonal - RAM"
                core_sku = resolve_sku(GCP_CLOUD_SQL, core_desc, region)
                ram_sku = resolve_sku(GCP_CLOUD_SQL, ram_desc, region)
                base_note = f"Aurora Serverless v2 ACU-hrs → Cloud SQL for MySQL unbundled vCPU+RAM (1 ACU = {_ACU_VCPU:g} vCPU + {_ACU_RAM_GIB:g} GiB [1:{_ACU_RAM_GIB/_ACU_VCPU:g} memory-optimized shape]; AWS docs / Cloud SQL docs)" + engine_note
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_SQL,
                    "gcp_sku_id":         str(core_sku) if core_sku else None,
                    "gcp_sku_name":       core_desc,
                    "component":          "core",
                    "strategy":           "map" if core_sku else "passthrough",
                    "unit_multiplier":    _ACU_VCPU,
                    "gcp_region":         region,
                    "projection_note":    base_note,
                    "mapping_confidence": 0.65,
                    "is_assumption":      True,
                    "assumption":         acu_assumption,
                })
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_CLOUD_SQL,
                    "gcp_sku_id":         str(ram_sku) if ram_sku else None,
                    "gcp_sku_name":       ram_desc,
                    "component":          "ram",
                    "strategy":           "map" if ram_sku else "passthrough",
                    "unit_multiplier":    _ACU_RAM_GIB,
                    "gcp_region":         region,
                    "projection_note":    base_note,
                    "mapping_confidence": 0.65,
                    "is_assumption":      True,
                    "assumption":         acu_assumption,
                })
        else:
            # Non-ACU rows (standard RDS/Aurora instance-hour rows):
            # Consolidated from family_mapper.py (AR-3).
            itype = _resolve_instance_type(r)
            if itype and not r.get("instance_type"):
                r["instance_type"] = itype
                _resolved_instance_types_cache[r["aws_li_key"]] = itype
            if itype:
                _backfill_specs_from_ec2_types(r, itype)
            parsed = parse_instance(itype)
            mapped_any = False
            if parsed:
                db_res = map_db_row(r, parsed)
                if db_res:
                    out.extend(db_res)
                    mapped_any = True
            if not mapped_any:
                llm_rows.append(r)

    return out, llm_rows


_ELASTICACHE_RAM_GIB = _inst_cfg.get("elasticache_ram_gib", {})

# Regex to extract a bare node type from the operation text when instance_type is null.
# Matches patterns like "M5.large", "m6g.xlarge", "R5.large", "T4G Medium", "T3 Small", etc.
_EC_NODE_RE = re.compile(
    r"\b(t[234]g?)\s*(micro|small|medium)"        # T-family with optional space
    r"|\b(m[567]g?)\.(large|xlarge|[248]xlarge|12xlarge|16xlarge|24xlarge)"  # M-family
    r"|\b(r[567]g?)\.(large|xlarge|[248]xlarge|12xlarge|16xlarge|24xlarge)"  # R-family
    , re.IGNORECASE
)


def _elasticache_ram(r: dict) -> float | None:
    """Return RAM in GiB for an ElastiCache/DAX/MemoryDB row, or None if unknown."""
    prod_low = (r.get("product") or "").lower()
    pc_low = (r.get("product_code") or "").lower()
    is_dax = "dax" in prod_low or "dynamodb accelerator" in prod_low or "dax" in pc_low
    is_memdb = "memorydb" in prod_low or "memorydb" in pc_low

    if is_dax:
        return float(_ASSUMPTIONS.get("dax_node_gib", 16.0))
    if is_memdb:
        # Step 1 (§4.4.5): Real node sizing for MemoryDB from instance_type / EC2 types
        # Fall back to memorydb_node_gib assumption when instance_type is unknown.
        # Note: If CUR has explicit instance_type, use it. If instance_type is absent,
        # fallback to memorydb_node_gib assumption.
        itype = (r.get("instance_type") or "").strip()
        parsed = parse_instance(itype) if itype else None
        if parsed and parsed.get("ram_gb"):
            return float(parsed["ram_gb"])
        # Check instance_ram_gb
        ram = r.get("instance_ram_gb")
        if ram:
            return float(ram)
        # Check _ELASTICACHE_RAM_GIB
        if itype and itype.lower() in _ELASTICACHE_RAM_GIB:
            return _ELASTICACHE_RAM_GIB[itype.lower()]
        return float(_ASSUMPTIONS.get("memorydb_node_gib", 16.0))

    # instance_ram_gb is populated by ingest.py for rows that have instance_type
    ram = r.get("instance_ram_gb")
    if ram:
        return float(ram)
    itype = (r.get("instance_type") or "").lower().strip()
    if itype in _ELASTICACHE_RAM_GIB:
        return _ELASTICACHE_RAM_GIB[itype]
    # Try extracting node type from usage_type: "APS5-NodeUsage:cache.r7g.large"
    ut = r.get("usage_type") or ""
    ut_match = re.search(r"NodeUsage:(cache\.\S+)", ut, re.IGNORECASE)
    if ut_match:
        key = ut_match.group(1).lower()
        if key in _ELASTICACHE_RAM_GIB:
            return _ELASTICACHE_RAM_GIB[key]
    # Fall back to parsing the operation text (PDF bills often lack instance_type)
    op = r.get("operation") or ""
    m = _EC_NODE_RE.search(op)
    if m:
        # Reconstruct a canonical cache.family.size key
        if m.group(1):   # T-family: "T4G Medium" → "cache.t4g.medium"
            key = f"cache.{m.group(1).lower()}.{m.group(2).lower()}"
        elif m.group(3): # M-family
            key = f"cache.{m.group(3).lower()}.{m.group(4).lower()}"
        else:            # R-family
            key = f"cache.{m.group(5).lower()}.{m.group(6).lower()}"
        return _ELASTICACHE_RAM_GIB.get(key)
    return None


# Real Memorystore for Redis capacity-tier maximum GiB per tier name. The
# catalog's own SKU description ("Redis Capacity Basic M1 <region>") never
# encodes the GiB boundary — only Google's product documentation does — so
# this small table is unavoidable, same as the compute tier/workload tables.
# What IS discovered dynamically is which tier names actually exist in the
# catalog (below) — this replaces a RAM-band table that referenced M10/M20,
# which don't exist anywhere in the real Memorystore catalog (confirmed: the
# real tiers are M1 through M5 only), meaning every node that used to land in
# the "M10"/"M20" band was priced against a nonexistent SKU, and nodes that
# should have landed in M2/M3/M4 were always overcharged as M5.
_MEMORYSTORE_TIER_MAX_GIB = _gcp_cfg.get("memorystore_tier_max_gib", {"M1": 4, "M2": 10, "M3": 35, "M4": 100, "M5": 300})

_MEMORYSTORE_TIERS_CACHE = None


def _discover_memorystore_tiers():
    """Scan the real bundled Memorystore catalog for every distinct
    "Redis Capacity {Basic,Standard} M*" tier that actually exists.
    Returns a list of (cache_tier, size_tier, max_gib) sorted by max_gib.
    """
    global _MEMORYSTORE_TIERS_CACHE
    if _MEMORYSTORE_TIERS_CACHE is not None:
        return _MEMORYSTORE_TIERS_CACHE

    pat = re.compile(r"^Redis Capacity (Basic|Standard) (M\d+)\b")
    found = set()
    try:
        services = _load_services()
        service_id = services.get(GCP_MEMORYSTORE)
        sku_file = os.path.join(DATA_DIR, "skus", f"{service_id}.json.gz") if service_id else None
        if sku_file and os.path.exists(sku_file):
            skus = _load_sku_file(sku_file)
            for sku in skus:
                desc = (sku.get("description") or "").strip()
                m = pat.match(desc)
                if not m:
                    continue
                found.add((m.group(1), m.group(2)))
    except Exception as e:
        print(f"WARNING: _discover_memorystore_tiers catalog scan failed ({e}); falling back to "
              f"empty candidate set — ElastiCache sizing will find nothing", file=sys.stderr)

    result = []
    for cache_tier, size_tier in found:
        max_gib = _MEMORYSTORE_TIER_MAX_GIB.get(size_tier)
        if max_gib is None:
            print(f"WARNING: catalog Memorystore tier {size_tier!r} has no GiB classification — "
                  f"add it to _MEMORYSTORE_TIER_MAX_GIB or it will never be considered when sizing "
                  f"ElastiCache rows", file=sys.stderr)
            continue
        result.append((cache_tier, size_tier, max_gib))
    result.sort(key=lambda x: x[2])
    _MEMORYSTORE_TIERS_CACHE = result
    return result


def _cheapest_memorystore_tier(cache_tier, ram_gib, region):
    """Pick the cheapest real Memorystore tier at the given guarantee tier
    (Basic/Standard — never crossed, that's the HA guarantee already
    correctly detected via deployment_option) whose capacity covers ram_gib.
    Returns (sku_name, size_tier) or (None, None) if no real tier covers it."""
    for tier, size_tier, max_gib in _discover_memorystore_tiers():
        if tier == cache_tier and max_gib >= ram_gib:
            return f"Redis Capacity {cache_tier} {size_tier}", size_tier
    return None, None


# Memorystore for Redis Cluster capacity ladder (§4.21, M10 node-to-node retarget).
# Official GCP docs: cloud.google.com/memorystore/cluster/pricing
# Ascending capacity: pick cheapest node whose capacity >= ElastiCache node RAM.
_REDIS_CLUSTER_NODES = [
    (1.4, "Redis Cluster Node Shared Core Nano"),
    (6.5, "Redis Cluster Node Standard Small"),
    (13.0, "Redis Cluster Node Default"),
    (26.0, "Redis Cluster Node Standard Large"),
    (58.0, "Redis Cluster Node Highmem XLarge"),
    (116.0, "Redis Cluster Node Highmem 2xlarge"),
]


def map_elasticache(rows: list) -> list:
    """ElastiCache for Redis/Memcached → Cloud Memorystore for Redis.

    Billing model: ElastiCache charges per node-hour; Memorystore charges per
    GiBy.h of capacity.  unit_multiplier = RAM_GiB converts node-hours into
    GiBy.h so the catalog rate applies directly.

    Tier: `deployment_option` (the same CUR column already used for RDS
    Multi-AZ detection — populated generically by ingest.py from
    product/deploymentOption, not an RDS-only field) is checked directly.
    "Multi-AZ" -> Standard HA tier (replicated, automatic failover);
    anything else -> Basic (single-instance). This used to always default
    to Basic regardless of the source's actual replication topology — a
    real Multi-AZ/replication-group source would silently get priced
    against a non-HA target, understating cost for the guarantee the
    customer is actually paying AWS for. When deployment_option itself is
    blank (some CUR formats omit it for ElastiCache specifically), we still
    can't tell — that residual uncertainty is why the confidence ceiling
    stays at 0.80 rather than reaching 1.0, not because the check isn't
    attempted.
    """
    out = []
    for r in rows:
        region = r.get("gcp_region")

        ut_raw = (r.get("usage_type") or "").strip()
        op_raw = (r.get("operation") or "").strip()
        combined_blob = f"{r.get('product') or ''} {ut_raw} {op_raw}".lower()

        # 1. Serverless ElastiCache (data-stored & ECPU)
        if "serverless" in combined_blob:
            is_ecpu = "ecpu" in combined_blob or "request" in combined_blob
            if is_ecpu:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_MEMORYSTORE,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "cache",
                    "strategy":           "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         region,
                    "projection_note":    ("ElastiCache Serverless ECPU (ElastiCache Processing Units) — "
                                           "no direct per-operation equivalent on Cloud Memorystore; "
                                           "passthrough at AWS cost with architecture review recommended"),
                    "passthrough_reason": "no_gcp_equivalent",
                    "mapping_confidence": 0.70,
                })
                continue
            else:
                # Data-stored: charges per GB-hr ($0.125 Redis/Memcached, $0.084 Valkey).
                # Map 1:1 to Cloud Memorystore for Redis Capacity Basic M1 (GiBy.h).
                sku_id = resolve_sku(GCP_MEMORYSTORE, "Redis Capacity Basic M1", region)
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_MEMORYSTORE,
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Redis Capacity Basic M1",
                    "component":          "cache",
                    "strategy":           "map" if sku_id else "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         region,
                    "projection_note":    ("ElastiCache Serverless data stored → Cloud Memorystore for Redis Capacity Basic (GiBy.h)"
                                           + _no_rate_suffix(sku_id, region)),
                    "mapping_confidence": 0.80 if sku_id else 0.65,
                })
                continue

        # 2. Backup / Snapshot storage ($0.085/GB-mo on AWS)
        if re.search(r"backup|snapshot", combined_blob):
            sku_id = resolve_sku(GCP_MEMORYSTORE, "Backups", region)
            # AWS CUR reports backups in GB-Mo or GB-Hours. Unit multiplier converts to GBy.h (1 GB-mo = 730 GB-h).
            unit_lower = (r.get("unit") or "").lower()
            mult = 730.0 if ("mo" in unit_lower or "month" in unit_lower) else 1.0
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_MEMORYSTORE,
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       "Memorystore for Redis Cluster: Backups",
                "component":          "backup",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    mult,
                "gcp_region":         region,
                "projection_note":    (f"ElastiCache backup/snapshot storage → Cloud Memorystore for Redis Backups ($0.00011111/GB-h; "
                                       f"cloud.google.com/memorystore)" + _no_rate_suffix(sku_id, region)),
                "mapping_confidence": 0.85 if sku_id else 0.70,
            })
            continue

        # 3. Memcached nodes: map → Memorystore for Memcached (Custom RAM M1/M2) + deprecation disclosure
        # Cloud Memorystore for Memcached is live/billable on GCP (shutting down 2029-01-31; migrate to Valkey).
        if "memcached" in combined_blob:
            ram = _elasticache_ram(r)
            if ram is None:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_MEMORYSTORE_MEMCACHED,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       "Custom RAM M1",
                    "component":          "cache",
                    "strategy":           "passthrough",
                    "unit_multiplier":    1.0,
                    "gcp_region":         region,
                    "projection_note":    ("ElastiCache for Memcached → Cloud Memorystore for Memcached; "
                                           "node RAM unknown (instance_type missing from CUR) — passthrough at cost parity; "
                                           "GCP deprecation: Memcached shuts down 2029-01-31; recommended migration to Valkey"),
                    "passthrough_reason": "unresolved_sku",
                    "mapping_confidence": 0.50,
                })
                continue

            # Memorystore for Memcached bills BOTH per-vCPU (Custom Core $0.05/vCPU-h) AND per-GiB
            # (Custom RAM $0.0044 ≤4 GiB / $0.0089 larger). Emit BOTH legs — a RAM-only mapping
            # under-projects a Memcached node by ~45-50% (the Core leg is often the larger half).
            # Tier M1 if <= 4 GiB else M2 (applies to both Core and RAM SKUs).
            tier = "M1" if ram <= 4.0 else "M2"
            # Derive vCPU from the node type (strip the "cache." prefix → EC2 spec table).
            _t_blob = f"{r.get('instance_type') or ''} {r.get('usage_type') or ''} {r.get('operation') or ''}".lower()
            _tm = re.search(r"cache\.([a-z0-9]+\.[a-z0-9]+)", _t_blob)
            _vcpu = (_EC2_TYPES_FOR_VCPU.get(_tm.group(1)) or {}).get("vcpus") if _tm else None
            depr = "GCP deprecation: Memcached shuts down 2029-01-31; recommended migration to Valkey"

            ram_pat = f"Custom RAM {tier}"
            ram_sku = resolve_sku(GCP_MEMORYSTORE_MEMCACHED, ram_pat, region)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_MEMORYSTORE_MEMCACHED,
                "gcp_sku_id":         ram_sku if ram_sku else None,
                "gcp_sku_name":       ram_pat,
                "component":          "ram",
                "strategy":           "map" if ram_sku else "passthrough",
                "unit_multiplier":    ram,
                "gcp_region":         region,
                "projection_note":    (f"ElastiCache for Memcached node (RAM leg) → Cloud Memorystore for Memcached ({ram_pat}); "
                                       f"node RAM={ram:.2f} GiB → ×{ram:.2f} (GiBy.h); {depr}"
                                       + _no_rate_suffix(ram_sku, region)),
                "mapping_confidence": 0.85 if ram_sku else 0.70,
            })
            if _vcpu:
                core_pat = f"Custom Core {tier}"
                core_sku = resolve_sku(GCP_MEMORYSTORE_MEMCACHED, core_pat, region)
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_MEMORYSTORE_MEMCACHED,
                    "gcp_sku_id":         core_sku if core_sku else None,
                    "gcp_sku_name":       core_pat,
                    "component":          "core",
                    "strategy":           "map" if core_sku else "passthrough",
                    "unit_multiplier":    float(_vcpu),
                    "gcp_region":         region,
                    "projection_note":    (f"ElastiCache for Memcached node (vCPU leg) → Cloud Memorystore for Memcached ({core_pat}); "
                                           f"{_vcpu} vCPU → ×{_vcpu} ($0.05/vCPU-h); {depr}"
                                           + _no_rate_suffix(core_sku, region)),
                    "mapping_confidence": 0.85 if core_sku else 0.70,
                })
            continue

        prod_low = (r.get("product") or "").lower()
        pc_low = (r.get("product_code") or "").lower()
        is_dax = "dax" in prod_low or "dynamodb accelerator" in prod_low or "dax" in pc_low
        is_memdb = "memorydb" in prod_low or "memorydb" in pc_low

        ram = _elasticache_ram(r)
        deployment_raw = (r.get("deployment_option") or "").strip().lower()
        # MemoryDB is an inherently durable Multi-AZ primary database with a transaction log;
        # it MUST map to Standard HA tier (never Basic).
        is_ha = (deployment_raw == "multi-az") or is_memdb
        cache_tier = "Standard" if is_ha else "Basic"
        # deployment_option itself absent (not just "Single-AZ") means CUR gave
        # no topology signal at all for this row — genuine ambiguity, same
        # category as OpenSearch's "no application-context in CUR" situation,
        # so it gets the same 70% confidence ceiling CLAUDE.md §6 already
        # established for that case, rather than a higher confidence that
        # implies we actually know the topology.
        has_deployment_signal = bool(deployment_raw)

        if ram is None:
            # Can't determine node size — passthrough with correct GCP label
            if is_dax:
                sku_name = "Redis Capacity Basic M1"
                note = ("DynamoDB Accelerator (DAX) → Memorystore for Redis; node RAM unknown "
                        "(instance_type missing from CUR) — passthrough at cost parity")
            elif is_memdb:
                sku_name = "Redis Capacity Standard M1"
                note = ("Amazon MemoryDB → Memorystore for Redis Standard HA; node RAM unknown "
                        "(instance_type missing from CUR) — passthrough at cost parity")
            else:
                sku_name = "Redis Cluster Node Default"
                note = ("ElastiCache → Memorystore for Redis Cluster; node RAM unknown "
                        "(instance_type missing from CUR) — passthrough at cost parity")
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_MEMORYSTORE,
                "gcp_sku_id":         None,
                "gcp_sku_name":       sku_name,
                "component":          "cache",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    note,
                "passthrough_reason": "unresolved_sku",
                "mapping_confidence": 0.50,
            })
            continue

        if is_dax or is_memdb:
            # DAX / MemoryDB preserve legacy capacity-tier pricing (per-GiBy.h, multiplier=ram)
            sku_name, size_tier = _cheapest_memorystore_tier(cache_tier, ram, region)
            if sku_name is None:
                tiers = _discover_memorystore_tiers()
                largest = max((t for t in tiers if t[0] == cache_tier), key=lambda t: t[2], default=None)
                size_tier = largest[1] if largest else "M1"
                sku_name = f"Redis Capacity {cache_tier} {size_tier}"
            sku_id = resolve_sku(GCP_MEMORYSTORE, sku_name, region)
            strategy = "map" if sku_id else "passthrough"
            is_assump = False
            assump_text = None
            if is_dax:
                is_assump = True
                assump_text = f"dax_node_gib={ram:g}"
                note = (f"DynamoDB Accelerator (DAX) node-hours → Memorystore for Redis Basic ({sku_name}); "
                        f"node RAM={ram:.2f} GiB via assumption {assump_text} → unit_multiplier={ram:.2f} (GiBy.h)")
            else:  # is_memdb
                itype = (r.get("instance_type") or "").strip()
                parsed = parse_instance(itype) if itype else None
                has_real_sizing = bool((parsed and parsed.get("ram_gb")) or r.get("instance_ram_gb") or (itype and itype.lower() in _ELASTICACHE_RAM_GIB))
                if has_real_sizing:
                    note = (f"Amazon MemoryDB node-hours → Memorystore for Redis Standard HA ({sku_name}); "
                            f"node RAM={ram:.2f} GiB (from instance type {itype}); "
                            f"durable Multi-AZ primary database guarantee preserved (never downgraded to Basic)")
                else:
                    is_assump = True
                    assump_text = f"memorydb_node_gib={ram:g}"
                    note = (f"Amazon MemoryDB node-hours → Memorystore for Redis Standard HA ({sku_name}); "
                            f"node RAM={ram:.2f} GiB via assumption {assump_text} → unit_multiplier={ram:.2f} (GiBy.h); "
                            f"durable Multi-AZ primary database guarantee preserved (never downgraded to Basic)")
            res_row = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_MEMORYSTORE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       sku_name,
                "component":          "cache",
                "strategy":           strategy,
                "unit_multiplier":    ram,
                "gcp_region":         region,
                "projection_note":    note + (_no_rate_suffix(sku_id, region) if not sku_id else ""),
                "mapping_confidence": 0.85 if has_deployment_signal else 0.70,
                "is_assumption":      is_assump,
                "assumption":         assump_text,
            }
            if strategy == "passthrough":
                res_row["passthrough_reason"] = "unresolved_sku"
            out.append(res_row)
            continue

        # Best-Fit Target Selection for Redis burstable nodes (WORKORDER_best_fit_target_selector §5.1):
        # A burstable, single-node (non-HA) ElastiCache node has no burstable tier on
        # Memorystore for Redis (dedicated per-GiB capacity → ~2x over-projection).
        # Memorystore for Valkey's Shared Core Nano node is the like-for-like burstable
        # fit at ~half the per-GiB cost. Gated on regional availability; never silently
        # self-hosts. Verified: cloud.google.com/memorystore/docs/valkey/pricing
        is_burstable = bool(re.search(r"\bt[234]g?\b",
                                      f"{r.get('instance_type') or ''} {r.get('usage_type') or ''}",
                                      re.IGNORECASE))
        if (is_burstable and not is_ha
                and is_managed_service_available("memorystore.googleapis.com", region)):
            try:
                valkey_sku = resolve_sku(GCP_MEMORYSTORE, "Redis Cluster Node Shared Core Nano", region)
            except Exception:
                valkey_sku = None
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_MEMORYSTORE_VALKEY,
                "gcp_sku_id":         str(valkey_sku) if valkey_sku else None,
                "gcp_sku_name":       "Shared Core Nano Node",
                "component":          "cache",
                "strategy":           "map" if valkey_sku else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    (
                    f"Selected Memorystore for Valkey (Shared Core Nano Node; best-fit for "
                    f"burstable {r.get('instance_type') or 't-family'} node — no burstable "
                    f"Redis tier). Priced from the catalog's Redis Cluster Shared Core Nano "
                    f"SKU (no separate Valkey SKU bundled). Alternatives considered: "
                    f"Memorystore for Redis Cluster Standard Small"),
                "mapping_confidence": 0.85 if has_deployment_signal else 0.70,
                "is_assumption":      False,
                "assumption":         None,
            })
            continue

        # Plain ElastiCache Redis / Valkey node -> Memorystore for Redis Cluster (§4.21, M10 retarget).
        # Node-to-node matching: pick the cheapest Redis Cluster node whose capacity >= node RAM.
        # Allow ~5% tolerance for binary GiB vs decimal GB / AWS nominal RAM overheads
        # (e.g. cache.m5.2xlarge is 26.04 GiB, cache.r5.large is 13.07 GiB matching 13.0 GB node).
        # unit_multiplier = 1.0 (AWS bills primary and each replica as separate NodeUsage rows — no HA multiplier).
        chosen_node_desc = None
        chosen_capacity = None
        for cap, node_desc in _REDIS_CLUSTER_NODES:
            if (cap * 1.05) >= ram:
                chosen_node_desc = node_desc
                chosen_capacity = cap
                break

        is_ceiling = False
        if chosen_node_desc is None:
            chosen_capacity, chosen_node_desc = _REDIS_CLUSTER_NODES[-1]
            is_ceiling = True

        sku_id = resolve_sku(GCP_MEMORYSTORE, rf"^{re.escape(chosen_node_desc)}", region)
        strategy = "map" if sku_id else "passthrough"
        engine_name = "Valkey" if "valkey" in combined_blob else "Redis"

        if not is_ceiling:
            note = (
                f"ElastiCache for {engine_name} node ({ram:.2f} GiB) → Memorystore for Redis Cluster "
                f"({chosen_node_desc}, {chosen_capacity:g} GB capacity); 1:1 node mapping "
                f"(replicas/Multi-AZ are separate CUR NodeUsage rows — no HA multiplier); "
                f"corrects legacy per-GiBy.h 2–3× over-projection"
            )
        else:
            note = (
                f"ElastiCache for {engine_name} node ({ram:.2f} GiB) → Memorystore for Redis Cluster "
                f"({chosen_node_desc}, {chosen_capacity:g} GB capacity ceiling; node RAM exceeds largest "
                f"single node — Redis Cluster shards across nodes, 116 GB node used as ceiling interim); "
                f"1:1 node mapping (replicas/Multi-AZ are separate CUR NodeUsage rows); "
                f"corrects legacy per-GiBy.h 2–3× over-projection"
            )

        res_row = {
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        GCP_MEMORYSTORE,
            "gcp_sku_id":         str(sku_id) if sku_id else None,
            "gcp_sku_name":       chosen_node_desc,
            "component":          "cache",
            "strategy":           strategy,
            "unit_multiplier":    1.0,
            "gcp_region":         region,
            "projection_note":    note + (_no_rate_suffix(sku_id, region) if not sku_id else ""),
            "mapping_confidence": 0.85 if has_deployment_signal else 0.70,
            "is_assumption":      False,
            "assumption":         None,
        }
        if strategy == "passthrough":
            res_row["passthrough_reason"] = "no_rate_in_region"
        out.append(res_row)
    return out


# Redshift node-type → BigQuery Standard Edition slot-hour conversion table.
# Edit data/instance-specs.json → redshift_slot_map to add new node types.
#
# CONFIRMED REAL: the claim this table was previously documented with — "sourced
# from AWS/BigQuery's own published migration-guide capacity recommendations" —
# does NOT hold up. Checked both primary sources directly:
#   - AWS's own RA3/DC2 node spec table (docs.aws.amazon.com/redshift/latest/
#     mgmt/working-with-clusters.html) publishes vCPU/RAM/slices per node, but
#     no BigQuery-slot equivalence of any kind (AWS has no reason to publish one).
#   - Google's own BigQuery slots doc (docs.cloud.google.com/bigquery/docs/slots)
#     defines a slot as "a virtual compute unit" and explicitly does NOT state a
#     vCPU or RAM equivalent — Google deliberately does not publish one, since
#     BigQuery's Dremel execution model isn't node-for-node comparable to a
#     Redshift MPP cluster. No official Redshift-node → BigQuery-slot migration
#     table exists at either vendor.
#   - This table's own numbers are internally inconsistent with that unstated
#     assumption anyway: dividing each slot count by AWS's published vCPU count
#     gives ~125 slots/vCPU for every RA3 size (250/2, 500/4, 1500/12, 6000/48)
#     but 250 slots/vCPU for DC2 (500/2, 4000/32) — the same 2-vCPU node type
#     (dc2.large vs ra3.large) getting a 2x different slots-per-vCPU ratio, with
#     no documented reason, is not what a real sourced table would look like.
#   - Independent estimates for BigQuery's own slot-to-vCPU ratio (not official,
#     but load-bearing here since no official one exists) cluster around 0.5
#     vCPU per slot — i.e. ~2 slots/vCPU — roughly 60x smaller than this table's
#     ~125 slots/vCPU. A real-world Redshift→BigQuery sizing case study (100TB
#     workload, 6× ra3.4xlarge ≈ 600 BQ Enterprise slots) independently implies
#     ~100 slots per ra3.4xlarge node, ~15x smaller than this table's 1500.
#   - Confirmed on a real job: this table's 1500 slots/ra3.4xlarge produced a
#     +$10,763/mo (1761%) overprojection on ordinary node-hour rows, and (via a
#     separate seconds/hours unit bug layered on top) a $75.5M/mo phantom charge
#     on a Concurrency Scaling row — see the "APS3-CS:" check above.
#
# Given no authoritative source exists and every independent cross-check says
# this table overstates slots-per-node by 15-60x, these numbers are kept ONLY
# as a rough scale reference (still used to size the ballpark shown in the
# projection_note); the actual pricing decision below no longer trusts them
# enough to emit a confident "map" strategy — see the on-demand branch further
# down, which now passthroughs with a loud caveat instead, same treatment this
# function already gives the Reserved-Instance case for the identical reason
# (CLAUDE.md: never claim precision the evidence doesn't support).
_REDSHIFT_SLOT_MAP = _inst_cfg.get("redshift_slot_map", {
    "dc2.large": 500, "dc2.8xlarge": 4000,
    "ds2.xlarge": 500, "ds2.8xlarge": 4000,
    "ra3.large": 250, "ra3.xlplus": 500,
    "ra3.4xlarge": 1500, "ra3.16xlarge": 6000,
})
# Every entry in this table is unsourced (see block above) — all node types are
# now treated as estimated, not just ra3.large.
_REDSHIFT_SLOT_ESTIMATED = set(_REDSHIFT_SLOT_MAP.keys())
# Both of these were wrong against the real bundled catalog — confirmed live:
# "Standard Edition Slot Hour" matches nothing at all (the real per-region SKU
# is "BigQuery Standard Edition for <City> (<region>)", and it's billed under
# a SEPARATE service, "BigQuery Reservation API", not the base "BigQuery"
# service at all — every Redshift node-hour row silently failed to resolve a
# rate in every region, not just one). "Active Storage" was also wrong — the
# real storage SKU is "Active Logical Storage".
GCP_BIGQUERY_RESERVATION = "BigQuery Reservation API"

# Redshift COMPUTE (provisioned node-hours + Serverless RPU) has NO deterministic GCP
# equivalent. Neither AWS nor Google publishes a node/RPU -> BigQuery-slot ratio (both
# vendors' pricing docs checked directly, 2026-12). A prior assumed ratio
# (unit_multiplier=1500 / "1 RPU ~= 128 slots") produced a confirmed +1761%
# overprojection and, stacked with a Concurrency-Scaling seconds/hours bug, a
# $75.5M/mo phantom charge. Compute therefore passes through at AWS cost. The note below
# also records what IS verified and deterministically mapped elsewhere in this function.
_REDSHIFT_COMPUTE_PASSTHROUGH_NOTE = (
    "Redshift compute (provisioned node-hour / Serverless RPU) -> passthrough at AWS cost. "
    "VERIFIED: no official AWS or Google node/RPU-to-BigQuery-slot equivalence exists (both "
    "vendors' pricing pages checked directly, 2026-12); an assumed ratio previously caused a "
    "+1761% / $75.5M-per-month phantom charge, so compute is carried as honest passthrough. "
    "Candidate sizing models: BigQuery Editions committed slots (Editions autoscaling or on-demand analysis) "
    "vs on-demand query pricing ($/TiB). Utilization not in CUR. "
    "VERIFIED deterministic Redshift mappings handled elsewhere: RMS managed storage -> BigQuery "
    "Active Logical Storage; Spectrum (per-TB scanned) -> BigQuery on-demand analysis; "
    "Concurrency Scaling free tier -> $0. Source: cloud.google.com/bigquery/pricing"
)
_BQ_SLOT_SKU      = "BigQuery Standard Edition for"
_BQ_STORAGE_SKU   = "Active Logical Storage"


def map_redshift(rows):
    """Redshift → BigQuery deterministic mapping.

    Node-hours: converted to BigQuery Standard Edition slot-hours using
    _REDSHIFT_SLOT_MAP (slots per node). RA3 ManagedStorage → BQ active storage.
    Serverless RPU → BQ slot-hours at 128 slots/RPU. Backups → passthrough.
    Unknown instance types → passthrough with a note.
    """
    out = []
    for r in rows:
        ut  = (r.get("usage_type") or "").lower()
        op  = (r.get("operation")  or "").lower()
        gcp_region = r.get("gcp_region")
        blob = f"{ut} {op} {(r.get('product') or '').lower()}"

        # Spectrum: per-TB scanned -> BigQuery on-demand analysis (rate from service_specs.json)
        if re.search(r"spectrum|scannedbytes|bytes[- ]scanned", blob, re.IGNORECASE):
            _rs_spec = {}
            try:
                _rs_cts = (_cfg("service_specs") or {}).get("redshift", {}).get("charge_types", [])
                _rs_spec = next((c.get("gcp_target", {}) for c in _rs_cts if c.get("id") == "redshift_spectrum"), {})
            except Exception:
                _rs_spec = {}
            _spec_sku_name = _rs_spec.get("sku_name", "Analysis")
            _spec_svc = _rs_spec.get("service", "BigQuery")
            _tb_to_tib = float(_rs_spec.get("tb_to_tib", 0.9095))
            _rate_tib = _rs_spec.get("rate_usd_tib")
            _src_url = _rs_spec.get("source", "cloud.google.com/bigquery/pricing")

            sku_id = _strict_resolve_sku(_spec_svc, rf"^{re.escape(_spec_sku_name)}\b", gcp_region)
            unit_lower = (r.get("unit") or "").lower()
            if "gb" in unit_lower or "gib" in unit_lower:
                mult = _tb_to_tib / 1000.0
            elif "tb" in unit_lower or "tib" in unit_lower:
                mult = _tb_to_tib
            elif "byte" in unit_lower:
                mult = 1.0 / (1024.0 ** 4)
            else:  # default TB
                mult = _tb_to_tib

            _rate_tag = f" (${_rate_tib}/TiB processed)" if _rate_tib is not None else ""
            note = (
                f"Redshift Spectrum (per-TB scanned) -> {_spec_svc} on-demand analysis{_rate_tag}. "
                f"Unit converted from decimal TB to binary TiB (x{_tb_to_tib}). Source: {_src_url}"
            )
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        _spec_svc,
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       _spec_sku_name,
                "component":          "analysis",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.85,
            }
            if sku_id:
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        # Concurrency Scaling ("APS3-CS:ra3.4xlarge") → free credit portion to ignore ($0);
        # overage beyond free credits to passthrough review.
        if re.search(r'\bcs:', ut) or "concurrencyscaling" in blob:
            cost = float(r.get("aws_amortized_cost") or 0.0)
            if cost <= 0.01:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "BigQuery",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "compute",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    ("Redshift Concurrency Scaling free tier -> $0 on GCP. "
                                           "BigQuery dynamic slot autoscaling handles burst capacity "
                                           "within reservations with no separate burst charge. "
                                           "Source: cloud.google.com/bigquery/pricing"),
                    "mapping_confidence": 0.95,
                })
            else:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "BigQuery",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "compute",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    ("Redshift Concurrency Scaling (per-second burst capacity) — "
                                           "no BigQuery equivalent charge (BQ Editions autoscaling dynamically "
                                           "scales slots within the reservation, no separate burst SKU); "
                                           "passthrough at cost parity. Source: cloud.google.com/bigquery/pricing"),
                    "mapping_confidence": 0.60,
                })
            continue

        # Backup and snapshot rows → passthrough (no BQ equivalent charge)
        if "backup" in blob or "snapshot" in blob:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "BigQuery",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "backup",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("Redshift backup/snapshot — no BigQuery equivalent charge; "
                                       "passthrough at cost parity. Table snapshots/retention policy review. "
                                       "Source: cloud.google.com/bigquery/pricing"),
                "mapping_confidence": 0.70,
            })
            continue

        # RA3 ManagedStorage → BigQuery active storage ($0.02/GB-mo).
        # AWS usage_type can be "APS3-RMS:ra3.4xlarge" where "RMS" = Redshift
        # Managed Storage; also matches "ManagedStorage" literal and "rms"
        # abbreviation. PDF-format bills carry "RMS" in `product` instead of
        # `usage_type` (confirmed real: product="Amazon Redshift APS3-RMS:
        # ra3.4xlarge" with usage_type blank) — checking `ut` alone missed
        # this, letting a GB-Mo storage row fall through to the node-hour/
        # slot-hour conversion path below instead of the correct storage SKU.
        if "managedstorage" in ut or "managed storage" in blob or re.search(r'\brms\b', blob):
            sku_id = resolve_sku("BigQuery", _BQ_STORAGE_SKU, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "BigQuery",
                "gcp_sku_id":         None,
                "gcp_sku_name":       _BQ_STORAGE_SKU,
                "component":          "storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("Redshift RA3 ManagedStorage → BigQuery Active Logical Storage. "
                                       "Source: cloud.google.com/bigquery/pricing" + _no_rate_suffix(sku_id, gcp_region)),
                "mapping_confidence": 0.80,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        # Serverless RPU hours -> passthrough (no deterministic RPU->slot equivalence)
        if "serverless" in blob or re.search(r"\brpu\b", ut):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "BigQuery",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "compute",
                "strategy":           "passthrough",
                "passthrough_reason": "no_deterministic_compute_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    _REDSHIFT_COMPUTE_PASSTHROUGH_NOTE
                                      + " GCP equivalent would be BigQuery Editions autoscaling or on-demand analysis.",
                "mapping_confidence": 0.50,
            })
            continue

        # Node-hour rows (provisioned RA3/DC2/etc.) and any unrecognized Redshift row ->
        # passthrough. No deterministic node->slot equivalence exists (see
        # _REDSHIFT_COMPUTE_PASSTHROUGH_NOTE); mapping via an assumed ratio previously
        # caused a +1761% / $75.5M-per-month phantom charge.
        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        GCP_BIGQUERY_RESERVATION,
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "compute",
            "strategy":           "passthrough",
            "passthrough_reason": "no_deterministic_compute_equivalent",
            "unit_multiplier":    1.0,
            "gcp_region":         gcp_region,
            "projection_note":    _REDSHIFT_COMPUTE_PASSTHROUGH_NOTE,
            "mapping_confidence": 0.40,
        })
    return out


def map_cloudwatch(rows):
    out = []
    for r in rows:
        ut = (r.get("usage_type") or "").lower()
        op = (r.get("operation") or "").lower()
        prod = (r.get("product") or "").lower()
        gcp_region = r.get("gcp_region")
        p_unit = (r.get("unit") or "").lower()

        # Dashboard charges: GCP Cloud Monitoring has no per-dashboard fee.
        # DashboardHour rows map to $0 (ignore) — NOT passthrough — so they
        # don't carry the AWS cost through and over-project.
        # PDF bills have empty usage_type with the charge info embedded in the
        # product field ("AmazonCloudWatch DashboardHour") — check all three.
        dash_blob = f"{prod} {ut} {op}"
        is_dashboard = "dashboard" in dash_blob

        # Alarms: same free-tier story as Dashboards — GCP Cloud Monitoring
        # alerting policies carry no per-alarm-metric-month charge, so this
        # is a genuine $0 GCP cost, not merely a unit-incompatible passthrough.
        # Previously these fell through to the generic count-based-unit
        # passthrough at the bottom of this function (same bucket as ordinary
        # API-call/query charges), which kept the full AWS cost on the GCP
        # side instead of showing the real $0 — understating the actual
        # migration saving. Detected the same way as Dashboards (PDF bills
        # carry the signal in product/operation, not usage_type).
        is_alarm = "alarm" in dash_blob

        # CloudWatch control-plane API requests (describe/list/get-type calls,
        # billed AWS-side at $0.01/1,000 requests beyond the free tier): GCP
        # Cloud Monitoring has no billable SKU for its own API calls at all —
        # same free-tier story as Alarms/Dashboards above, not a genuine
        # unit-incompatible passthrough. Previously fell to the generic
        # count-based-unit passthrough at the bottom of this function,
        # keeping the full AWS cost on the GCP side instead of showing the
        # real $0. Detected by the AWS per-1,000-requests billing shape
        # itself (dynamic — matches the real rate description text, not a
        # hardcoded row) rather than usage_type, since PDF bills carry this
        # signal only in `operation`/`product`, same as Alarms/Dashboards.
        is_api_requests = bool(re.search(r"per\s*1,?000\s*requests?", op, re.IGNORECASE))

        # CloudWatch Database Insights (usage_type "CW:DatabaseInsights-vCPU-
        # Hours", e.g. "Aurora-MySQL:Provisioned"): AWS bills this per vCPU-
        # hour of the monitored DB instance ($0.0125/vCPU-hr observed). GCP's
        # equivalent capability — Cloud SQL Query Insights — has no matching
        # billable SKU anywhere in the catalog (confirmed by sweeping every
        # Cloud SQL SKU whose description mentions query/diagnostics/
        # performance/monitoring — the only hits are ordinary compute-tier
        # vCPU SKUs, not a separate insights surcharge); it's bundled into the
        # base instance price at $0 extra. Unlike custom metrics above, this
        # doesn't depend on unknowable ingestion volume — it's a flat, fully-
        # disclosed per-vCPU-hour AWS-only charge with a confirmed-free GCP
        # counterpart, so $0 here isn't a hedge, it's the real answer.
        is_db_insights = "databaseinsights" in dash_blob.replace(" ", "").replace("-", "")

        # CloudWatch custom metrics (billed AWS-side per metric-month): GCP
        # Cloud Monitoring bills custom-metric ingestion by INGESTED VOLUME
        # (MiB/month), not per-metric-count, with the first 150 MiB per BILLING
        # ACCOUNT per month free (NOT per-project; verified 2026-11-11 at
        # cloud.google.com/stackdriver/pricing). Unlike Alarms/Dashboards/API-requests above, this is
        # NOT unconditionally free — it depends on real ingestion volume
        # (sample frequency × cardinality × payload size), which a metric
        # COUNT alone can't determine. Rather than either (a) leaving this
        # in the generic passthrough bucket, silently carrying the full AWS
        # cost as if GCP charged the same for a completely different billing
        # unit, or (b) fabricating a byte-per-metric conversion factor this
        # codebase has no verified source for, mark it $0 with an explicit,
        # disclosed assumption the reader can act on: normal per-metric
        # counts in the tens-to-hundreds range are far below 150 MiB/month
        # under any realistic sampling rate, but a customer with unusually
        # high-frequency or high-cardinality custom metrics should verify
        # actual ingested volume against the real GCP free-tier threshold.
        # Detection previously only matched literal "metric month"/"metricmonth" text
        # in `operation` — but the real AWS CUR shape for this charge is usage_type
        # "...CW:MetricMonitorUsage" + operation "MetricStorage" (verified against the
        # raw CUR pricing description: "$0.30 per metric-month for the first 10,000
        # metrics"), which never contains that literal phrase. The regex-only check
        # silently missed every genuine custom-metrics row and let them fall through
        # to the generic count-based passthrough below (carrying the full AWS cost
        # forward as if it were a GCP charge) — confirmed on job 6a561187 where an
        # 11,764-metric / $3,013 row was misrouted this way. Match on the actual
        # usage_type/operation signature first; keep the description-text regex
        # (checked against dash_blob, not just `op`) as a fallback for PDF bills
        # whose usage_type is empty.
        is_custom_metrics = (
            ("metricmonitorusage" in ut and op == "metricstorage")
            or bool(re.search(r"metric.?month", dash_blob, re.IGNORECASE))
        ) and not is_alarm

        # PutLogEvents = pure log ingestion (not multi-component CloudWatch).
        # Checked against dash_blob (product+usage_type+operation), not just
        # `op` alone — confirmed real bug this fixes: for PDF-format bills,
        # "PutLogEvents" appears in `product` ("AmazonCloudWatch
        # PutLogEvents") but NOT in `operation` (which only carries the
        # pricing-description text, e.g. "$0.67 per GB custom log data
        # ingested..."). Checking `op` alone always missed these rows on PDF
        # bills, so is_putlogevents was silently False for genuine ingestion
        # rows — and combined with those same rows' `pricing_unit` being
        # mislabeled "GB-Mo" upstream (a separate ingest data-quality issue),
        # they fell into the MONTHLY STORAGE branch below instead of
        # ingestion, pricing at the ~$0.01/GiBy storage rate instead of the
        # correct ~$0.50/GiBy ingestion rate — a ~50x undercount.
        is_putlogevents = "putlogevents" in dash_blob

        # CloudWatch log delivery to S3/Firehose/Lambda is charged at $0.335/GB on
        # AWS. GCP Cloud Logging log export to any destination (GCS, Pub/Sub,
        # BigQuery) is FREE — the Log Router doesn't charge for routing. Setting
        # this to ignore (not passthrough) surfaces the real $0 GCP cost.
        is_log_export = (
            re.search(r"delivered to s3|s3[- ]egress|log.*export|export.*s3"
                      r"|subscription.*filter|delivered to firehose|delivered to kinesis",
                      f"{ut} {op} {prod}", re.IGNORECASE)
        )

        # CloudWatch Synthetics / Canaries (AWS $0.0012/canary-run beyond 100 free):
        # GCP Cloud Monitoring offers synthetic monitors and uptime checks, but the unit
        # models differ (per-run vs per-check-month); passthrough at AWS cost parity.
        is_synthetics = "synthetics" in dash_blob or "canary" in dash_blob

        # CloudWatch Logs Insights (data scanned, ~$0.005/GB on AWS):
        # GCP Cloud Logging Log Analytics includes standard SQL queries at $0 on the
        # bundled tier; BigQuery on-demand analysis charges only apply when querying
        # external linked datasets. Mapping to $0 with disclosure avoids a ~100x
        # over-projection that would occur if priced as log ingestion ($0.50/GiB).
        is_logs_insights = (
            ("datascanned" in dash_blob or "loginsights" in dash_blob or "logs-insights" in dash_blob
             or ("insights" in dash_blob and "log" in dash_blob))
            and not is_db_insights
        )

        # Only map log DATA VOLUME rows to Cloud Logging — those where the billing
        # unit is GB/GiB (ingested bytes) or GB-Mo (storage bytes). Every other
        # CloudWatch row (API calls, queries, metric periods, alarms, dashboard refreshes)
        # is priced in a count unit incompatible with Cloud Logging's $/GiBy.mo rate;
        # multiplying call counts by a GiBy rate inflates by 100x+. Passthrough at AWS cost
        # parity is the safe default until a proper per-unit pricer exists.
        is_log_volume = (
            (
                is_putlogevents
                or ("logbytes" in ut or "logstorage" in ut or "timedstorage" in ut
                    or "logingest" in ut or "logingestion" in ut or "dataingestion" in ut)
                or (("log" in ut or "log" in op or "timedstorage" in ut or "ingestion" in ut)
                    and p_unit in ("gb", "gib", "gb-mo", "giby.mo"))
            )
            and not is_logs_insights
        )

        if is_log_export:
            # CloudWatch Logs delivery to S3/Firehose at $0.335/GB has no GCP equivalent.
            # GCP Cloud Logging routes logs via the Log Router for free — $0 regardless of
            # destination (GCS, Pub/Sub, BigQuery). Setting strategy=ignore surfaces the
            # real $0 GCP cost instead of passthroughing the AWS charge.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Logging",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "log-export",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    "CloudWatch Logs delivery to S3 ($0.335/GB) → GCP Cloud Logging Log Router "
                    "export to GCS is free ($0); Log Router charges $0 on GCP"
                ),
                "mapping_confidence": 0.93,
            }
            out.append(entry)
            continue
        elif is_alarm:
            # GCP Cloud Monitoring alerting policies carry no per-alarm-metric-
            # month charge; $0 on GCP — same free-tier story as Dashboards below.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "alarms",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                # Verified 2026-11-11 against cloud.google.com/stackdriver/pricing:
                # alerting policies are FREE today, but GCP will begin charging for
                # alerting no sooner than 2027-09-01 ($0.35/mo per metric reference +
                # $0.50 per 1M condition points). $0 is correct for bills before that
                # date; re-verify / switch to a priced map for usage months >= 2027-09.
                "projection_note":    (
                    "CloudWatch Alarms → $0 on GCP (Cloud Monitoring alerting policies free "
                    "today). NOTE: GCP will charge for alerting from 2027-09-01 — $0.35/mo per "
                    "metric reference + $0.50/1M condition points (source: cloud.google.com/"
                    "stackdriver/pricing); re-verify before then for bills dated on/after 2027-09"
                ),
                "mapping_confidence": 0.95,
            }
            out.append(entry)
            continue
        elif is_api_requests:
            # GCP Cloud Monitoring has no billable SKU for its own API
            # requests; $0 on GCP — same free-tier story as Alarms/Dashboards.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "api-requests",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                # Verified 2026-11-11 against cloud.google.com/stackdriver/pricing:
                # Monitoring WRITE API calls are free, but READ API calls ARE charged
                # since 2025-10-02 ($0.50/million time series returned, first 1M/billing-
                # account/month free). The AWS unit (per-1,000 requests) doesn't convert
                # cleanly to GCP's per-time-series-returned read billing, and typical
                # control-plane call volumes sit within the 1M free allotment, so $0 is a
                # disclosed free-tier assumption here, not a claim of "no billable SKU".
                "projection_note":    (
                    "CloudWatch API requests → $0 on GCP (assumed within free tier). Cloud "
                    "Monitoring write API is free; read API is chargeable since 2025-10-02 at "
                    "$0.50/M time series returned (first 1M/billing-account/mo free) — source: "
                    "cloud.google.com/stackdriver/pricing. AWS per-1,000-requests unit doesn't "
                    "map cleanly to GCP's per-time-series read billing; verify if read-API volume "
                    "is material"
                ),
                "mapping_confidence": 0.55,
            }
            out.append(entry)
            continue
        elif is_custom_metrics:
            # GCP's real SKU for this (catalog A924-09D0-8854, "Metric Volume", $0.258/
            # $0.151/$0.061 per MiB tiered, 150 MiB/billing-account/month free) bills by INGESTED
            # BYTES, which the AWS CUR never exposes directly (depends on sample
            # frequency and label cardinality, not metric count alone). BUT Google
            # publishes an official, sourced bytes-per-datapoint constant for exactly
            # this conversion (cloud.google.com/stackdriver/observability-pricing-
            # examples, "Metric data charged by bytes ingested", checked 2026-09-30):
            # each scalar data point is 8 bytes, and their own worked example gives
            # 0.33416748 MiB per metric per month at the standard 1-datapoint/minute
            # rate. That rate — not a fabricated one — is what AWS custom metrics
            # default to absent evidence of high-resolution (1-second) publishing, so
            # using it here is a disclosed, sourced assumption, not a guess. For
            # ordinary metric counts (tens-to-hundreds) the 150 MiB/billing-account/month free tier
            # safely absorbs this under the same assumption, so $0 is still a
            # defensible placeholder there. But that free-tier assumption breaks down
            # well before it reaches the thousands, so above that scale this now
            # computes an actual estimated dollar figure via the real SKU instead of
            # either zeroing it or leaving AWS's number as an unexplained placeholder.
            custom_metric_qty = float(r.get("total_usage") or 0.0)
            HIGH_VOLUME_METRIC_THRESHOLD = 1000
            MIB_PER_METRIC_MONTH_AT_1MIN = 0.33416748
            if custom_metric_qty > HIGH_VOLUME_METRIC_THRESHOLD:
                sku_id = resolve_sku("Cloud Monitoring", "Metric Volume", gcp_region)
                est_mib = custom_metric_qty * MIB_PER_METRIC_MONTH_AT_1MIN
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Monitoring",
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Metric Volume" if sku_id else None,
                    "component":          "custom-metrics",
                    "strategy":           "map" if sku_id else "passthrough",
                    "unit_multiplier":    MIB_PER_METRIC_MONTH_AT_1MIN,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        f"CloudWatch custom metrics ({custom_metric_qty:,.0f} metric-months) → "
                        "GCP Cloud Monitoring Metric Volume SKU (A924-09D0-8854), estimated at "
                        f"~{est_mib:,.0f} MiB/month using Google's own published 8-bytes/scalar-"
                        "datapoint rate at standard 1-datapoint/minute resolution (source: cloud."
                        "google.com/stackdriver/observability-pricing-examples) — the same "
                        "assumption AWS's own metric-month billing defaults to absent evidence of "
                        "high-resolution (1-second) publishing. This is an estimate from a "
                        "disclosed, sourced assumption, not AWS's passthrough number — verify "
                        "actual write frequency with the customer if it's known to differ; note "
                        "the tiered rate is blended against this row's raw metric count rather "
                        "than its converted MiB figure (a small, pre-existing limitation of the "
                        "shared tier-blending step), which can overstate this estimate by a few "
                        "percent"
                    ) + _no_rate_suffix(sku_id, gcp_region),
                    "mapping_confidence": 0.55 if sku_id else 0.40,
                }
            else:
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Monitoring",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "custom-metrics",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    (
                        "CloudWatch custom metrics → $0 on GCP: Cloud Monitoring bills custom-"
                        "metric ingestion by volume (first 150 MiB per BILLING ACCOUNT per month "
                        "free, verified 2026-11-11 at cloud.google.com/stackdriver/pricing), not "
                        "per-metric-count like AWS. Assumption: this metric count is well below the "
                        "free-tier volume under normal sampling rates. LIMITATION: this $0 is decided "
                        "per row, but the 150 MiB free tier is a single account-wide pool — many "
                        "individually-small metric rows can collectively exceed it, so verify total "
                        "ingested MiB/month on metric-heavy bills"
                    ),
                    "mapping_confidence": 0.60,
                }
            out.append(entry)
            continue
        elif is_dashboard:
            # GCP Cloud Monitoring has no dashboard charge; $0 on GCP.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "dashboard",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    "CloudWatch DashboardHour → $0 on GCP (Cloud Monitoring includes dashboards free)",
                "mapping_confidence": 0.95,
            }
            out.append(entry)
            continue
        elif is_db_insights:
            # Cloud SQL Query Insights carries no separate per-vCPU-hour SKU —
            # it's included in the base instance price; $0 on GCP.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "db-insights",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    "CloudWatch Database Insights (per-vCPU-hour AWS charge) → $0 on GCP: "
                    "Cloud SQL Query Insights is bundled into the base instance price with no "
                    "separate billable SKU (verified against the full GCP SKU catalog)"
                ),
                "mapping_confidence": 0.90,
            }
            out.append(entry)
            continue
        elif is_synthetics:
            # CloudWatch Synthetics / Canaries (AWS $0.0012/canary-run beyond 100 free):
            # GCP Cloud Monitoring offers synthetic monitors and uptime checks, but the unit
            # models differ (per-run vs per-check-month); passthrough at AWS cost parity.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "synthetics",
                "strategy":           "passthrough",
                "passthrough_reason": "unit_model_mismatch",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    "CloudWatch Synthetics ($0.0012/canary-run) → GCP Cloud Monitoring "
                    "uptime/synthetic checks: unit model mismatch (per-run vs per-check-month); "
                    "passthrough at AWS cost parity"
                ),
                "mapping_confidence": 0.70,
            }
            out.append(entry)
            continue
        elif is_logs_insights:
            # CloudWatch Logs Insights (data scanned, AWS ~$0.005/GB):
            # Cloud Logging Log Analytics includes standard SQL queries at $0 on the
            # bundled tier; BigQuery on-demand analysis charges only apply if querying
            # via external linked datasets. Mapping to $0 with disclosure avoids a ~100x
            # over-projection that would occur if priced as log ingestion ($0.50/GiB).
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Logging",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "log-insights",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    (
                    "CloudWatch Logs Insights (data scanned, AWS ~$0.005/GB) → $0 on GCP "
                    "(Cloud Logging Log Analytics includes search and SQL queries at $0 on the "
                    "standard tier; BigQuery on-demand rates only apply if querying via linked datasets)"
                ),
                "mapping_confidence": 0.85,
            }
            out.append(entry)
            continue
        elif is_log_volume:
            # CloudWatch Logs ingest = $0.50/GB (AWS decimal GB).
            # Cloud Logging ingestion = $0.50/GiB = ~$0.4655/GB — GCP is ~7% CHEAPER
            # than AWS due to the GiB/GB difference (1 GiB = 1.074 GB → $0.50/1.074 = $0.4655/GB).
            #
            # The catalog DOES carry the real ingestion SKU — confirmed by
            # querying data/catalog.duckdb directly: "Log Storage cost"
            # (143F-A1B0-E0BE), despite its misleading name, has tiered_rates
            # (0-50 GiB: free, 50+ GiB: $0.50/GiB) — that IS GCP's real
            # published log-ingestion pricing (50 GiB/project/month free,
            # then $0.50/GiB), with real regional coverage including
            # asia-south1. A prior version of this code assumed no matching
            # catalog SKU existed and injected a hardcoded flat-$0.50/GiB
            # pseudo-SKU instead — resolving the real SKU dynamically is
            # strictly better: it stays accurate across catalog refreshes,
            # and apply_rates.py's tiered-rate blending applies the real
            # 50 GiB free tier per-SKU (based on that SKU's total usage
            # across the bill) instead of ignoring it entirely.
            if is_putlogevents:
                # AWS bills in decimal GB; Cloud Logging is priced per GiB.
                # 1 GB = 1/1.0737 GiB → multiply usage by 0.9313 before applying $0.50/GiB.
                sku_id = resolve_sku("Cloud Logging", "Log Storage cost", gcp_region)
                note = (
                    "CloudWatch PutLogEvents (log ingestion) → Cloud Logging log ingestion "
                    "(catalog SKU 143F-A1B0-E0BE — despite being named 'Log Storage cost', its "
                    "real tiered rate is 0-50 GiB free then $0.50/GiB, GCP's actual ingestion "
                    "pricing); AWS $0.50/GB, 1 GiB = 1.074 GB so GCP is ~7% cheaper per byte"
                ) + _no_rate_suffix(sku_id, gcp_region)
                confidence = 0.92 if sku_id else 0.60
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Logging",
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Log Storage cost",
                    "component":          "logs",
                    "strategy":           "map" if sku_id else "passthrough",
                    "passthrough_reason": None if sku_id else "unresolved_sku",
                    "unit_multiplier":    GB_TO_GIB,  # decimal GB → binary GiB
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": confidence,
                }
            elif p_unit.endswith("-mo") or p_unit.endswith(".mo"):
                # A "-Mo"/"-mo" unit (e.g. "GB-Mo", "GiBy.Mo") is a MONTHLY
                # STORAGE volume (CloudWatch's TimedStorage-ByteHrs: what's
                # retained, billed per GB stored per month), not ingested
                # bytes — a completely different SKU/rate. Confirmed real,
                # severe bug this fixes: this branch used to reuse the
                # ingestion pseudo-SKU (GCP-CLLOG-INGEST-GIB, $0.50/GiB —
                # injected in apply_rates.py specifically and only for
                # PutLogEvents rows, per that injection's own comment) for
                # EVERY is_log_volume row regardless of unit, so a
                # TimedStorage-ByteHrs row got billed at the $0.50/GiB
                # ingestion rate instead of the real ~$0.01/GiB-mo storage
                # rate — a ~50x overcount (confirmed: a 2,227 GB-Mo storage
                # row priced at $1,013.94 instead of the correct ~$22).
                #
                # The catalog has THREE similarly-named Cloud Logging SKUs —
                # confirmed by querying data/catalog.duckdb directly:
                #   "Log Storage cost"    (143F-A1B0-E0BE): tiers (0-50 GiB
                #                          free, 50+ GiB: $0.50/GiB) — that's
                #                          the INGESTION structure under a
                #                          misleading name, NOT this row's rate.
                #   "Vended Logs Storage" (376D-A4B0-82E4): flat $0.25/GiB —
                #                          a different Logging product tier.
                #   "Log Retention cost"  (F4AE-5A52-ACE3): flat $0.01/GiBy,
                #                          unit "GiBy.mo" — matches this row's
                #                          unit shape AND the real extended-
                #                          retention storage rate. This is the
                #                          correct SKU; resolve it dynamically
                #                          via the real catalog instead of
                #                          hardcoding a rate, so a future
                #                          catalog refresh (new region
                #                          coverage, a rate change) is picked
                #                          up automatically rather than going
                #                          stale behind a fixed injected value.
                sku_id = resolve_sku("Cloud Logging", "Log Retention cost", gcp_region)
                note = ("CloudWatch Logs storage (TimedStorage-ByteHrs) → Cloud Logging "
                        "Log Retention cost (~$0.01/GiBy-mo; catalog SKU F4AE-5A52-ACE3 — "
                        "NOT the similarly-named 'Log Storage cost' SKU, which despite its "
                        "name carries the $0.50/GiB ingestion tier structure); GB→GiB "
                        "conversion applied") + _no_rate_suffix(sku_id, gcp_region)
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Logging",
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Log Retention cost",
                    "component":          "logs",
                    "strategy":           "map" if sku_id else "passthrough",
                    "passthrough_reason": None if sku_id else "unresolved_sku",
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": 0.90 if sku_id else 0.60,
                }
            else:
                sku_id = resolve_sku("Cloud Logging", "Log Storage cost", gcp_region)
                note = ("CloudWatch Logs data volume → Cloud Logging log ingestion (catalog SKU "
                        "143F-A1B0-E0BE, real tiered rate 0-50 GiB free then $0.50/GiB); "
                        "GB→GiB conversion applied (~7% cheaper on GCP)") + _no_rate_suffix(sku_id, gcp_region)
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Logging",
                    "gcp_sku_id":         sku_id if sku_id else None,
                    "gcp_sku_name":       "Log Storage cost",
                    "component":          "logs",
                    "strategy":           "map" if sku_id else "passthrough",
                    "passthrough_reason": None if sku_id else "unresolved_sku",
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note,
                    "mapping_confidence": 0.90 if sku_id else 0.60,
                }
        else:
            # API calls, queries, metric periods, alarms, dashboards — count-based units
            # don't translate to Cloud Monitoring/Logging volume rates. Passthrough.
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Monitoring",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "monitoring",
                "strategy":           "passthrough",
                "passthrough_reason": "unit_model_mismatch",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    "CloudWatch metric/API/query charge — unit-incompatible with Cloud Monitoring rates; passthrough at AWS cost parity",
                "mapping_confidence": 0.70,
            }
        out.append(entry)
    return out


def map_athena(rows):
    """Athena → BigQuery on-demand.

    Athena bills per-TB-scanned. BigQuery on-demand is also $/TB-analyzed
    (same unit, directly comparable). We map at unit_multiplier=1.0 — the
    total_usage (bytes or GB/TB scanned) maps to BigQuery Analysis pricing.
    If bytes_scanned is not in the usage unit, passthrough with note.

    BigQuery's on-demand Analysis SKU is NOT one flat worldwide rate — the
    catalog publishes a separate "Analysis ({region})" SKU per region (54 of
    them), each its own priced tier ($6.25/TiB in US-default regions, $7.50/
    TiB in most others including asia-south1 — confirmed by sweeping the real
    catalog before writing this: the bare "Analysis" SKU with no region suffix
    only covers ~2 (US multi-region) locations and silently under-prices every
    other region by ~17% if used as if it were universal). A bare desc_pattern
    of "Analysis" also loses the region match entirely for any other region —
    `lookup_sku_in_catalog`'s noise-qualifier filter excludes the region-
    suffixed variants because the caller's pattern didn't ask for that
    qualifier, so the search finds only the (region-mismatched) bare SKU and
    returns no match at all, forcing this row to strategy='passthrough' for
    every Athena bill outside the ~2 default regions — this was silently true
    for every single previous run of this mapper, not specific to this bill.
    Try the exact region-specific SKU first; fall back to the bare
    multi-region default only if this exact region has no dedicated SKU yet.

    Unit conversion: the GCP Analysis SKU bills per BINARY TiB (usage_unit=
    "TiBy"), but AWS Athena's DataScannedInTB usage_type is DECIMAL TB
    (10^12 bytes) — 1 TiB = 1.0995 TB, so treating them as equal (the old
    unit_multiplier=1.0) over-projects by ~10% regardless of region. Some
    bill formats report the same charge in GB or raw bytes instead of TB
    (pricing_unit varies by export format) — converted here explicitly
    rather than assumed, so this isn't silently wrong for those either.
    """
    _BYTES_PER_TIB = 2 ** 40
    out = []
    for r in rows:
        ut  = (r.get("usage_type") or "").lower()
        gcp_region = r.get("gcp_region")

        # Passthrough for non-data-scanned rows (CTAS, DDL, cancelled, limits)
        if re.search(r"data.?scanned|bytes.?scanned|tb.?scanned", ut):
            region_pattern = rf"^Analysis \({re.escape(gcp_region)}\)$" if gcp_region else None
            candidates = []
            if region_pattern:
                candidates.append(("BigQuery", region_pattern, f"Analysis ({gcp_region})"))
            candidates.append(("BigQuery", r"^Analysis$", "Analysis (multi-region default — no per-region SKU for this region)"))
            sku_id, sku_display, fallback_used, _ = resolve_sku_with_fallback(candidates, gcp_region)

            # Order matters: "terabytes"/"gigabytes" both contain the substring
            # "byte", so the generic raw-bytes check must run LAST, or every
            # TB/GB-labeled row gets misdetected as raw bytes (a ~10^9-10^12x
            # under-conversion — confirmed this exact miscategorization while
            # testing this fix: pricing_unit="Terabytes" matched "byte" before
            # the "tb"/"terabyte" check ever got a chance to run).
            pricing_unit = (r.get("unit") or "").lower()
            if "terabyte" in pricing_unit or pricing_unit in ("tb", "tbs"):
                unit_mult = 1e12 / _BYTES_PER_TIB
                unit_note = "decimal TB → TiB"
            elif "gigabyte" in pricing_unit or pricing_unit in ("gb", "gbs"):
                unit_mult = 1e9 / _BYTES_PER_TIB
                unit_note = "decimal GB → TiB"
            elif "byte" in pricing_unit:
                unit_mult = 1.0 / _BYTES_PER_TIB
                unit_note = "raw bytes → TiB"
            else:
                # Default/documented AWS unit for this usage_type: decimal TB.
                unit_mult = 1e12 / _BYTES_PER_TIB
                unit_note = "decimal TB → TiB (assumed — pricing_unit blank/unrecognized)"

            note = (
                f"Athena data-scanned → BigQuery Analysis (on-demand, per-TiB; first 1 TiB/mo "
                f"free — real rate varies by region, applied from the resolved SKU; {unit_note} "
                f"conversion applied, {unit_mult:.4f}x)"
            )
            if fallback_used:
                note += f" [no dedicated Analysis SKU for {gcp_region} — used the multi-region default rate instead, which may not match this region's real published rate]"
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "BigQuery",
                "gcp_sku_name":       sku_display,
                "component":          "analysis",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    unit_mult if sku_id else 1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.85,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
        else:
            # Other Athena charges (DDL, cancelled queries, DML metadata) → passthrough
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "BigQuery",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "analysis",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"Athena row (usage_type={r.get('usage_type')!r}) not data-scanned charge — passthrough at cost parity",
                "mapping_confidence": 0.50,
            })
    return out


def map_kinesis(rows):
    """Kinesis shard-hours → Pub/Sub throughput (hourly billing only).

    Kinesis Shard-Hours are the per-shard reservation fee. GCP Pub/Sub does not
    have a shard model — it's throughput-based. A shard supports 1 MB/s write and
    2 MB/s read. We map shard-hours → Pub/Sub message delivery as an approximation:
    1 shard × 1 hr ≈ 3.6 GB throughput capacity (1 MB/s × 3600 s). This is an
    over-estimate (many shards run < full utilization) — passthrough is also honest.
    Strategy: passthrough with Pub/Sub label, because unit models differ too much
    for an accurate rate-based projection without utilization data.
    """
    out = []
    for r in rows:
        ut  = (r.get("usage_type") or "").lower()
        gcp_region = r.get("gcp_region")

        if re.search(r"shard.?hr|shardhours|extended.?retention", ut):
            note = "Kinesis shard-hours → Pub/Sub (no shard model on GCP; throughput-based billing differs fundamentally); passthrough at cost parity"
        else:
            note = f"Kinesis hourly charge (usage_type={r.get('usage_type')!r}) → Pub/Sub passthrough"

        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        GCP_PUBSUB,
            "gcp_sku_id":         None,
            "gcp_sku_name":       None,
            "component":          "messaging",
            "strategy":           "passthrough",
            "passthrough_reason": "unit_model_mismatch",
            "unit_multiplier":    1.0,
            "gcp_region":         gcp_region,
            "projection_note":    note,
            "mapping_confidence": 0.55,
        })
    return out


# EFS storage class → Filestore tier
# Availability-matched flat targets (Custom Performance OFF):
# Standard Regional -> Filestore Regional ($0.45/GiB-mo)
# Standard One-Zone -> Filestore Zonal ($0.25/GiB-mo)
# Sub-1 TiB -> Filestore Regional (100 GiB min capacity)
# IA and Archive are handled in a dedicated branch in map_efs (passthrough with Agent Volumes Cold disclosure)
GCP_FILESTORE_REGIONAL = "Filestore Capacity Regional and Enterprise"
GCP_FILESTORE_ZONAL    = "Filestore Capacity Zonal and High Scale"
GCP_FILESTORE_BACKUP   = "Filestore Backup Usage"
GCP_MANAGED_LUSTRE     = "Google Cloud Managed Lustre"
GCP_NETAPP_VOLUMES     = "Google Cloud NetApp Volumes"

_EFS_STORAGE_MAP = {
    # One-Zone variants match first before generic standard
    "onezone":         ("Cloud Filestore", GCP_FILESTORE_ZONAL,    GB_TO_GIB),
    "-z-":             ("Cloud Filestore", GCP_FILESTORE_ZONAL,    GB_TO_GIB),
    "one-zone":        ("Cloud Filestore", GCP_FILESTORE_ZONAL,    GB_TO_GIB),
    # Standard Regional
    "standard":        ("Cloud Filestore", GCP_FILESTORE_REGIONAL, GB_TO_GIB),
}
_EFS_DEFAULT_STORAGE = ("Cloud Filestore", GCP_FILESTORE_REGIONAL, GB_TO_GIB)


def map_efs(rows):
    """EFS → Filestore mapping.

    Standard Regional storage → Filestore Regional ($0.45/GiB-mo, custom-perf OFF).
    Standard One-Zone storage → Filestore Zonal ($0.25/GiB-mo, custom-perf OFF).
    Infrequent Access (IA) & Archive → passthrough at AWS cost with mandatory disclosure
    naming Filestore Agent Volumes Cold ($0.02/GiB-mo) as the cold-NFS architecture target.
    Provisioned Throughput (MB/s-month) → $0 (ignore): bundled into capacity, no separate SKU.
    Elastic Throughput read/write (per GB) → $0 (ignore): bundled into capacity, no separate SKU.
    EFS Backup → Filestore Backup Usage ($0.08/GiB-mo) map.
    """
    out = []
    for r in rows:
        ut  = (r.get("usage_type") or "").lower()
        op  = (r.get("operation") or "").lower()
        gcp_region = r.get("gcp_region")
        blob = f"{ut} {op}"

        # Provisioned Throughput (MB/s-month) → $0 (ignore): bundled into Filestore capacity, no separate SKU
        if re.search(r"provisioned.?throughput|throughput.?capacity|provisionedtp", blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("EFS Provisioned Throughput — bundled into Filestore capacity — "
                                       "no separate SKU (Custom Performance OFF: Per-IOPS $0). "
                                       "Source: cloud.google.com/filestore/pricing"),
                "mapping_confidence": 0.85,
            })
            continue

        # Data access requests / IO charges (EFS Elastic Throughput mode) -> $0 (ignore): bundled into capacity
        if re.search(r"data.?access|io.?request|metered.?throughput|elastic.?throughput|meterediobytes", blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    ("EFS Elastic Throughput data-access charge — bundled into Filestore "
                                       "capacity — no separate SKU (Custom Performance OFF: Per-IOPS $0). "
                                       "Source: cloud.google.com/filestore/pricing"),
                "mapping_confidence": 0.85,
            })
            continue

        # AWS Backup for EFS → Filestore Backup Usage ($0.08/GiB-mo) map
        if re.search(r"backup.?storage|warm.?backup|backupusage|\bbackup\b", blob):
            sku_id = resolve_sku("Cloud Filestore", GCP_FILESTORE_BACKUP, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_id":         sku_id if sku_id else None,
                "gcp_sku_name":       GCP_FILESTORE_BACKUP,
                "component":          "backup",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    GB_TO_GIB,
                "gcp_region":         gcp_region,
                "projection_note":    (f"EFS backup storage → {GCP_FILESTORE_BACKUP} ($0.08/GiB-mo). "
                                       "Source: cloud.google.com/filestore/pricing" + _no_rate_suffix(sku_id, gcp_region)),
                "mapping_confidence": 0.85 if sku_id else 0.60,
            }
            if sku_id:
                entry["gcp_sku_unit"] = sku_id.unit
            out.append(entry)
            continue

        # IA and Archive storage: passthrough at AWS cost with mandatory disclosure naming Filestore Agent Volumes Cold
        # (avoiding the 10x-20x Basic HDD overprojection trap)
        is_ia = bool(re.search(r"standard.?ia|-ia\b|timedstorage-ia", blob))
        is_archive = bool(re.search(r"archive", blob))
        if is_ia or is_archive:
            tier_name = "Archive" if is_archive else "IA"
            aws_rate = "$0.008/GB" if is_archive else "$0.016/GB"
            overproj = "20×" if is_archive else "10×"
            note = (f"EFS {tier_name} ({aws_rate}) has no general-NFS cold equivalent on Filestore "
                    f"(Basic HDD $0.16 would be {overproj} over); passthrough at AWS cost. "
                    "Accurate target: Filestore Agent Volumes Cold/Frozen ~$0.02/GiB-mo (architecture review — "
                    "agent-scoped, not yet GA/documented). GCS Nearline/Coldline only if the workload can leave NFS. "
                    "Source: cloud.google.com/filestore/pricing")
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": 0.65,
            })
            continue

        # Storage rows — read target SKU from data/service_specs.json (P0: no hardcoded tier table)
        _efs_min_tb = float((load_assumptions() or {}).get("efs_filestore_min_tb", 1.0))
        _efs_cts = (_cfg("service_specs") or {}).get("efs", {}).get("charge_types", [])
        _std_sku = next((c.get("gcp_target", {}).get("sku_name") for c in _efs_cts if c.get("id") == "efs_storage_standard"), None) or GCP_FILESTORE_REGIONAL
        _oz_sku = next((c.get("gcp_target", {}).get("sku_name") for c in _efs_cts if c.get("id") in ("efs_storage_onezone", "efs_storage_one_zone")), None) or GCP_FILESTORE_ZONAL

        service, sku_name, mult = ("Cloud Filestore", _std_sku, GB_TO_GIB)
        for _oz_tok in ("onezone", "-z-", "one-zone"):
            if _oz_tok in blob:
                service, sku_name, mult = ("Cloud Filestore", _oz_sku, GB_TO_GIB)
                break

        sku_id = resolve_sku(service, sku_name, gcp_region)
        note_parts = [
            f"EFS storage -> {sku_name} (assumption efs_filestore_min_tb={_efs_min_tb:g} TB provisioned min; sub-1TB volumes round up on Filestore)",
            "Source: cloud.google.com/filestore/pricing",
        ]
        if not sku_id:
            note_parts.append(_no_rate_suffix(sku_id, gcp_region))

        entry = {
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        service,
            "gcp_sku_name":       sku_name,
            "component":          "storage",
            "strategy":           "map" if sku_id else "passthrough",
            "unit_multiplier":    mult,
            "gcp_region":         gcp_region,
            "projection_note":    " ".join(note_parts),
            "mapping_confidence": 0.85 if sku_id else 0.70,
        }
        if sku_id:
            entry["gcp_sku_id"] = sku_id
            entry["gcp_sku_unit"] = sku_id.unit
        else:
            entry["passthrough_reason"] = "no_rate_in_region"
        out.append(entry)
    return out


def map_fsx(rows):
    """FSx variants → protocol-matched GCP targets per WORKORDER §4.10.

    - FSx for Lustre → Google Cloud Managed Lustre (fallback Filestore High Scale SSD)
    - FSx for NetApp ONTAP → Google Cloud NetApp Volumes (Extreme/Premium/Standard)
    - FSx for Windows → Google Cloud NetApp Volumes (native SMB; fallback Filestore Enterprise)
    - FSx for OpenZFS → Cloud Filestore (Single-AZ: Zonal; Multi-AZ: Regional)
    - Throughput / IOPS → $0 (IGNORE; bundled into provisioned capacity)
    - Intelligent-Tiering cold storage → passthrough review with Cloud Storage cold-tier disclosure
    - Backups → parent file system backup SKU (never blanket passthrough; never live disk)
    - Data transfer → data_transfer inter-zone mechanic
    """
    out = []
    for r in rows:
        product = (r.get("product") or "").lower()
        ut      = (r.get("usage_type") or "").lower()
        op      = (r.get("operation") or "").lower()
        gcp_region = r.get("gcp_region")
        blob = f"{product} {ut} {op}"

        # 1. Inter-AZ data transfer / replication
        if any(k in blob for k in ("inter-az", "datatransfer", "data-transfer", "interzone", "replication")):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Data Transfer",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "network",
                "strategy":           "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    "FSx inter-AZ data transfer ($0.01/GB) — route to inter-zone data transfer",
                "mapping_confidence": 0.80,
            })
            continue

        # 2. Backups (all types) -> SKU by parent file system (never blanket passthrough, never live disk)
        if "backup" in blob or "snapshot" in blob:
            if "lustre" in blob:
                parent_svc = GCP_MANAGED_LUSTRE
                candidates = [
                    (GCP_MANAGED_LUSTRE, "Backup", f"{GCP_MANAGED_LUSTRE} Backup"),
                    ("Cloud Filestore", GCP_FILESTORE_BACKUP, GCP_FILESTORE_BACKUP),
                ]
            elif "ontap" in blob or "netapp" in blob or "windows" in blob:
                parent_svc = GCP_NETAPP_VOLUMES
                candidates = [
                    (GCP_NETAPP_VOLUMES, "Backup", f"{GCP_NETAPP_VOLUMES} Backup"),
                    ("Cloud Filestore", GCP_FILESTORE_BACKUP, GCP_FILESTORE_BACKUP),
                ]
            else:
                parent_svc = "Cloud Filestore"
                candidates = [
                    ("Cloud Filestore", GCP_FILESTORE_BACKUP, GCP_FILESTORE_BACKUP),
                ]

            sku_id, display_name, fallback_used, orig_name = resolve_sku_with_fallback(candidates, gcp_region)
            if sku_id:
                matched_svc = "Cloud Filestore" if GCP_FILESTORE_BACKUP in display_name else parent_svc
                note = f"FSx backup → {display_name} ($0.08/GiB-mo; cloud.google.com/filestore/pricing)."
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        matched_svc,
                    "gcp_sku_id":         sku_id,
                    "gcp_sku_name":       display_name,
                    "gcp_sku_unit":       sku_id.unit,
                    "component":          "backup",
                    "strategy":           "map",
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                    "mapping_confidence": 0.80,
                }
            else:
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        parent_svc,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "backup",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_rate_in_region",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    f"FSx backup → {parent_svc} Backup (NetApp Volumes backup: usage $0.032/GiB-mo + storage $0.045/GiB-mo; cloud.google.com/netapp/volumes/pricing; Filestore backup: $0.08/GiB-mo; cloud.google.com/filestore/pricing); passthrough at cost parity",
                    "mapping_confidence": 0.65,
                }
            out.append(entry)
            continue

        # 3. Throughput capacity & IOPS -> bundled $0 ignore
        if any(k in blob for k in ("throughput", "mbps", "iops", "metadataiops", "ssdiops")):
            if "lustre" in blob:
                svc = GCP_MANAGED_LUSTRE
                note = "FSx for Lustre throughput/IOPS — bundled into Managed Lustre / Filestore provisioned capacity; no separate GCP SKU."
            elif "ontap" in blob or "netapp" in blob:
                svc = GCP_NETAPP_VOLUMES
                note = "FSx for NetApp ONTAP throughput/IOPS — bundled into NetApp Volumes provisioned capacity (throughput-per-GiB); no separate GCP SKU."
            elif "windows" in blob:
                svc = GCP_NETAPP_VOLUMES
                note = "FSx for Windows throughput/IOPS — bundled into NetApp Volumes / Filestore provisioned capacity; no separate GCP SKU."
            else:
                svc = "Cloud Filestore"
                note = "FSx throughput/IOPS — bundled into Filestore provisioned capacity (custom performance OFF); no separate GCP SKU."
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        svc,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "throughput",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    note,
                "mapping_confidence": 0.90,
            })
            continue

        # 4. Capacity Pool (ONTAP)
        if "capacitypool" in blob:
            if any(k in blob for k in ("request", "read", "write")):
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_NETAPP_VOLUMES,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    "FSx for NetApp ONTAP Capacity Pool requests — NetApp Volumes has no per-request tier-access charge; passthrough review.",
                    "mapping_confidence": 0.70,
                })
            else:
                is_monthly = any(u in (r.get("unit") or "").lower() for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"]) or (r.get("unit") or "").lower() in ("", "gb")
                mult = GB_TO_GIB if is_monthly else (GB_TO_GIB / 730.0)
                # Capacity Pool is FSx ONTAP's cold/auto-tiered tier ($0.0438/GB-mo AWS);
                # maps to NetApp Volumes auto-tiering COLD capacity ($0.06/GiB-mo), NOT the
                # Standard hot rate ($0.20) — cold rate verified cloud.google.com/netapp/volumes/pricing
                # (Auto tiering: Premium/Extreme Cold $0.000082192/GiB-h ×730, 2026-11-19).
                sku_id = "NETAPP-AUTOTIER-COLD"
                sku_name = "NetApp Volumes Auto-tiering Cold Capacity"
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_NETAPP_VOLUMES,
                    "gcp_sku_id":         sku_id,
                    "gcp_sku_name":       sku_name,
                    "gcp_sku_unit":       "GiBy.mo",
                    "component":          "storage",
                    "strategy":           "map",
                    "unit_multiplier":    mult,
                    "gcp_region":         gcp_region,
                    "projection_note":    (f"FSx for NetApp ONTAP Capacity Pool (cold/auto-tiered) storage → NetApp Volumes "
                                           f"Auto-tiering Cold Capacity ($0.06/GiB-mo; cloud.google.com/netapp/volumes/pricing); "
                                           f"unit_multiplier={mult:.4f}"),
                    "mapping_confidence": 0.85,
                }
                out.append(entry)
            continue

        # 5. Intelligent-Tiering (Lustre / OpenZFS)
        if any(k in blob for k in ("frequentaccess", "infrequentaccess", "archiveinstant", "intelligenttiering", "readcache", "monitoring", "-ia-")):
            if any(k in blob for k in ("monitoring", "request")):
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Filestore",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "ignore",
                    "unit_multiplier":    0.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    "FSx Intelligent-Tiering monitoring/requests — no per-request file charge on GCP; $0 ignore.",
                    "mapping_confidence": 0.85,
                })
            else:
                out.append({
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Filestore",
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_gcp_equivalent",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    "FSx Intelligent-Tiering cold storage — no direct in-filesystem cold tier in Managed Lustre/Filestore; Cloud Storage Coldline/Archive (~$0.004–0.010/GB-mo) applies if data leaves the filesystem; passthrough at cost parity.",
                    "mapping_confidence": 0.65,
                })
            continue

        # 6. Primary Storage Capacity (GB-Mo)
        if "lustre" in blob:
            is_monthly = any(u in (r.get("unit") or "").lower() for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"]) or (r.get("unit") or "").lower() in ("", "gb")
            mult = GB_TO_GIB if is_monthly else (GB_TO_GIB / 730.0)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Parallelstore",
                "gcp_sku_id":         "PARALLELSTORE-CAPACITY",
                "gcp_sku_name":       "Parallelstore Capacity",
                "gcp_sku_unit":       "GiBy.mo",
                "component":          "storage",
                "strategy":           "map",
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region,
                "projection_note":    (f"FSx for Lustre → Parallelstore Capacity (high-throughput parallel HPC; "
                                       f"$0.14/GiB-mo; cloud.google.com/parallelstore/pricing); "
                                       f"unit_multiplier={mult:.4f}"),
                "mapping_confidence": 0.85,
            })

        elif "ontap" in blob or "netapp" in blob:
            is_monthly = any(u in (r.get("unit") or "").lower() for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"]) or (r.get("unit") or "").lower() in ("", "gb")
            mult = GB_TO_GIB if is_monthly else (GB_TO_GIB / 730.0)

            is_hdd = any(k in blob for k in ("hdd", "st1", "sc1", "capacitypool", "capacity-pool"))
            is_extreme = any(k in blob for k in ("extreme", "high-iops", "highiops", "perf"))

            if is_hdd:
                tier_label = "Standard"
                sku_id = "NETAPP-STANDARD"
                sku_name = "NetApp Volumes Standard"
                mo_rate = 0.20
            elif is_extreme:
                tier_label = "Extreme"
                sku_id = "NETAPP-EXTREME"
                sku_name = "NetApp Volumes Extreme"
                mo_rate = 0.393
            else:
                tier_label = "Premium"
                sku_id = "NETAPP-PREMIUM"
                sku_name = "NetApp Volumes Premium"
                mo_rate = 0.294

            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_NETAPP_VOLUMES,
                "gcp_sku_id":         sku_id,
                "gcp_sku_name":       sku_name,
                "gcp_sku_unit":       "GiBy.mo",
                "component":          "storage",
                "strategy":           "map",
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region,
                "projection_note":    (f"FSx for NetApp ONTAP {tier_label} storage → Google Cloud NetApp Volumes ({sku_name}; "
                                       f"${mo_rate:.3f}/GiB-mo; cloud.google.com/netapp/volumes/pricing); "
                                       f"unit_multiplier={mult:.4f}"),
                "mapping_confidence": 0.85,
            })

        elif "windows" in blob:
            candidates = [
                (GCP_NETAPP_VOLUMES, "NetApp Volumes", f"{GCP_NETAPP_VOLUMES} (SMB)"),
                ("Cloud Filestore", GCP_FILESTORE_REGIONAL, GCP_FILESTORE_REGIONAL),
            ]
            sku_id, display_name, fallback_used, orig_name = resolve_sku_with_fallback(candidates, gcp_region)
            if sku_id:
                matched_svc = "Cloud Filestore" if GCP_FILESTORE_REGIONAL in display_name else GCP_NETAPP_VOLUMES
                note = f"FSx for Windows → {display_name} (SMB-compatible; cloud.google.com/filestore/pricing)."
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        matched_svc,
                    "gcp_sku_id":         sku_id,
                    "gcp_sku_name":       display_name,
                    "gcp_sku_unit":       sku_id.unit,
                    "component":          "storage",
                    "strategy":           "map",
                    "unit_multiplier":    GB_TO_GIB,
                    "gcp_region":         gcp_region,
                    "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                    "mapping_confidence": 0.75,
                }
            else:
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        GCP_NETAPP_VOLUMES,
                    "gcp_sku_id":         None,
                    "gcp_sku_name":       None,
                    "component":          "storage",
                    "strategy":           "passthrough",
                    "passthrough_reason": "no_rate_in_region",
                    "unit_multiplier":    1.0,
                    "gcp_region":         gcp_region,
                    "projection_note":    f"FSx for Windows → {GCP_NETAPP_VOLUMES} (SMB: $0.20–$0.39/GiB-mo; cloud.google.com/netapp/volumes/pricing; fallback Filestore Enterprise $0.45/GiB-mo; cloud.google.com/filestore/pricing); passthrough at cost parity.",
                    "mapping_confidence": 0.65,
                }
            out.append(entry)

        elif "openzfs" in blob or "zfs" in blob:
            is_multiaz = any(k in blob for k in ("multi-az", "multiaz", "-mz-"))
            sku_name = GCP_FILESTORE_REGIONAL if is_multiaz else GCP_FILESTORE_ZONAL
            tier_desc = "Regional" if is_multiaz else "Zonal"
            sku_id = resolve_sku("Cloud Filestore", sku_name, gcp_region)
            note = f"FSx for OpenZFS → Filestore {tier_desc} (NFS semantics; cloud.google.com/filestore/pricing)."
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_name":       sku_name if sku_id else None,
                "component":          "storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    GB_TO_GIB if sku_id else 1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.85 if sku_id else 0.70,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)

        else:
            # Generic FSx fallback → Filestore Zonal
            sku_id = resolve_sku("Cloud Filestore", GCP_FILESTORE_ZONAL, gcp_region)
            note = f"FSx generic storage → Filestore Zonal (cloud.google.com/filestore/pricing)."
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Filestore",
                "gcp_sku_name":       GCP_FILESTORE_ZONAL if sku_id else None,
                "component":          "storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    GB_TO_GIB if sku_id else 1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.70 if sku_id else 0.50,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)

    return out


def map_xray(rows):
    """X-Ray → Cloud Trace.

    X-Ray: $5.00/million traces (first 100k free). Cloud Trace: $0.20/million spans.
    Unit models are compatible (count-based), though GCP spans are more granular than
    AWS traces. We map at unit_multiplier=1.0 and flag the rate difference — the GCP
    price is dramatically lower ($0.20 vs $5.00/M), so passthrough would overstate cost.
    """
    # "Trace Ingestion" never matched any real catalog SKU (confirmed via
    # find-sku.sh) — resolve_sku always returned None, so every X-Ray row
    # silently fell to strategy='passthrough' (AWS-cost parity) instead of
    # applying the real, much cheaper Cloud Trace rate this function's own
    # docstring says it should. Real (only) SKU is "Spans ingested",
    # $0.20/M spans.
    _TRACE_SKU = "Spans ingested"
    out = []
    for r in rows:
        gcp_region = r.get("gcp_region")
        sku_id = resolve_sku("Cloud Trace", _TRACE_SKU, gcp_region)
        entry = {
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Cloud Trace",
            "gcp_sku_name":       _TRACE_SKU,
            "component":          "tracing",
            "strategy":           "map" if sku_id else "passthrough",
            "unit_multiplier":    1.0,
            "gcp_region":         gcp_region,
            "projection_note":    "AWS X-Ray → Cloud Trace ($0.20/M spans vs $5.00/M traces on AWS — GCP significantly cheaper)" + _no_rate_suffix(sku_id, gcp_region),
            "mapping_confidence": 0.75,
        }
        if sku_id:
            entry["gcp_sku_id"] = sku_id
            entry["gcp_sku_unit"] = sku_id.unit
        else:
            entry["passthrough_reason"] = "no_rate_in_region"
        out.append(entry)
    return out


# EMR instance type → vCPU count. Edit data/instance-specs.json → emr_vcpu_map to add types.
_EMR_VCPU_MAP = _inst_cfg.get("emr_vcpu_map", {})


def _emr_vcpus(usage_type, instance_vcpus):
    """Extract vCPU count for an EMR management fee row."""
    if instance_vcpus:
        try:
            return int(instance_vcpus)
        except (TypeError, ValueError):
            pass
    if not usage_type:
        return None
    # usage_type pattern: "m5.xlarge-EMR-CORE" or "USE2-m5.2xlarge-EMR-MASTER"
    m = re.search(r'([a-z][0-9][a-z0-9]*\.[a-z0-9]+)-EMR', usage_type, re.IGNORECASE)
    if m:
        v = _EMR_VCPU_MAP.get(m.group(1).lower())
        if v:
            return v
    # Raw-CUR EMR surcharge lines look like "APS3-BoxUsage:m8g.4xlarge" (no
    # "-EMR" suffix, instance_vcpus column NULL) — the pattern above never
    # matched them, so every such row fell to "vCPU count unknown" passthrough
    # at AWS cost. Fall back to the bundled EC2 spec table by instance type.
    m2 = re.search(r'(?:BoxUsage|HeavyUsage|InstanceUsage):([a-z][0-9][a-z0-9]*\.[a-z0-9]+)',
                   usage_type, re.IGNORECASE)
    if m2:
        spec = _EC2_TYPES_FOR_VCPU.get(m2.group(1).lower())
        if spec and spec.get("vcpus"):
            return int(spec["vcpus"])
    return None


GCP_DATAFLOW = "Cloud Dataflow"

# 1 AWS Glue standard DPU (G.1X worker) = 4 vCPU + 16 GiB memory — AWS's own
# published Glue worker-type spec. Confirmed via a real catalog sweep before
# writing this (per the "check GCP's actual SKUs before deciding" methodology):
# Cloud Dataflow has real, separately-billed "vCPU Time Batch" ($/vCPU-hr) and
# "RAM Time" ($/GiB-hr) SKUs in every region including asia-south1 — no bundled
# DPU-equivalent SKU exists on the GCP side, so a DPU-hour has to be split into
# its vCPU and RAM components and priced against each rate independently.
_GLUE_DPU_VCPU    = _ASSUMPTIONS.get("glue_dpu_vcpu", 4.0)
_GLUE_DPU_RAM_GIB = _ASSUMPTIONS.get("glue_dpu_ram_gib", 16.0)
_ACU_VCPU         = _ASSUMPTIONS.get("aurora_acu_vcpu", 0.25)
_ACU_RAM_GIB      = _ASSUMPTIONS.get("aurora_acu_ram_gib", 2.0)
_LAMBDA_MB_PER_VCPU = _ASSUMPTIONS.get("lambda_mb_per_vcpu", 1769.0)
# Batch vs Streaming pricing differs (~23% higher for Streaming on both vCPU
# and RAM SKUs) but Glue's CUR usage_type/operation never distinguish Streaming
# ETL jobs from standard batch ETL jobs — defaulting to Batch (Glue's dominant,
# far more common job type) is a disclosed assumption, not a detected fact.
_GLUE_VCPU_SKU_DESC = r"^vCPU Time Batch\b"
_GLUE_RAM_SKU_DESC = r"^RAM Time (?!Streaming|Arm|FlexRS)"


def map_lambda(rows):
    """AWS Lambda GB-seconds & Requests -> Cloud Run Functions.

    AWS Lambda bundles memory and CPU into a single metered unit: the GB-second
    (allocating 1 vCPU per 1769 MB of memory). GCP Cloud Run functions bills memory
    (GiB-s) and CPU (vCPU-s) on separate SKUs.
    This mapper splits GB-second rows into both 'memory' and 'cpu' components.
    Lambda invocations (Requests / Count) map to Cloud Run Functions Invocations.
    Lambda Provisioned Concurrency maps to Cloud Run min-instances (idle/instance-based billing).
    Lambda Ephemeral storage (/tmp > 512 MB) maps to ignore ($0, covered by memory allocation).
    """
    out = []
    # Anchored patterns strictly excluding Min-Instance and 1st Gen variants
    mem_pattern = r"^(?!.*(?:Min.Instance|1st Gen)).*Cloud Run functions Memory \(Request-based billing\)"
    cpu_pattern = r"^(?!.*(?:Min.Instance|1st Gen)).*Cloud Run functions CPU \(Request-based billing\)"
    inv_pattern = r"^(?!.*(?:Min.Instance)).*Cloud Run Functions (?:(?:\(1st Gen\) )?Invocations)"
    pc_mem_pattern = r"^(?!.*1st Gen).*Cloud Run functions Min-Instance Memory \(Request-based billing\)"
    pc_cpu_pattern = r"^(?!.*1st Gen).*Cloud Run functions Min-Instance CPU \(Request-based billing\)"

    for r in rows:
        gcp_region = r.get("gcp_region")
        unit = (r.get("unit") or "").strip()
        ut = (r.get("usage_type") or "").strip()
        prod = (r.get("product") or "").strip()
        blob = f"{prod} {ut} {unit}".lower()

        # Ephemeral storage branch: detect /tmp GB-s or capacity -> ignore
        # Cloud Run covers local filesystem space inside the container's memory allocation (no separate charge).
        # Source: cloud.google.com/run/docs/configuring/services/memory-limits
        is_ephemeral = bool(re.search(r"storage[- ]duration|lambda[- ]storage|ephemeral[- ]?storage|gb[- ]second[- ]storage|storage[- ]byte", blob, re.IGNORECASE))
        if is_ephemeral:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Run Functions",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "ignore",
                "unit_multiplier":    0.0,
                "gcp_region":         gcp_region,
                "projection_note":    "Cloud Run folds ephemeral /tmp into the memory allocation — no separate charge. Source: cloud.google.com/run/docs/configuring/services/memory-limits",
                "mapping_confidence": 0.95,
            })
            continue

        # Provisioned Concurrency branch: kept-warm capacity -> Cloud Run min-instances idle billing
        # Source: cloud.google.com/run/docs/configuring/min-instances
        is_pc = bool(re.search(r"provisioned[- ]?concurrency|gb[- ]second[- ]provisioned|provisionedconcurrency", blob, re.IGNORECASE))
        if is_pc:
            mem_sku = _strict_resolve_sku("Cloud Run Functions", pc_mem_pattern, gcp_region)
            cpu_sku = _strict_resolve_sku("Cloud Run Functions", pc_cpu_pattern, gcp_region)

            cpu_mult = 1.0 / (_LAMBDA_MB_PER_VCPU / 1024.0)
            mem_mult = 1.0

            note = (
                "Lambda Provisioned Concurrency -> Cloud Run min-instances (kept-warm idle memory + CPU). "
                "Source: cloud.google.com/run/docs/configuring/min-instances"
            )

            components = [
                ("memory", mem_sku, mem_mult, "Cloud Run functions Min-Instance Memory (Request-based billing)"),
                ("cpu",    cpu_sku, cpu_mult, "Cloud Run functions Min-Instance CPU (Request-based billing)"),
            ]
            for comp, sku, mult, desc in components:
                strategy = "map" if sku else "passthrough"
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Run Functions",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       desc,
                    "component":          comp,
                    "strategy":           strategy,
                    "unit_multiplier":    mult,
                    "gcp_region":         gcp_region,
                    "projection_note":    note + _no_rate_suffix(sku, gcp_region),
                    "mapping_confidence": 0.85,
                    "break_down":         True,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)
            continue

        is_gb_sec = (unit.lower() == "lambda-gb-second" or "gb-second" in ut.lower() or "gb-second" in blob)

        if is_gb_sec:
            # Resolve CPU and memory SKUs in the exact same region
            mem_sku = _strict_resolve_sku("Cloud Run Functions", mem_pattern, gcp_region)
            cpu_sku = _strict_resolve_sku("Cloud Run Functions", cpu_pattern, gcp_region)

            cpu_mult = 1.0 / (_LAMBDA_MB_PER_VCPU / 1024.0)
            mem_mult = 1.0

            note = (
                f"Lambda GB-seconds -> Cloud Run functions memory (GiB-s) + CPU (vCPU-s). "
                f"AWS Lambda allocates 1 vCPU per 1769 MB (AWS docs); this projection sizes "
                f"Cloud Run CPU at 1 vCPU per {_LAMBDA_MB_PER_VCPU:.0f} MB"
                + (" — a CPU right-sizing assumption on migration (calibrated to AWS-OD/GCP-OD "
                   "parity; verify for CPU-bound functions)" if _LAMBDA_MB_PER_VCPU > 1769 else "")
                + ". GCP bills CPU and memory separately, so one AWS row becomes two GCP components."
            )

            components = [
                ("memory", mem_sku, mem_mult, "Cloud Run functions Memory (Request-based billing)"),
                ("cpu",    cpu_sku, cpu_mult, "Cloud Run functions CPU (Request-based billing)"),
            ]
            for comp, sku, mult, desc in components:
                strategy = "map" if sku else "passthrough"
                entry = {
                    "aws_li_key":         r["aws_li_key"],
                    "gcp_service":        "Cloud Run Functions",
                    "gcp_sku_id":         sku if sku else None,
                    "gcp_sku_name":       desc,
                    "component":          comp,
                    "strategy":           strategy,
                    "unit_multiplier":    mult,
                    "gcp_region":         gcp_region,
                    "projection_note":    note + _no_rate_suffix(sku, gcp_region),
                    "mapping_confidence": 0.85,
                    "break_down":         True,
                }
                if sku:
                    entry["gcp_sku_unit"] = sku.unit
                out.append(entry)

        elif unit.lower() in ("requests", "count") or "request" in ut.lower() or "invocations" in ut.lower():
            inv_sku = _strict_resolve_sku("Cloud Run Functions", inv_pattern, gcp_region)
            strategy = "map" if inv_sku else "passthrough"
            note = "Lambda invocations -> Cloud Run Functions Invocations"
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Run Functions",
                "gcp_sku_id":         inv_sku if inv_sku else None,
                "gcp_sku_name":       "Cloud Run Functions Invocations",
                "component":          "requests",
                "strategy":           strategy,
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(inv_sku, gcp_region),
                "mapping_confidence": 0.85,
            }
            if inv_sku:
                entry["gcp_sku_unit"] = inv_sku.unit
            out.append(entry)

        else:
            # Other unhandled Lambda rows pass through untouched
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Cloud Run Functions",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "requests",
                "strategy":           "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"Lambda {ut or unit} -> Cloud Run Functions (passthrough at cost parity)",
                "mapping_confidence": 0.50,
            })

    return out


def map_glue(rows):
    """AWS Glue ETL/Crawler DPU-hours -> Cloud Dataflow vCPU + RAM FORMULA.

    Only rows with a real DPU-Hour usage figure reach this mapper (classify_
    mechanics.py gates on pricing_unit); Glue rows with no DPU count in the
    CUR (Catalog-Storage, Catalog-Request, etc.) are left to misc/LLM, per the
    pricing matrix's documented "PASS when DPU absent" design.
    """
    out = []
    for r in rows:
        gcp_region = r.get("gcp_region")
        dpu_hours = r.get("total_usage") or 0.0
        op = (r.get("operation") or "").lower()
        job_kind = "Crawler" if "crawler" in op else "ETL job"

        vcpu_sku = resolve_sku(GCP_DATAFLOW, _GLUE_VCPU_SKU_DESC, gcp_region)
        ram_sku = resolve_sku(GCP_DATAFLOW, _GLUE_RAM_SKU_DESC, gcp_region)

        note = (
            f"AWS Glue {job_kind} DPU-hours → Cloud Dataflow Batch (1 DPU ≈ 4 vCPU + "
            f"16 GiB, AWS's own G.1X worker spec; assumes Batch, not Streaming — Glue's "
            f"CUR data never distinguishes the two)"
        )
        components = [
            ("vcpu", vcpu_sku, _GLUE_DPU_VCPU, "Dataflow vCPU Time (Batch)"),
            ("ram", ram_sku, _GLUE_DPU_RAM_GIB, "Dataflow RAM Time"),
        ]
        assump_text = f"glue_dpu_vcpu={_GLUE_DPU_VCPU:g}, glue_dpu_ram_gib={_GLUE_DPU_RAM_GIB:g}"
        for comp, sku, mult, desc in components:
            strategy = "map" if sku else "passthrough"
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAFLOW,
                "gcp_sku_id":         sku if sku else None,
                "gcp_sku_name":       desc,
                "component":          comp,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         gcp_region,
                "projection_note":    note + _no_rate_suffix(sku, gcp_region),
                "mapping_confidence": 0.65,
                "is_assumption":      True,
                "assumption":         assump_text,
            })
    return out


def map_emr(rows):
    """EMR management fee → Cloud Dataproc Premium.

    EMR charges a per-node-hour management fee on top of the underlying EC2 cost.
    The EC2 cost is captured separately by compute_breakdown. This mapper converts
    the EMR management premium to the Dataproc cluster service charge.

    Dataproc Premium: $0.01/vCPU-hr. We multiply the node-hours by vCPU count
    to get vCPU-hours, then apply the Dataproc Premium SKU rate.
    When the instance type is unknown, passthrough at cost parity with Dataproc label.
    """
    # "Dataproc Premium" under service GCP_DATAPROC ("Dataproc", the Dataproc
    # Serverless Batch billing service) never matched any real catalog SKU —
    # confirmed via find-sku.sh: the real cluster-mode management-fee SKU
    # ("Licensing Fee for Google Cloud Dataproc (CPU cost)", $0.01/h — matches
    # this function's own documented rate) is billed under service
    # "Compute Engine", resource_group "Dataproc", not the "Dataproc" service
    # at all. Both the service name AND the desc pattern were wrong, so
    # resolve_sku always returned None and every EMR management-fee row
    # silently fell to strategy='passthrough' (AWS-cost parity) instead of
    # the vCPU-scaled Dataproc rate this function claims to apply.
    _DATAPROC_PREMIUM_SERVICE = GCP_COMPUTE_ENGINE
    _DATAPROC_PREMIUM_SKU = r"Licensing Fee for Google Cloud Dataproc \(CPU cost\)"
    _DATAPROC_SERVERLESS_DCU_SKU = r"^(?!.*Premium)(?!.*ccelerator).*Data Compute Unit.*Hours - Dataproc Serverless Batch"
    out = []
    for r in rows:
        ut = r.get("usage_type") or ""
        gcp_region = r.get("gcp_region")
        blob = f"{ut} {r.get('operation') or ''} {r.get('product') or ''}".lower()

        # EMR Serverless compute & memory branch (M12 fix):
        # Maps deterministically to Dataproc Serverless DCU (Standard batch).
        # vCPU-Hours: 0.6 DCU/vCPU-h × 1,000 milli-DCU/h = 600.0 multiplier.
        # Memory-GB-Hours: 0.1 DCU/GiB-h × 1,000 milli-DCU/h = 100.0 multiplier (assumption: ≤8 GiB/vCPU).
        # Ephemeral Storage: passthrough at cost parity with unit_model_mismatch reason (shuffle storage is GiB-mo vs AWS GiB-h).
        is_serverless_storage = bool(
            re.search(r"storage[- ](?:gb[- ]?)?hours?|storage-bytehrs?", blob)
            or (re.search(r"storage", blob) and ("serverless" in blob or "startjobrun" in blob or "hour" in blob))
        )
        is_serverless_vcpu = bool(
            re.search(r"vcpu[- ]?hours?|vcpu", blob)
            and not is_serverless_storage
            and not re.search(r"boxusage", blob)
            and not _emr_vcpus(ut, r.get("instance_vcpus"))
        )
        is_serverless_mem = bool(
            re.search(r"(?:memory|gb)[- ]?hours?|mem", blob)
            and not is_serverless_storage
            and not is_serverless_vcpu
            and not re.search(r"storage|boxusage", blob)
            and not _emr_vcpus(ut, r.get("instance_vcpus"))
        )

        if is_serverless_vcpu:
            sku_id = resolve_sku(GCP_DATAPROC, _DATAPROC_SERVERLESS_DCU_SKU, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAPROC,
                "gcp_sku_name":       "Data Compute Unit (standard) — Dataproc Serverless",
                "component":          "compute",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    600.0 if sku_id else 1.0,
                "gcp_region":         gcp_region,
                "projection_note":    "EMR Serverless compute → Dataproc Serverless DCU (0.6 DCU/vCPU × 1,000 milli-DCU/h standard batch)" + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.75,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        if is_serverless_mem:
            sku_id = resolve_sku(GCP_DATAPROC, _DATAPROC_SERVERLESS_DCU_SKU, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAPROC,
                "gcp_sku_name":       "Data Compute Unit (standard) — Dataproc Serverless",
                "component":          "compute",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    100.0 if sku_id else 1.0,
                "gcp_region":         gcp_region,
                "projection_note":    "EMR Serverless memory → Dataproc Serverless DCU (0.1 DCU/GiB × 1,000 milli-DCU/h standard batch; assumes worker config ≤8 GiB/vCPU)" + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.75,
                "is_assumption":      True,
                "assumption":         "dataproc_serverless_mem_dcu_ratio=0.1",
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
            out.append(entry)
            continue

        if is_serverless_storage:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAPROC,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "storage",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"EMR Serverless ephemeral storage (>20 GB free tier) — passthrough at cost parity (GCP shuffle storage is billed GiB-month vs AWS GiB-hour; usage_type={ut!r})",
                "mapping_confidence": 0.60,
                "passthrough_reason": "unit_model_mismatch",
            })
            continue

        # Spot/preemptible rows and storage-only rows → passthrough
        if re.search(r"spot|storage|backup", blob):
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAPROC,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "management",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"EMR spot/storage row — passthrough at cost parity (usage_type={ut!r})",
                "mapping_confidence": 0.55,
                "passthrough_reason": "no_gcp_equivalent",
            })
            continue

        vcpus = _emr_vcpus(ut, r.get("instance_vcpus"))
        if vcpus:
            sku_id = resolve_sku(_DATAPROC_PREMIUM_SERVICE, _DATAPROC_PREMIUM_SKU, gcp_region)
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        _DATAPROC_PREMIUM_SERVICE,
                "gcp_sku_name":       "Licensing Fee for Google Cloud Dataproc (CPU cost)",
                "component":          "management",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    float(vcpus),
                "gcp_region":         gcp_region,
                "projection_note":    f"EMR management fee → Dataproc Premium ({vcpus} vCPU × $0.01/hr per node-hour)" + _no_rate_suffix(sku_id, gcp_region),
                "mapping_confidence": 0.70,
            }
            if sku_id:
                entry["gcp_sku_id"] = sku_id
                entry["gcp_sku_unit"] = sku_id.unit
            else:
                entry["passthrough_reason"] = "no_rate_in_region"
        else:
            entry = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_DATAPROC,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "management",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         gcp_region,
                "projection_note":    f"EMR management fee — vCPU count unknown for usage_type={ut!r}; passthrough at cost parity",
                "mapping_confidence": 0.45,
                "passthrough_reason": "unresolved_sku",
            }
        out.append(entry)
    return out


# MSK broker instance type → (vCPU, RAM_GiB). ARM (Graviton/m7g) and x86 (m5/t3) families.
# Map Kafka broker hours to self-hosted GCE using the same core+ram breakdown as EC2.
_MSK_VCPU_RAM: dict[str, tuple[int, float]] = {
    # t3 family (burstable, small brokers)
    "t3.small":   (2,  2.0),  "t3.medium":  (2,  4.0),
    # m5 / m5.large family (x86)
    "m5.large":   (2,  8.0),  "m5.xlarge":  (4, 16.0),  "m5.2xlarge": (8, 32.0),
    "m5.4xlarge": (16, 64.0), "m5.12xlarge":(48,192.0), "m5.24xlarge":(96,384.0),
    # m7g family (Graviton3, ARM)
    "m7g.large":  (2,  8.0),  "m7g.xlarge": (4, 16.0),  "m7g.2xlarge":(8, 32.0),
    "m7g.4xlarge":(16, 64.0), "m7g.8xlarge":(32,128.0), "m7g.12xlarge":(48,192.0),
    "m7g.16xlarge":(64,256.0),
    # m6g family (Graviton2)
    "m6g.large":  (2,  8.0),  "m6g.xlarge": (4, 16.0),  "m6g.2xlarge":(8, 32.0),
    "m6g.4xlarge":(16, 64.0), "m6g.8xlarge":(32,128.0), "m6g.12xlarge":(48,192.0),
    "m6g.16xlarge":(64,256.0),
    # r5 / r6g / r7g (memory-optimised, larger brokers)
    "r5.large":   (2, 16.0),  "r5.xlarge":  (4, 32.0),  "r5.2xlarge": (8, 64.0),
    "r5.4xlarge": (16,128.0), "r5.8xlarge": (32,256.0),
    "r6g.large":  (2, 16.0),  "r6g.xlarge": (4, 32.0),  "r6g.2xlarge":(8, 64.0),
    "r6g.4xlarge":(16,128.0), "r6g.8xlarge":(32,256.0), "r6g.12xlarge":(48,384.0), "r6g.16xlarge":(64,512.0),
    "r7g.large":  (2, 16.0),  "r7g.xlarge": (4, 32.0),  "r7g.2xlarge":(8, 64.0),
    "r7g.4xlarge":(16,128.0), "r7g.8xlarge":(32,256.0),
    # MSK Connect (usage_type "Kafka.mcu.general", operation "RunConnect") is a
    # different sub-service from the broker fleet above — it bills per "MCU"
    # (MSK Connect Unit), AWS's own abstraction, not an EC2 instance family.
    # 1 MCU = 1 vCPU + 4 GiB memory (AWS's published MSK Connect worker spec —
    # same class of per-unit conversion as Glue's 1 DPU = 4 vCPU + 16 GiB).
    # Without this entry, "mcu.general" never matched any EC2 family shape, so
    # every MSK Connect row silently fell to the "instance type not in table"
    # passthrough fallback below — confirmed real: this specific row.
    "mcu.general": (1, 4.0),
}

# Region prefix embedded in AWS usage_type (e.g. "APS5-Kafka.t3.small") → GCP region.
# ingest.py now decodes this universally for every row at ingestion time (Step 5,
# region assignment) — before any mapper runs — so by the time rows reach this
# file gcp_region should already be resolved. These per-mapper calls remain as
# defense-in-depth for any row whose gcp_region gets reset to 'global' later in
# the pipeline (e.g. an LLM-provided override). Shared with ingest.py via
# region_prefix.py so the prefix table has exactly one definition.
from region_prefix import UT_PREFIX_TO_GCP as _UT_PREFIX_TO_GCP, UT_PREFIX_RE as _UT_PREFIX_RE
_MSK_UT_PREFIX_TO_GCP = _UT_PREFIX_TO_GCP  # backward-compat alias

# "general" (added alongside small/medium/large) catches MSK Connect's
# "Kafka.mcu.general" usage_type — its size suffix isn't an EC2 T-shirt size,
# but the same family.size shape otherwise, so extending the one regex is
# simpler and safer than adding a parallel one that could drift out of sync.
_MSK_UT_INSTANCE_RE = re.compile(r"Kafka\.([a-z][0-9a-z]+\.[0-9]*x?(?:small|medium|large|general))", re.IGNORECASE)
_MSK_UT_PREFIX_RE   = _UT_PREFIX_RE  # same regex, kept for backward compat

# Regions known to be geographically close to a given region — consulted ONLY
# for the "no ARM family available in this region" architecture-review
# disclosure note below, never to silently switch the priced region. A real
# job (asia-south2/Delhi, m7g.2xlarge) confirmed GCP genuinely has no C4A/T2A
# ARM family in Delhi (checked directly against the live billing catalog:
# zero Arm/C4A/T2A SKUs list asia-south2 in service_regions, while N4 x86 has
# a full rate there) — that part of the existing passthrough decision is
# correct, not a bug. But the note only said "confirm ... whether a different
# region is acceptable" without naming one, even though C4A Arm IS available
# in asia-south1 (Mumbai) — the SAME region this bill's every other resource
# is already priced against. Naming a concrete, real nearby option is more
# useful than a generic hand-wave. Curated, not exhaustive; a region absent
# from this map simply gets no extra hint, same behavior as before this existed.
_NEARBY_REGION_HINTS = {
    "asia-south2": ["asia-south1"],   # Delhi -> Mumbai
}


def _nearby_arm_hint(region, vcpu, ram_gib, arm_default, tiers, workloads):
    """For the ARM-unavailable disclosure note only: check a short curated
    list of geographically nearby regions for a real, priced ARM family, and
    return (hint_region, family_label, hourly_cost) for the first one found,
    or None. Never used to switch the row's own priced region — purely an
    informational addition to the existing passthrough note."""
    for hint_region in _NEARBY_REGION_HINTS.get(region, []):
        label, cpu_desc, ram_desc, _, _ = cheapest_in_scope(
            arm_default, vcpu, ram_gib, hint_region, archs=("arm",), tiers=tiers,
            workloads=workloads)
        if not (cpu_desc and ram_desc):
            continue
        cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, hint_region)
        ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, hint_region)
        if not (cpu_sku and ram_sku):
            continue
        cpu_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, cpu_desc, hint_region)
        ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, hint_region)
        if cpu_rate is None or ram_rate is None:
            continue
        return hint_region, label, vcpu * cpu_rate + ram_gib * ram_rate
    return None


def map_msk(rows: list) -> list:
    """MSK broker-hours → Managed Service for Apache Kafka (DCU retarget per §4.22).

    Retargets MSK broker-hours to GCP's Managed Service for Apache Kafka DCU
    (DCU = 0.6 * vCPU + 0.1 * RAM_GiB) at the synthetic $0.09/DCU-h CPU+RAM SKU,
    or $0.12/DCU-h for Connect workers (MCU).
    Storage rows map to Managed Service for Apache Kafka Local Storage
    ($0.000232877/GiB-h ~ $0.17/GiB-mo).
    Falls back to self-hosted Kafka on GCE passthrough when the instance type is unknown.
    """
    out = []
    for r in rows:
        ut     = r.get("usage_type") or ""
        region = r.get("gcp_region") or ""
        unit_low = (r.get("unit") or "").lower()
        blob_low = f"{r.get('product') or ''} {ut} {r.get('operation') or ''}".lower()

        # Derive GCP region from usage_type prefix when ingest left it as 'global' or blank.
        if not region or region == "global":
            m = _MSK_UT_PREFIX_RE.match(ut)
            if m:
                region = _MSK_UT_PREFIX_TO_GCP.get(m.group(1).lower(), region)

        # Extract instance type: "APS5-Kafka.t3.small" → "t3.small"
        m = _MSK_UT_INSTANCE_RE.search(ut)
        itype = m.group(1).lower() if m else None
        specs = _MSK_VCPU_RAM.get(itype) if itype else None
        if specs is None and itype:
            parts = itype.split(".")
            if len(parts) == 2:
                specs = _arm_specs(parts[0], parts[1])
                if specs is None and itype in _EC2_TYPES_FOR_VCPU:
                    tinfo = _EC2_TYPES_FOR_VCPU[itype]
                    specs = (tinfo.get("vcpus"), tinfo.get("ram_gb"))

        # Storage rows (GB-Mo / Byte-Hours)
        is_storage = (
            any(u in unit_low for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"])
            or "storage" in blob_low
            or "storage" in ut.lower()
        ) and not (specs is not None and any(k in ut.lower() for k in ["kafka.t", "kafka.m", "kafka.r", "kafka.c", "broker-hour", "runconnect"]))

        if is_storage:
            is_monthly = any(u in unit_low for u in ["gb-mo", "gb month", "gb-month", "byte-mo", "byte-month"]) or unit_low in ("", "gb")
            mult = GB_TO_GIB if is_monthly else (GB_TO_GIB / 730.0)
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Managed Service for Apache Kafka",
                "gcp_sku_id":         "KAFKA-LOCAL-STORAGE",
                "gcp_sku_name":       "Managed Service for Apache Kafka: Local Storage",
                "gcp_sku_unit":       "GiBy.mo",
                "component":          "storage",
                "strategy":           "map",
                "unit_multiplier":    mult,
                "gcp_region":         region or r.get("gcp_region") or "global",
                "projection_note":    (f"MSK broker storage → Managed Service for Apache Kafka Local Storage (KAFKA-LOCAL-STORAGE); "
                                       f"$0.17/GiB-mo (cloud.google.com/managed-service-for-apache-kafka/pricing); unit_multiplier={mult:.4f}"),
                "mapping_confidence": 0.85,
            })
            continue

        if specs is None:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        "Compute Engine",
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "broker",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region or r.get("gcp_region"),
                "projection_note":    (f"MSK broker {itype or ut!r} not in instance table — "
                                       "passthrough at cost parity with Compute Engine label (self-hosted GCE fallback)"),
                "passthrough_reason": "unresolved_sku",
                "mapping_confidence": 0.40,
            })
            continue

        vcpu, ram_gib = specs
        dcu = 0.6 * float(vcpu) + 0.1 * float(ram_gib)
        is_connect = (itype and itype.startswith("mcu.")) or "runconnect" in blob_low or "connect" in blob_low
        is_arm = (itype and (itype.startswith("r6g") or itype.startswith("m7g") or itype.startswith("c7g") or itype.startswith("t4g") or "graviton" in blob_low or "arm" in blob_low))
        sku_id = "KAFKA-DCU-CONNECT" if is_connect else "KAFKA-DCU-CPURAM"
        sku_name = ("Managed Service for Apache Kafka: Connect CPU and RAM (DCU)"
                    if is_connect else
                    "Managed Service for Apache Kafka: CPU and RAM (DCU)")
        rate_str = "$0.12/DCU-h" if is_connect else "$0.09/DCU-h"
        worker_label = "Connect worker" if is_connect else "broker"
        arm_label = " (Graviton ARM)" if is_arm else ""

        note = (f"MSK {worker_label}{arm_label} ({itype}: {vcpu} vCPU / {ram_gib:g} GiB RAM) → "
                f"Managed Service for Apache Kafka ({sku_name}); "
                f"DCU={dcu:.2f} (0.6×vCPU + 0.1×GiB) → unit_multiplier={dcu:.2f} ({rate_str}); "
                f"replaces self-hosted-GCE proxy")

        out.append({
            "aws_li_key":         r["aws_li_key"],
            "gcp_service":        "Managed Service for Apache Kafka",
            "gcp_sku_id":         sku_id,
            "gcp_sku_name":       sku_name,
            "component":          "connect" if is_connect else "broker",
            "strategy":           "map",
            "unit_multiplier":    dcu,
            "gcp_region":         region or r.get("gcp_region") or "global",
            "projection_note":    note,
            "mapping_confidence": 0.85,
        })
    return out


# ---------------------------------------------------------------------------
# ARM (Graviton) EC2 static mapper
# ---------------------------------------------------------------------------
# Formula-driven — no per-instance-type dict. vCPU derived from AWS standard
# size names; RAM derived from the family's GiB-per-vCPU ratio. C4A is tried
# first via the catalog; if the SKU doesn't exist in the target region, N2D AMD
# is used instead. No hardcoded region lists — availability is read from the
# catalog's serviceRegions field on every resolve_sku call.

# Standard AWS size → vCPU count (same across all Graviton families)
_ARM_SIZE_VCPU: dict[str, int] = {
    "nano": 2, "micro": 2, "small": 2, "medium": 2, "large": 2,
    "xlarge": 4, "2xlarge": 8, "4xlarge": 16, "8xlarge": 32,
    "12xlarge": 48, "16xlarge": 64, "24xlarge": 96, "32xlarge": 128,
    "48xlarge": 192, "metal": 64,
}
# "medium" is 2 vCPU only for t4g (part of its irregular burstable sizing
# schedule, along with nano/micro/small below "large" — all genuinely 2 vCPU
# for t4g). Every other Graviton family (m6g/m7g/c6g/c7g/r6g/r7g/etc.) is
# genuinely 1 vCPU at "medium" — confirmed real: an m7g.medium row was priced
# at 2 vCPU (double the real spec) until an LLM outlier-fix caught it by hand.
# nano/micro/small aren't offered at all outside t4g, so they're never queried
# for another family in practice — only "medium" needed this override.
_ARM_SIZE_VCPU_NON_T4G_OVERRIDE: dict[str, int] = _inst_cfg.get("arm_size_vcpu_non_t4g_override", {"medium": 1})
_ARM_RAM_RATIO: dict[str, float]                 = _inst_cfg.get("arm_ram_ratio",                 {"c": 2.0, "m": 4.0, "r": 8.0, "x": 16.0, "i": 4.0, "h": 4.0})
_T4G_SIZE_RAM: dict[str, float]                  = _inst_cfg.get("t4g_size_ram",                  {"nano": 0.5, "micro": 1.0, "small": 2.0, "medium": 4.0, "large": 8.0, "xlarge": 16.0, "2xlarge": 32.0})

# Matches the Graviton family + size from usage_type (e.g. APS5-BoxUsage:m8g.2xlarge)
_ARM_UT_RE = re.compile(
    r'BoxUsage:([a-z]\d[a-z0-9]*g[a-z0-9]*)\.([a-z0-9]+)',
    re.IGNORECASE,
)


def _arm_specs(family: str, size: str):
    """Return (vcpu, ram_gib) or None when the combination is unknown."""
    fam = family.lower()
    is_t4g = fam.startswith("t") and fam.endswith("g")
    if is_t4g:
        vcpu = _ARM_SIZE_VCPU.get(size)
    else:
        vcpu = _ARM_SIZE_VCPU_NON_T4G_OVERRIDE.get(size, _ARM_SIZE_VCPU.get(size))
    if vcpu is None:
        return None
    if is_t4g:
        ram = _T4G_SIZE_RAM.get(size)
        return (vcpu, ram) if ram is not None else None
    ratio = _ARM_RAM_RATIO.get(fam[0])
    if ratio is None:
        return None
    return vcpu, float(vcpu) * ratio


# ---------------------------------------------------------------------------
# Burstable EC2 static mapper (t2/t3/t3a/t4g)
# ---------------------------------------------------------------------------
# t2/t3/t3a default to E2; t4g (ARM/Graviton) defaults to its own native
# burstable family, T2A Arm — NOT silently cross-architected to E2/x86 (a
# genuine binary-compatibility boundary, same principle applied everywhere
# else in this file). x86 is only ever surfaced as a disclosed option when
# genuinely cheaper, never switched to silently. Neither GCP family has a
# burst-credit billing model (the AWS CPUCredits rows are already ignored by
# the non_workload rule) — that's a pricing-model fact, not license to treat
# architecture as freely interchangeable.
# Specs: AWS t-family vCPU and RAM counts per instance size. Edit data/instance-specs.json to add types.
_BURSTABLE_EC2_SPECS: dict[str, tuple[int, float]] = {
    k: tuple(v) for k, v in _inst_cfg.get("burstable_ec2_specs", {}).items()
}

_BURST_ITYPE_RE = re.compile(
    r'\b(t[234][ag]?\.(?:[0-9]+x)?(?:xlarge|large|medium|small|micro|nano))\b',
    re.IGNORECASE,
)


_OPENSEARCH_ITYPE_RE = re.compile(r'\b([a-z]\d+[a-z]?)\.([a-z0-9]+)\.search\b', re.IGNORECASE)
_OPENSEARCH_ARM_RE = re.compile(r'^[a-z]\d+g$', re.IGNORECASE)


def map_opensearch(rows: list[dict]) -> list[dict]:
    """OpenSearch/Elasticsearch domain COMPUTE rows (r5.large.search,
    r6g.large.search, t3.medium.search, ...) map deterministically to
    self-managed Compute Engine — same core+ram breakdown, same
    cheapest_in_scope() cost-tier sweep with the generation floor, and the
    same ARM/x86/burstable branching already used for plain EC2 rows
    (map_gce_row) and MSK broker hours (map_msk). OpenSearch's own instance
    naming is identical to EC2's, just with a trailing '.search' suffix, so
    no separate vCPU/RAM table is needed — _arm_specs()/_BURSTABLE_EC2_SPECS
    (both formula/table-driven off the family's first letter and AWS's
    standard size names) apply unchanged.

    This replaces the previous no-op stub that deferred every OpenSearch row
    to the Phase 2 LLM sub-agent unconditionally. Rows whose instance type
    can't be parsed (no '.search' instance-hour row — storage, IOPS,
    snapshots, or an unrecognized family/size) still fall through to that
    LLM path via the returned llm_rows list, unchanged from before.

    'Self-managed GCE' is a real capability gap, not a like-for-like swap —
    OpenSearch is a managed service, this only prices the raw compute. Every
    emitted row discloses that so it reads as directional, not authoritative,
    same caveat the report's own methodology section already states.
    """
    out = []
    llm_rows = []
    for r in rows:
        region = r.get("gcp_region") or "global"
        raw_itype = (r.get("instance_type") or "").lower().strip()
        m = (_OPENSEARCH_ITYPE_RE.search(raw_itype)
             or _OPENSEARCH_ITYPE_RE.search(f"{r.get('usage_type') or ''} {r.get('operation') or ''}".lower()))
        if not m:
            llm_rows.append(r)
            continue

        family, size = m.group(1).lower(), m.group(2).lower()
        is_burstable = family in ("t2", "t3", "t3a", "t4g")
        specs = (_BURSTABLE_EC2_SPECS.get(f"{family}.{size}") if is_burstable
                 else _arm_specs(family, size))
        if specs is None and f"{family}.{size}" in _EC2_TYPES_FOR_VCPU:
            tinfo = _EC2_TYPES_FOR_VCPU[f"{family}.{size}"]
            specs = (tinfo.get("vcpus"), tinfo.get("ram_gb"))
        if specs is None:
            llm_rows.append(r)
            continue

        vcpu, ram_gib = specs
        is_arm = bool(_OPENSEARCH_ARM_RE.match(family))
        is_compute_workload = bool(re.match(r"^c\d", family))
        workloads = ("general",)

        if is_arm:
            native_default = "T2A Arm" if is_burstable else "C4A Arm"
            native_archs = ("arm",)
            tiers = ("burstable", "sustained") if is_burstable else ("sustained",)
        elif is_burstable:
            native_default = "E2"
            native_archs = ("x86",)
            tiers = ("burstable", "sustained")
        elif is_compute_workload:
            native_default = "C4D"
            native_archs = ("x86",)
            tiers = ("sustained",)
            workloads = ("compute",)
        else:
            native_default = "N4D"
            native_archs = ("x86",)
            tiers = ("sustained",)

        # Same N4D/T2A-Arm generation-floor fix as map_compute_burstable/
        # map_msk: a burstable default's own generation (E2:2 / T2A Arm:4)
        # must not be the floor for a cost-tier switch — only N4D/T2A Arm's
        # generation (4) is, so a switch can never land on N2D/T2D (gen 2).
        min_gen = None
        if is_burstable:
            min_gen = _GP_FAMILY_GENERATION.get("T2A Arm" if is_arm else "N4D", 4)

        family_label, core_desc, ram_desc, switched, reason = cheapest_in_scope(
            native_default, vcpu, ram_gib, region, archs=native_archs, tiers=tiers,
            workloads=workloads, min_generation=min_gen)
        cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, core_desc, region)
        ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region)

        cost_tag = ""
        if switched:
            cost_tag = (f" [cost-tier: {family_label} cheaper than {native_default} here, same/better perf]"
                        if reason == "cheaper"
                        else f" [cost-tier: {native_default} unavailable in region — {family_label} used instead]")

        for comp, sku, mult, desc in (
            ("core", cpu_sku, float(vcpu),    core_desc),
            ("ram",  ram_sku, float(ram_gib), ram_desc),
        ):
            strategy = "map" if sku else "passthrough"
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         sku if sku else None,
                "gcp_sku_name":       desc,
                "component":          comp,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         region,
                "projection_note":    (f"OpenSearch {family}.{size}.search → self-managed GCE "
                                       f"{family_label} ({vcpu} vCPU / {ram_gib:.1f} GiB); component={comp}; "
                                       "self-managed infra estimate, not a managed-service equivalent — "
                                       f"treat as directional only{cost_tag}"),
                "mapping_confidence": 0.70,
            })
    return out, llm_rows


def map_compute_burstable(rows: list[dict]) -> list[dict]:
    """Map t-family (t2/t3/t3a/t4g) EC2 hours to the cheaper of E2 (GCP's
    burstable-class family) or a sustained-performance alternative (N4D),
    compared on REAL per-region rates via cheapest_family().

    AWS CPU credits are a performance-availability mechanism, not a pricing
    discount — the AWS bill never gets cheaper for staying within baseline
    CPU, so there is no scenario where E2 is a strictly better deal than a
    cheaper sustained family meeting the same vCPU/RAM spec. Defaulting to E2
    unconditionally missed real savings: for an 8vCPU/32GB spec this session
    confirmed N4D undercuts E2 by ~20% in asia-south1 while costing ~9% MORE
    in asia-south2 — genuinely region-dependent, which is exactly why this
    must be a real rate comparison rather than a fixed family choice either
    way. Unit multipliers: vcpu count for core SKU, ram_gib for ram SKU.
    """
    out = []
    for r in rows:
        ut     = r.get("usage_type") or ""
        itype  = (r.get("instance_type") or "").lower().strip()
        region = r.get("gcp_region") or "global"

        # Prefer instance_type column; fall back to regex parse of usage_type
        if itype not in _BURSTABLE_EC2_SPECS:
            m = _BURST_ITYPE_RE.search(ut)
            itype = m.group(1).lower() if m else ""

        specs = _BURSTABLE_EC2_SPECS.get(itype)
        if specs is None:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "instance",
                "strategy":           "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    f"Burstable EC2 {itype or ut[:40]!r}: size not in table — passthrough",
                "mapping_confidence": 0.30,
            })
            continue

        vcpu, ram_gib = specs
        _sc_cfg = _cfg("burstable_shared_core") or {}
        _itype_prefix, _, _itype_size = itype.partition(".")
        _shared_core = (
            _sc_cfg.get("shared_core_sizes", {}).get(_itype_size)
            if _itype_prefix in (_sc_cfg.get("eligible_aws_prefixes") or [])
            else None
        )
        if _shared_core:
            vcpu = float(_shared_core["vcpu_fraction"])
            ram_gib = float(_shared_core["ram_gib"])
        # This is the ACTUAL, primary handler for burstable EC2 rows —
        # classify_mechanics.py routes t2/t3/t3a/t4g rows here BEFORE they
        # ever reach family_mapper.py's map_gce_row(), which only sees
        # burstable rows as a rarely-hit safety net. Confirmed real, severe
        # bug: this function's cheapest_in_scope() call was hardcoded to
        # archs=("x86",) regardless of the SOURCE instance's own
        # architecture — every real t4g (Graviton/ARM) burstable row was
        # being SILENTLY force-mapped onto an x86 GCP family (E2/N2D/etc.),
        # never even trying the native ARM (T2A) target first, with zero
        # disclosure that an architecture crossing happened at all. Fixed to
        # default to the row's own native architecture (never silently
        # cross it), then disclose (never silently switch) if the OTHER
        # architecture would be cheaper — same principle as the
        # architecture-review disclosures elsewhere in this codebase: ARM vs
        # x86 is a real binary-compatibility boundary a customer must
        # confirm, not something safe to swap into on cost alone.
        is_arm_source = itype.split(".")[0] == "t4g"
        native_default = "T2A Arm" if is_arm_source else "E2"
        native_archs = ("arm",) if is_arm_source else ("x86",)
        # min_generation pinned to N4D/T2A's own generation (4), not E2's (2):
        # E2 itself stays a valid candidate (it's always kept regardless of
        # floor — see cheapest_in_scope's default_label carve-out), but any
        # OTHER family a cost-tier switch lands on must be gen-4-or-newer.
        # Without this, the floor defaulted to E2's own generation (2), so
        # N2D AMD/T2D AMD (also gen 2) cleared it and won on price alone —
        # exactly the legacy-hardware substitution the floor exists to block,
        # just reached via the burstable default instead of a sustained one.
        sustained_alt = "N4D" if not is_arm_source else "T2A Arm"
        family_label, core_desc, ram_desc, switched, reason = cheapest_in_scope(
            native_default, vcpu, ram_gib, region, archs=native_archs, tiers=("burstable", "sustained"),
            min_generation=_GP_FAMILY_GENERATION.get(sustained_alt, 4))
        # _strict_resolve_sku, not resolve_sku — see its docstring: a plain
        # resolve_sku() call could continent-fallback to a different region's
        # SKU/price for a family cheapest_in_scope() already confirmed (via
        # strict exact-region matching) has no rate here at all.
        cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, core_desc, region)
        ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region)

        if switched and reason == "cheaper":
            note = (f"{itype} → {family_label} ({vcpu} vCPU / {ram_gib:.1f} GiB)"
                    f" [cost-tier: {family_label} cheaper than {native_default} here, same/better perf — "
                    f"AWS credits don't lower price]")
        elif switched:
            note = (f"{itype} → {family_label} ({vcpu} vCPU / {ram_gib:.1f} GiB)"
                    f" [cost-tier: {native_default} unavailable in region — {family_label} used instead, "
                    f"same/better perf]")
        else:
            note = f"{itype} → {native_default} (burstable); {vcpu} vCPU / {ram_gib:.1f} GiB"

        # Disclose (never silently switch) the OTHER architecture if it
        # would be cheaper for this same spec — mirrors the disclosure
        # already applied for this exact crossing in family_mapper.py's
        # map_gce_row(), kept in sync here since this is the function real
        # burstable rows actually reach.
        other_archs = ("x86",) if is_arm_source else ("arm",)
        other_default = "E2" if is_arm_source else "T2A Arm"
        other_label = _gp_family_by_label(other_default)
        if other_label:
            _, ocore, oram, _, _, _, _ = other_label
            ocore_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ocore, region)
            oram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, oram, region)
            fcore_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, core_desc, region)
            fram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, region)
            if None not in (ocore_rate, oram_rate, fcore_rate, fram_rate):
                other_total = vcpu * ocore_rate + ram_gib * oram_rate
                chosen_total = vcpu * fcore_rate + ram_gib * fram_rate
                if other_total < chosen_total:
                    pct = round((1 - other_total / chosen_total) * 100)
                    from_arch, to_arch = ("ARM", "x86") if is_arm_source else ("x86", "ARM")
                    note += (f" [architecture review recommended: {to_arch} {other_default} would be "
                             f"~{pct}% cheaper here than {family_label} — not switched automatically "
                             f"since {from_arch} binaries aren't {to_arch}-compatible without a rebuild; "
                             "confirm with customer whether this architecture is viable]")

        for comp, sku, mult, desc in (
            ("core", cpu_sku, float(vcpu),    core_desc),
            ("ram",  ram_sku, float(ram_gib), ram_desc),
        ):
            strategy = "map" if sku else "passthrough"
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         sku if sku else None,
                "gcp_sku_name":       desc if sku else f"{family_label} {comp}",
                "component":          comp,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         region,
                "projection_note":    note,
                "mapping_confidence": 0.85,
            })
    return out


def map_compute_arm(rows: list[dict]) -> list[dict]:
    """
    Static mapper for Graviton (ARM) EC2 instance-hours.

    For each row:
      1. Parse family (e.g. m8g) and size (e.g. 2xlarge) from usage_type.
      2. Derive vCPU and RAM GiB from formula (no per-instance lookup table).
      3. Sweep real ARM general-purpose families (C4A Arm, N4A) for the
         target GCP region/spec and use the cheapest one actually priced
         there. If NO ARM family has a rate in this region at all, the row
         goes to passthrough with a disclosed (never auto-applied) x86 cost
         estimate — ARM vs x86 is an instruction-set boundary, not a cost
         optimization, so it's always a customer decision, never a silent
         substitution. Region availability comes from the catalog — no
         hardcoded lists (except a small, explicit exceptions table in
         _KNOWN_PHANTOM_AVAILABILITY for confirmed cases where the catalog's
         own region listing is itself wrong).
      4. Emit core + ram components (strategy='map') or passthrough on failure.
    """
    out = []
    for r in rows:
        ut     = r.get("usage_type") or ""
        region = r.get("gcp_region") or "global"

        m = _ARM_UT_RE.search(ut)
        if not m:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "instance",
                "strategy":           "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    f"ARM EC2 usage_type not parseable: {ut[:60]}",
                "mapping_confidence": 0.30,
            })
            continue

        family = m.group(1).lower()
        size   = m.group(2).lower()
        specs  = _arm_specs(family, size)
        itype  = f"{family}.{size}"

        if specs is None:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "instance",
                "strategy":           "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    f"ARM EC2 {itype}: size/family not in formula tables — passthrough",
                "mapping_confidence": 0.30,
            })
            continue

        vcpu, ram_gib = specs

        # t4g is BURSTABLE (AWS CPU-credit family), unlike m7g/c7g/r7g/etc
        # which are sustained-performance Graviton. Per the Performance-Tier
        # Safety Rule, a burstable source may move to ANY cheaper GCP option
        # — including crossing out of the "ARM-native" default — because AWS
        # never charges less for staying within baseline; there is no
        # performance guarantee being silently downgraded. Every candidate
        # family comes from the single `_GP_FAMILIES` registry (not a local
        # hardcoded list) so a family added there later is automatically
        # considered here too, with no risk of this branch's list quietly
        # falling out of sync with everyone else's.
        if family == "t4g":
            # BUG (found during a repo-wide audit after fixing the same class
            # of issue in family_mapper.py's map_gce_row()): this used to
            # sweep archs=("x86","arm") TOGETHER in one call — if an x86
            # family won the sweep, it got silently priced and used, no
            # disclosure at all. Burstable-vs-sustained is a performance-tier
            # axis (safe to cross freely per the Performance-Tier Safety
            # Rule — AWS CPU credits never make staying idle cheaper), but
            # ARM-vs-x86 is a SEPARATE, orthogonal axis (instruction-set
            # compatibility) that's never safe to cross silently regardless
            # of tier — same reasoning already applied to every other
            # ARM/x86 boundary in this file and in family_mapper.py's
            # is_burstable ARM handling. Fixed to sweep ARM only, then
            # disclose (never auto-switch) a cheaper x86 alternative.
            fam_label, cpu_desc, ram_desc, switched, reason = cheapest_in_scope(
                "C4A Arm", vcpu, ram_gib, region,
                archs=("arm",), tiers=("burstable", "sustained"))
            cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, region) if cpu_desc else None
            ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region) if ram_desc else None
            cost_tag = ""
            if cpu_sku and ram_sku:
                gcp_family = fam_label
                if switched:
                    cost_tag = (" [cost-tier: t4g burstable — AWS CPU credits don't lower AWS price, "
                                "so cheapest available ARM family is a pure win, no performance downside]")
                x86_label, x86_core, x86_ram, _, _ = cheapest_in_scope(
                    "N4D", vcpu, ram_gib, region, archs=("x86",), tiers=("burstable", "sustained"))
                arm_core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, cpu_desc, region)
                arm_ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, region)
                x86_core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_core, region)
                x86_ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_ram, region)
                if None not in (arm_core_rate, arm_ram_rate, x86_core_rate, x86_ram_rate):
                    arm_total = vcpu * arm_core_rate + ram_gib * arm_ram_rate
                    x86_total = vcpu * x86_core_rate + ram_gib * x86_ram_rate
                    if x86_total < arm_total:
                        pct = round((1 - x86_total / arm_total) * 100)
                        cost_tag += (f" [architecture review recommended: x86 {x86_label} would be "
                                     f"~{pct}% cheaper here than {fam_label} — not switched automatically "
                                     "since Graviton/ARM binaries aren't x86-compatible without a rebuild; "
                                     "confirm with customer whether x86 is viable]")
            else:
                cpu_sku = ram_sku = None
                gcp_family = fam_label
                passthrough_reason = "family_not_available_in_region"
        else:
            # Was hardcoded to always try "C4A Arm Instance Core/Ram" directly,
            # with NO cheapest_in_scope() sweep and NO workload-tier awareness at
            # all — a memory-oriented Graviton source (r6g/r7g) or general-purpose
            # one (m6g/m7g) was force-mapped onto C4A regardless of whether N4A
            # (GCP's other real general-purpose ARM family) might be available/
            # cheaper, and never disclosed a cheaper x86 sustained alternative
            # either (unlike every other compute mapper in this file). Fixed to
            # do a real sweep — archs=("arm",) so a sustained Graviton source
            # never silently downgrades to T2A (burstable ARM, now correctly
            # tagged in _GP_FAMILY_TIER) — and to disclose (never silently
            # switch) a cheaper x86 alternative, matching the same
            # architecture-review pattern used everywhere else for this exact
            # crossing.
            #
            # workloads uses _arm_workloads() (every workload tag actually
            # discovered among arch='arm' families — currently general/
            # compute/memory from N4A/T2A Arm/C4A Arm) rather than this
            # family's own AWS-side letter (m=general/c=compute/r=memory),
            # because GCP's ARM lineup doesn't split by workload as granularly
            # as x86 does — C4A Arm and N4A are both legitimate real
            # candidates for any Graviton workload category regardless of
            # which single tag each carries; letting real per-region
            # availability/price decide is more useful than a workload filter
            # that would exclude a perfectly valid, cheaper option.
            fam_label, cpu_desc, ram_desc, switched, reason = cheapest_in_scope(
                "C4A Arm", vcpu, ram_gib, region, archs=("arm",), tiers=("sustained",),
                workloads=_arm_workloads())
            cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, region) if cpu_desc else None
            ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region) if ram_desc else None
            cost_tag = ""
            found_arm = bool(cpu_sku and ram_sku)
            if found_arm:
                gcp_family = fam_label
                if switched:
                    cost_tag = (f" [cost-tier: {fam_label} cheaper here, same tier as C4A Arm]" if reason == "cheaper"
                                else f" [cost-tier: C4A Arm unavailable in region — {fam_label} used instead, same tier]")
            else:
                cpu_sku = ram_sku = None
                gcp_family = fam_label
                passthrough_reason = "family_not_available_in_region"
                x86_label, x86_core, x86_ram, _, _ = cheapest_in_scope(
                    "N4D", vcpu, ram_gib, region, archs=("x86",), tiers=("sustained",))
                x86_core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_core, region)
                x86_ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_ram, region)
                if x86_core_rate is not None and x86_ram_rate is not None:
                    x86_total = vcpu * x86_core_rate + ram_gib * x86_ram_rate
                    cost_tag = (f" [architecture review recommended: no ARM family available in this "
                                f"region; x86 {x86_label} would cost ~${x86_total:.4f}/hr here — not "
                                "switched automatically since Graviton/ARM binaries aren't x86-compatible "
                                "without a rebuild; confirm with customer whether x86 is viable, or "
                                "whether a different region is acceptable]")
                    hint = _nearby_arm_hint(region, vcpu, ram_gib, "C4A Arm", ("sustained",), _arm_workloads())
                    if hint:
                        hint_region, hint_label, hint_cost = hint
                        cost_tag = cost_tag[:-1] + (f"; {hint_label} IS available in nearby {hint_region} "
                                                     f"at ~${hint_cost:.4f}/hr if migrating region is acceptable]")

            # Disclose (never silently switch) a cheaper x86 alternative when a
            # real ARM SKU WAS found above — mirrors the disclosure already
            # applied for this exact crossing in family_mapper.py's
            # map_gce_row() and apply_static_mappings.py's
            # map_compute_burstable().
            if found_arm:
                x86_label, x86_core, x86_ram, x86_switched, _ = cheapest_in_scope(
                    "N4D", vcpu, ram_gib, region, archs=("x86",), tiers=("sustained",))
                arm_core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, cpu_desc, region)
                arm_ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, ram_desc, region)
                x86_core_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_core, region)
                x86_ram_rate = _family_hourly_rate(GCP_COMPUTE_ENGINE, x86_ram, region)
                if None not in (arm_core_rate, arm_ram_rate, x86_core_rate, x86_ram_rate):
                    arm_total = vcpu * arm_core_rate + ram_gib * arm_ram_rate
                    x86_total = vcpu * x86_core_rate + ram_gib * x86_ram_rate
                    if x86_total < arm_total:
                        pct = round((1 - x86_total / arm_total) * 100)
                        cost_tag += (f" [architecture review recommended: x86 {x86_label} would be "
                                     f"~{pct}% cheaper here than {fam_label} — not switched automatically "
                                     "since Graviton/ARM binaries aren't x86-compatible without a rebuild; "
                                     "confirm with customer whether x86 is viable]")

        for comp, sku, mult, desc in (
            ("core", cpu_sku, float(vcpu),    cpu_desc),
            ("ram",  ram_sku, float(ram_gib), ram_desc),
        ):
            strategy = "map" if sku else "passthrough"
            row_dict = {
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         sku if sku else None,
                "gcp_sku_name":       desc if sku else None,
                "component":          comp,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         region,
                "projection_note":    (
                    f"{itype} → {gcp_family}; {vcpu} vCPU / {ram_gib:.1f} GiB RAM{cost_tag}"
                ),
                "mapping_confidence": 0.82,
            }
            if not sku:
                row_dict["passthrough_reason"] = passthrough_reason
            out.append(row_dict)
    return out


# ---------------------------------------------------------------------------
# Windows EC2 static mapper
# ---------------------------------------------------------------------------
# EC2 instance type → (vCPU, RAM_GiB). Covers all instance types commonly
# seen in Windows-licensed EC2 billing. Missing types fall to passthrough.
_WIN_EC2_SPECS: dict[str, tuple[int, float]] = {
    # t2 family
    "t2.nano": (1, 0.5), "t2.micro": (1, 1.0), "t2.small": (1, 2.0),
    "t2.medium": (2, 4.0), "t2.large": (2, 8.0), "t2.xlarge": (4, 16.0),
    "t2.2xlarge": (8, 32.0),
    # t3 family
    "t3.nano": (2, 0.5), "t3.micro": (2, 1.0), "t3.small": (2, 2.0),
    "t3.medium": (2, 4.0), "t3.large": (2, 8.0), "t3.xlarge": (4, 16.0),
    "t3.2xlarge": (8, 32.0),
    # t3a family
    "t3a.nano": (2, 0.5), "t3a.micro": (2, 1.0), "t3a.small": (2, 2.0),
    "t3a.medium": (2, 4.0), "t3a.large": (2, 8.0), "t3a.xlarge": (4, 16.0),
    "t3a.2xlarge": (8, 32.0),
    # m4 family
    "m4.large": (2, 8.0), "m4.xlarge": (4, 16.0), "m4.2xlarge": (8, 32.0),
    "m4.4xlarge": (16, 64.0), "m4.10xlarge": (40, 160.0), "m4.16xlarge": (64, 256.0),
    # m5 family
    "m5.large": (2, 8.0), "m5.xlarge": (4, 16.0), "m5.2xlarge": (8, 32.0),
    "m5.4xlarge": (16, 64.0), "m5.8xlarge": (32, 128.0), "m5.12xlarge": (48, 192.0),
    "m5.16xlarge": (64, 256.0), "m5.24xlarge": (96, 384.0),
    # m5a family
    "m5a.large": (2, 8.0), "m5a.xlarge": (4, 16.0), "m5a.2xlarge": (8, 32.0),
    "m5a.4xlarge": (16, 64.0), "m5a.12xlarge": (48, 192.0), "m5a.24xlarge": (96, 384.0),
    # m6i family
    "m6i.large": (2, 8.0), "m6i.xlarge": (4, 16.0), "m6i.2xlarge": (8, 32.0),
    "m6i.4xlarge": (16, 64.0), "m6i.8xlarge": (32, 128.0), "m6i.12xlarge": (48, 192.0),
    "m6i.16xlarge": (64, 256.0), "m6i.24xlarge": (96, 384.0), "m6i.32xlarge": (128, 512.0),
    # c4 family
    "c4.large": (2, 3.75), "c4.xlarge": (4, 7.5), "c4.2xlarge": (8, 15.0),
    "c4.4xlarge": (16, 30.0), "c4.8xlarge": (36, 60.0),
    # c5 family
    "c5.large": (2, 4.0), "c5.xlarge": (4, 8.0), "c5.2xlarge": (8, 16.0),
    "c5.4xlarge": (16, 32.0), "c5.9xlarge": (36, 72.0), "c5.18xlarge": (72, 144.0),
    # c5a family
    "c5a.large": (2, 4.0), "c5a.xlarge": (4, 8.0), "c5a.2xlarge": (8, 16.0),
    "c5a.4xlarge": (16, 32.0), "c5a.8xlarge": (32, 64.0), "c5a.12xlarge": (48, 96.0),
    # r5 family
    "r5.large": (2, 16.0), "r5.xlarge": (4, 32.0), "r5.2xlarge": (8, 64.0),
    "r5.4xlarge": (16, 128.0), "r5.8xlarge": (32, 256.0), "r5.12xlarge": (48, 384.0),
    # r5a family (AMD)
    "r5a.large": (2, 16.0), "r5a.xlarge": (4, 32.0), "r5a.2xlarge": (8, 64.0),
    "r5a.4xlarge": (16, 128.0), "r5a.8xlarge": (32, 256.0), "r5a.12xlarge": (48, 384.0),
    "r5a.16xlarge": (64, 512.0), "r5a.24xlarge": (96, 768.0),
    # r6i family
    "r6i.large": (2, 16.0), "r6i.xlarge": (4, 32.0), "r6i.2xlarge": (8, 64.0),
    "r6i.4xlarge": (16, 128.0), "r6i.8xlarge": (32, 256.0), "r6i.12xlarge": (48, 384.0),
}

# Windows Server Standard Edition license SKU ("Licensing Fee for Windows
# Server 2019 Standard Edition on VM", SKU 1991-54F9-2129).
# Official pricing (https://cloud.google.com/compute/disks-image-pricing,
# verified 2026-12-11): Windows Server is billed at $0.046 USD/hour per
# visible vCPU (flat $0.023/h applies only to f1-micro/g1-small).
# Accordingly, map_compute_windows() emits unit_multiplier = float(vcpu).
#
# Hardcoding the "2019" year has no cost-accuracy impact regardless of the
# AWS bill's actual Windows version: every Standard Edition SKU (2008..2022)
# is priced identically at $0.046/vCPU-h — GCP doesn't price this license by
# version.
#
# A genuinely cheaper option — BYOL (Bring Your Own License), $0.00/h — also
# exists in the real catalog, but is NEVER silently assumed here: CUR data
# alone can't confirm whether the customer holds an eligible portable license
# (Microsoft Software Assurance / License Mobility) to bring, and AWS's
# "License Included" billing model specifically means they're paying
# per-use through AWS, not that they lack one. Same evidence-vs-fabrication
# principle as elsewhere in this file — disclosed as a customer-verifiable
# option (see note below), never silently substituted.
_WIN_LICENSE_SKU = "1991-54F9-2129"
_WIN_BYOL_NOTE = (" [if you hold an eligible portable Windows Server license via Microsoft "
                  "Software Assurance/License Mobility, GCP's BYOL licensing option is $0/h — "
                  "verify eligibility with customer, not inferable from AWS billing data alone]")

# SQL Server license SKUs on Compute Engine
# (https://cloud.google.com/compute/disks-image-pricing, verified 2026-12-11).
# Two-SKU design for Standard Edition ($0.1200 USD per core/hour, 4-core min):
#   - 1-4 vCPU: $0.48/h flat 4-core minimum SKU 6B90-18D5-E700 (unit_multiplier = 1.0)
#   - >4 vCPU:  $0.12/h per-vCPU SKU F685-956C-2D64 (unit_multiplier = float(vcpu))
# Standard edition: 2019 SKUs used as the canonical year-independent proxy
# (GCP prices Standard identically across 2014/2016/2017/2019/2022/2025).
_SQL_STD_SKU_LE4  = "6B90-18D5-E700"   # SQL Server 2019 Standard on VM, 1-4 vCPU
_SQL_STD_SKU_GT4  = "F685-956C-2D64"   # SQL Server 2019 Standard on VM, >4 vCPU
_SQL_ENT_SKU_LE4  = "0BA1-9A4F-3F6A"   # SQL Server 2017 Enterprise on VM, 1-4 vCPU
_SQL_ENT_SKU_GT4  = "0810-E21D-8709"   # SQL Server 2019 Enterprise on VM, >4 vCPU
_SQL_WEB_SKU_LE4  = None               # Web edition: not supported on standard VMs
_SQL_WEB_SKU_GT4  = None

_WIN_ITYPE_RE = re.compile(
    r'\b([a-z][0-9][a-z0-9]*\.(?:[0-9]+x)?(?:xlarge|large|medium|micro|small|nano|metal))\b',
    re.IGNORECASE,
)


def _detect_sql_server_sku(product: str, operation: str, vcpu: int) -> tuple[str | None, str]:
    """Return (sku_id, edition_label) for a SQL Server license component, or (None, '')."""
    blob = f"{product} {operation}".lower()
    if "sql server" not in blob and "sql std" not in blob and "sql ent" not in blob:
        return None, ""
    gt4 = vcpu > 4
    if "enterprise" in blob:
        sku = _SQL_ENT_SKU_GT4 if gt4 else _SQL_ENT_SKU_LE4
        label = "Enterprise"
    else:
        sku = _SQL_STD_SKU_GT4 if gt4 else _SQL_STD_SKU_LE4
        label = "Standard"
    vcpu_tier = f"{'more than' if gt4 else '1 to'} 4 vCPU"
    return sku, f"SQL Server 2019 {label} Edition license ({vcpu_tier})"


def map_compute_windows(rows: list[dict]) -> list[dict]:
    """
    Static mapper for Windows EC2 instance-hours.

    Emits three or four components per row:
      core       — E2/N2D vCPU-hours (same as Linux compute_breakdown)
      ram        — E2/N2D RAM GiB-hours
      license    — Windows Server 2019 Standard Edition license ($0.046/vCPU-h, scaled by vCPU)
      sql_license — SQL Server license when product/operation mentions SQL Server ($0.48/h 1-4 vCPU min; $0.12/vCPU-h >4 vCPU)

    The license components use global SKUs so gcp_region does not affect the rate.
    Falls back through _EC2_TYPES and row vCPU/RAM fields before passthrough.
    """
    out: list[dict] = []
    for r in rows:
        op = r.get("operation") or ""
        ut = r.get("usage_type") or ""
        region = r.get("gcp_region") or ""

        # Derive region from usage_type prefix when blank/global
        if not region or region == "global":
            m = _UT_PREFIX_RE.match(ut)
            if m:
                region = _UT_PREFIX_TO_GCP.get(m.group(1).lower(), region)

        # Extract instance type from operation ("On Demand Windows t2.xlarge Instance Hour")
        m = _WIN_ITYPE_RE.search(op) or _WIN_ITYPE_RE.search(ut)
        itype = (r.get("instance_type") or (m.group(1) if m else "") or "").lower().strip() or None
        specs = _WIN_EC2_SPECS.get(itype) if itype else None
        if specs is None and itype and itype in _EC2_TYPES:
            _ec2_e = _EC2_TYPES[itype]
            if _ec2_e.get("vcpus") and _ec2_e.get("memory_gb"):
                specs = (_ec2_e["vcpus"], _ec2_e["memory_gb"])
        if specs is None and r.get("instance_vcpus") and r.get("instance_ram_gb"):
            specs = (r["instance_vcpus"], r["instance_ram_gb"])

        if specs is None:
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         None,
                "gcp_sku_name":       None,
                "component":          "instance",
                "strategy":           "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier":    1.0,
                "gcp_region":         region or r.get("gcp_region"),
                "projection_note":    (f"Windows EC2 {itype or repr(op[:60])} — instance type not in "
                                       "table; passthrough at cost parity (includes OS license)"),
                "mapping_confidence": 0.40,
            })
            continue

        vcpu, ram_gib = specs
        is_arm = itype.split(".")[0] in ("t4g", "m6g", "c6g", "r6g", "m7g", "c7g")
        # t2/t3/t3a are AWS's burstable families; everything else in
        # _WIN_EC2_SPECS (m4/m5/m5a/m6i/c4/c5/c5a/r5/r6i) is sustained-
        # performance. These MUST branch separately: defaulting every non-ARM
        # row to E2 regardless of source family (as this used to) mapped
        # genuinely sustained AWS instances — which never burst on AWS either
        # — onto GCP's burstable family, a real performance-tier downgrade,
        # not just a missed cost optimization. Only the burstable branch may
        # ever land on E2; the sustained branch stays within the sustained
        # tier (N2D/N4D/T2D) so a "cheaper" pick can never mean "lower tier."
        is_burstable = itype.split(".")[0] in ("t2", "t3", "t3a")
        # Workload scoping (Performance-Tier Safety Rule, same as
        # map_gce_row()): a compute-optimized source (c4/c5/c5a) must only be
        # compared against GCP's compute-optimized line (C4/C4D/C4N/...),
        # never silently cross into general-purpose N4/N4D even if cheaper;
        # a memory-optimized source (r5/r6i) stays in the general/N-series
        # pool (GCP's dedicated M-series has large fixed minimum sizes unfit
        # for arbitrary r5.large-style requests — same reasoning as
        # family_mapper.py's map_gce_row()). Was previously hardcoded to
        # "general" workload for every non-ARM/non-burstable row regardless
        # of AWS family letter — silently letting a compute-optimized c5/c5a
        # Windows instance shop against the cheaper general-purpose pool.
        aws_prefix = itype[0] if itype else "m"
        is_compute_workload = aws_prefix == "c"
        sustained_workloads = ("compute",) if is_compute_workload else ("general",)
        sustained_default = "C4D" if is_compute_workload else "N4D"
        switched = False
        if is_arm:
            # Confirmed dead code today (AWS doesn't sell Windows on
            # Graviton) but fixed for consistency anyway, and because this
            # branch had its own real bug: it previously fell back to
            # "C4A Instance Core"/"C4A Instance Ram" (missing "Arm"), which
            # never resolves to any SKU — the fallback silently failed every
            # time regardless of region. Now uses the same registry-driven
            # sweep as every other ARM branch: T2A ARM's default preference is
            # preserved via `default_label`, but if it's unavailable ANY
            # sustained ARM family in `_GP_FAMILIES` is a valid same-tier pick.
            family_label, cpu_desc, ram_desc, switched, reason = cheapest_in_scope(
                "T2A Arm", vcpu, ram_gib, region, archs=("arm",), tiers=("sustained",))
            # _strict_resolve_sku everywhere below — see its docstring: avoids
            # resolve_sku()'s continent-fallback silently substituting a
            # different region's SKU/price for a family cheapest_in_scope()
            # already confirmed has no rate in THIS region.
            cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, region)
            ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region)
        elif is_burstable:
            family_label, cpu_desc, ram_desc, switched, reason = cheapest_in_scope(
                "E2", vcpu, ram_gib, region, archs=("x86",), tiers=("burstable", "sustained"))
            cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, region)
            ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region)
        else:
            family_label, cpu_desc, ram_desc, switched, reason = cheapest_in_scope(
                sustained_default, vcpu, ram_gib, region, archs=("x86",), tiers=("sustained",),
                workloads=sustained_workloads)
            cpu_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, cpu_desc, region)
            ram_sku = _strict_resolve_sku(GCP_COMPUTE_ENGINE, ram_desc, region)

        cost_tier_note = ""
        if switched:
            cost_tier_note = (f" [cost-tier: {family_label} cheaper here, same tier as default]" if reason == "cheaper"
                              else f" [cost-tier: default unavailable in region — {family_label} used instead, same tier]")

        sql_sku, sql_desc = _detect_sql_server_sku(
            r.get("product") or "", op, vcpu)
        sql_suffix = f" + SQL Server {sql_desc.split()[2]} license" if sql_sku else ""
        note_base = (f"Windows EC2 {itype} ({vcpu} vCPU, {ram_gib} GiB) → "
                     f"{family_label} core+RAM + Windows Server Standard license "
                     f"($0.046/vCPU-h × {vcpu} vCPU; cloud.google.com/compute/all-pricing){sql_suffix}{cost_tier_note}")

        sql_mult = float(vcpu) if vcpu > 4 else 1.0
        components = [
            ("core",        cpu_sku,           float(vcpu),    cpu_desc),
            ("ram",         ram_sku,           float(ram_gib), ram_desc),
            ("license",     _WIN_LICENSE_SKU,  float(vcpu),    "Windows Server 2019 Standard Edition license"),
        ]
        if sql_sku:
            components.append(("sql_license", sql_sku, sql_mult, sql_desc))

        for comp, sku, mult, desc in components:
            strategy = "map" if sku else "passthrough"
            out.append({
                "aws_li_key":         r["aws_li_key"],
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         sku,
                "gcp_sku_name":       desc,
                "component":          comp,
                "strategy":           strategy,
                "unit_multiplier":    mult,
                "gcp_region":         region or r.get("gcp_region"),
                "projection_note":    note_base + (_WIN_BYOL_NOTE if comp == "license" else ""),
                "mapping_confidence": 0.82,
            })
    return out


_resolved_instance_types_cache: dict[str, str] = {}

_ITYPE_RE = re.compile(r'^(?:db\.)?([a-z]+)(\d+)([a-z]*)\.(.*)$')

_ITYPE_FROM_UT_RE = re.compile(
    r'(?:BoxUsage:|InstanceUsage:)?\b((?:db\.)?[a-z][a-z0-9]*\.[0-9]*x?(?:large|medium|small|micro|nano|metal|l))\b',
    re.IGNORECASE,
)


def _resolve_instance_type(r):
    itype = r.get("instance_type")
    if itype:
        return itype
    for field in ("usage_type", "operation"):
        val = r.get(field) or ""
        for m in re.finditer(r'[a-zA-Z0-9_\-\.:]+', val):
            tok = m.group(0).split(":")[-1].strip(".,;:()")
            clean = re.sub(r'^(?:db\.|cache\.|kafka\.)', '', tok, flags=re.IGNORECASE).lower().strip()
            if clean and not clean.startswith("_") and clean in _EC2_TYPES:
                if tok.lower().startswith("db."):
                    return f"db.{clean}"
                return clean
    m = _ITYPE_FROM_UT_RE.search(r.get("usage_type") or "")
    if m:
        itype = m.group(1)
        if itype.endswith("xl") and not itype.endswith("xlarge"):
            itype += "arge"
        return itype
    m = _ITYPE_FROM_UT_RE.search(r.get("operation") or "")
    if m:
        itype = m.group(1)
        if itype.endswith("xl") and not itype.endswith("xlarge"):
            itype += "arge"
        return itype
    return None


def derive_identity(product: str = "", usage_type: str = "", instance_type: str = "") -> dict:
    """Pure helper deriving compute identity: {arch, instance_family, vendor, workload}.
    arch: 'arm64' | 'x86_64'
    vendor: 'intel' | 'amd' | 'graviton' | 'aws'
    instance_family: 'm7g' | 'c7i' | 'r5' | ...
    """
    itype = (instance_type or "").strip()
    if not itype:
        mock_r = {"product": product, "usage_type": usage_type, "operation": ""}
        itype = _resolve_instance_type(mock_r) or ""

    if not itype and usage_type:
        m = re.search(r'(?:BoxUsage:|InstanceUsage:|Fargate-)?([a-z][0-9][a-z0-9]*(?:\.[a-z0-9]+)?)', usage_type, re.IGNORECASE)
        if m:
            itype = m.group(1)

    if not itype:
        blob = f"{product} {usage_type}".lower()
        if "graviton" in blob or "fargate-arm" in blob or "arm64" in blob:
            return {"arch": "arm64", "instance_family": "fargate", "vendor": "graviton", "workload": "general"}
        return {"arch": "", "instance_family": "", "vendor": "", "workload": ""}

    clean = re.sub(r'^(?:db\.|cache\.|kafka\.)', '', itype.strip().lower())
    fam = clean.split(".")[0]
    raw_arch, workload = family_arch(fam)

    if raw_arch == "arm":
        arch = "arm64"
        vendor = "graviton"
    elif raw_arch == "amd":
        arch = "x86_64"
        vendor = "amd"
    else:
        arch = "x86_64"
        vendor = "intel"

    return {
        "arch": arch,
        "instance_family": fam,
        "vendor": vendor,
        "workload": workload,
    }


def _backfill_specs_from_ec2_types(r, itype):
    if r.get("instance_vcpus") and r.get("instance_ram_gb"):
        return
    key = (itype or "").lower().strip()
    if key.startswith("db."):
        key = key[3:]
    entry = _EC2_TYPES.get(key)
    if not entry:
        return
    if not r.get("instance_vcpus") and entry.get("vcpus"):
        r["instance_vcpus"] = entry["vcpus"]
    if not r.get("instance_ram_gb") and entry.get("ram_gb"):
        r["instance_ram_gb"] = entry["ram_gb"]


_ACCEL_RE = re.compile(r'^(\d+)x\s+NVIDIA\s+(?:Tesla\s+)?([A-Za-z0-9]+)(?:\s+(\d+)GB)?$', re.IGNORECASE)


def _aws_gpu_spec(instance_type):
    entry = _EC2_TYPES.get(instance_type)
    if not entry:
        return None
    accel = (entry.get("accelerator") or "").strip()
    m = _ACCEL_RE.match(accel)
    if not m:
        return None
    count = int(_GPU_COUNT_PER_INSTANCE.get(instance_type.lower(), m.group(1)))
    model = m.group(2).upper()
    vram = int(m.group(3)) if m.group(3) else None
    return model, vram, count


def parse_instance(itype):
    if not itype:
        return None
    raw = itype.lower().strip()
    clean = re.sub(r'^(?:db\.|cache\.|kafka\.|ml\.)', '', raw)
    entry = _EC2_TYPES.get(clean)
    if entry:
        fam, _, sz = clean.partition(".")
        m = re.match(r'^([a-z]+[a-z0-9-]*?)(\d+)([a-z0-9-]*)$', fam)
        if m:
            prefix = m.group(1).rstrip("-")
            gen = int(m.group(2))
            suffixes = m.group(3)
        else:
            prefix = fam.rstrip("-")
            gen = 1
            suffixes = ""
        return {
            "prefix": prefix,
            "gen": gen,
            "suffixes": suffixes,
            "size": sz,
            "vcpus": entry.get("vcpus"),
            "ram_gb": entry.get("ram_gb"),
            "arch": entry.get("arch"),
            "chip": entry.get("chip"),
            "accelerator": entry.get("accelerator"),
        }
    m = _ITYPE_RE.match(raw)
    if not m:
        return None
    return {
        "prefix": m.group(1),
        "gen": int(m.group(2)),
        "suffixes": m.group(3),
        "size": m.group(4)
    }


def get_gcp_family(parsed):
    prefix   = parsed["prefix"]
    suffixes = parsed["suffixes"]
    gen      = parsed["gen"]

    workload = _AWS_WORKLOAD.get(prefix, "general")

    if prefix in _ARM_PREFIX:
        arch = "arm"
    else:
        arch = "intel"
        for char, detected in _ARCH_SUFFIX.items():
            if char in suffixes:
                arch = detected
                break

    target = _GCP_FAMILIES.get(workload, {}).get(arch)
    if not target:
        return None, False

    family = target["family"]
    if gen < target.get("min_aws_gen", 1):
        family = target.get("prev_gen_family", family)

    return family, target.get("arm_sku", False)


_RHEL_VCPU_BANDS = [
    (127, "Red Hat Enterprise Linux 9 on VM with 128 VCPU or more"),
    (8, "Red Hat Enterprise Linux 9 on VM with 9 to 127 VCPU"),
    (0, "Red Hat Enterprise Linux 9 on VM with up to 8 VCPU"),
]

_UBUNTU_PRO_VCPU_BANDS = [
    (221, "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 222 or more VCPU (CPU cost)"),
    (97,  "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 98 to 221 VCPU (CPU cost)"),
    (79,  "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 80 to 97 VCPU (CPU cost)"),
    (49,  "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 50 to 79 VCPU (CPU cost)"),
    (17,  "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 18 to 49 VCPU (CPU cost)"),
    (9,   "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 10 to 17 VCPU (CPU cost)"),
    (5,   "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 6 to 9 VCPU (CPU cost)"),
    (3,   "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 4 to 5 VCPU (CPU cost)"),
    (1,   "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with 2 to 3 VCPU (CPU cost)"),
    (0,   "Licensing Fee for Ubuntu Pro 22.04 LTS (Jammy Jellyfish) on VM with up to 1 VCPU (CPU cost)"),
]

_SUSE_VCPU_BANDS = [
    (5, "Licensing Fee for SUSE Linux Enterprise Server 15 on VM with 6 or more VCPU"),
    (3, "Licensing Fee for SUSE Linux Enterprise Server 15 on VM with 4 to 5 VCPU"),
    (0, "Licensing Fee for SUSE Linux Enterprise Server 15 on VM with up to 3 VCPU"),
]


def _is_accelerator_instance(r: dict, parsed: dict | None = None) -> bool:
    """Return True if the instance is a GPU, Trainium, Inferentia, or other accelerator shape."""
    itype = (r.get("instance_type") or "").strip().lower()
    p = parsed or parse_instance(itype)
    prefix = (p.get("prefix") or "").lower() if p else ""
    if _AWS_WORKLOAD.get(prefix) == "accelerated":
        return True
    if _accel_kind(p, itype) == "tpu_mappable":
        return True
    if prefix.startswith(("inf", "trn")) or itype.startswith(("inf", "trn")):
        return True
    if itype and _aws_gpu_spec(itype):
        return True
    entry = _EC2_TYPES.get(itype) or {}
    if entry.get("accelerator"):
        return True
    if prefix and _gpu_profile(prefix, p.get("gen", 1) if p else 1, r.get("instance_vcpus") or 2):
        return True
    return False


def _license_entries(r, aws_key, gcp_region, vcpus, ram):
    if _is_accelerator_instance(r):
        return []

    os_name = (r.get("operating_system") or "").strip().lower()
    license_model = (r.get("license_model") or "").strip().lower()
    product_str = (r.get("product") or "").strip().lower()
    operation_str = (r.get("operation") or "").strip().lower()
    usage_type_str = (r.get("usage_type") or "").strip().lower()
    db_engine = (r.get("database_engine") or "").strip().lower()

    # Oracle DB: branch on license_model (A-4)
    if "oracle" in os_name or "oracle" in db_engine or "oracle" in operation_str or "oracle" in product_str:
        if "license included" in license_model or "license-included" in license_model:
            return [{
                "aws_li_key": aws_key, "gcp_service": "Cloud SQL",
                "gcp_sku_name": "Oracle Database License (License Included)", "component": "license",
                "strategy": "passthrough", "unit_multiplier": 1.0, "gcp_region": gcp_region,
                "passthrough_reason": "no_gcp_equivalent",
                "projection_note": "Oracle license — License Included; no native GCP managed license equivalent, carry over or renegotiate",
                "mapping_confidence": 0.50, "is_workload": True, "break_down": True,
            }]
        return [{
            "aws_li_key": aws_key, "gcp_service": "Cloud SQL",
            "gcp_sku_name": "Oracle Database License (BYOL)", "component": "license",
            "strategy": "passthrough", "unit_multiplier": 1.0, "gcp_region": gcp_region,
            "passthrough_reason": "no_gcp_equivalent",
            "projection_note": "Oracle license — BYOL; not modeled, add separately",
            "mapping_confidence": 0.50, "is_workload": True, "break_down": True,
        }]

    if "byol" in license_model:
        return []

    combined_os_blob = f"{os_name} {operation_str} {usage_type_str}"

    if os_name == "rhel" or "red hat" in combined_os_blob:
        desc = next((d for min_v, d in _RHEL_VCPU_BANDS if vcpus > min_v), _RHEL_VCPU_BANDS[-1][1])
        sku = resolve_sku("Compute Engine", re.escape(desc), gcp_region)
        return [{
            "aws_li_key": aws_key, "gcp_service": "Compute Engine",
            "gcp_sku_name": desc, "component": "license",
            "strategy": "map" if sku else "passthrough", "unit_multiplier": 1.0, "gcp_region": gcp_region,
            "projection_note": f"Deterministic OS-license mapping: {desc}" + _no_rate_suffix(sku, gcp_region),
            "mapping_confidence": 0.85, "is_workload": True, "break_down": True,
            **({"gcp_sku_id": sku, "gcp_sku_unit": sku.unit} if sku else {}),
        }]

    if "ubuntu pro" in combined_os_blob or "ubuntu-pro" in combined_os_blob:
        desc = next((d for min_v, d in _UBUNTU_PRO_VCPU_BANDS if vcpus > min_v), _UBUNTU_PRO_VCPU_BANDS[-1][1])
        sku = resolve_sku("Compute Engine", re.escape(desc), gcp_region)
        return [{
            "aws_li_key": aws_key, "gcp_service": "Compute Engine",
            "gcp_sku_name": desc, "component": "license",
            "strategy": "map" if sku else "passthrough", "unit_multiplier": 1.0, "gcp_region": gcp_region,
            "projection_note": f"Deterministic OS-license mapping: {desc}" + _no_rate_suffix(sku, gcp_region),
            "mapping_confidence": 0.85, "is_workload": True, "break_down": True,
            **({"gcp_sku_id": sku, "gcp_sku_unit": sku.unit} if sku else {}),
        }]

    if "suse" in combined_os_blob:
        desc = next((d for min_v, d in _SUSE_VCPU_BANDS if vcpus > min_v), _SUSE_VCPU_BANDS[-1][1])
        sku = resolve_sku("Compute Engine", re.escape(desc), gcp_region)
        return [{
            "aws_li_key": aws_key, "gcp_service": "Compute Engine",
            "gcp_sku_name": desc, "component": "license",
            "strategy": "map" if sku else "passthrough", "unit_multiplier": 1.0, "gcp_region": gcp_region,
            "projection_note": f"Deterministic OS-license mapping: {desc}" + _no_rate_suffix(sku, gcp_region),
            "mapping_confidence": 0.85, "is_workload": True, "break_down": True,
            **({"gcp_sku_id": sku, "gcp_sku_unit": sku.unit} if sku else {}),
        }]

    if "windows" in combined_os_blob:
        return [{
            "aws_li_key": aws_key, "gcp_service": "Compute Engine",
            "gcp_sku_id": _WIN_LICENSE_SKU,
            "gcp_sku_name": "Windows Server 2019 Standard Edition license",
            "component": "license",
            "strategy": "map", "unit_multiplier": float(vcpus or 1), "gcp_region": gcp_region,  # non-derivable: Windows Server license billed per-vCPU ($0.046/vCPU-h, = Datacenter (CPU cost) SKU); floor 1 vCPU for shared-core
            "gcp_sku_unit": "h",
            "projection_note": (
                f"Deterministic Windows Server license: $0.046/vCPU-h × {vcpus} vCPU "
                "(cloud.google.com/compute/all-pricing)" + _WIN_BYOL_NOTE
            ),
            "mapping_confidence": 0.90, "is_workload": True, "break_down": True,
        }]

    return []


def _gce_machine_type_label(gcp_family: str, vcpus: float, ram_gb: float) -> str:
    vcpus_int = max(1, round(vcpus))
    ratio = ram_gb / vcpus_int if vcpus_int else 4.0
    if ratio <= 2.0:
        tier = "highcpu"
    elif ratio >= 6.0:
        tier = "highmem"
    else:
        tier = "standard"
    family_slug = re.sub(r"\s+arm\b", "", gcp_family, flags=re.IGNORECASE).strip().lower().replace(" ", "-")
    return f"{family_slug}-{tier}-{vcpus_int}"


def map_gce_row(r, parsed):
    gcp_family, arm_sku = get_gcp_family(parsed)
    if not gcp_family:
        return None

    gcp_region = r.get("gcp_region")
    aws_key = r["aws_li_key"]
    vcpus = r.get("instance_vcpus") or 2
    ram = r.get("instance_ram_gb") or 8.0

    is_burstable = _AWS_WORKLOAD.get(parsed["prefix"]) == "burstable"
    arm_infix = "Arm " if arm_sku else ""

    workload_type = _AWS_WORKLOAD.get(parsed["prefix"], "general")
    if workload_type == "compute":
        workloads = ("compute",)
    elif workload_type == "storage":
        workloads = ("storage", "general")
    else:
        workloads = ("general",)

    _EFA_HPC_FAMILIES = {"hpc6a", "hpc6id", "hpc7a", "hpc7g", "c5n", "m5n", "m5dn", "r5n", "r5dn"}
    aws_family_key = (r.get("instance_type") or "").split(".")[0].lower()
    min_network_tier = "high" if aws_family_key in _EFA_HPC_FAMILIES else "standard"

    cost_tag = ""
    if not arm_sku:
        default_label = gcp_family
        tiers = ("burstable", "sustained") if is_burstable else ("sustained",)
        min_gen = _GP_FAMILY_GENERATION.get("N4D", 4) if is_burstable else None
        switched_family, core_desc, ram_desc, switched, reason = cheapest_in_scope(
            default_label, vcpus, ram, gcp_region, archs=("x86",), tiers=tiers, workloads=workloads,
            min_network_tier=min_network_tier, min_generation=min_gen)
        if switched:
            gcp_family = switched_family
            cost_tag = (f" [cost-tier: {switched_family} cheaper here, same/better tier]" if reason == "cheaper"
                        else f" [cost-tier: {default_label} unavailable in region — {switched_family} used instead, same/better tier]")
            if switched_family == "Z3":
                cost_tag += (" [architecture review recommended: Z3 is GCP's storage-optimized "
                             "family, genuinely cheaper here for this vCPU/RAM shape, but its "
                             "real-world minimum provisioning size isn't captured by the linear "
                             "per-vCPU rate used for this comparison — verify with customer that "
                             "a Z3 instance is actually offered at this size before finalizing]")

        if is_burstable:
            t2a_entry = _gp_family_by_label("T2A Arm")
            if t2a_entry:
                _, t2a_core, t2a_ram, _, _, _, _ = t2a_entry
                t2a_core_rate = _family_hourly_rate("Compute Engine", t2a_core, gcp_region)
                t2a_ram_rate = _family_hourly_rate("Compute Engine", t2a_ram, gcp_region)
                x86_core_rate = _family_hourly_rate("Compute Engine", core_desc, gcp_region)
                x86_ram_rate = _family_hourly_rate("Compute Engine", ram_desc, gcp_region)
                if (t2a_core_rate is not None and t2a_ram_rate is not None
                        and x86_core_rate is not None and x86_ram_rate is not None):
                    t2a_total = vcpus * t2a_core_rate + ram * t2a_ram_rate
                    x86_total = vcpus * x86_core_rate + ram * x86_ram_rate
                    if t2a_total < x86_total:
                        pct = round((1 - t2a_total / x86_total) * 100)
                        cost_tag += (f" [architecture review recommended: ARM T2A would be ~{pct}% cheaper "
                                     f"here for this vCPU/RAM shape than {gcp_family} — not switched "
                                     "automatically since x86 binaries aren't ARM-compatible without a "
                                     "rebuild; confirm with customer whether ARM is viable]")
    else:
        arm_default_label = f"{gcp_family} {arm_infix.strip()}".strip()
        arm_tiers = ("burstable", "sustained") if is_burstable else ("sustained",)
        switched_family, core_desc, ram_desc, switched, reason = cheapest_in_scope(
            arm_default_label, vcpus, ram, gcp_region, archs=("arm",), tiers=arm_tiers,
            workloads=workloads, min_network_tier=min_network_tier)
        if switched:
            gcp_family = switched_family
            cost_tag = (f" [cost-tier: {switched_family} cheaper here, same/better tier]" if reason == "cheaper"
                        else f" [cost-tier: {arm_default_label} unavailable in region — {switched_family} used "
                             "instead, same/better tier]")

        if is_burstable:
            e2_core_rate = _family_hourly_rate("Compute Engine", "E2 Instance Core", gcp_region)
            e2_ram_rate = _family_hourly_rate("Compute Engine", "E2 Instance Ram", gcp_region)
            if e2_core_rate is not None and e2_ram_rate is not None:
                arm_core_rate = _family_hourly_rate("Compute Engine", core_desc, gcp_region)
                arm_ram_rate = _family_hourly_rate("Compute Engine", ram_desc, gcp_region)
                if arm_core_rate is not None and arm_ram_rate is not None:
                    arm_total = vcpus * arm_core_rate + ram * arm_ram_rate
                    e2_total = vcpus * e2_core_rate + ram * e2_ram_rate
                    if e2_total < arm_total:
                        pct = round((1 - e2_total / arm_total) * 100)
                        cost_tag += (f" [architecture review recommended: x86 E2 would be ~{pct}% cheaper "
                                     f"here for this vCPU/RAM shape than {gcp_family} — not switched "
                                     "automatically since Graviton/ARM binaries aren't x86-compatible "
                                     "without a rebuild; confirm with customer whether x86 is viable]")

    burst_note = (f" [Note: {gcp_family} has no burst-credit model; projection assumes steady-state CPU usage]"
                  if is_burstable else "")

    gcp_machine_type = _gce_machine_type_label(gcp_family, vcpus, ram)

    core_sku = _strict_resolve_sku("Compute Engine", core_desc, gcp_region)
    core_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Compute Engine",
        "gcp_sku_name": core_desc,
        "component": "core",
        "strategy": "map" if core_sku else "passthrough",
        "unit_multiplier": float(vcpus),
        "gcp_region": gcp_region,
        "projection_note": f"Deterministic mapping: GCE {gcp_family} Core{burst_note}{cost_tag}" + _no_rate_suffix(core_sku, gcp_region),
        "mapping_confidence": 0.85 if is_burstable else 1.0,
        "is_workload": True,
        "break_down": True,
        "gcp_machine_type": gcp_machine_type,
    }
    if core_sku:
        core_entry["gcp_sku_id"] = core_sku
        core_entry["gcp_sku_unit"] = core_sku.unit

    ram_sku = _strict_resolve_sku("Compute Engine", ram_desc, gcp_region)
    ram_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Compute Engine",
        "gcp_sku_name": ram_desc,
        "component": "ram",
        "strategy": "map" if ram_sku else "passthrough",
        "unit_multiplier": float(ram),
        "gcp_region": gcp_region,
        "projection_note": f"Deterministic mapping: GCE {gcp_family} RAM{burst_note}{cost_tag}" + _no_rate_suffix(ram_sku, gcp_region),
        "mapping_confidence": 0.85 if is_burstable else 1.0,
        "is_workload": True,
        "break_down": True,
        "gcp_machine_type": gcp_machine_type,
    }
    if ram_sku:
        ram_entry["gcp_sku_id"] = ram_sku
        ram_entry["gcp_sku_unit"] = ram_sku.unit

    mappings = [core_entry, ram_entry]

    # Local SSD Suffix Handling or Storage Optimized (P-11 / AR-3)
    if "d" in parsed["suffixes"] or parsed["prefix"] in ("i", "im", "is", "d", "h"):
        _lssd_cfg = _cfg("local_ssd_families") or {}
        _lssd_fams = _lssd_cfg.get("lssd_families", {})
        _lssd_fallback = _lssd_cfg.get("non_lssd_fallback_family", {})
        _ssd_family = gcp_family if gcp_family in _lssd_fams else _lssd_fallback.get(gcp_family, gcp_family)
        _fam_meta = _lssd_fams.get(_ssd_family, {})
        ssd_desc = _fam_meta.get("sku_desc") or f"{_ssd_family} Instance Local SSD"
        ssd_sku = resolve_sku("Compute Engine", ssd_desc, gcp_region)
        if not ssd_sku:
            ssd_desc = _fam_meta.get("fallback_sku_desc") or _lssd_cfg.get("default_local_ssd_sku", "SSD backed Local Storage")
            ssd_sku = resolve_sku("Compute Engine", ssd_desc, gcp_region)
        _AVG_HOURS_PER_MONTH = 730.0
        clean_itype = (r.get("instance_type") or "").strip()
        type_entry = _EC2_TYPES.get(clean_itype) or _EC2_TYPES.get(clean_itype.lower())
        real_local_ssd_gib = type_entry.get("storage_gb") if type_entry else None

        if _local_storage_media(clean_itype, type_entry) == "hdd":
            ssd_entry = {
                "aws_li_key": aws_key,
                "gcp_service": "Compute Engine",
                "gcp_sku_name": None,
                "component": "storage",
                "strategy": "ignore",
                "unit_multiplier": 0.0,
                "gcp_region": gcp_region,
                "passthrough_reason": "no_gcp_equivalent",
                "projection_note": (
                    f"Dense-storage instance local disk ({real_local_ssd_gib:g} GiB spinning HDD) — "
                    f"no GCP equivalent: GCP Local SSD is flash-only and has no dense-HDD tier, so this "
                    f"capacity is NOT priced (pricing it at Local SSD rates over-projects ~10x). "
                    f"CPU/RAM are projected normally; the disk capacity needs a manual decision "
                    f"(Persistent Disk Standard or Cloud Storage) before this instance is migratable."
                ),
                "mapping_confidence": 0.50,
                "is_workload": True,
                "break_down": True,
            }
        elif real_local_ssd_gib and real_local_ssd_gib > 0:
            ssd_entry = {
                "aws_li_key": aws_key,
                "gcp_service": "Compute Engine",
                "gcp_sku_name": ssd_desc,
                "component": "storage",
                "strategy": "map" if ssd_sku else "passthrough",
                "unit_multiplier": float(real_local_ssd_gib) / _AVG_HOURS_PER_MONTH,
                "gcp_region": gcp_region,
                "projection_note": f"Local SSD suffix / storage-optimized VM attachment ({real_local_ssd_gib:g} GiB, GiB-month rate, hours->month corrected)" + _no_rate_suffix(ssd_sku, gcp_region),
                "mapping_confidence": 0.95,
                "is_workload": True,
                "break_down": True
            }
        else:
            ssd_entry = {
                "aws_li_key": aws_key,
                "gcp_service": "Compute Engine",
                "gcp_sku_name": ssd_desc,
                "component": "storage",
                "strategy": "passthrough",
                "passthrough_reason": "unresolved_sku",
                "unit_multiplier": 1.0,
                "gcp_region": gcp_region,
                "projection_note": f"Local SSD suffix / storage-optimized VM attachment: local NVMe capacity unknown for {clean_itype or 'instance'} — passthrough at cost parity",
                "mapping_confidence": 0.40,
                "is_workload": True,
                "break_down": True
            }
        if ssd_sku and ssd_entry["strategy"] == "map":
            ssd_entry["gcp_sku_id"] = ssd_sku
            ssd_entry["gcp_sku_unit"] = ssd_sku.unit
        mappings.append(ssd_entry)

    if not _is_accelerator_instance(r, parsed):
        mappings.extend(_license_entries(r, aws_key, gcp_region, vcpus, ram))
    return mappings


def _resolve_gpu_count(entry, vcpus):
    if "fixed_count" in entry:
        return float(entry["fixed_count"])
    if "gpu_per_vcpu" in entry:
        return max(float(entry.get("min_count", 1)), vcpus * entry["gpu_per_vcpu"])
    if "vcpu_breakpoints" in entry:
        for bp in sorted(entry["vcpu_breakpoints"], key=lambda x: -x["min_vcpu"]):
            if vcpus >= bp["min_vcpu"]:
                return float(bp["count"])
        return float(entry.get("default_count", 1))
    return 1.0


def _gpu_profile(prefix, gen, vcpus):
    for entry in _GPU_PROFILES_CFG.get(prefix, []):
        min_gen = entry.get("min_gen", 1)
        max_gen = entry.get("max_gen", 9999)
        if min_gen <= gen <= max_gen:
            return entry["family"], entry["gpu_desc"], _resolve_gpu_count(entry, vcpus)
    return None


_AWS_GPU_NO_EQUIVALENT = {"K80", "GAUDI", "HL-205", "VU9P", "V520", "H200"}
_NON_NVIDIA_ACCEL_RE = re.compile(r"\b(AMD|Habana|Xilinx|Gaudi|FPGA|Radeon)\b", re.IGNORECASE)
_AWS_GPU_MODEL_ALIAS = {"A10G": "L4", "T4G": "T4"}


def _no_gpu_equivalent_entry(r, aws_key, gcp_region, vcpus, ram, why):
    note = f"No GCP GPU equivalent for this AWS accelerator ({why}) — priced as plain compute only, accelerator cost not represented"
    entries = []
    for component, unit_mult in (("core", vcpus), ("ram", ram)):
        entries.append({
            "aws_li_key": aws_key,
            "gcp_service": "Compute Engine",
            "gcp_sku_name": None,
            "component": component,
            "strategy": "passthrough",
            "passthrough_reason": "accelerator_manual_sizing",
            "unit_multiplier": float(unit_mult),
            "gcp_region": gcp_region,
            "projection_note": note,
            "mapping_confidence": 0.40,
            "is_workload": True,
            "break_down": True,
        })
    return entries


def _accel_kind(parsed, itype):
    prefix = (parsed.get("prefix") or "").lower() if parsed else ""
    raw_itype = (itype or "").lower()
    if prefix.startswith(("inf", "trn")) or raw_itype.startswith(("inf", "trn")):
        return "tpu_mappable"
    return "other"


def _compute_mapper_kind(parsed, itype):
    if _accel_kind(parsed, itype) == "tpu_mappable":
        return "tpu"
    prefix = parsed.get("prefix") if parsed else None
    if _AWS_WORKLOAD.get(prefix) == "accelerated":
        return "gpu"
    return "gce"


def map_tpu_row(r, parsed, itype):
    aws_key = r["aws_li_key"]
    gcp_region = r.get("gcp_region") or "us-central1"
    raw_itype = (itype or r.get("instance_type") or "").strip().lower()

    chip_entry = _ACCEL_CHIPS.get(raw_itype)
    assumed_count = False
    if chip_entry:
        chips = chip_entry.get("chips", 1)
        family = chip_entry.get("family", "accelerator")
    else:
        chips = 1
        assumed_count = True
        family = "accelerator"
        if raw_itype.startswith("inf"):
            family = "inferentia"
        elif raw_itype.startswith("trn"):
            family = "trainium"

    family_display = family.capitalize()

    synth_sku_id = _TPU_RATES_CFG.get("synthetic_sku_id", "TPU-V5E-ONDEMAND")
    sku_name = _TPU_RATES_CFG.get("gcp_sku_name", "Cloud TPU v5e (on-demand, per chip-hour)")
    by_region = _TPU_RATES_CFG.get("by_region", {})
    default_rate = _TPU_RATES_CFG.get("default_usd_per_chip_hour")
    rate = by_region.get(gcp_region, default_rate)

    if "inferentia" in family:
        ratio = float(_ASSUMPTIONS.get("inferentia_chip_to_tpu", 1.0))
        assumption_text = f"inferentia_chip_to_tpu={ratio:g}"
    elif "trainium" in family:
        ratio = float(_ASSUMPTIONS.get("trainium_chip_to_tpu", 1.0))
        assumption_text = f"trainium_chip_to_tpu={ratio:g}"
    else:
        ratio = 1.0
        assumption_text = None

    if ratio <= 0:
        strategy = "passthrough"
        mult = 1.0
    else:
        strategy = "map" if rate is not None else "passthrough"
        mult = float(chips) * ratio

    note_parts = [
        f"Mapped AWS {family_display} ({chips} chips) → Cloud TPU v5e (chip-count parity, {chips} chips, ratio={ratio:g} via assumption {assumption_text or '1.0'}). "
        "PRICE assumption only, NOT a verified performance equivalence — no public Inferentia/Trainium-vs-TPU "
        "benchmark exists (checked 2026-10). TPU v5e per-chip rate bundles the host VM, so no separate CPU/RAM line. "
        "Migration requires recompiling models from AWS Neuron SDK to GCP XLA/JAX; treat as directional."
    ]
    if assumed_count:
        note_parts.append(" chip count assumed = 1 (instance not in accelerator-chips.json).")

    projection_note = "".join(note_parts)

    entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Cloud TPU",
        "gcp_sku_id": synth_sku_id,
        "gcp_sku_name": sku_name,
        "component": "accelerator",
        "strategy": strategy,
        "unit_from": "instance-hour",
        "unit_to": "chip-hour",
        "unit_multiplier": mult,
        "gcp_region": gcp_region,
        "mapping_confidence": 0.3,
        "projection_note": projection_note,
        "is_workload": True,
        "break_down": False,
        "is_assumption": bool(assumption_text),
        "assumption": assumption_text,
    }
    return [entry]


def map_gpu_row(r, parsed):
    prefix = parsed["prefix"]
    gen = parsed["gen"]
    gcp_region = r.get("gcp_region")
    aws_key = r["aws_li_key"]
    vcpus = r.get("instance_vcpus") or 8
    ram = r.get("instance_ram_gb") or 32.0

    itype = r.get("instance_type") or ""
    accel_raw = ""
    entry = _EC2_TYPES.get(itype)
    if entry:
        accel_raw = (entry.get("accelerator") or "")
    is_arm_host = bool(entry) and (entry.get("arch") or "").lower() == "arm64"

    if _NON_NVIDIA_ACCEL_RE.search(accel_raw):
        return _no_gpu_equivalent_entry(r, aws_key, gcp_region, vcpus, ram, accel_raw.strip())

    spec = _aws_gpu_spec(itype)
    cost_tag = ""
    if spec and spec[0] in _AWS_GPU_NO_EQUIVALENT:
        return _no_gpu_equivalent_entry(r, aws_key, gcp_region, vcpus, ram, f"{spec[2]}x {spec[0]}")

    alias_note = ""
    if spec:
        model, vram, gpu_count = spec
        aliased_model = _AWS_GPU_MODEL_ALIAS.get(model, model)
        if aliased_model != model:
            alias_note = (f" [no exact GCP equivalent for Nvidia {model}; substituted {aliased_model} "
                          "— different generation/performance tier, verify with customer]")
        model = aliased_model
        if vram is None:
            vram = _GPU_VRAM_GB_FALLBACK.get(model)
        if vram is not None:
            best_model, best_vram, core_desc, ram_desc, gpu_desc, gpu_display_desc, switched, reason = \
                cheapest_gpu_in_scope(model, vram, gpu_count, vcpus, ram, gcp_region)
            if switched:
                cost_tag = (f" [cost-tier: {best_model} {best_vram}GB cheaper here, same/better "
                             "class — verify with customer that this GPU model/size is actually "
                             "available at this size before finalizing]" if reason == "cheaper"
                             else f" [cost-tier: {model} {vram}GB unavailable in region — "
                             f"{best_model} {best_vram}GB used instead, same/better class — "
                             "verify with customer]")
        else:
            core_desc = ram_desc = gpu_desc = gpu_display_desc = None
    else:
        core_desc = ram_desc = gpu_desc = gpu_display_desc = None

    if core_desc is None:
        profile = _gpu_profile(prefix, gen, vcpus)
        if not profile:
            return None
        gcp_family, gpu_desc, gpu_count = profile
        if itype.lower() in _GPU_COUNT_PER_INSTANCE:
            gpu_count = float(_GPU_COUNT_PER_INSTANCE[itype.lower()])
        gpu_display_desc = gpu_desc
        core_desc = f"{gcp_family} Instance Core"
        ram_desc = f"{gcp_family} Instance Ram"

    host_arch_note = (" [no ARM-hosted GPU offering on GCP for this accelerator class — "
                      "host CPU silently would have been x86 either way, but flagging since the "
                      "AWS source runs Graviton/ARM64; verify application compatibility with "
                      "customer]") if is_arm_host else ""

    core_sku = _strict_resolve_sku("Compute Engine", core_desc, gcp_region)
    core_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Compute Engine",
        "gcp_sku_name": core_desc,
        "component": "core",
        "strategy": "map" if core_sku else "passthrough",
        "unit_multiplier": float(vcpus),
        "gcp_region": gcp_region,
        "projection_note": f"GPU workload mapping: GCE {core_desc.replace(' Instance Core', '')} Core" + cost_tag + host_arch_note + _no_rate_suffix(core_sku, gcp_region),
        "mapping_confidence": 0.75 if is_arm_host else 0.95,
        "is_workload": True,
        "break_down": True
    }
    if core_sku:
        core_entry["gcp_sku_id"] = core_sku
        core_entry["gcp_sku_unit"] = core_sku.unit

    ram_sku = _strict_resolve_sku("Compute Engine", ram_desc, gcp_region)
    ram_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Compute Engine",
        "gcp_sku_name": ram_desc,
        "component": "ram",
        "strategy": "map" if ram_sku else "passthrough",
        "unit_multiplier": float(ram),
        "gcp_region": gcp_region,
        "projection_note": f"GPU workload mapping: GCE {ram_desc.replace(' Instance Ram', '')} RAM" + _no_rate_suffix(ram_sku, gcp_region),
        "mapping_confidence": 0.95,
        "is_workload": True,
        "break_down": True
    }
    if ram_sku:
        ram_entry["gcp_sku_id"] = ram_sku
        ram_entry["gcp_sku_unit"] = ram_sku.unit

    gpu_sku = _strict_resolve_sku("Compute Engine", gpu_desc, gcp_region)
    gpu_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Compute Engine",
        "gcp_sku_name": gpu_display_desc,
        "component": "accelerator",
        "strategy": "map" if gpu_sku else "passthrough",
        "unit_multiplier": gpu_count,
        "gcp_region": gcp_region,
        "projection_note": f"Nvidia Accelerator attachment ({gpu_display_desc})" + alias_note + cost_tag + _no_rate_suffix(gpu_sku, gcp_region),
        "mapping_confidence": 0.75 if alias_note else 0.95,
        "is_workload": True,
        "break_down": True
    }
    if gpu_sku:
        gpu_entry["gcp_sku_id"] = gpu_sku
        gpu_entry["gcp_sku_unit"] = gpu_sku.unit

    results = [core_entry, ram_entry, gpu_entry]

    clean_itype = (itype or r.get("instance_type") or "").strip()
    type_entry = _EC2_TYPES.get(clean_itype) or _EC2_TYPES.get(clean_itype.lower())
    real_local_ssd_gib = type_entry.get("storage_gb") if type_entry else None
    if real_local_ssd_gib and real_local_ssd_gib > 0 and \
            _local_storage_media(clean_itype, type_entry) != "hdd":
        _AVG_HOURS_PER_MONTH = 730.0
        ssd_desc = "SSD backed Local Storage"
        ssd_sku = _strict_resolve_sku("Compute Engine", ssd_desc, gcp_region)
        ssd_entry = {
            "aws_li_key": aws_key,
            "gcp_service": "Compute Engine",
            "gcp_sku_name": ssd_desc,
            "component": "storage",
            "strategy": "map" if ssd_sku else "passthrough",
            "unit_multiplier": float(real_local_ssd_gib) / _AVG_HOURS_PER_MONTH,
            "gcp_region": gcp_region,
            "projection_note": f"GPU instance local NVMe storage ({real_local_ssd_gib:g} GiB) attachment (GiB-month rate, hours->month corrected)" + _no_rate_suffix(ssd_sku, gcp_region),
            "mapping_confidence": 0.90,
            "is_workload": True,
            "break_down": True,
        }
        if ssd_sku:
            ssd_entry["gcp_sku_id"] = ssd_sku
            ssd_entry["gcp_sku_unit"] = ssd_sku.unit
        results.append(ssd_entry)

    return results


def map_db_row(r, parsed):
    gcp_family, arm_sku = get_gcp_family(parsed)
    if not gcp_family:
        return None
    arm_source_note = (" [source is a Graviton/ARM64 RDS instance — Cloud SQL Enterprise (default) runs on x86; "
                       "Enterprise Plus candidate offers C4A Arm compatibility — evaluate with customer if Arm architecture is required]") if arm_sku else ""

    gcp_region = r.get("gcp_region")
    aws_key = r["aws_li_key"]
    vcpus = r.get("instance_vcpus") or 2
    ram = r.get("instance_ram_gb") or 8.0
    is_ha = r.get("deployment_option") == "Multi-AZ" or "multi-az" in (r.get("operation") or "").lower()
    is_cluster = "cluster" in (r.get("deployment_option") or "").lower() or "cluster" in (r.get("operation") or "").lower()
    is_ha = is_ha or is_cluster

    engine = (r.get("database_engine") or "").strip().lower()
    prod_op = f"{r.get('product') or ''} {r.get('operation') or ''} {r.get('usage_type') or ''}".lower()
    engine_note = ""
    engine_confidence = 0.90

    # 1. Db2 (RDS for Db2 has no native GCP managed equivalent)
    if "db2" in engine or "db2" in prod_op:
        return [{
            "aws_li_key": aws_key,
            "gcp_service": "Manual Review",
            "gcp_sku_name": "RDS for Db2 (no native GCP managed Db2)",
            "component": "db_instance",
            "strategy": "passthrough",
            "passthrough_reason": "no_gcp_equivalent",
            "unit_multiplier": 1.0,
            "gcp_region": gcp_region,
            "projection_note": "RDS for Db2 has no native GCP managed database equivalent; passthrough at AWS cost for migration architecture review (self-hosted on Compute Engine or IBM Cloud Pak). Source: https://cloud.google.com/sql/docs",
            "mapping_confidence": 0.50,
            "is_workload": True,
            "break_down": False
        }]

    # 2. Oracle (Oracle Database@Google Cloud - OCI in GCP data centers; region-gated)
    elif "oracle" in engine or "oracle" in prod_op:
        is_oracle_avail = is_managed_service_available("oracledatabase.googleapis.com", gcp_region)
        license_model = (r.get("license_model") or "").strip()
        lic_suffix = f" (license model: {license_model})" if license_model else ""
        if is_oracle_avail:
            svc_label = "Oracle Database@Google Cloud"
            is_byol = "byol" in license_model.lower() or "bring-your-own-license" in license_model.lower() or "byol" in prod_op

            if is_byol:
                edition_name = "BYOL"
                sku_id = "ORACLE-BASE-DB-BYOL-ECPU"
                sku_name = "Oracle Database@Google Cloud: Base Database Service - BYOL (ECPU)"
                rate_str = "$0.0484/ECPU-hr ($0.0968/vCPU-hr)"
            elif any(k in engine for k in ("ee", "enterprise")) or any(k in prod_op for k in ("ee", "enterprise")):
                edition_name = "Enterprise Edition"
                sku_id = "ORACLE-BASE-DB-EE-ECPU"
                sku_name = "Oracle Database@Google Cloud: Base Database Service - Enterprise Edition (ECPU)"
                rate_str = "$0.1075/ECPU-hr ($0.2150/vCPU-hr)"
            else:
                edition_name = "Standard Edition"
                sku_id = "ORACLE-BASE-DB-SE-ECPU"
                sku_name = "Oracle Database@Google Cloud: Base Database Service - Standard Edition (ECPU)"
                rate_str = "$0.0538/ECPU-hr ($0.1076/vCPU-hr)"

            # 1 OCPU = 2 vCPU = 4 ECPU (therefore 1 vCPU = 2 ECPUs per Oracle PaaS docs).
            # Base Database Service bundles memory into the ECPU shape.
            ha_mult = 2.0 if is_ha else 1.0
            total_ecpus = float(vcpus) * 2.0 * ha_mult
            ha_note = " (Multi-AZ / HA 2-node deployment)" if is_ha else ""

            proj_note = (
                f"Oracle Database@Google Cloud: Base Database Service {edition_name} in {gcp_region}{lic_suffix}{ha_note}. "
                f"Sized at 1 vCPU = 2 ECPUs ({vcpus} vCPU -> {float(vcpus) * 2.0:.0f} ECPU{ha_note}; memory bundled in ECPU allocation). "
                f"Rate: {rate_str} via Oracle Marketplace on GCP. "
                f"Source: https://www.oracle.com/cloud/price-list/#database-google-cloud and https://cloud.google.com/oracle/database/docs/overview"
            )

            return [{
                "aws_li_key": aws_key,
                "gcp_service": svc_label,
                "gcp_sku_id": sku_id,
                "gcp_sku_name": sku_name,
                "gcp_sku_unit": "ECPU-hour",
                "component": "db_instance",
                "strategy": "map",
                "unit_multiplier": total_ecpus,
                "gcp_region": gcp_region,
                "projection_note": proj_note,
                "mapping_confidence": 0.85,
                "is_workload": True,
                "break_down": False
            }]
        else:
            svc_label = "Oracle Database@Google Cloud"
            sku_label = f"Oracle Database@Google Cloud (unavailable in region {gcp_region}){lic_suffix}"
            proj_note = (f"Oracle Database@Google Cloud is not offered in region {gcp_region}; "
                         f"passthrough at AWS cost for migration architecture review. "
                         f"Source: https://cloud.google.com/oracle/database/docs/regions-and-zones")

            return [{
                "aws_li_key": aws_key,
                "gcp_service": svc_label,
                "gcp_sku_name": sku_label,
                "component": "db_instance",
                "strategy": "passthrough",
                "passthrough_reason": "family_not_available_in_region",
                "unit_multiplier": 1.0,
                "gcp_region": gcp_region,
                "projection_note": proj_note,
                "mapping_confidence": 0.60,
                "is_workload": True,
                "break_down": False
            }]

    # 3. SQL Server (Cloud SQL for SQL Server native engine)
    elif any(k in engine for k in ("sqlserver", "sql server", "sql-server", "mssql")) or any(k in prod_op for k in ("sqlserver", "sql server", "sql-server", "mssql")):
        cloud_sql_engine = "SQL Server"
        engine_confidence = 0.90
        engine_note = " [Cloud SQL for SQL Server native engine mapping. Source: https://cloud.google.com/sql/docs/sqlserver]"

    # 4. MariaDB (disclosed MySQL substitution)
    elif "mariadb" in engine or "mariadb" in prod_op:
        cloud_sql_engine = "MySQL"
        engine_confidence = 0.85
        engine_note = (" [engine substitution: Cloud SQL has no native MariaDB offering — "
                       "MySQL used as the closest available equivalent (MariaDB is a MySQL "
                       "fork, largely wire-compatible but not identical); verify application "
                       "compatibility with customer before migrating. Source: https://cloud.google.com/sql/docs/mysql]")

    # 5. Aurora PostgreSQL (default to Cloud SQL for PostgreSQL; AlloyDB disclosed as alternative)
    elif ("aurora" in engine or "aurora" in prod_op) and ("postgres" in engine or "postgres" in prod_op):
        cloud_sql_engine = "PostgreSQL"
        engine_confidence = 0.90
        engine_note = (" [Aurora PostgreSQL mapped to Cloud SQL for PostgreSQL; disclosed alternative: "
                       "AlloyDB for PostgreSQL (GCP's high-performance, scale-out PostgreSQL-compatible database, "
                       "~+39%/vCPU, evaluate with customer if analytics/scaling requires it). "
                       "Source: https://cloud.google.com/sql/docs/postgres and https://cloud.google.com/alloydb/docs/overview]")

    # 6. Standard PostgreSQL (Cloud SQL for PostgreSQL, AlloyDB as architectural candidate)
    elif "postgres" in engine or "postgres" in prod_op:
        cloud_sql_engine = "PostgreSQL"
        engine_confidence = 0.90
        engine_note = (" [possible architectural alternative: AlloyDB for PostgreSQL — a fully "
                       "PostgreSQL-compatible managed service with better read-scaling/analytics "
                       "performance than Cloud SQL, at a real price premium; requires workload "
                       "context this bill alone doesn't provide, so not auto-mapped — worth "
                       "evaluating with customer if analytics/scaling was a driver for this instance. "
                       "Source: https://cloud.google.com/sql/docs/postgres]")

    # 7. MySQL (incl. aurora-mysql)
    elif "mysql" in engine or "mysql" in prod_op:
        cloud_sql_engine = "MySQL"
        engine_confidence = 0.90
        engine_note = " [Cloud SQL for MySQL native engine mapping. Source: https://cloud.google.com/sql/docs/mysql]"

    # 8. DocumentDB (MongoDB-compatible document database -> Firestore with MongoDB compatibility; NEVER Cloud SQL MySQL!)
    elif "docdb" in engine or "documentdb" in engine or "docdb" in prod_op or "documentdb" in prod_op:
        return [{
            "aws_li_key": aws_key,
            "gcp_service": "Firestore",
            "gcp_sku_name": "Firestore (MongoDB compatibility)",
            "component": "db_instance",
            "strategy": "passthrough",
            "passthrough_reason": "service_policy_review",
            "unit_multiplier": 1.0,
            "gcp_region": gcp_region,
            "projection_note": ("Amazon DocumentDB (MongoDB-compatible) -> Cloud Firestore with MongoDB compatibility (review). "
                                "Disclosed candidates: Cloud Firestore Enterprise (MongoDB API compat default); "
                                "MongoDB Atlas on GCP (Marketplace PAYG/contract); self-hosted MongoDB on Compute Engine. "
                                "Firestore bills per-operation (reads/writes/deletes) and storage, while DocumentDB bills "
                                "provisioned instance-hours — unit models differ, requiring workload review; passthrough at AWS cost. "
                                "Source: https://cloud.google.com/firestore/mongodb-compatibility"),
            "mapping_confidence": 0.55,
            "is_workload": True,
            "break_down": False
        }]

    # 9. Unknown engine (never guess MySQL!)
    else:
        return [{
            "aws_li_key": aws_key,
            "gcp_service": "Manual Review",
            "gcp_sku_name": "Manual Review — DB Engine Unknown",
            "component": "db_instance",
            "strategy": "passthrough",
            "unit_multiplier": 1.0,
            "gcp_region": gcp_region,
            "projection_note": ("[engine could not be determined from CUR — manual review required "
                                "to confirm target engine (Cloud SQL MySQL/Postgres/SQL Server or "
                                "Oracle@GCP); passthrough at AWS cost]"),
            "mapping_confidence": 0.40,
            "is_workload": True,
            "break_down": False
        }]

    tier = "Regional" if is_ha else "Zonal"
    topology_note = " [Multi-AZ DB cluster (2 readable standbys) mapped to Regional HA with replica topology recommendation]" if is_cluster else ""
    core_desc = f"Cloud SQL for {cloud_sql_engine}: {tier} - vCPU"
    ram_desc = f"Cloud SQL for {cloud_sql_engine}: {tier} - RAM"

    core_sku = resolve_sku("Cloud SQL", core_desc, gcp_region)
    core_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Cloud SQL",
        "gcp_sku_name": core_desc,
        "component": "core",
        "strategy": "map" if core_sku else "passthrough",
        "unit_multiplier": float(vcpus),
        "gcp_region": gcp_region,
        "projection_note": f"Deterministic DB mapping: Cloud SQL for {cloud_sql_engine} {tier} vCPU ({gcp_family} family equivalent)" + engine_note + topology_note + arm_source_note + _no_rate_suffix(core_sku, gcp_region),
        "mapping_confidence": engine_confidence,
        "is_workload": True,
        "break_down": True
    }
    if core_sku:
        core_entry["gcp_sku_id"] = str(core_sku)
        core_entry["gcp_sku_unit"] = core_sku.unit

    ram_sku = resolve_sku("Cloud SQL", ram_desc, gcp_region)
    ram_entry = {
        "aws_li_key": aws_key,
        "gcp_service": "Cloud SQL",
        "gcp_sku_name": ram_desc,
        "component": "ram",
        "strategy": "map" if ram_sku else "passthrough",
        "unit_multiplier": float(ram),
        "gcp_region": gcp_region,
        "projection_note": f"Deterministic DB mapping: Cloud SQL for {cloud_sql_engine} {tier} RAM ({gcp_family} family equivalent)" + engine_note + topology_note + arm_source_note + _no_rate_suffix(ram_sku, gcp_region),
        "mapping_confidence": engine_confidence,
        "is_workload": True,
        "break_down": True
    }
    if ram_sku:
        ram_entry["gcp_sku_id"] = str(ram_sku)
        ram_entry["gcp_sku_unit"] = ram_sku.unit

    out_entries = [core_entry, ram_entry]

    # §B: RDS License-Included (LI) SQL Server -> carry db_license component to GCP side
    _li_blob = f"{prod_op} {r.get('license_model') or ''}".lower()
    _is_li = ("(li)" in _li_blob or "license included" in _li_blob) and "byol" not in _li_blob
    if cloud_sql_engine == "SQL Server" and _is_li:
        _lic_cfg = _cfg("sql_server_licensing") or {}
        _eds = _lic_cfg.get("editions", {})
        _lic_svc = _lic_cfg.get("gcp_service", "Compute Engine")
        if "express" in _li_blob or " exp " in _li_blob or "(exp" in _li_blob:
            _ed_key = "express"
        elif "enterprise" in _li_blob or " ee " in _li_blob:
            _ed_key = "enterprise"
        else:
            _ed_key = "standard"

        _ed_info = _eds.get(_ed_key, {})
        if _ed_info and not _ed_info.get("free"):
            _min_vcpu = int(_ed_info.get("min_vcpu", 4))
            _gt4 = float(vcpus) > _min_vcpu
            _lic_sku_id = _ed_info.get("sku_gt4") if _gt4 else _ed_info.get("sku_le4")
            _lic_mult = float(vcpus) if _gt4 else 1.0
            _lic_label = _ed_info.get("label", "SQL Server license")
            if _lic_sku_id:
                out_entries.append({
                    "aws_li_key":         aws_key,
                    "gcp_service":        _lic_svc,
                    "gcp_sku_id":         _lic_sku_id,
                    "gcp_sku_name":       _lic_label,
                    "component":          "db_license",
                    "strategy":           "map",
                    "unit_multiplier":    _lic_mult,
                    "gcp_region":         gcp_region,
                    "gcp_sku_unit":       "h",
                    "projection_note":    (
                        f"RDS SQL Server (LI) -> {_lic_label} ({'per-vCPU' if _gt4 else '1-4 vCPU flat'} SKU). "
                        "Source: https://cloud.google.com/sql/pricing (verified 2026-12-10)"
                    ),
                    "mapping_confidence": engine_confidence,
                    "is_workload":        True,
                    "break_down":         True,
                })

    return out_entries


# ─── SageMaker sub-type constants ────────────────────────────────────────────
# Maps the charge-type id produced by spec_dispatch → the Vertex AI product
# label used in gcp_sku_name / projection_note.
# Source: aws.amazon.com/sagemaker/ai/pricing (verified 2026-11-13)
#         docs.cloud.google.com/vertex-ai/docs/training/overview
#         docs.cloud.google.com/vertex-ai/docs/predictions/overview
#         docs.cloud.google.com/vertex-ai/docs/workbench/overview
_SM_SUBTYPE_TO_VERTEX_PRODUCT: dict = {
    "sagemaker_training":    "Custom Training",
    "sagemaker_realtime":    "Online Prediction",
    "sagemaker_batch":       "Batch Prediction",
    "sagemaker_notebook":    "Workbench",
    "sagemaker_processing":  "Custom Processing",
    "sagemaker_hyperpod":    "GCE Cluster (HyperPod analogue)",
}
# Sub-types that have no GCP equivalent → deterministic passthrough with reason.
_SM_PASSTHROUGH_SUBTYPES: dict = {
    "sagemaker_serverless": (
        "Serverless Inference → passthrough/review; no per-ms Vertex serverless-inference "
        "SKU. Closest: Cloud Run (request-based) or Vertex AI Online Prediction. "
        "Disclose, do not force."
    ),
    "sagemaker_datawrangler": (
        "Data Wrangler → passthrough/review; closest GCP analogue is Dataflow or Dataproc "
        "data-prep compute, but unit model differs. Review with customer."
    ),
    "sagemaker_groundtruth": (
        "Ground Truth → passthrough; GCP Data Labeling Service is deprecated (no managed "
        "replacement). Never project $0 — carry AWS cost as the floor."
    ),
    "sagemaker_mlflow": (
        "MLflow tracking server → passthrough/review; no managed GCP MLflow equivalent. "
        "Closest: Cloud Logging + GCS artifact store + Vertex Experiments, but no "
        "single managed SKU."
    ),
    "sagemaker_featurestore": (
        "Feature Store → passthrough/review; Vertex AI Feature Store V2 is the analogue "
        "(legacy FS deprecated 2027-02-17). Storage is deterministic; online-serving "
        "node sizing needs workload review."
    ),
}


# GPU family map for SageMaker accelerator instance types.
# AWS prefix → (GCP accelerator description, GiB-of-accelerator-RAM-per-card)
# verified from: aws.amazon.com/sagemaker/ai/pricing (instance specs tab, 2026-11-13)
# and cloud.google.com/compute/docs/gpus (SKU name patterns, 2026-11-13).
_SM_GPU_INSTANCE_MAP: dict = {
    "g4dn":  ("NVIDIA T4",   16),  # g4dn → T4 GPU
    "g5":    ("NVIDIA A10G", 24),  # g5 → A10G (Vertex: closest if A10G absent → A100)
    "p3":    ("NVIDIA V100", 16),  # p3 → V100
    "p4d":   ("NVIDIA A100", 40),  # p4d.24xlarge → 8×A100 40GB
    "p4de":  ("NVIDIA A100", 80),  # p4de → A100 80GB
    "p5":    ("NVIDIA H100", 80),  # p5 → H100
    "g5g":   ("NVIDIA T4",   16),  # g5g → T4 Graviton (Vertex: T4)
}


def map_sagemaker(rows: list) -> tuple:
    """SageMaker sub-service router → Vertex AI (Custom Training / Online Prediction /
    Batch Prediction / Workbench / Custom Processing) + GCE for HyperPod.

    Sizing strategy (reuses existing compute helpers):
    - `parse_instance(ml.<family>.<size>)` now works (Step 1 added ml. strip).
    - Compute sub-types (training/realtime/batch/notebook/processing/hyperpod):
        • parse_instance → vcpus + ram_gb → emit core + ram rows (Vertex N1/N4/etc.)
        • GPU instances (g4dn/g5/p3/p4d/p5) → emit additional accelerator row
        • Inferentia/Trainium (inf/trn) → passthrough (no GCP equivalent)
    - Non-compute sub-types (serverless/datawrangler/groundtruth/mlflow/featurestore):
        → passthrough with disclosed reason (never $0)
    - Unknown catch-all → review passthrough

    Returns (mapped: list, llm_rows: list) matching map_compute_breakdown contract.
    """
    mapped: list = []
    llm_rows: list = []

    for r in rows:
        region = r.get("gcp_region")
        aws_key = r["aws_li_key"]
        itype_raw = (r.get("instance_type") or "").strip()
        rule_val = str(r.get("mechanic_rule") or "")
        if rule_val.startswith("spec:"):
            # Format: 'spec:sagemaker.sagemaker_training' -> 'sagemaker_training'
            charge_type = rule_val.split(".", 1)[-1] if "." in rule_val else rule_val.split(":", 1)[-1]
        else:
            charge_type = rule_val
        usage_type_low = (r.get("usage_type") or "").lower()

        # ── 1. Feature Store: passthrough/review (storage det; serving review) ──────
        if charge_type == "sagemaker_featurestore" or "featurestore" in usage_type_low:
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Vertex AI",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Feature Store V2",
                "component":          "featurestore",
                "strategy":           "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    _SM_PASSTHROUGH_SUBTYPES["sagemaker_featurestore"],
                "mapping_confidence": 0.55,
            })
            continue

        # ── 2. No-equivalent sub-types: deterministic passthrough ────────────────────
        pt_reason = _SM_PASSTHROUGH_SUBTYPES.get(charge_type)
        if pt_reason is None and charge_type == "sagemaker_all":
            # Catch-all unknown sub-type
            pt_reason = (
                f"Unknown SageMaker sub-type ({r.get('usage_type', '?')!r}); "
                "routing to Vertex AI review passthrough. Inspect usage_type to identify "
                "the sub-service and add an explicit charge-type."
            )
        if pt_reason:
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Vertex AI",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Manual Review",
                "component":          "sagemaker",
                "strategy":           "passthrough",
                "passthrough_reason": "service_policy_review",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    pt_reason,
                "mapping_confidence": 0.40,
            })
            continue

        # ── 3. Compute sub-types: size from ml.* instance type ──────────────────────
        vertex_product = _SM_SUBTYPE_TO_VERTEX_PRODUCT.get(charge_type, "Custom Training")
        # HyperPod → Compute Engine (self-hosted cluster)
        gcp_svc = "Compute Engine" if charge_type == "sagemaker_hyperpod" else "Vertex AI"

        # Inferentia / Trainium: no GCP equivalent → passthrough
        itype_low = itype_raw.lower()
        if re.search(r'\b(?:inf|trn)\d', itype_low):
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Vertex AI",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Manual Review",
                "component":          "sagemaker",
                "strategy":           "passthrough",
                "passthrough_reason": "accelerator_manual_sizing",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    (
                    f"SageMaker {charge_type} on {itype_raw} (Inferentia/Trainium) → "
                    "passthrough/review; no GCP Inferentia/Trainium equivalent. "
                    "Closest: Cloud TPU (TPU v4/v5), but unit model and pricing differ. "
                    "Disclose, do not force."
                ),
                "mapping_confidence": 0.35,
            })
            continue

        parsed = parse_instance(itype_raw) if itype_raw else None
        if not parsed:
            # Can't size → LLM review
            llm_rows.append(r)
            continue

        vcpus   = parsed.get("vcpus") or 0
        ram_gb  = parsed.get("ram_gb") or 0.0
        prefix  = parsed.get("prefix", "")

        # Determine GPU type from instance prefix
        gpu_info = None
        # Build full instance family string (e.g. "g5", "g4dn", "p4d") for GPU lookup
        _fam_str = f"{prefix}{parsed.get('gen', '')}{parsed.get('suffixes', '')}"
        for gpu_prefix, (gpu_name, gpu_vram_gib) in _SM_GPU_INSTANCE_MAP.items():
            if _fam_str == gpu_prefix or _fam_str.startswith(gpu_prefix):
                gpu_info = (gpu_name, gpu_vram_gib)
                break

        emitted = 0
        gcp_family = get_gcp_family(parsed)
        family_label = gcp_family[0] if gcp_family and gcp_family[0] else "N1"

        # Emit core row
        if vcpus > 0:
            core_sku = resolve_sku(gcp_svc, f"{family_label} Instance Core", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        gcp_svc,
                "gcp_sku_id":         str(core_sku) if core_sku else None,
                "gcp_sku_name":       f"{family_label} Instance Core",
                "component":          "core",
                "strategy":           "map" if core_sku else "passthrough",
                "unit_multiplier":    float(vcpus),
                "gcp_region":         region,
                "projection_note":    (
                    f"SageMaker {vertex_product} ({itype_raw}) → {gcp_svc} "
                    f"{family_label} vCPU-hours; vcpus={vcpus}"
                ),
                "mapping_confidence": 0.75,
            })
            emitted += 1

        # Emit RAM row
        if ram_gb > 0:
            ram_sku = resolve_sku(gcp_svc, f"{family_label} Instance Ram", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        gcp_svc,
                "gcp_sku_id":         str(ram_sku) if ram_sku else None,
                "gcp_sku_name":       f"{family_label} Instance Ram",
                "component":          "ram",
                "strategy":           "map" if ram_sku else "passthrough",
                "unit_multiplier":    float(ram_gb),
                "gcp_region":         region,
                "projection_note":    (
                    f"SageMaker {vertex_product} ({itype_raw}) → {gcp_svc} "
                    f"{family_label} RAM GiB-hours; ram={ram_gb:.1f} GiB"
                ),
                "mapping_confidence": 0.75,
            })
            emitted += 1

        # Emit GPU accelerator row (if applicable)
        if gpu_info:
            gpu_name, _gpu_vram = gpu_info
            # Vertex AI bills GPU accelerators separately via accelerator SKUs.
            # cloud.google.com/vertex-ai/docs/predictions/configure-compute#gpu-types
            gpu_sku = resolve_sku(gcp_svc, gpu_name, region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        gcp_svc,
                "gcp_sku_id":         str(gpu_sku) if gpu_sku else None,
                "gcp_sku_name":       gpu_name,
                "component":          "accelerator",
                "strategy":           "map" if gpu_sku else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    (
                    f"SageMaker {vertex_product} ({itype_raw}) → {gcp_svc} GPU "
                    f"{gpu_name} accelerator; billed per-GPU-hour by Vertex AI"
                ),
                "mapping_confidence": 0.70,
            })
            emitted += 1

        # If nothing emitted (e.g. vcpus=0 and ram=0), route to LLM
        if emitted == 0:
            llm_rows.append(r)

    return mapped, llm_rows


# ─── AWS Backup source-type mapper ───────────────────────────────────────────
def map_backup(rows: list) -> tuple:
    """AWS Backup vault storage and operations router.

    Core invariant: An AWS Backup row must NEVER be priced as live Hyperdisk/PD capacity.
    Source-type routing:
    - EBS / AMI -> Compute Engine Storage PD Snapshot (~$0.05/GB-mo)
    - Cold storage (EBS Archive, ColdStorage) -> Cloud Storage Archive / PD Archive Snapshot
    - Managed Databases (RDS, Aurora, DocumentDB, Neptune) -> Cloud SQL: Backups
    - EFS / FSx / DynamoDB / S3 -> Cloud Storage Nearline
    - Restore -> Cloud Storage Data Retrieval
    - Copy (cross-region/account) -> Compute Engine Inter-Region Egress
    - Audit / Search / Malware -> passthrough with explicit reason
    - Unknown source warm storage -> Compute Engine Storage PD Snapshot (conservative default, NEVER live disk)
    """
    mapped = []
    llm_rows = []

    for r in rows:
        region = r.get("gcp_region")
        aws_key = r["aws_li_key"]
        rule_val = str(r.get("mechanic_rule") or "")
        if rule_val.startswith("spec:"):
            charge_type = rule_val.split(".", 1)[-1] if "." in rule_val else rule_val.split(":", 1)[-1]
        else:
            charge_type = rule_val

        ut_low = (r.get("usage_type") or "").lower()
        op_low = (r.get("operation") or "").lower()
        blob = f"{ut_low} {op_low}"

        # 1. Audit / Search / Malware -> passthrough
        if charge_type == "backup_audit" or "evaluation" in blob or "audit" in blob:
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Manual Review",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Backup Audit Manager",
                "component":          "backup_audit",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup Audit Manager evaluations -> passthrough at cost parity (no direct GCP equivalent)",
                "mapping_confidence": 0.60,
            })
            continue

        if charge_type == "backup_search" or "search" in blob:
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Manual Review",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Backup Search",
                "component":          "backup_search",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup Search indexing and query units -> passthrough at cost parity (no direct GCP equivalent)",
                "mapping_confidence": 0.60,
            })
            continue

        if charge_type == "backup_malware" or "malware" in blob or "scan" in blob:
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        "Manual Review",
                "gcp_sku_id":         None,
                "gcp_sku_name":       "Backup Malware Protection",
                "component":          "backup_malware",
                "strategy":           "passthrough",
                "passthrough_reason": "no_gcp_equivalent",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup Malware Protection scan bytes -> passthrough at cost parity (no direct GCP equivalent)",
                "mapping_confidence": 0.60,
            })
            continue

        # 2. Restore operations
        if charge_type == "backup_restore" or "restore" in blob:
            sku_id = resolve_sku(GCP_CLOUD_STORAGE, "Data Retrieval", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Data Retrieval",
                "component":          "backup_restore",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup restore operations -> Cloud Storage Data Retrieval",
                "mapping_confidence": 0.75,
            })
            continue

        # 3. Cross-Region / Cross-Account copy
        if charge_type == "backup_copy" or "crossregion" in blob or "crossaccount" in blob or "copy" in blob:
            sku_id = resolve_sku(GCP_COMPUTE_ENGINE, "Inter-region", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_COMPUTE_ENGINE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Inter-region",
                "component":          "backup_copy",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup cross-region/account copy data transfer -> Compute Engine Inter-Region Egress",
                "mapping_confidence": 0.80,
            })
            continue

        # 4. Cold / Archive tier
        if charge_type == "backup_cold" or "cold" in blob or "archive" in blob:
            sku_id = resolve_sku(GCP_CLOUD_STORAGE, "Archive Storage", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Archive Storage",
                "component":          "backup_storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup cold/archive tier -> Cloud Storage Archive Storage (90-day retention tier)",
                "mapping_confidence": 0.85,
            })
            continue

        # 5. DocumentDB backup storage -> Cloud Storage Nearline / Firestore backup (NEVER Cloud SQL Backups!)
        if charge_type in ("documentdb_backup", "backup_documentdb") or "docdb" in blob or "documentdb" in blob:
            sku_id = resolve_sku(GCP_CLOUD_STORAGE, "Nearline Storage", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Nearline Storage",
                "component":          "backup_storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    ("DocumentDB backup storage -> Cloud Storage Nearline (backup tier for NoSQL/MongoDB; "
                                       "not Cloud SQL Backups, DocumentDB is non-relational). "
                                       "Source: https://cloud.google.com/firestore/mongodb-compatibility"),
                "mapping_confidence": 0.80,
            })
            continue

        # 5b. Neptune backup storage -> Cloud Storage Nearline (NEVER Cloud SQL Backups — Neptune is a graph DB!)
        if charge_type in ("neptune_backup", "backup_neptune") or "neptune" in blob:
            sku_id = resolve_sku(GCP_CLOUD_STORAGE, "Nearline Storage", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Nearline Storage",
                "component":          "backup_storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    ("Neptune backup storage -> Cloud Storage Nearline (backup tier for graph DB; "
                                       "not Cloud SQL Backups, Neptune is non-relational/graph DB). "
                                       "Source: AWS Neptune / GCP Spanner Graph architecture docs"),
                "mapping_confidence": 0.80,
            })
            continue

        # 6. Relational Managed Databases: RDS / Aurora -> Cloud SQL: Backups (Neptune excluded: graph DB)
        if charge_type == "backup_db" or any(k in blob for k in ("rds", "aurora")):
            sku_id = resolve_sku(GCP_CLOUD_SQL, "Cloud SQL: Backups", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_SQL,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Cloud SQL: Backups",
                "component":          "backup_storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup (managed database: RDS/Aurora) -> Cloud SQL: Backups",
                "mapping_confidence": 0.85,
            })
            continue

        # 6. EFS / FSx / DynamoDB / S3 file & object backup -> Cloud Storage Nearline
        if charge_type in ("backup_efs", "backup_fsx", "backup_dynamodb", "backup_s3") or any(k in blob for k in ("efs", "fsx", "dynamodb", "ddb", "-s3", ":s3")):
            sku_id = resolve_sku(GCP_CLOUD_STORAGE, "Nearline Storage", region)
            mapped.append({
                "aws_li_key":         aws_key,
                "gcp_service":        GCP_CLOUD_STORAGE,
                "gcp_sku_id":         str(sku_id) if sku_id else None,
                "gcp_sku_name":       "Nearline Storage",
                "component":          "backup_storage",
                "strategy":           "map" if sku_id else "passthrough",
                "unit_multiplier":    1.0,
                "gcp_region":         region,
                "projection_note":    "AWS Backup (EFS/FSx/DynamoDB/S3) -> Cloud Storage Nearline Storage (backup tier)",
                "mapping_confidence": 0.80,
            })
            continue

        # 7. EBS / AMI or default warm backup -> Compute Engine Storage PD Snapshot
        # NEVER emit live Hyperdisk / PD capacity!
        sku_id = resolve_sku(GCP_COMPUTE_ENGINE, "Storage PD Snapshot", region, prefer_single_region=True)
        mapped.append({
            "aws_li_key":         aws_key,
            "gcp_service":        GCP_COMPUTE_ENGINE,
            "gcp_sku_id":         str(sku_id) if sku_id else None,
            "gcp_sku_name":       "Storage PD Snapshot",
            "component":          "backup_storage",
            "strategy":           "map" if sku_id else "passthrough",
            "unit_multiplier":    1.0,
            "gcp_region":         region,
            "projection_note":    "AWS Backup (EBS/AMI/unspecified warm storage) -> Compute Engine Storage PD Snapshot (conservative snapshot-class rate; NEVER live disk capacity)",
            "mapping_confidence": 0.85,
        })

    return mapped, llm_rows


def map_compute_breakdown(rows: list[dict]):
    """Deterministic compute breakdown mapper for GCE CPU, GPU, and Cloud TPU.
    Consolidated from family_mapper.py (AR-3).
    """
    mapped = []
    llm_rows = []
    for r in rows:
        itype = _resolve_instance_type(r)
        if itype and not r.get("instance_type"):
            r["instance_type"] = itype
            _resolved_instance_types_cache[r["aws_li_key"]] = itype
        if itype:
            _backfill_specs_from_ec2_types(r, itype)
        parsed = parse_instance(itype)
        if not parsed:
            llm_rows.append(r)
            continue
        kind = _compute_mapper_kind(parsed, itype)
        if kind == "tpu":
            res = map_tpu_row(r, parsed, itype)
        elif kind == "gpu":
            res = map_gpu_row(r, parsed)
        else:
            res = map_gce_row(r, parsed)
        if res:
            mapped.extend(res)
        else:
            llm_rows.append(r)
    return mapped, llm_rows


def main():
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <projection.duckdb>", file=sys.stderr)
        sys.exit(1)

    db_path = sys.argv[1]
    # If a per-job assumptions.json exists, reload assumptions for this job
    global _ASSUMPTIONS, _GLUE_DPU_VCPU, _GLUE_DPU_RAM_GIB, _ACU_VCPU, _ACU_RAM_GIB, GCP_LOOKER_STUDIO_PRO_RATE, _LAMBDA_MB_PER_VCPU
    candidate_job_dir = os.path.dirname(os.path.dirname(os.path.abspath(db_path)))
    if os.path.exists(os.path.join(candidate_job_dir, "assumptions.json")):
        _ASSUMPTIONS = load_assumptions(candidate_job_dir)
    elif os.path.exists(os.path.join(os.getcwd(), "assumptions.json")):
        _ASSUMPTIONS = load_assumptions(os.getcwd())
    _GLUE_DPU_VCPU    = _ASSUMPTIONS.get("glue_dpu_vcpu", 4.0)
    _GLUE_DPU_RAM_GIB = _ASSUMPTIONS.get("glue_dpu_ram_gib", 16.0)
    _ACU_VCPU         = _ASSUMPTIONS.get("aurora_acu_vcpu", 0.25)
    _ACU_RAM_GIB      = _ASSUMPTIONS.get("aurora_acu_ram_gib", 2.0)
    GCP_LOOKER_STUDIO_PRO_RATE = _ASSUMPTIONS.get("looker_studio_pro_seat_usd", 9.0)
    _LAMBDA_MB_PER_VCPU = _ASSUMPTIONS.get("lambda_mb_per_vcpu", 1769.0)

    log.info(f"SKU cache: {RESOLVED_SKUS_FILE}")
    print(f"SKU cache: {RESOLVED_SKUS_FILE}")
    con = duckdb.connect(db_path)

    # product_code (authoritative CUR lineItem/ProductCode) lets canonical_service
    # key on the stable code first; guard for DBs created before the column existed.
    catalog_cols = {c[1].lower() for c in con.execute("PRAGMA table_info('aws_li_catalog')").fetchall()}
    _pc_expr = "product_code" if "product_code" in catalog_cols else "NULL AS product_code"
    _vcpu_expr = "instance_vcpus" if "instance_vcpus" in catalog_cols else "NULL AS instance_vcpus"
    _os_expr = "operating_system" if "operating_system" in catalog_cols else "NULL AS operating_system"
    _lic_expr = "license_model" if "license_model" in catalog_cols else "NULL AS license_model"
    _bm_expr = "billing_month" if "billing_month" in catalog_cols else "NULL AS billing_month"
    _from_expr = "from_region" if "from_region" in catalog_cols else "NULL AS from_region"
    _to_expr = "to_region" if "to_region" in catalog_cols else "NULL AS to_region"
    _mr_expr = "mechanic_rule" if "mechanic_rule" in catalog_cols else "NULL AS mechanic_rule"

    rows = con.execute(f"""
        SELECT aws_li_key, mechanic_group, product, usage_type, pricing_unit AS unit,
               aws_amortized_cost, aws_region AS region, gcp_region, operation, volume_type,
               total_usage, instance_type, instance_ram_gb, deployment_option, database_engine,
               pricing_model, {_pc_expr}, {_vcpu_expr}, {_os_expr}, {_lic_expr}, line_item_type,
               {_bm_expr}, {_from_expr}, {_to_expr}, {_mr_expr}
        FROM aws_li_catalog
        WHERE mechanic_group IN
              ('flat_hourly', 'object_storage', 'per_request', 'block_storage', 'data_transfer',
               'non_workload', 'ignore', 'passthrough', 'cloudwatch', 'guardduty', 'inspector', 'marketplace_thirdparty', 'quicksight', 'redshift', 'athena', 'kinesis', 'efs',
               'xray', 'fsx', 'emr', 'elasticache', 'msk', 'compute_windows', 'compute_arm',
               'compute_burstable', 'compute_breakdown', 'managed_db', 'opensearch', 'commitment_discount', 'rds_extended_support', 'glue', 'shield', 'dynamodb_storage', 'dynamodb_capacity', 'mwaa', 'ssm_parameter_store', 'sagemaker', 'backup')
    """).fetchall()
    con.close()

    cols = STATIC_MAPPER_ROW_COLS
    by_group: dict[str, list] = {g: [] for g in
                                 ("flat_hourly", "object_storage", "per_request",
                                  "block_storage", "data_transfer", "non_workload", "ignore", "passthrough", "cloudwatch", "msk",
                                  "guardduty", "inspector", "marketplace_thirdparty", "quicksight", "redshift", "athena", "kinesis", "efs", "xray",
                                  "fsx", "emr", "elasticache", "compute_windows", "compute_arm",
                                  "compute_burstable", "compute_breakdown", "managed_db", "opensearch", "commitment_discount", "rds_extended_support", "glue", "shield", "dynamodb_storage", "dynamodb_capacity", "mwaa", "ssm_parameter_store", "sagemaker", "backup")}
    for raw in rows:
        r = dict(zip(cols, raw))
        by_group[r["mechanic_group"]].append(r)

    out_dir = _safe_path(os.path.dirname(db_path), "mappings")
    os.makedirs(out_dir, exist_ok=True)

    handlers = {
        "flat_hourly":    map_flat_hourly,
        "object_storage": map_object_storage,
        "per_request":    map_per_request,
        "block_storage":  map_block_storage,
        "data_transfer":  map_data_transfer,
        "non_workload":   map_non_workload,
        "ignore":         map_ignore,
        "passthrough":    map_passthrough,
        "cloudwatch":     map_cloudwatch,
        "guardduty":      map_guardduty,
        "inspector":      map_inspector,
        "marketplace_thirdparty": map_marketplace_thirdparty,
        "quicksight":     map_quicksight,
        "redshift":       map_redshift,
        "athena":         map_athena,
        "kinesis":        map_kinesis,
        "efs":            map_efs,
        "xray":           map_xray,
        "fsx":            map_fsx,
        "emr":            map_emr,
        "elasticache":         map_elasticache,
        "msk":                 map_msk,
        "compute_windows":     map_compute_windows,
        "compute_arm":         map_compute_arm,
        "compute_burstable":   map_compute_burstable,
        "compute_breakdown":   map_compute_breakdown,
        "commitment_discount": map_commitment_discount,
        "managed_db":          map_managed_db,
        "opensearch":          map_opensearch,
        "rds_extended_support": map_rds_extended_support,
        "glue":                 map_glue,
        "shield":               map_shield,
        "dynamodb_storage":     map_dynamodb_storage,
        "dynamodb_capacity":    map_dynamodb_capacity,
        "mwaa":                 map_mwaa,
        "ssm_parameter_store":  map_ssm_parameter_store,
        "sagemaker":            map_sagemaker,
        "backup":               map_backup,
    }
    all_llm_rows: list[dict] = []

    for group, handler in handlers.items():
        try:
            result = handler(by_group[group])
        except Exception as e:
            err_rows = by_group[group]
            err_usd = sum(float(_r.get("aws_amortized_cost") or 0.0) for _r in err_rows)
            print(f"WARNING: {group} mapper raised {type(e).__name__}: {e} — "
                  f"emitting {len(err_rows)} row(s) as mapper_error passthrough",
                  file=sys.stderr)
            diag(ERROR, "mapper_error", "apply_static_mappings.py",
                 f"{group} mapper raised {type(e).__name__}: {e}; {len(err_rows)} rows carried at AWS cost",
                 rows=len(err_rows), usd=err_usd, phase=2,
                 detail={"mechanic_group": group})
            result = [
                {
                    "aws_li_key": _r["aws_li_key"],
                    "gcp_service": "Manual Review — Mapper Error",
                    "strategy": "passthrough",
                    "component": None,
                    "unit_multiplier": 1.0,
                    "gcp_region": _r.get("gcp_region"),
                    "projection_note": f"[mapper_error] {group} mapper raised "
                                       f"{type(e).__name__}: {e}",
                    "mapping_confidence": 0.0,
                    "is_workload": True,
                    "break_down": False,
                    "passthrough_reason": "mapper_error",
                    "decided_by": "apply_static_mappings.py",
                }
                for _r in err_rows
            ]

        # Handlers that have LLM fallback return (mapped, llm_rows).
        # Legacy handlers return a plain list — treat as (result, []).
        if isinstance(result, tuple):
            mappings, llm_rows = result
            all_llm_rows.extend(llm_rows)
        else:
            mappings = result

        path = _safe_path(out_dir, f"{group}_mappings.json")
        if not mappings and os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f_prev:
                    existing_rows = json.load(f_prev)
                if existing_rows:
                    print(f"{group}: 0 rows mapped; keeping existing mappings file ({len(existing_rows)} rows from prior step)")
                    continue
            except Exception:
                pass

        with open(path, "w", encoding="utf-8") as f:
            json.dump(mappings, f, indent=2)
        llm_note = f" (+{len(llm_rows)} → LLM)" if isinstance(result, tuple) and llm_rows else ""
        log.info(f"{group}: {len(mappings)} rows -> {path}{llm_note}")
        print(f"{group}: {len(mappings)} rows → {path}{llm_note}")

    # Persist resolved instance types back onto aws_li_catalog
    if _resolved_instance_types_cache and os.path.exists(db_path):
        con = duckdb.connect(db_path)
        try:
            con.executemany(
                "UPDATE aws_li_catalog SET instance_type = ? WHERE aws_li_key = ? "
                "AND instance_type IS NULL",
                [(itype, key) for key, itype in _resolved_instance_types_cache.items()],
            )
            con.commit()
            print(f"  apply_static_mappings: persisted instance_type for {len(_resolved_instance_types_cache)} row(s)")
        finally:
            con.close()

    # Prune mapped compute/db rows from phase2_manifest.json so LLM does not double-map them
    manifest_path = _safe_path(os.path.dirname(db_path), "phase2_manifest.json")
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path) as f:
                manifest = json.load(f)
            pruned = False
            compute_mapped_keys = {m["aws_li_key"] for m in by_group.get("compute_breakdown", [])}
            if compute_mapped_keys and "compute_breakdown" in manifest and manifest["compute_breakdown"].get("rows"):
                orig_cnt = len(manifest["compute_breakdown"]["rows"])
                manifest["compute_breakdown"]["rows"] = [
                    r for r in manifest["compute_breakdown"]["rows"]
                    if r["aws_li_key"] not in compute_mapped_keys
                ]
                manifest["compute_breakdown"]["row_count"] = len(manifest["compute_breakdown"]["rows"])
                if len(manifest["compute_breakdown"]["rows"]) != orig_cnt:
                    pruned = True
            db_mapped_keys = {m["aws_li_key"] for m in by_group.get("managed_db", [])}
            if db_mapped_keys and "managed_db" in manifest and manifest["managed_db"].get("rows"):
                orig_cnt = len(manifest["managed_db"]["rows"])
                manifest["managed_db"]["rows"] = [
                    r for r in manifest["managed_db"]["rows"]
                    if r["aws_li_key"] not in db_mapped_keys
                ]
                manifest["managed_db"]["row_count"] = len(manifest["managed_db"]["rows"])
                if len(manifest["managed_db"]["rows"]) != orig_cnt:
                    pruned = True
            if pruned:
                with open(manifest_path, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, indent=2)
                print("  apply_static_mappings: pruned manifest.json")
        except Exception as e:
            print(f"WARNING: failed to prune manifest: {e}", file=sys.stderr)

    # Inject unknown rows from static mappers into the manifest misc group so the
    # Phase 2 LLM handles them with full context instead of them being silently lost.
    if all_llm_rows:
        llm_usd = sum(float(r.get("aws_amortized_cost") or 0.0) for r in all_llm_rows)
        diag(WARN, "rows_sent_to_llm", "apply_static_mappings.py",
             f"{len(all_llm_rows)} static-mapper row(s) sent to LLM for mapping",
             rows=len(all_llm_rows), usd=llm_usd, phase=2)
        if os.path.exists(manifest_path):
            with open(manifest_path) as f:
                manifest = json.load(f)
            misc = manifest.setdefault("misc", {"row_count": 0, "rows": []})
            for r in all_llm_rows:
                misc["rows"].append({
                    "aws_li_key":          r["aws_li_key"],
                    "product":             r.get("product"),
                    "usage_type":          r.get("usage_type"),
                    "operation":           r.get("operation"),
                    "gcp_region":          r.get("gcp_region"),
                    "aws_amortized_cost":  r.get("aws_amortized_cost"),
                    "mechanic_group":      r.get("mechanic_group"),
                    "_injected_from_static": True,
                })
            misc["row_count"] = len(misc["rows"])
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=2)
            print(f"\nInjected {len(all_llm_rows)} unknown static-mapper row(s) into misc for LLM.")
        else:
            print(f"\nWARNING: {len(all_llm_rows)} unknown row(s) could not be injected "
                  f"— phase2_manifest.json not found at {manifest_path}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Never exit 1 — a partial mapping is always better than no report.
        print(f"FATAL in apply_static_mappings: {type(e).__name__}: {e}", file=sys.stderr)
        import traceback; traceback.print_exc()
        sys.exit(0)
