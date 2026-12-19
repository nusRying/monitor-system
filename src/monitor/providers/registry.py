"""Provider registry that picks the right provider by asset kind."""

from __future__ import annotations

from typing import Dict, Iterable, List, Type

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

    def for_kind(self, kind: AssetKind) -> MarketDataProvider:
        settings = get_settings()
        name = (
            settings.monitor_crypto_provider
            if kind == AssetKind.CRYPTO
            else settings.monitor_stock_provider
        )
        key = f"{kind.value}:{name}"
        if key in self._instances:
            return self._instances[key]

        cls = _REGISTRY.get(name)
        if cls is None:
            raise ProviderError(
                f"Unknown provider '{name}'. Registered: {sorted(_REGISTRY)}"
            )
        provider = cls()
        self._instances[key] = provider
        return provider

    def all_supported(self) -> Dict[AssetKind, MarketDataProvider]:
        return {kind: self.for_kind(kind) for kind in AssetKind}


def list_provider_names() -> List[str]:
    return sorted(_REGISTRY)
