"""SEC EDGAR filings stream (Atom feed).

SEC exposes a per-CIK Atom feed of recent filings at::

    https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=<CIK>&type=<form>&dateb=&owner=include&count=<N>&output=atom

This is a free public endpoint; we cache and de-duplicate by the
``accessionNumber`` field so each filing is stored once.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, List, Optional

import requests

from monitor.core.logging import get_logger
from monitor.research.providers.sec_edgar import normalize_cik

LOG = get_logger(__name__)

DEFAULT_UA = "MonitorSystem research@example.com"
_BASE = "https://www.sec.gov/cgi-bin/browse-edgar"
_VALID_COUNTS = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 500)


@dataclass(frozen=True)
class Filing:
    accession: str
    form: str
    filed_at: datetime
    primary_doc_url: Optional[str]
    description: Optional[str]

    def to_dict(self) -> dict:
        return {
            "accession": self.accession,
            "form": self.form,
            "filed_at": self.filed_at.isoformat(),
            "primary_doc_url": self.primary_doc_url,
            "description": self.description,
        }


def _parse_atom(xml_text: str) -> List[Filing]:
    """Tiny, dependency-free Atom parser.

    We only need the fields we use for news: ``accession-number``,
    ``form-type``, ``filing-date``, ``primary-document``,
    ``description``. A full Atom parser is out of scope.
    """
    import re

    entries: List[Filing] = []
    # Capture the entire <entry>...</entry> blocks.
    blocks = re.findall(r"<entry>(.*?)</entry>", xml_text, flags=re.DOTALL)
    for block in blocks:
        accession_m = re.search(r"<accession-number>([^<]+)</accession-number>", block)
        form_m = re.search(r"<form-type>([^<]+)</form-type>", block)
        date_m = re.search(r"<filing-date>([^<]+)</filing-date>", block)
        url_m = re.search(r"<accession-nunber[^>]*>([^<]+)</accession-nunber>", block)  # typo in EDGAR?
        doc_m = re.search(r"<primary-document[^>]*>([^<]+)</primary-document>", block)
        desc_m = re.search(r"<description>([^<]*)</description>", block)
        if not (accession_m and form_m and date_m):
            continue
        try:
            filed = datetime.strptime(date_m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        accession = accession_m.group(1).strip()
        primary_url = None
        if accession:
            # Format: NNNNNNNNNNN-NN-NNNNNN -> dashes.
            acc = accession.replace("-", "")
            if len(acc) >= 10:
                cik_dir = acc[:10]
                docno = acc[10:]
                primary_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{int(cik_dir)}/"
                    f"{acc[:10]}{docno[:2]}{docno[2:]}/"
                )
        entries.append(
            Filing(
                accession=accession,
                form=form_m.group(1).strip(),
                filed_at=filed,
                primary_doc_url=primary_url,
                description=(desc_m.group(1).strip() if desc_m else None),
            )
        )
    return entries


def _normalize_count(count: int) -> int:
    """SEC's Atom feed only accepts a fixed set of count values; pick the
    closest legal one. Ties go to the *larger* value (e.g. 15 -> 20
    rather than 10) so callers receive as many rows as possible
    without exceeding their requested amount by much.
    """
    if count in _VALID_COUNTS:
        return count
    # The legal set is sorted ascending; binary-search for the closest.
    lo, hi = 0, len(_VALID_COUNTS) - 1
    best = _VALID_COUNTS[0]
    best_diff = abs(best - count)
    while lo <= hi:
        mid = (lo + hi) // 2
        v = _VALID_COUNTS[mid]
        d = abs(v - count)
        if d < best_diff or (d == best_diff and v > best):
            best = v
            best_diff = d
        if v < count:
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def fetch_recent_filings(
    cik_or_ticker: str,
    *,
    form_type: str = "",
    count: int = 20,
    timeout: float = 15.0,
) -> List[Filing]:
    """Fetch the recent SEC filings Atom feed for ``cik_or_ticker``.

    ``form_type`` is an optional filter (e.g. ``"8-K"``, ``"10-Q"``).
    ``count`` is rounded to SEC's allowed values.
    """
    cik = normalize_cik(cik_or_ticker)
    params = {
        "action": "getcompany",
        "CIK": cik,
        "type": form_type,
        "dateb": "",
        "owner": "include",
        "count": str(_normalize_count(count)),
        "output": "atom",
    }
    headers = {"User-Agent": DEFAULT_UA, "Accept": "application/atom+xml"}
    try:
        resp = requests.get(_BASE, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        LOG.warning("sec_atom.network err=%s", exc)
        return []
    if resp.status_code >= 400:
        LOG.warning("sec_atom.http status=%s", resp.status_code)
        return []
    return _parse_atom(resp.text)


def filings_fingerprint(filings: Iterable[Filing]) -> str:
    """Stable hash for a batch of filings (sorted by accession)."""
    accs = sorted({f.accession for f in filings})
    raw = "|".join(accs).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


__all__ = ["Filing", "fetch_recent_filings", "filings_fingerprint"]
