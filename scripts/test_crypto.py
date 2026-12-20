import os
import tempfile
import pandas as pd

tmp = tempfile.mkdtemp()
os.environ['MONITOR_DATA_DIR'] = tmp
os.environ['MONITOR_LOG_DIR'] = tmp
os.environ['MONITOR_API_TOKEN'] = ''
os.environ['MONITOR_APPRISE_URLS'] = ''

print('start', flush=True)

from monitor.core.config import get_settings
get_settings.cache_clear()
print('cfg ok', flush=True)

from monitor.providers.registry import ProviderRegistry
r = ProviderRegistry()
p = r.for_kind('crypto')
print('provider ok', flush=True)

for sym in ['BTC-USD', 'BTCUSD', 'BTC', 'bitcoin', 'ETH-USD']:
    try:
        df = p.get_history(sym, 'crypto', range_='1y', interval='1d')
        if df is None:
            print(f'{sym!r}: None', flush=True)
        else:
            print(f'{sym!r}: bars={len(df)} latest={df.index.max()}', flush=True)
    except Exception as exc:
        print(f'{sym!r}: EXC {exc}', flush=True)
