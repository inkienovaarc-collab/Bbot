"""Optional Tavily candidate search and conservative supplier-site corroboration.

Only public supplier details leave the machine. Search results are untrusted hints;
no result is an official website until corroborated against the visited site.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from urllib.request import Request, urlopen
from urllib.parse import urlparse

TAVILY_ENDPOINT = 'https://api.tavily.com/search'
BATCH_SIZE = 4


def _normalize(value: str) -> str:
    return ' '.join(re.findall(r'[a-z0-9]+', (value or '').casefold()))


def _name_matches(name: str, text: str) -> bool:
    # Never try to verify truncated or very short supplier names.
    if not name or '...' in name or '…' in name: return False
    normalized = _normalize(name)
    return len(normalized) >= 12 and bool(normalized) and normalized in _normalize(text)


def corroborate(supplier: dict, text: str, url: str) -> list[str]:
    """Require the full company name and at least one independent contact signal."""
    if not _name_matches(supplier.get('name', ''), text): return []
    details = supplier.get('contact_details') or {}
    normalized_text = _normalize(text)
    evidence = ['Full supplier name on site']
    address = _normalize(details.get('address', ''))
    if len(address) >= 20 and address in normalized_text:
        evidence.append('Full public profile address on site')
    digits = re.sub(r'\D', '', text or '')
    for field in ('phone', 'mobile', 'fax'):
        value = re.sub(r'\D', '', details.get(field, ''))
        if len(value) >= 8 and value in digits:
            evidence.append(f'Public profile {field} on site')
            break
    host = (urlparse(url).hostname or '').lower().removeprefix('www.')
    for item in supplier.get('supplier_emails') or []:
        email = (item.get('email') or '').casefold()
        domain = email.rsplit('@', 1)[-1] if '@' in email else ''
        if domain and len(domain) > 4 and domain == host and email in (text or '').casefold():
            evidence.append('Public profile email also appears on its domain')
            break
    return evidence if len(evidence) >= 2 else []


def candidates_for(supplier: dict, results: list[dict]) -> list[dict]:
    """Rank only results which explicitly mention the complete supplier name."""
    return [r for r in results if _name_matches(supplier.get('name', ''), f"{r.get('title','')} {r.get('content','')}")][:5]


def _search(query: str, key: str) -> list[dict]:
    data = json.dumps({'query':query, 'search_depth':'basic', 'max_results':20}).encode()
    request = Request(TAVILY_ENDPOINT, data=data, headers={'Content-Type':'application/json', 'Authorization':f'Bearer {key}'}, method='POST')
    with urlopen(request, timeout=20) as response:
        payload = json.loads(response.read(1_000_000))
    return [dict(url=str(r.get('url',''))[:2000], title=str(r.get('title',''))[:300], content=str(r.get('content',''))[:1000])
            for r in payload.get('results', []) if isinstance(r, dict)][:20]


async def search_batch(suppliers: list[dict]) -> list[dict]:
    key = os.environ.get('TAVILY_API_KEY', '').strip()
    if not key: raise RuntimeError('Tavily search is not configured (TAVILY_API_KEY is missing).')
    names = [s.get('name','').replace('"','').strip()[:160] for s in suppliers[:BATCH_SIZE]]
    names = [name for name in names if name and '...' not in name and '…' not in name]
    if not names: return []
    query = ' OR '.join('"' + name + '"' for name in names) + ' official manufacturer company website contact'
    try: return await asyncio.to_thread(_search, query, key)
    except Exception as exc:
        # Do not leak keys, response bodies or user data into event logs.
        raise RuntimeError(f'Tavily search failed ({type(exc).__name__}); check connection, credits and local configuration.') from exc
