import sys
import os
import tempfile
import json
from datetime import datetime, timezone

print('start', flush=True)

tmp = tempfile.mkdtemp(prefix='md-')
os.environ['MONITOR_DATA_DIR'] = tmp
os.environ['MONITOR_LOG_DIR'] = tmp
os.environ['MONITOR_API_TOKEN'] = ''
os.environ['MONITOR_APPRISE_URLS'] = ''
os.environ['MONITOR_SEC_USER_AGENT'] = 'MonitorSystem research@example.com'

print('env set', flush=True)

from monitor.core.config import get_settings
get_settings.cache_clear()
print('cfg ok', flush=True)

from monitor.research.providers import sec_edgar as se
se.reset_ticker_table_cache()
print('cache reset', flush=True)

# Section 1: live SEC CIK resolution.
print('=== CIK resolution (live SEC www.sec.gov) ===')
tickers = ['NVDA', 'AMD', 'MSFT', 'SPY']
ciks = {}
for t in tickers:
    ciks[t] = se.resolve_cik(t)
    print(f'  {t:6s} -> {ciks[t]}', flush=True)
print()

# Section 2: live price history (Yahoo).
from monitor.providers.registry import ProviderRegistry
registry = ProviderRegistry()

print('=== Price history (Yahoo) ===')
history = {}
for sym in ['NVDA', 'AMD', 'MSFT', 'SPY']:
    kind = 'etf' if sym == 'SPY' else 'stock'
    p = registry.for_kind(kind)
    df = p.get_history(sym, kind, range_='1y', interval='1d')
    if df is None or df.empty:
        print(f'  {sym:6s}: NO DATA', flush=True)
        history[sym] = None
        continue
    has_adjclose = 'adjclose' in df.columns and not df['adjclose'].isna().all()
    latest_ts = df.index.max()
    latest_close = float(df['close'].iloc[-1])
    history[sym] = df
    print(f'  {sym:6s}: bars={len(df)} latest_ts={latest_ts} latest_close={latest_close:.2f} adjclose={"yes" if has_adjclose else "no"}', flush=True)

for sym in ['COIN:bitcoin', 'COIN:ethereum']:
    p = registry.for_kind('crypto')
    df = p.get_history(sym, 'crypto', range_='1y', interval='1d')
    if df is None or df.empty:
        print(f'  {sym:16s}: NO DATA', flush=True)
        history[sym] = None
        continue
    latest_ts = df.index.max()
    latest_close = float(df['close'].iloc[-1])
    history[sym] = df
    print(f'  {sym:16s}: bars={len(df)} latest_ts={latest_ts} latest_close={latest_close:.2f}', flush=True)
print()

# Section 3: live SEC fundamentals.
print('=== SEC fundamentals (live) ===')
fundamentals = {}
for t, cik in ciks.items():
    if cik is None:
        print(f'  {t:6s}: NO CIK', flush=True)
        continue
    try:
        facts = se.fetch_all_metrics(cik)
    except Exception as exc:
        print(f'  {t:6s}: EXC {exc}', flush=True)
        continue
    rows_summary = {}
    for metric in ('Revenues', 'NetIncomeLoss', 'Assets', 'StockholdersEquity'):
        rs = facts.get(metric, [])
        if rs:
            r = rs[-1]
            rows_summary[metric] = {
                'value': r.value,
                'unit': r.unit,
                'period_end': r.period_end.isoformat(),
                'filed_at': r.filed_at.isoformat(),
                'form': r.form,
                'fiscal_year': r.fiscal_year,
                'fiscal_period': r.fiscal_period,
                'source_url': r.source_url,
            }
    fundamentals[t] = rows_summary
    print(f'  {t:6s}: metrics_with_data={sorted(rows_summary.keys())}', flush=True)
print()

# Section 4: end-to-end scan_one per asset (live).
from monitor.research.models.scanner import scan_one
from monitor.storage import database as db

print('=== scan_one() (live providers) ===')
evidence_table = []
all_symbols = ['NVDA', 'AMD', 'MSFT', 'SPY', 'COIN:bitcoin', 'COIN:ethereum']
for sym in all_symbols:
    kind = 'etf' if sym == 'SPY' else ('crypto' if sym.startswith('COIN:') else 'stock')
    try:
        score, err, observations, indicators = scan_one(sym, kind, min_history_bars=200)
    except Exception as exc:
        evidence_table.append({'symbol': sym, 'kind': kind, 'error': repr(exc)})
        print(f'  {sym:16s}: EXC {exc}', flush=True)
        continue
    if err:
        evidence_table.append({'symbol': sym, 'kind': kind, 'error': err.reason})
        print(f'  {sym:16s}: ERR {err.reason}', flush=True)
        continue
    if score is None:
        evidence_table.append({'symbol': sym, 'kind': kind, 'error': 'no score'})
        print(f'  {sym:16s}: no score', flush=True)
        continue
    snap = db.record_research_snapshot(score=score)
    row = {
        'symbol': sym,
        'asset_kind': kind,
        'resolved_provider': (
            'Yahoo Finance' if kind != 'crypto' else 'CoinGecko + Yahoo'
        ),
        'cik' if kind == 'stock' else None: ciks.get(sym),
        'snapshot_id': snap.id,
        'historical_observation_count': (
            0 if history.get(sym) is None else len(history[sym])
        ),
        'latest_market_data_timestamp': (
            None if history.get(sym) is None
            else history[sym].index.max().isoformat()
        ),
        'retrieved_fundamentals': fundamentals.get(sym, {}),
        'data_provenance': {
            'sec_user_agent': se.get_user_agent(),
            'yahoo_endpoint': 'https://query1.finance.yahoo.com/v8/finance/chart/',
            'coingecko_endpoint': 'https://api.coingecko.com/api/v3/',
        },
        'model_id': score.model_id,
        'model_score': round(score.model_score, 2),
        'category_coverage': score.category_coverage,
        'data_completeness': round(score.data_completeness, 4),
        'is_actionable': score.is_actionable,
        'required_evidence_met': score.required_evidence_met,
        'is_stale': score.is_stale,
        'missing_metrics': list(score.missing_metrics),
        'unsupported_fields': list(score.unsupported_fields),
        'metrics_as_of': score.metrics_as_of.isoformat() if score.metrics_as_of else None,
        'data_freshness_days': score.data_freshness_days,
        'eligibility_reasons': {
            'is_actionable': score.is_actionable,
            'required_evidence_met': score.required_evidence_met,
            'is_stale': score.is_stale,
            'missing_metrics': list(score.missing_metrics),
            'data_completeness': round(score.data_completeness, 4),
            'note': (
                'actionable requires evidence_met AND not stale'
            ),
        },
        'snapshot_persisted_id': snap.id,
    }
    # Strip nulls
    row = {k: v for k, v in row.items() if v is not None}
    evidence_table.append(row)
    print(
        f'  {sym:16s} ({kind}): id={snap.id} overall={score.model_score:.2f} '
        f'completeness={score.data_completeness:.2f} '
        f'actionable={score.is_actionable} obs={len(observations or [])}',
        flush=True,
    )

print()
print('=== Verify snapshots via dashboard API path (top_research_snapshots) ===')
verification = []
for kind, model_id in [
    ('stock', 'equity-v2'),
    ('etf', 'etf-v2'),
    ('crypto', 'crypto-v2'),
]:
    rows = db.top_research_snapshots(model_id=model_id, asset_kind=kind, actionable_only=False, exclude_stale=False, limit=10)
    verification.append({'kind': kind, 'model_id': model_id, 'count': len(rows), 'symbols': [r.symbol for r in rows]})
    print(f'  {kind:8s}: {len(rows)} row(s) -> {[r.symbol for r in rows]}', flush=True)

print()
print('=== Dashboard endpoint retrieval (via FastAPI test client) ===')
try:
    from fastapi.testclient import TestClient
    from monitor.dashboard.server import app
    client = TestClient(app, client=('127.0.0.1', 50000))
    for kind in ['stock', 'etf', 'crypto']:
        r = client.get(f'/api/research/opportunities?asset_kind={kind}&limit=10')
        if r.status_code == 200:
            body = r.json()
            print(f'  opportunities/{kind}: HTTP 200, {len(body)} row(s)', flush=True)
        else:
            print(f'  opportunities/{kind}: HTTP {r.status_code}', flush=True)
    r = client.get('/api/research/universe')
    if r.status_code == 200:
        body = r.json()
        print(f'  universe: HTTP 200, universes={list(body["universes"].keys())}', flush=True)
except Exception as exc:
    print(f'  test client: EXC {exc}', flush=True)

out = {
    'ticker_resolution': ciks,
    'fundamentals_per_symbol': fundamentals,
    'scan_results': evidence_table,
    'dashboard_retrieval': verification,
    'captured_at': datetime.now(timezone.utc).isoformat(),
}

import pathlib
pathlib.Path('docs').mkdir(exist_ok=True)
pathlib.Path('docs/PHASE_3B_LIVE_RESEARCH.json').write_text(json.dumps(out, indent=2, default=str), encoding='utf-8')
print()
print('wrote docs/PHASE_3B_LIVE_RESEARCH.json', flush=True)
