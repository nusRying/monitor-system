"""Hacker News public search (Algolia) for asset mentions.

Free, no API key. We search for ``<ticker> stock`` style queries and
filter results by date / ticker relevance.

We deliberately keep this source's NLP footprint minimal: every
result keeps a stable URL and publication timestamp; sentiment is
left to the consumer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

import requests

from monitor.core.logging import get_logger

LOG = get_logger(__name__)

API = "https://hn.algolia.com/api/v1/search"


@dataclass(frozen=True)
class HackerNewsItem:
    object_id: str
    title: str
    url: str
    published_at: Optional[datetime]
    author: str

    def to_dict(self) -> dict:
        return {
            "object_id": self.object_id,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "author": self.author,
        }


def search(query: str, *, hits_per_page: int = 20, timeout: float = 15.0) -> List[HackerNewsItem]:
    params = {"query": query, "hitsPerPage": str(hits_per_page)}
    try:
        resp = requests.get(API, params=params, timeout=timeout)
    except requests.RequestException as exc:
        LOG.warning("hn.network err=%s", exc)
        return []
    if resp.status_code >= 400:
        LOG.warning("hn.http status=%s", resp.status_code)
        return []
    try:
        payload = resp.json()
    except ValueError:
        return []
    hits = payload.get("hits") or []
    out: List[HackerNewsItem] = []
    for h in hits:
        ts = h.get("created_at_i")
        published = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc)
            if isinstance(ts, (int, float))
            else None
        )
        out.append(
            HackerNewsItem(
                object_id=str(h.get("objectID") or ""),
                title=str(h.get("title") or ""),
                url=str(h.get("url") or h.get("story_url") or ""),
                published_at=published,
                author=str(h.get("author") or ""),
            )
        )
    return out


__all__ = ["HackerNewsItem", "search"]
