"""Tests for ingest.resolve_region_name (tolerant AWS region display-name parsing)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import pytest
import ingest

R = lambda raw: ingest.resolve_region_name(raw, ingest.REGION_MAP, ingest.DESCRIPTIVE_REGION_MAP)


@pytest.mark.parametrize("raw,expected", [
    ("EU (Paris)", "europe-west9"),
    ("eu-west-3", "europe-west9"),
    ("Europe (Paris)", "europe-west9"),
    ("  europe (paris) ", "europe-west9"),
    ("EU (Frankfurt)", "europe-west3"),
    ("AP (Tokyo)", "asia-northeast1"),
    ("Asia Pacific (Tokyo)", "asia-northeast1"),
    ("Asia Pacific (Mumbai)", "asia-south1"),
    ("APAC (Singapore)", "asia-southeast1"),
    ("ME (UAE)", "me-central1"),
    ("Middle East (Bahrain)", "me-west1"),
    ("SA (Sao Paulo)", "southamerica-east1"),
    ("CA (Central)", "northamerica-northeast1"),
    ("Canada (Central)", "northamerica-northeast1"),
    ("AF (Cape Town)", "africa-south1"),
    ("US East (N. Virginia)", "us-east4"),
    ("us-east-1", "us-east4"),
])
def test_known(raw, expected):
    assert R(raw) == expected


@pytest.mark.parametrize("raw", ["Atlantis (Lost City)", "mars-1", "EU (Nowhere)", "xyz"])
def test_unknown_is_global(raw):
    assert R(raw) == "global"


@pytest.mark.parametrize("raw", ["", None, "   ", "global"])
def test_empty_none_global(raw):
    assert R(raw) == "global"
