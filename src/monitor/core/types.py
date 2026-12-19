"""Asset-kind enum and shared domain types."""

from __future__ import annotations

from enum import Enum


class AssetKind(str, Enum):
    STOCK = "stock"
    ETF = "etf"
    CRYPTO = "crypto"

    @classmethod
    def from_symbol(cls, symbol: str) -> "AssetKind":
        """Best-effort inference from ticker shape.

        Detection order:
          1. The literal ``COIN:<id>`` prefix (canonical app form).
          2. Any ticker present in :mod:`monitor.providers.crypto_map`'s
             :data:`DEFAULT_TICKER_MAP` (e.g. ``BTC`` -> ``bitcoin``).
          3. Otherwise treat as a stock/ETF.
        """
        if not symbol:
            return cls.STOCK
        s = symbol.strip()
        if s.upper().startswith("COIN:"):
            return cls.CRYPTO
        # Lazy import to avoid a circular import.
        try:
            from monitor.providers.crypto_map import resolve_coingecko_id

            if resolve_coingecko_id(s):
                return cls.CRYPTO
        except Exception:  # noqa: BLE001
            pass
        return cls.STOCK
