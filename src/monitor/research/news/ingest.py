"""News aggregator: orchestrates SEC filings + Hacker News and persists
them into ``news_items``.

The aggregator is intentionally simple - it deduplicates on the
``fingerprint`` column (sha256(source|source_id)) and never overwrites
existing rows.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Sequence

from monitor.core.logging import get_logger
from monitor.storage import database as db
from monitor.research.news.hackernews import search as hn_search
from monitor.research.news.sec_atom import Filing, fetch_recent_filings

LOG = get_logger(__name__)

_WORD_RE = re.compile(r"[A-Za-z]{2,6}")


def _detect_tickers(text: str, known: Iterable[str]) -> List[str]:
    """Match ``known`` tickers (uppercase, $AAPL etc.) against ``text``.

    Returns the intersection, preserving ``known`` order. Tickers that
    appear inside longer words are still matched - the caller is
    responsible for filtering common false positives (we keep the rule
    simple here).
    """
    if not text:
        return []
    text = text.upper()
    matches: List[str] = []
    for ticker in known:
        t = ticker.upper()
        if re.search(r"\b" + re.escape(t) + r"\b", text) or t in text:
            matches.append(t)
    return matches


def ingest_sec_filings(
    cik_or_ticker: str,
    *,
    form_type: str = "",
    count: int = 20,
) -> List[Filing]:
    """Fetch SEC filings and persist them as news_items."""
    filings = fetch_recent_filings(cik_or_ticker, form_type=form_type, count=count)
    for f in filings:
        title = f"Form {f.form} filed"
        summary = f.description or ""
        url = f.primary_doc_url or "https://www.sec.gov/cgi-bin/browse-edgar"
        # We don't have a stable source_id from SEC; use accession.
        try:
            db.upsert_news_item(
                source="sec-edgar",
                source_id=f.accession,
                title=title,
                url=url,
                summary=summary,
                symbols=[cik_or_ticker],
                category=f.form,
                published_at=f.filed_at,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("news.sec.persist_failed err=%s", exc)
    return filings


def ingest_hackernews(
    query: str,
    *,
    related_symbols: Optional[Sequence[str]] = None,
    limit: int = 15,
) -> int:
    """Search Hacker News and persist matches.

    Returns the number of items successfully persisted (duplicates are
    skipped silently). ``related_symbols`` lets the caller tag each
    result with the tickers it mentions.
    """
    items = hn_search(query, hits_per_page=limit)
    persisted = 0
    for item in items:
        if not item.published_at:
            continue
        try:
            stored = db.upsert_news_item(
                source="hackernews",
                source_id=item.object_id,
                title=item.title,
                url=item.url,
                summary=item.author,
                symbols=related_symbols or (),
                category="discussion",
                published_at=item.published_at,
            )
            if stored is not None:
                persisted += 1
        except Exception as exc:  # noqa: BLE001
            LOG.warning("news.hn.persist_failed err=%s", exc)
    return persisted


__all__ = [
    "ingest_hackernews",
    "ingest_sec_filings",
]
