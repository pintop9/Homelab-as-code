#!/usr/bin/env python3
"""
Diagnostic runner for repairs/dl-fix — run this ON the machine that hosts Jackett/qBittorrent.
Saves you from running the whole bot; prints connectivity info used by /trtest.
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MOD_PATH = ROOT / "torrent2.py"
if not MOD_PATH.exists():
    print('ERROR: torrent2.py not found at', MOD_PATH)
    raise SystemExit(1)

spec = importlib.util.spec_from_file_location('rep_torrent2', str(MOD_PATH))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

print('Using module:', MOD_PATH)
print('JACKETT_HOST=', mod.JACKETT_HOST)
print('JACKETT_API_KEY set=', bool(mod.JACKETT_API_KEY))
print('JACKETT_INDEXERS (primary)=', getattr(mod, 'JACKETT_INDEXERS', '?'))
print('JACKETT_FALLBACK_INDEXERS=', getattr(mod, 'JACKETT_FALLBACK', []))
print('QBIT_URL=', mod.QBIT_URL)
print('QBIT_USER set=', bool(mod.QBIT_USER))

if hasattr(mod, 'jackett_ping'):
    print('\n--- Jackett ping (connectivity + API key only) ---')
    try:
        ok, info = mod.jackett_ping()
        print('ping:', ok, info)
    except Exception as e:
        print('ping exception:', repr(e))

# Test each indexer in the primary+fallback chain individually so you can
# see exactly which indexer slugs are valid/working and which are dead or
# misspelled (Jackett's internal id doesn't always match its display name).
if hasattr(mod, '_jackett_search_one'):
    primary = [s.strip() for s in getattr(mod, 'JACKETT_INDEXERS', '').split(',') if s.strip()]
    fallback = getattr(mod, 'JACKETT_FALLBACK', [])
    chain = []
    seen = set()
    for ind in primary + fallback:
        if ind and ind not in seen:
            chain.append(ind)
            seen.add(ind)
    print(f'\n--- Per-indexer search test (chain={chain}) ---')
    for ind in chain:
        try:
            status, results, err = mod._jackett_search_one(ind, 'ubuntu')
            if results:
                print(f'  {ind:25s} -> OK, {len(results)} results (status={status})')
            else:
                print(f'  {ind:25s} -> 0 results (status={status}) {err}')
        except Exception as e:
            print(f'  {ind:25s} -> exception: {e!r}')
else:
    print('\n--- Jackett search (ubuntu), primary+fallback chain ---')
    try:
        res = mod.jackett_search('ubuntu')
        print('results:', len(res))
        for r in res[:8]:
            print(' -', r.get('title'), 'seeds=', r.get('seeders'))
    except Exception as e:
        print('search exception:', repr(e))

print('\n--- qBittorrent ---')
try:
    if mod.qbit_is_configured():
        try:
            q = mod._get_qbit()
            print('attempting version()...')
            ver = q.version()
            print('qBittorrent version ->', ver)
        except Exception as e:
            print('qBittorrent check exception:', repr(e))
    elif mod.offsite_only():
        print('none on the Pi: downloads go to the offsite')
    else:
        print('qBittorrent not fully configured (missing URL/user/pass)')
except Exception as e:
    print('qBittorrent outer exception:', repr(e))

print('\nDiagnostics complete')
