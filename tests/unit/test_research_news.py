"""Tests for the news aggregator + Atom feed parser + Hacker News helper.

All tests use synthetic data and never hit the network.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from monitor.research.news import sec_atom
from monitor.research.news.sec_atom import Filing, _parse_atom, _normalize_count


_ATOM_BODY = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>SEC Filings</title>
  <entry>
    <title>Form 8-K</title>
    <id>urn:tag:sec.gov,2008:accession-number=0000320193-25-000001</id>
    <updated>2025-02-01T00:00:00Z</updated>
    <accession-number>0000320193-25-000001</accession-number>
    <form-type>8-K</form-type>
    <filing-date>2025-02-01</filing-date>
    <primary-document>form8k.htm</primary-document>
    <description>Current report</description>
  </entry>
  <entry>
    <title>Form 10-Q</title>
    <id>urn:tag:sec.gov,2008:accession-number=0000320193-25-000010</id>
    <updated>2025-05-02T00:00:00Z</updated>
    <accession-number>0000320193-25-000010</accession-number>
    <form-type>10-Q</form-type>
    <filing-date>2025-05-02</filing-date>
    <primary-document>form10q.htm</primary-document>
  </entry>
</feed>
"""


def test_parse_atom_extracts_filings():
    filings = _parse_atom(_ATOM_BODY)
    assert len(filings) == 2
    assert filings[0].accession == "0000320193-25-000001"
    assert filings[0].form == "8-K"
    assert filings[0].filed_at == datetime(2025, 2, 1, tzinfo=timezone.utc)
    assert filings[0].primary_doc_url is not None
    assert "Archives/edgar" in filings[0].primary_doc_url


def test_parse_atom_skips_malformed_entries():
    body = _ATOM_BODY.replace(
        "<accession-number>0000320193-25-000001</accession-number>",
        "<accession-number></accession-number>",
    )
    filings = _parse_atom(body)
    # The first entry has no accession number -> skipped. Second remains.
    assert len(filings) == 1


def test_normalize_count_picks_closest_legal_value():
    assert _normalize_count(15) in (10, 20)
    assert _normalize_count(15) == 20
    assert _normalize_count(5) == 10
    assert _normalize_count(0) == 10
    assert _normalize_count(1000) == 500


def test_filings_fingerprint_is_stable():
    f = [Filing("A", "8-K", datetime(2025, 1, 1, tzinfo=timezone.utc), None, "x")]
    g = [Filing("B", "8-K", datetime(2025, 1, 2, tzinfo=timezone.utc), None, "x")]
    h = [Filing("A", "8-K", datetime(2025, 1, 1, tzinfo=timezone.utc), None, "y")]
    # Sorting absorbs order differences.
    assert sec_atom.filings_fingerprint([f[0], g[0]]) == sec_atom.filings_fingerprint([g[0], f[0]])
    # Same set, same fingerprint.
    assert sec_atom.filings_fingerprint([f[0], g[0]]) == sec_atom.filings_fingerprint([g[0], f[0]])
    # Different description -> same fingerprint (description isn't part of key).
    assert sec_atom.filings_fingerprint([f[0], g[0]]) == sec_atom.filings_fingerprint([h[0], g[0]])
