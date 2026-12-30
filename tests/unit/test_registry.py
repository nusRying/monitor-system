"""The real registry; other tests replace it."""

import pytest

from monitor.core.types import AssetKind
from monitor.providers import registry
from monitor.providers.base import ProviderError


def test_providers_are_found_by_what_they_support():
    assert registry.list_provider_names() == ["coingecko", "yahoo"]
    registry.validate_provider_selection("stock", "yahoo")
    registry.validate_provider_selection("crypto", "coingecko")
    with pytest.raises(ProviderError):
        registry.validate_provider_selection("stock", "coingecko")
    with pytest.raises(ProviderError):
        registry.validate_provider_selection(AssetKind.STOCK.value, "nobody")
