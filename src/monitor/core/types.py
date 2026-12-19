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

        Crypto symbols in this app use a ``COIN:ID`` convention where the
        ``ID`` part is the CoinGecko id (e.g. ``COIN:bitcoin``).
        """
        s = symbol.upper()
        if s.startswith("COIN:") or ":" in s:
            return cls.CRYPTO
        return cls.STOCK
