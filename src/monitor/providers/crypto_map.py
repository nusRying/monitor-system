"""Static mappings for crypto tickers and CoinGecko IDs.

Two layers of resolution are supported:
  1. ``CRYPTO_TICKER_MAP``: short ticker -> CoinGecko id (e.g. BTC -> bitcoin).
  2. ``resolve_coingecko_id``: pass-through id lookup with sanity checks so
     callers don't have to know CoinGecko's internal ``coin:`` syntax.

A small static snapshot is shipped with the project; users with internet
access can refresh via :func:`refresh_known_coins` (returns CoinGecko's
public ``coins/list`` endpoint and merges into the in-memory map).
"""

from __future__ import annotations

import threading
from typing import Dict, Iterable, Optional, Tuple

import requests

from monitor.core.logging import get_logger

LOG = get_logger(__name__)


# Static snapshot. Lower-cased keys so lookups are case-insensitive.
# Add symbols here if you find a popular ticker CoinGecko doesn't auto-resolve.
DEFAULT_TICKER_MAP: Dict[str, str] = {
    "btc": "bitcoin",
    "eth": "ethereum",
    "sol": "solana",
    "bnb": "binancecoin",
    "xrp": "ripple",
    "ada": "cardano",
    "doge": "dogecoin",
    "matic": "matic-network",
    "dot": "polkadot",
    "ltc": "litecoin",
    "link": "chainlink",
    "avax": "avalanche-2",
    "uni": "uniswap",
    "xlm": "stellar",
    "atom": "cosmos",
    "fil": "filecoin",
    "apt": "aptos",
    "arb": "arbitrum",
    "op": "optimism",
    "near": "near",
    "icp": "internet-computer",
    "trx": "tron",
    "ton": "the-open-network",
    "hbar": "hedera-hashgraph",
    "shib": "shiba-inu",
    "pepe": "pepe",
    "wif": "dogwifcoin",
    "sui": "sui",
    "inj": "injective-protocol",
    "tia": "celestia",
}


_lock = threading.RLock()
_ticker_map: Dict[str, str] = dict(DEFAULT_TICKER_MAP)


def resolve_coingecko_id(symbol: str) -> Optional[str]:
    """Resolve a user-provided crypto symbol to a CoinGecko id.

    Accepts:
      - ``COIN:bitcoin`` (canonical form used throughout this app)
      - ``bitcoin`` (already an id)
      - ``BTC`` (a ticker; looked up in :data:`DEFAULT_TICKER_MAP`)
      - ``bitcoin,ethereum`` (comma list, returns the first resolvable id)
    """
    if not symbol:
        return None
    raw = symbol.strip()
    if not raw:
        return None
    # Allow comma-separated multi-resolution; take the first hit.
    for part in raw.split(","):
        candidate = part.strip()
        if not candidate:
            continue
        cid = _resolve_one(candidate)
        if cid:
            return cid
    return None


def _resolve_one(symbol: str) -> Optional[str]:
    if not symbol:
        return None
    lower = symbol.lower()
    if lower.startswith("coin:"):
        lower = lower[len("coin:"):].strip()
    if not lower:
        return None
    # 1. Ticker-map lookup first so popular tickers (btc, eth) win.
    with _lock:
        mapped = _ticker_map.get(lower)
        if mapped:
            return mapped
    # 2. Treat as a CoinGecko id only when the string looks like an id
    # (contains hyphen / underscore / digit, or is known single-word id).
    # Pure alphabetic strings of <= 4 letters are ambiguous between stock
    # tickers (e.g. "aapl") and short crypto ids; require an id-like signal.
    if any(c in lower for c in "-_.") or any(c.isdigit() for c in lower) or len(lower) > 4:
        if _is_valid_id(lower):
            return lower
    return None


def _is_valid_id(candidate: str) -> bool:
    """CoinGecko ids are lowercase, hyphen/underscore allowed."""
    if not candidate:
        return False
    if any(c.isspace() for c in candidate):
        return False
    return all(c.islower() or c.isdigit() or c in "-_." for c in candidate)


def refresh_known_coins(timeout: float = 10.0) -> int:
    """Best-effort refresh of the ticker -> id map from CoinGecko's public
    ``coins/list`` endpoint. Returns the number of new entries merged.

    Failures are logged at WARNING; the static map remains usable.
    """
    url = "https://api.coingecko.com/api/v3/coins/list"
    try:
        resp = requests.get(url, timeout=timeout)
    except requests.RequestException as exc:
        LOG.warning("coingecko.refresh.network error=%s", exc)
        return 0
    if resp.status_code != 200:
        LOG.warning("coingecko.refresh.status status=%s", resp.status_code)
        return 0
    try:
        payload = resp.json()
    except ValueError as exc:
        LOG.warning("coingecko.refresh.parse error=%s", exc)
        return 0
    # Build a small ticker -> id index from the *symbol* field. Conflicts are
    # resolved by preferring the highest market-cap-rank entry; the public
    # ``coins/list`` endpoint doesn't include rank, so first-wins.
    merged = 0
    new_entries: Dict[str, str] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        sym = (row.get("symbol") or "").lower()
        cid = (row.get("id") or "").lower()
        if not sym or not cid:
            continue
        if sym not in _ticker_map and sym not in new_entries:
            new_entries[sym] = cid
    with _lock:
        for k, v in new_entries.items():
            _ticker_map[k] = v
            merged += 1
    LOG.info("coingecko.refresh.merged count=%s", merged)
    return merged


def known_tickers() -> Iterable[Tuple[str, str]]:
    with _lock:
        return list(_ticker_map.items())
