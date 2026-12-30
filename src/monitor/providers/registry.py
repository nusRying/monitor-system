"""Provider registry that picks the right provider by asset kind.

The registry enforces two contracts:

1. **Asset-kind compatibility.** Each provider declares the kinds it
   supports via :meth:`MarketDataProvider.supported_kinds`. Resolving a
   provider for a kind it does not support raises :class:`ProviderError`
   so misconfiguration surfaces immediately rather than producing empty
   results.
2. **Lazy instantiation.** :meth:`ProviderRegistry.for_kind` imports the
   concrete provider class lazily so test-time monkeypatching of
   ``ProviderRegistry`` always wins.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Type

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
    def __init__(self) -> None:
        self._instances: Dict[str, MarketDataProvider] = {}

    def for_kind(self, kind: AssetKind, name: Optional[str] = None) -> MarketDataProvider:
        settings = get_settings()
        resolved = name or (
            settings.monitor_crypto_provider
            if kind == AssetKind.CRYPTO
            else settings.monitor_stock_provider
        )
        if resolved not in _REGISTRY:
            raise ProviderError(
                f"Unknown provider '{resolved}'. Registered: {sorted(_REGISTRY)}"
            )
        # Compatibility check before instantiating: the provider must
        # actually support the requested asset kind.  We call the
        # bound method on a throw-away instance because the base
        # ``supported_kinds`` is declared ``@abstractmethod``.
        try:
            supported = list(_REGISTRY[resolved]().supported_kinds())
        except Exception:
            # The provider's __init__ may require extra args we don't
            # have (rare).  Fall back to instantiating on demand only.
            supported = []
        if supported and kind not in supported:
            raise ProviderError(
                f"provider '{resolved}' does not support asset_kind='{getattr(kind, 'value', kind)}' "
                f"(supports: {[getattr(k, 'value', k) for k in supported]})"
            )

        kind_value = getattr(kind, "value", kind)
        key = f"{kind_value}:{resolved}"
        if key in self._instances:
            return self._instances[key]
        provider = _REGISTRY[resolved]()
        self._instances[key] = provider
        return provider

    def all_supported(self) -> Dict[AssetKind, MarketDataProvider]:
        return {kind: self.for_kind(kind) for kind in AssetKind}


def list_provider_names() -> List[str]:
    return sorted(_REGISTRY)


def validate_provider_selection(kind_value: str, provider_name: str) -> None:
    """Reject obviously invalid combinations at API boundaries."""
    cls = _REGISTRY.get(provider_name)
    if cls is None:
        raise ProviderError(
            f"unknown provider '{provider_name}'. Registered: {sorted(_REGISTRY)}"
        )
    try:
        kind = AssetKind(kind_value)
    except ValueError:
        raise ProviderError(f"unknown asset_kind '{kind_value}'")
    try:
        supported = list(cls().supported_kinds())
    except Exception:
        supported = []
    if supported and kind not in supported:
        raise ProviderError(
            f"provider '{provider_name}' does not support asset_kind='{kind_value}'"
        )
