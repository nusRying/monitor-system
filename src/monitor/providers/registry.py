"""Provider registry that picks the right provider by asset kind."""

from __future__ import annotations

from typing import Dict, List, Type

from monitor.core.config import get_settings
from monitor.core.types import AssetKind
from monitor.providers.base import MarketDataProvider, ProviderError
from monitor.providers.coingecko import CoinGeckoProvider
from monitor.providers.yahoo import YahooFinanceProvider


_REGISTRY: Dict[str, Type[MarketDataProvider]] = {
    "yahoo": YahooFinanceProvider,
    "coingecko": CoinGeckoProvider,
}


class ProviderRegistry:
    """Resolve a market data provider by kind and configured name."""

    def __init__(self) -> None:
        self._instances: Dict[str, MarketDataProvider] = {}

    def for_kind(self, kind: AssetKind, name: Optional[str] = None) -> MarketDataProvider:
        """Return a provider for ``kind``.

        ``name`` overrides the configured default; the caller's preferred
        provider from :class:`monitor.storage.models.WatchlistItem` flows
        through here.
        """
        settings = get_settings()
        resolved = name or (
            settings.monitor_crypto_provider
            if kind == AssetKind.CRYPTO
            else settings.monitor_stock_provider
        )
        key = f"{kind.value}:{resolved}"
        if key in self._instances:
            return self._instances[key]

        cls = _REGISTRY.get(resolved)
        if cls is None:
            raise ProviderError(
                f"Unknown provider '{resolved}'. Registered: {sorted(_REGISTRY)}"
            )
        provider = cls()
        self._instances[key] = provider
        return provider

    def all_supported(self) -> Dict[AssetKind, MarketDataProvider]:
        return {kind: self.for_kind(kind) for kind in AssetKind}


def list_provider_names() -> List[str]:
    return sorted(_REGISTRY)
