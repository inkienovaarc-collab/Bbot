from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import uuid
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

from . import db, timing, website_search
from .form_detector import InquiryFormDetector, _is_verification_field
from .form_utils import build_inquiry_message

MIC = "https://www.made-in-china.com/"


def _host(url: str) -> str:
    try: return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception: return ""


def _is_mic(url: str) -> bool:
    host = _host(url)
    return host == "made-in-china.com" or host.endswith(".made-in-china.com")


def _safe_public_url(url: str) -> bool:
    try:
        parsed=urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password: return False
        host=(parsed.hostname or "").lower().rstrip(".")
        if not host or host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".lan", ".home", ".test")): return False
        try: return ipaddress.ip_address(host).is_global
        except ValueError: return True
    except Exception: return False


async def _public_dns_reason(url: str) -> str:
    """Return a safe reason code without exposing DNS records or URL query strings."""
    if not _safe_public_url(url): return 'unsafe_url'
    host = urlparse(url).hostname or ''
    try:
        records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=5)
        if not records: return 'dns_no_records'
        if not all(ipaddress.ip_address(record[4][0].split('%')[0]).is_global for record in records): return 'dns_non_public_address'
        return ''
    except asyncio.TimeoutError:
        return 'dns_timeout'
    except Exception:
        return 'dns_resolution_failed'


async def _public_dns(url: str) -> bool:
    return not bool(await _public_dns_reason(url))


async def _guard_route(route):
    reason = await _public_dns_reason(route.request.url)
    if reason:
        await route.abort("blockedbyclient")
    else:
        await route.continue_()
    return reason


async def _block_websocket(socket_route):
    # WebSockets bypass ordinary HTTP route interception; close them rather than
    # allowing a script to contact a private destination outside the guard.
    await socket_route.close()


async def _guard_automatic_route(route, origin: str):
    # Public third-party form handlers are permitted under campaign authorization.
    await _guard_route(route)


def _profile_key(url: str) -> str:
    """Normalize a profile URL for re-identification, ignoring tracking query strings."""
    try:
        parsed = urlparse(url)
        host = _host(url)
        path = re.sub(r'/+', '/', parsed.path or '/').rstrip('/') or '/'
        # A storefront's Contact Us tab and homepage are the same supplier identity.
        if host.endswith('.made-in-china.com') and host != 'made-in-china.com' and path.casefold() == '/contact-info.html': path = '/'
        return f"{host}{path}".casefold()
    except Exception:
        return ""


def _profile_url(url: str) -> bool:
    parsed = urlparse(url)
    path, host = re.sub(r"/+", "/", parsed.path.lower()), _host(url)
    if not _is_mic(url): return False
    # Supplier storefronts commonly use a supplier-specific subdomain root.
    # Exclude Made-in-China's own app/member/trading hosts, which are not suppliers.
    first_label = host.split(".", 1)[0]
    reserved = {"ai", "trading", "m", "mobile", "login", "member", "supplier", "sourcing", "service"}
    is_supplier_subdomain = host not in ("made-in-china.com", "www.made-in-china.com") and first_label not in reserved and ".made-in-china.com" in host
    if is_supplier_subdomain and path in ("", "/", "/index.html", "/contact-info.html"):
        return True
    if re.match(r"^/company-(?!search(?:/|$))[^/]+", path): return True
    if re.match(r"^/company(?:/|_|_profile)", path): return True
    if re.match(r"^/supplier(?:/|[-_])", path): return True
    if re.match(r"^/showroom/", path): return True
    return bool(re.match(r"^/catalog/", path))


def _public_email(page_text: str, exclude: tuple[str, ...] = ()) -> str:
    found = re.findall(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", page_text)
    excluded = {x.lower() for x in exclude}
    return next((x for x in found if x.lower() not in excluded and not any(t in x.lower() for t in ("example.", "@domain.com"))), "")


async def _emails_from_page(page, exclude: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """Collect visible public email text and mailto links from the page Bbot actually opened."""
    try:
        payload = await page.evaluate("""() => ({url:location.href, text:document.body?.innerText||'',
          mailtos:[...document.querySelectorAll('a[href]')].map(a=>a.getAttribute('href')||'').filter(h=>h.toLowerCase().startsWith('mailto:'))})""")
        page_url, text, links = payload.get("url", ""), payload.get("text", ""), payload.get("mailtos", [])
    except Exception:
        return []
    excluded = {value.strip().lower() for value in exclude if value}
    found = re.findall(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text or "")
    for href in links or []:
        found.extend(re.findall(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", href.split("?", 1)[0]))
    result=[]; seen=set()
    for email in found:
        normalized=email.strip().lower()
        if normalized in seen or normalized in excluded or any(token in normalized for token in ("example.", "@domain.com")): continue
        seen.add(normalized); result.append({"email":email.strip(),"source_url":page_url or page.url})
    return result


def _merge_supplier_emails(existing: list[dict], additions: list[dict]) -> list[dict]:
    merged=[]; seen=set()
    for item in [*(existing or []), *(additions or [])]:
        email=(item.get("email") or "").strip()
        key=email.lower()
        if not email or key in seen: continue
        seen.add(key); merged.append({"email":email,"source_url":item.get("source_url","")})
    return merged


_CONTACT_LABELS = {
    "contact_person": r"contact\s+(?:person|name)|person\s+in\s+charge|name\s+of\s+contact",
    "position": r"(?:job\s+)?title|position",
    "mobile": r"mobile(?:\s+phone)?|cell(?:ular)?(?:\s+phone)?",
    "phone": r"telephone(?:\s+number)?|tel(?:\s*(?:no\.?|number))?|office\s+phone|phone(?:\s+number)?",
    "fax": r"fax(?:\s+number)?",
    "address": r"(?:company|business|office|street)?\s*address",
}


def _extract_contact_details(page_text: str) -> dict[str, str]:
    """Extract only explicitly labeled public contact values from visible page text."""
    lines = [re.sub(r"\s+", " ", line).strip() for line in page_text.splitlines()]
    details = {}
    for key, label_pattern in _CONTACT_LABELS.items():
        for index, line in enumerate(lines):
            match = re.match(rf"^(?:{label_pattern})\s*[:：]\s*(.*?)\s*$", line, re.IGNORECASE)
            value = match.group(1).strip() if match else ""
            bare_label = re.fullmatch(rf"(?:{label_pattern})\s*[:：]?", line, re.IGNORECASE)
            if (match and not value) or (not match and bare_label):
                value = next((candidate for candidate in lines[index + 1:] if candidate), "")
                if any(re.fullmatch(rf"(?:{pattern})\s*[:：]?", value, re.IGNORECASE) for pattern in _CONTACT_LABELS.values()):
                    value = ""
            value = re.sub(r"\s+", " ", value).strip(" :：")
            if value and len(value) <= 250 and not re.fullmatch(r"(?:unknown|n/?a|not available|none|[-—])", value, re.IGNORECASE):
                details[key] = value
                break
    return details


def _message(c: dict) -> str:
    """Backward-compatible alias for the shared inquiry-message builder."""
    return build_inquiry_message(c)


def _refresh_saved_form_values(fields: dict, campaign: dict) -> dict:
    """Apply current campaign policy to mappings persisted by older detector versions."""
    fields = fields or {}
    meta = fields.setdefault("__form__", {})
    if "message" in fields:
        fields["message"]["value"] = build_inquiry_message(campaign)
    if "product" in fields:
        fields["product"]["value"] = (campaign.get("product") or "").strip()
    for role, source_key in (("email", "reply_email"), ("phone", "phone")):
        if role in fields:
            verified = bool(campaign.get(f"{role}_verified"))
            fields[role]["value"] = (campaign.get(source_key) or "").strip() if verified else ""
            if not verified: fields[role]["value_reason"] = f"Campaign {role} is not marked verified."
    for role, reason in (("quantity", "Target quantity is no longer collected in campaign inquiry details."),
                         ("subject", "Bbot no longer generates an inquiry subject.")):
        if role in fields:
            fields[role]["value"] = ""
            fields[role]["value_reason"] = reason
    meta["missing_fields"] = ["message"] if not fields.get("message", {}).get("value") else []
    mapped_labels = {info.get("label") or role for role, info in fields.items() if not role.startswith("__") and isinstance(info, dict)}
    unclassified_labels = {info.get("label") for info in (meta.get("unclassified_fields") or [])}
    required_unmapped = [label for label in (meta.get("required_unmapped_fields") or [])
                         if label not in mapped_labels or label in unclassified_labels]
    for role, info in fields.items():
        if role.startswith("__") or not info.get("required") or info.get("value"): continue
        label = info.get("label") or role
        if label not in required_unmapped: required_unmapped.append(label)
    meta["required_unmapped_fields"] = required_unmapped
    return fields


async def _mic_search_snapshot(page):
    """Return one unambiguous live search control and its non-sensitive identity."""
    if not _safe_public_url(page.url) or not _is_mic(page.url) or await _challenge(page): return None
    candidates = page.locator("input[placeholder*='keyword' i],textarea[placeholder*='keyword' i],input[aria-label*='search' i]")
    matches = []
    for index in range(min(await candidates.count(), 30)):
        candidate = candidates.nth(index)
        try:
            if not await candidate.is_visible() or not await candidate.is_enabled(): continue
            attrs = tuple([await candidate.get_attribute(key) or '' for key in ('placeholder', 'aria-label', 'name')])
            mode = _search_mode_from_hint(' '.join(attrs))
            if not mode: continue
            box = await candidate.bounding_box(timeout=1000)
            handle = await candidate.element_handle(timeout=1000)
            if not box or not handle: continue
            matches.append((handle, (page.url, mode, attrs, tuple(round(box[k], 1) for k in ('x','y','width','height')))))
        except Exception:
            continue
    if len(matches) != 1:
        for handle, _ in matches: await handle.dispose()
        return None
    return matches[0]


async def _wait_for_stable_mic_search(page):
    """Accelerate only a unique, unchanged, enabled search input on MIC."""
    while True:
        first = second = None
        try:
            first = await _mic_search_snapshot(page)
            if first:
                await asyncio.sleep(0.35)
                second = await _mic_search_snapshot(page)
                if second and first[1] == second[1] and await page.evaluate('([a,b]) => a === b', [first[0], second[0]]):
                    return True
        except Exception:
            pass  # A navigating/replaced document must use the normal wait.
        finally:
            for snapshot in (first, second):
                if snapshot:
                    try: await snapshot[0].dispose()
                    except Exception: pass
        await asyncio.sleep(0.2)


@timing.timed("Page navigation including readiness")
async def _safe_goto(page, url: str, *, wait_for_mic_search: bool = False):
    if not _safe_public_url(url): raise ValueError("Blocked non-public or non-HTTP(S) navigation target")
    with timing.measure("Navigation to DOM content loaded"):
        response = await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    async def idle():
        try:
            await page.wait_for_load_state("networkidle", timeout=7000)
            return "NETWORK_IDLE"
        except PlaywrightTimeout:
            return "NETWORK_IDLE_TIMEOUT"
    with timing.measure("Navigation readiness wait") as readiness:
        if not wait_for_mic_search or not _is_mic(url):
            readiness.status(await idle())
        else:
            # Race only the landing search control against the existing idle wait.
            # Forms and all other navigation continue to wait as before.
            idle_task = asyncio.create_task(idle())
            ready_task = asyncio.create_task(_wait_for_stable_mic_search(page))
            try:
                done, _ = await asyncio.wait((idle_task, ready_task), return_when=asyncio.FIRST_COMPLETED)
                if ready_task not in done or ready_task.cancelled() or ready_task.exception() or not ready_task.result():
                    readiness.status(await idle_task)
                else:
                    readiness.status("SEARCH_READY")
            finally:
                for task in (idle_task, ready_task):
                    if not task.done(): task.cancel()
                await asyncio.gather(idle_task, ready_task, return_exceptions=True)
    return response


@timing.timed("Labeled control click and document readiness")
async def _click_exact_visible_text(page, text: str) -> bool:
    candidates = page.get_by_text(text, exact=True)
    for i in range(min(await candidates.count(), 30)):
        el = candidates.nth(i)
        try:
            ready = await el.is_visible() and await el.is_enabled()
        except Exception:
            continue
        if not ready: continue
        # A timeout or navigation error can happen after the click was sent.
        # Propagate it rather than clicking another match or pressing Enter.
        await el.click(timeout=5000)
        try: await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeout: pass
        return True
    return False


def _supplier_name_from_link_text(text: str, aria: str = "") -> str:
    name = re.sub(r"\s+", " ", (text or aria or "").strip())
    lowered = name.casefold()
    if len(name) < 3 or len(name) > 180 or lowered.startswith(("http://", "https://")):
        return ""
    if any(action in lowered for action in ("contact now", "contact us", "contact supplier", "send inquiry", "view profile")):
        return ""
    return name


def _listing_supplier_name(name: str, card: dict) -> bool:
    """Accept only the company-name link belonging to one visible supplier result card."""
    name = _supplier_name_from_link_text(name)
    if not name or not card.get("supplier_card") or card.get("sponsored") or card.get("product_link"):
        return False
    if name.casefold() in {"home", "products", "product", "company profile", "supplier profile", "website", "details", "more", "view more", "showroom", "about us", "supplier list"}:
        return False
    first = re.sub(r"\s+", " ", card.get("first_line", "")).strip().casefold()
    n = name.casefold()
    return bool(card.get("name_heading") or first == n or first.startswith(n + " "))


_SUPPLIER_CARD_INFO = r"""a => {
  const visible = e => !!e && !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  if (!visible(a)) return null;
  let card = a.parentElement;
  while (card && card !== document.body) {
    const text = card.innerText || '';
    const bt = (text.match(/business\s*type\s*[:：]/ig) || []).length;
    const mp = (text.match(/main\s*products?\s*[:：]/ig) || []).length;
    const location = (text.match(/city\s*\/\s*province\s*[:：]/ig) || []).length;
    const contact = /\b(?:contact\s+now|chat\s+with\s+supplier)\b/i.test(text);
    // Some genuine supplier cards omit Business Type, but retain their product,
    // location and supplier-contact controls. Inspect text only; never click them.
    if (mp && (bt || (location && contact))) {
      // A wrapper containing multiple supplier cards is not itself a supplier card.
      if (mp !== 1 || bt > 1 || location > 1 || text.length > 12000) return null;
      const lines = text.split(/\n/).map(x => x.trim()).filter(Boolean);
      const attrs = [card.className, card.id, card.getAttribute('aria-label')].join(' ');
      let node = a, product = false, nameHeading = false;
      while (node && node !== card) {
        const hint = [node.className, node.id, node.getAttribute('data-testid')].join(' ').toLowerCase();
        if (/(product[-_ ]?(item|list|name|image|card)|goods[-_ ]?(item|list|name)|sku[-_ ]|gallery)/i.test(hint)) product = true;
        if (/(company|supplier)[-_ ]?(name|title)/i.test(hint)) nameHeading = true;
        node = node.parentElement;
      }
      return {supplier_card:true, first_line:lines[0] || '', name_heading:nameHeading, product_link:product,
              sponsored:/\b(sponsored|advertisement|promoted)\b/i.test(text + ' ' + attrs)};
    }
    card = card.parentElement;
  }
  return null;
}"""


async def _supplier_result_rows(page) -> list[dict]:
    """Read qualifying cards in one snapshot; fall back to individual DOM reads."""
    try:
        snapshot = await _supplier_results_snapshot(page)
        return [{"name": name, "profile_url": profile, "profile_link_index": index}
                for index, profile, name in snapshot]
    except Exception:
        return await _supplier_result_rows_legacy(page)


async def _supplier_result_rows_legacy(page) -> list[dict]:
    """Extract supplier-name links individually if an atomic DOM snapshot fails."""
    anchors = page.locator("a[href]")
    rows, seen = [], set()
    for i in range(await anchors.count()):
        anchor = anchors.nth(i)
        try:
            if not await anchor.is_visible(): continue
            href = urljoin(page.url, await anchor.get_attribute("href") or "")
            if not _safe_public_url(href) or not _profile_url(href): continue
            # Supplier listing names point to profiles, not their product/contact tabs.
            parsed = urlparse(href)
            if parsed.path.lower().rstrip('/').endswith('contact-info.html'): continue
            name = _supplier_name_from_link_text((await anchor.inner_text(timeout=500)).strip(), await anchor.get_attribute("aria-label") or "")
            card = await anchor.evaluate(_SUPPLIER_CARD_INFO)
            if not card or not _listing_supplier_name(name, card): continue
            profile_url = parsed._replace(query="", fragment="").geturl().rstrip("/")
            key = _profile_key(profile_url)
            if key not in seen:
                seen.add(key)
                rows.append({"name": name, "profile_url": profile_url, "profile_link_index": i})
        except Exception:
            continue
    return rows


async def _find_supplier_profile_link(page, supplier: dict):
    """Re-identify the supplier's name/profile link. Never substitute Contact Now."""
    wanted = _profile_key(supplier["profile_url"])
    row = next((r for r in await _supplier_result_rows(page) if _profile_key(r["profile_url"]) == wanted), None)
    if row is None: return None
    return page.locator("a[href]").nth(row["profile_link_index"])


_PAGINATION_INFO = r"""e => {
  let node = e, disabled = false, pagination = false;
  while (node && node !== document.body) {
    const hint = [node.className, node.id, node.getAttribute('aria-label'), node.getAttribute('role')].join(' ');
    const tokens = hint.split(/\s+/);
    if (/pagination|paginator|pager/i.test(hint) || tokens.some(t => /^(?:(?:m|ui|c|search)[-_])?pages?$/i.test(t) || /^pages?[-_](?:list|nav|wrap|bar|numbers?|control|container)$/i.test(t))) pagination = true;
    if (node.disabled || node.getAttribute('aria-disabled') === 'true' || /(?:^|\s)(disabled|is-disabled)(?:\s|$)/i.test(String(node.className || ''))) disabled = true;
    node = node.parentElement;
  }
  return {pagination, disabled};
}"""


_SUPPLIER_SEARCH_KEYWORDS = {"word", "keyword", "searchword", "searchkey"}
_PRETTY_SUPPLIER_SEARCH = re.compile(r"^/company-search/([^/]+)/C1/([1-9][0-9]*)\.html/?$", re.IGNORECASE)


def _search_word_from_query(query: str) -> str | None:
    values = [value for key, entries in parse_qs(query, keep_blank_values=True).items()
              if key.casefold() in _SUPPLIER_SEARCH_KEYWORDS for value in entries]
    normalized = {re.sub(r"\s+", " ", value).strip().casefold() for value in values}
    if len(normalized) != 1 or not next(iter(normalized)): return None
    return next(iter(normalized))


def _pretty_supplier_word(path: str) -> str | None:
    match = _PRETTY_SUPPLIER_SEARCH.fullmatch(path)
    if not match: return None
    try: keyword = unquote(match.group(1), errors="strict")
    except (UnicodeDecodeError, ValueError): return None
    # An encoded separator or control character cannot be part of a single search segment.
    if not keyword or any(char in keyword for char in "/\\") or any(ord(char) < 32 for char in keyword): return None
    return re.sub(r"\s+", " ", keyword).strip().casefold()


def _same_supplier_results_route(target: str, first_url: str) -> bool:
    """Accept only the original MIC supplier search and its known paginated URL format."""
    if not _safe_public_url(target) or not _safe_public_url(first_url): return False
    try:
        a, b = urlparse(target), urlparse(first_url)
        if not _is_mic(target) or not _is_mic(first_url): return False
        def origin(p): return (p.scheme.lower(), (p.hostname or "").lower(), p.port or (443 if p.scheme.lower() == "https" else 80))
        if origin(a) != origin(b): return False
        source_legacy = b.path.rstrip("/").casefold() == "/companysearch.do"
        target_legacy = a.path.rstrip("/").casefold() == "/companysearch.do"
        source_pretty, target_pretty = _pretty_supplier_word(b.path), _pretty_supplier_word(a.path)
        if source_legacy:
            expected = _search_word_from_query(b.query)
            # Never infer the keyword from a malformed or ambiguous original search.
            if expected is None: return a.path == b.path and a.query == b.query
            if target_legacy: return _search_word_from_query(a.query) == expected
            if target_pretty is None: return False
            # MIC encodes spaces in this path as %2B. Preserve literal plus signs
            # in the original query rather than treating them as interchangeable.
            matching = target_pretty == expected or ("+" not in expected and target_pretty.replace("+", " ") == expected)
            query_word = _search_word_from_query(a.query)
            has_query_word = any(k.casefold() in _SUPPLIER_SEARCH_KEYWORDS for k in parse_qs(a.query, keep_blank_values=True))
            return matching and (not has_query_word or query_word == expected)
        if source_pretty is None or target_pretty is None or target_pretty != source_pretty: return False
        # A conflicting or ambiguous explicit query must not override the path.
        has_query_word = any(k.casefold() in _SUPPLIER_SEARCH_KEYWORDS for k in parse_qs(a.query, keep_blank_values=True))
        if has_query_word:
            query_word = _search_word_from_query(a.query)
            return bool(query_word and query_word in {source_pretty, source_pretty.replace("+", " ")})
        return True
    except (ValueError, TypeError): return False


async def _next_supplier_control(page, first_url: str):
    candidates = page.locator("a,button,[role='button']")
    rejected_path = None
    for i in range(await candidates.count()):
        item = candidates.nth(i)
        try:
            if not await item.is_visible(): continue
            text = re.sub(r"\s+", " ", (await item.inner_text(timeout=500) or '').strip())
            aria = (await item.get_attribute('aria-label') or '').strip()
            rel = (await item.get_attribute('rel') or '').strip().lower()
            if not (re.fullmatch(r"next(?:\s+page)?\s*[→›»>]*", text, re.I) or re.fullmatch(r"next(?:\s+page)?", aria, re.I) or rel == 'next'):
                continue
            info = await item.evaluate(_PAGINATION_INFO)
            if not info.get('pagination') and rel != 'next': continue
            if info.get('disabled') or not await item.is_enabled(): continue
            href = await item.get_attribute('href') or ''
            if href and not _same_supplier_results_route(urljoin(page.url, href), first_url):
                rejected_path = urlparse(urljoin(page.url, href)).path[:240] or "(no path)"
                continue
            return item
        except Exception:
            continue
    if rejected_path is not None:
        raise RuntimeError(f"Supplier pagination points outside the original supplier search (destination path: {rejected_path}); stopped safely")
    return None


_SUPPLIER_STABLE_SECONDS = 1.0
_SUPPLIER_STABLE_POLL = 0.25
_SUPPLIER_STABLE_TIMEOUT = 7.0


async def _supplier_results_snapshot(page) -> tuple:
    """Take a fast read-only snapshot of all identifiable supplier cards."""
    script = """anchors => {
          const inspect = (""" + _SUPPLIER_CARD_INFO + """);
          return anchors.map((a, index) => {
            const rect=a.getBoundingClientRect(), style=getComputedStyle(a);
            if (!rect.width || !rect.height || style.visibility === 'hidden' || style.visibility === 'collapse') return null;
            const card=inspect(a);
            return card ? {index, href:a.getAttribute('href') || '', text:(a.innerText || '').trim(), aria:a.getAttribute('aria-label') || '', card} : null;
          }).filter(Boolean);
        }"""
    raw = await page.locator('a[href]').evaluate_all(script)
    result, seen = [], set()
    for item in raw:
        href = urljoin(page.url, item.get('href') or '')
        if not _safe_public_url(href) or not _profile_url(href): continue
        parsed = urlparse(href)
        if parsed.path.lower().rstrip('/').endswith('contact-info.html'): continue
        name = _supplier_name_from_link_text(item.get('text') or '', item.get('aria') or '')
        if not _listing_supplier_name(name, item.get('card') or {}): continue
        profile = parsed._replace(query='', fragment='').geturl().rstrip('/')
        key = _profile_key(profile)
        if key in seen: continue
        seen.add(key)
        result.append((item['index'], profile, name))
    return tuple(result)


@timing.timed("Supplier results stability check")
async def _wait_for_stable_supplier_results(page, campaign_id: str, first_url: str):
    """Wait for the entire identifiable card set to remain unchanged, then recheck it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SUPPLIER_STABLE_TIMEOUT
    previous = None
    stable_since = None
    saw_candidates = False
    saw_errors = False
    while True:
        if not await _discovery_can_continue(campaign_id): return None
        if not _same_supplier_results_route(page.url, first_url):
            raise RuntimeError("Supplier discovery left the original search; stopped safely")
        if await _challenge(page): raise RuntimeError("Human verification appeared during supplier discovery; stopped without bypassing it")
        try:
            snapshot = await _supplier_results_snapshot(page)
        except Exception:
            saw_errors = True
            snapshot = None  # Document replacement while navigating: retry.
        now = loop.time()
        if snapshot:
            saw_candidates = True
            if snapshot != previous:
                previous, stable_since = snapshot, now
            elif stable_since is not None and now - stable_since >= _SUPPLIER_STABLE_SECONDS:
                rows = await _supplier_result_rows(page)
                # Never commit a mix of cards from a changing document.
                check = await _supplier_results_snapshot(page)
                extracted = tuple((r.get('profile_link_index'), r['profile_url'], r.get('name','')) for r in rows)
                if check == snapshot and extracted == snapshot:
                    if not await _discovery_can_continue(campaign_id): return None
                    if not _same_supplier_results_route(page.url, first_url) or await _challenge(page):
                        raise RuntimeError("Supplier results changed or verification appeared; stopped safely")
                    return rows
                previous, stable_since = None, None
        else:
            previous, stable_since = None, None
        if now >= deadline:
            if saw_candidates or saw_errors:
                raise RuntimeError("Supplier results did not stabilize; stopped rather than process an incomplete list")
            # Preserve the existing no-results behavior after the bounded wait.
            return []
        await asyncio.sleep(min(_SUPPLIER_STABLE_POLL, max(0, deadline - now)))


def _listing_signature(rows: list[dict]) -> tuple:
    return tuple(sorted(_profile_key(row['profile_url']) for row in rows))


@timing.timed("Supplier list next page", result_hint="advance")
async def _advance_supplier_page(page, first_url: str) -> bool:
    """Click a verified Next control once and require the displayed supplier cards to change."""
    before = _listing_signature(await _supplier_result_rows(page))
    before_url = page.url
    next_button = await _next_supplier_control(page, first_url)
    if next_button is None: return False
    await next_button.click(timeout=10000)
    try: await page.wait_for_load_state("domcontentloaded", timeout=12000)
    except PlaywrightTimeout: pass
    deadline = asyncio.get_running_loop().time() + 20
    while asyncio.get_running_loop().time() < deadline:
        await page.wait_for_timeout(400)
        if not _same_supplier_results_route(page.url, first_url):
            raise RuntimeError("Supplier pagination left the original search; stopped safely")
        if await _challenge(page): raise RuntimeError("Human verification appeared during supplier pagination; stopped without bypassing it")
        try: after = _listing_signature(await _supplier_result_rows(page))
        except Exception: continue  # Navigation may temporarily replace the document.
        if (after and after != before) or (page.url != before_url and not after): return True
    raise RuntimeError("Supplier pagination did not produce a different identifiable result page; stopped to avoid a loop")


async def _discovery_can_continue(campaign_id: str) -> bool:
    campaign = db.campaign(campaign_id)
    if campaign and campaign['state'] == 'PAUSED':
        with timing.checkpoint_pause():
            while campaign and campaign['state'] == 'PAUSED':
                await asyncio.sleep(1)
                campaign = db.campaign(campaign_id)
    return bool(campaign and campaign['state'] != 'STOPPED')


@timing.timed("Supplier list discovery", campaign_arg=1)
async def _collect_supplier_pages(page, campaign_id: str, first_url: str) -> dict | None:
    """Collect unique profiles up to the optional campaign-wide discovery limit."""
    campaign = db.campaign(campaign_id)
    limit = campaign.get('discovery_limit')
    product = campaign['product']
    # The dashboard count is the number of stored supplier records, including legacy rows.
    suppliers = db.suppliers(campaign_id)
    total = len(suppliers)
    existing = {_profile_key(s['profile_url']): s for s in suppliers}
    page_for_profile, seen_pages = {}, set()
    index = 0
    while True:
        if not await _discovery_can_continue(campaign_id): return None
        if not _same_supplier_results_route(page.url, first_url):
            raise RuntimeError("Supplier discovery left the original search; stopped safely")
        if await _challenge(page): raise RuntimeError("Human verification appeared during supplier discovery; stopped without bypassing it")
        rows = await _wait_for_stable_supplier_results(page, campaign_id, first_url)
        if rows is None: return None
        signature = _listing_signature(rows)
        if signature in seen_pages:
            raise RuntimeError("Repeated supplier page or unrecognizable results detected; stopped pagination to avoid a loop")
        seen_pages.add(signature)
        inserted = 0
        for row in rows:
            key = _profile_key(row['profile_url'])
            if key in page_for_profile: continue
            if key not in existing:
                if limit is not None and total >= limit:
                    continue
                with db.connect() as conn:
                    cur = conn.execute("INSERT OR IGNORE INTO suppliers(campaign_id,name,profile_url,status,stage,created_at,updated_at,listing_page,listing_product) VALUES(?,?,?,?,?,?,?,?,?)",
                        (campaign_id, row['name'], row['profile_url'], 'DISCOVERED', 'Supplier name/profile link discovered', db.now(), db.now(), index, product))
                    if cur.rowcount:
                        inserted += 1
                        total += 1
                if not cur.rowcount:
                    # A concurrent/legacy duplicate was not added; do not count or use it.
                    continue
                existing[key] = dict(row, id=cur.lastrowid)
            else:
                # Save only a page hint, not permission to process: the live card is
                # checked again immediately before any supplier interaction.
                with db.connect() as conn:
                    conn.execute("UPDATE suppliers SET listing_page=?,listing_product=? WHERE id=?", (index, product, existing[key]['id']))
            page_for_profile[key] = index
        db.log(campaign_id, f"Supplier results page {index+1}: {len(rows)} verified supplier listing(s), {inserted} new; ads and unrelated links ignored.", "DISCOVERY")
        if limit is not None and total >= limit:
            db.log(campaign_id, f"Discovery limit reached ({total} saved / {limit} limit); no additional suppliers added. Existing records are retained.", "DISCOVERY")
            break
        if not await _discovery_can_continue(campaign_id): return None
        if not await _advance_supplier_page(page, first_url):
            db.log(campaign_id, "No supported enabled Next control was found; supplier-page discovery ended. If more pages are visible, the site layout may need updating.", "DISCOVERY")
            break
        index += 1
    if not page_for_profile:
        db.log(campaign_id, "No verifiable saved supplier listing cards were found on visited pages.", "DISCOVERY", "WARNING")
    return page_for_profile


def _add_saved_listing_hints(page_for_profile: dict, suppliers: list[dict], product: str) -> None:
    """Restore navigation hints, never proof of a live listing or permission to send."""
    for supplier in suppliers:
        if (supplier.get('listing_product') == product and supplier.get('listing_page') is not None
                and supplier['status'] != 'SEARCH_CHANGED'):
            page_for_profile.setdefault(_profile_key(supplier['profile_url']), supplier['listing_page'])


@timing.timed("Return to supplier list page")
async def _navigate_to_supplier_page(page, first_url: str, index: int):
    """Restore the search and replay pagination for suppliers discovered on later pages."""
    await _safe_goto(page, first_url)
    if await _challenge(page): raise RuntimeError("Human verification appeared while returning to supplier results")
    for _ in range(index):
        if not await _advance_supplier_page(page, first_url):
            raise RuntimeError("The original supplier results page can no longer be reached")


@timing.timed("Find supplier in Made-in-China list", supplier_arg=2, result_hint="found")
async def _reidentify_supplier(page, first_url: str, supplier: dict, page_index: int):
    """Try the saved page, then scan the current search if pagination has shifted."""
    if _same_supplier_results_route(page.url, first_url):
        link = await _find_supplier_profile_link(page, supplier)
        if link is not None: return link
    try:
        await _navigate_to_supplier_page(page, first_url, page_index)
        link = await _find_supplier_profile_link(page, supplier)
        if link is not None: return link
    except RuntimeError as exc:
        if "original supplier results page can no longer be reached" not in str(exc): raise
    await _safe_goto(page, first_url)
    seen = set()
    while True:
        if await _challenge(page): raise RuntimeError("Human verification appeared while re-identifying supplier")
        if not _same_supplier_results_route(page.url, first_url): raise RuntimeError("Supplier search route changed during re-identification")
        rows = await _supplier_result_rows(page)
        signature = _listing_signature(rows)
        if signature in seen: raise RuntimeError("Repeated results page while re-identifying supplier")
        seen.add(signature)
        link = await _find_supplier_profile_link(page, supplier)
        if link is not None: return link
        if not await _advance_supplier_page(page, first_url): return None


_RETRYABLE_SUPPLIER_STATUSES = {"SEARCH_CHANGED", "DISCOVERED", "PROFILE_OPENED", "CONTACT_PAGE_FOUND", "WEBSITE_FOUND", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "INQUIRY_FORM_FOUND", "FORM_FOUND_FIELD_MAPPING_INCOMPLETE", "FORM_FOUND_NEEDS_REVIEW", "FORM_FOUND_VALIDATION_FAILED", "FORM_FOUND_DESTINATION_UNVERIFIED", "FORM_INACCESSIBLE", "FAILED"}
_PROTECTED_SUPPLIER_STATUSES = {"WEBSITE_REVIEW_REQUIRED", "PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "HUMAN_VERIFICATION_REQUIRED", "SUBMISSION_UNCONFIRMED", "SUBMITTED", "SKIPPED"}



def _retry_grant_token(supplier: dict, *, allow_review: bool = False) -> str | None:
    """One explicit selection grants at most one new attempt per supplier.

    Manual review may use its unconsumed grant after the selected worker ends;
    background/automatic work additionally requires the active durable scope.
    """
    if not supplier.get('retry_unobserved'): return None
    with db.connect() as conn:
        grant = conn.execute("""SELECT g.token, c.state, c.retry_selection FROM selected_retry_grants g
            JOIN campaigns c ON c.id=g.campaign_id JOIN suppliers s ON s.id=g.supplier_id
            WHERE g.supplier_id=? AND g.campaign_id=? AND g.claimed=1
            AND COALESCE(s.submission_timestamp,'')=g.baseline_timestamp AND COALESCE(s.submission_confirmation,'')=g.baseline_confirmation
            AND NOT EXISTS (SELECT 1 FROM send_attempts a WHERE a.supplier_id=g.supplier_id AND a.id>g.baseline_attempt_id)""",
            (supplier['id'], supplier['campaign_id'])).fetchone()
    if not grant: return None
    if allow_review: return grant['token']
    if grant['state'] not in ('RUNNING', 'PAUSED'): return None
    try: selected = json.loads(grant['retry_selection'] or 'null')
    except (ValueError, TypeError): return None
    return grant['token'] if isinstance(selected, list) and supplier['id'] in selected else None


def _retry_override_active(supplier: dict) -> bool:
    return bool(_retry_grant_token(supplier))


def select_retry_work(suppliers: list[dict], attempts: dict, ids: list[int]) -> tuple[list[dict], dict[int, str]]:
    by_id = {s["id"]: s for s in suppliers}
    chosen, rejected, seen = [], {}, set()
    for sid in ids:
        if sid not in by_id:
            rejected[sid] = "Supplier is not part of this campaign."
        elif sid in seen:
            rejected[sid] = "Supplier was selected more than once."
        else:
            chosen.append(by_id[sid]); seen.add(sid)
    return chosen, rejected

def _choose_supplier_work(existing: list[dict], page_for_profile: dict) -> tuple[list[dict], int]:
    """Select only reverified unique suppliers, never retrying any protected identity."""
    protected = {_profile_key(s["profile_url"]) for s in existing if s.get("submission_timestamp") or s["status"] in _PROTECTED_SUPPLIER_STATUSES}
    selected, selected_keys = [], set()
    for s in existing:
        key = _profile_key(s["profile_url"])
        if key not in page_for_profile or key in protected or key in selected_keys: continue
        if s["status"] not in _RETRYABLE_SUPPLIER_STATUSES or s.get("attempts", 0) >= 2: continue
        if not _safe_public_url(s["profile_url"]) or not _profile_url(s["profile_url"]): continue
        selected.append(s)
        selected_keys.add(key)
    selected.sort(key=lambda s: page_for_profile[_profile_key(s["profile_url"])])
    finished = {_profile_key(s["profile_url"]) for s in existing
                if s["status"] not in ("DISCOVERED", "PROFILE_OPENED", "SEARCH_CHANGED")
                and _profile_key(s["profile_url"]) not in selected_keys
                and (_profile_key(s["profile_url"]) in page_for_profile or s.get("submission_timestamp"))}
    return selected, len(finished)


@timing.timed("Click to destination including popup resolution")
async def _click_and_resolve_page(page, context, locator):
    """Click once, prioritizing popups; finish early only for an exact same-tab link.

    Ambiguous controls, redirects, and script-bearing destination documents keep
    the original bounded popup wait. Only an exact same-tab link whose loaded
    destination has no scripts, embedded frames, inline handlers, or refresh can finish early. A short grace period gives
    an accompanying popup precedence.
    """
    previous_url = page.url
    previous_pages = set(context.pages)
    expected_url = ''
    try:
        href = await locator.get_attribute('href', timeout=1000) or ''
        target = (await locator.get_attribute('target', timeout=1000) or '').strip().casefold()
        resolved = urljoin(previous_url, href)
        # Only a real, different HTTP(S) href with a self target is unambiguous.
        # Script controls, same-page fragments, and unknown targets stay on the
        # slower popup-resolution path.
        if (href and target in ('', '_self') and _safe_public_url(resolved)
                and urlparse(resolved)._replace(fragment='').geturl() != urlparse(previous_url)._replace(fragment='').geturl()):
            expected_url = urlparse(resolved)._replace(fragment='').geturl()
    except Exception:
        pass
    loop = asyncio.get_running_loop()
    popup_future = loop.create_future()
    nav_future = loop.create_future()
    deadline = loop.time() + 3.5

    def on_popup(candidate):
        if not popup_future.done(): popup_future.set_result(candidate)

    def on_navigation(frame):
        try:
            if (expected_url and frame == page.main_frame and
                    urlparse(frame.url)._replace(fragment='').geturl() == expected_url and not nav_future.done()):
                nav_future.set_result(True)
        except Exception:
            pass

    page.on('popup', on_popup)
    page.on('framenavigated', on_navigation)
    popup_page = None
    try:
        try:
            with timing.measure("Navigation control click"):
                await locator.click(timeout=7000)
        except PlaywrightTimeout:
            # The click may already have happened; never click again here.
            pass
        with timing.measure("Popup and navigation resolution wait"):
            remaining = max(0, deadline - loop.time())
            if remaining and not popup_future.done() and not nav_future.done():
                await asyncio.wait((popup_future, nav_future), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if nav_future.done() and not popup_future.done():
                async def exact_script_free_document():
                    try:
                        remaining = deadline - loop.time()
                        if remaining <= 0: return False
                        await page.wait_for_load_state('domcontentloaded', timeout=max(1, int(remaining * 1000)))
                        if urlparse(page.url)._replace(fragment='').geturl() != expected_url: return False
                        remaining = deadline - loop.time()
                        if remaining <= 0: return False
                        return bool(await asyncio.wait_for(page.evaluate("""() => {
                            if (document.scripts.length || document.querySelector('iframe,frame,object,embed,meta[http-equiv="refresh" i]')) return false;
                            return ![document.documentElement, ...document.querySelectorAll('*')].filter(Boolean)
                                .some(el => [...el.attributes].some(attr => /^on/i.test(attr.name)));
                        }"""), timeout=remaining))
                    except Exception:
                        return False
                # A script-bearing destination could open a popup later; it retains
                # the full wait. Redirects, including client-side ones, also fall
                # back rather than treating an intermediate URL as the destination.
                fast = await exact_script_free_document()
                remaining = max(0, deadline - loop.time())
                if fast and remaining:
                    await asyncio.wait((popup_future,), timeout=min(0.25, remaining))
                    fast = not popup_future.done() and await exact_script_free_document()
                remaining = max(0, deadline - loop.time())
                if not fast and remaining and not popup_future.done():
                    await asyncio.wait((popup_future,), timeout=remaining)
            if popup_future.done(): popup_page = popup_future.result()
            if popup_page is None:
                new_pages = [candidate for candidate in context.pages if candidate not in previous_pages]
                if new_pages: popup_page = new_pages[-1]
    finally:
        page.remove_listener('popup', on_popup)
        page.remove_listener('framenavigated', on_navigation)
        for future in (popup_future, nav_future):
            if not future.done(): future.cancel()
    destination = popup_page or page
    if destination is page and page.url != previous_url:
        try: await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeout: pass
    elif popup_page:
        try: await popup_page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PlaywrightTimeout: pass
    return destination


@timing.timed("Open Made-in-China supplier profile", supplier_arg=3)
async def _open_supplier_profile(page, context, profile_link, supplier: dict, results_url: str):
    """Click the supplier-name link; if its script route misfires, follow that same saved profile href."""
    clicked_page = await _click_and_resolve_page(page, context, profile_link)
    if clicked_page.url != results_url and _is_mic(clicked_page.url) and _profile_url(clicked_page.url):
        return clicked_page
    profile_href = supplier.get("profile_url", "")
    if _profile_url(profile_href) and _safe_public_url(profile_href):
        fallback = await context.new_page()
        try:
            await _safe_goto(fallback, profile_href)
            if fallback.url != results_url and _is_mic(fallback.url) and _profile_url(fallback.url):
                return fallback
        except Exception:
            pass
        try:
            await fallback.close()
        except Exception:
            pass
    return clicked_page


def _is_exact_website_control(text: str, aria: str = "", title: str = "") -> bool:
    return any(re.sub(r"\s+", " ", value or "").strip().casefold() == "website" for value in (text, aria, title))


def _is_exact_contact_us_control(text: str, aria: str = "", title: str = "") -> bool:
    return any(re.sub(r"\s+", " ", value or "").strip().casefold() == "contact us" for value in (text, aria, title))


async def _supplier_contact_us_tab(page):
    """Find the exact visible Contact Us item, including JS-driven tabs without link semantics."""
    labels = page.get_by_text(re.compile(r"^\s*Contact\s+Us\s*$", re.I))
    matches = []
    for i in range(min(await labels.count(), 100)):
        label = labels.nth(i)
        try:
            if not await label.is_visible(): continue
            node = label
            controls = []
            nav_found = False
            footer_found = False
            invalid_target = False
            for _depth in range(6):
                text = (await node.inner_text(timeout=250)).strip()
                aria = (await node.get_attribute("aria-label") or "").strip()
                title = (await node.get_attribute("title") or "").strip()
                tag = (await node.evaluate("element => element.tagName.toLowerCase()")).casefold()
                role = (await node.get_attribute("role") or "").casefold()
                classes = (await node.get_attribute("class") or "").casefold()
                meta = f"{classes} {role}"
                if tag == "footer" or "footer" in meta:
                    footer_found = True
                    break
                if tag == "nav" or "navigation" in meta or "tab" in meta or "menu" in meta:
                    nav_found = True
                if _is_exact_contact_us_control(text, aria, title):
                    href_attr = await node.get_attribute("href") or ""
                    href = urljoin(page.url, href_attr) if href_attr and not href_attr.lower().startswith("javascript:") else ""
                    if href and (not _is_mic(href) or not _safe_public_url(href)):
                        invalid_target = True
                        break
                    onclick = await node.get_attribute("onclick") or ""
                    interactive = tag in ("a", "button") or role in ("tab", "button") or bool(href or onclick)
                    if interactive:
                        score = 1
                        if role == "tab": score += 10
                        if any(word in classes for word in ("tab", "nav", "menu")): score += 4
                        if href and _host(href) == _host(page.url): score += 2
                        if href and re.search(r"contact|company|supplier", (urlparse(href).path + " " + urlparse(href).query + " " + urlparse(href).fragment), re.I): score += 3
                        controls.append((score, node, href))
                parent = node.locator("xpath=..")
                if await parent.count() == 0: break
                node = parent
            if footer_found or invalid_target: continue
            if controls:
                best = max(controls, key=lambda item: item[0])
                matches.append((best[0] + (5 if nav_found else 0), best[1], best[2]))
            elif nav_found:
                # A text-only tab may use a delegated click handler on its navigation container.
                matches.append((5, label, ""))
        except Exception:
            continue
    if not matches:
        # Some storefronts expose a supplier-local contact-info link with a
        # different label. Require a visible link on the exact storefront host.
        links = page.locator("a[href]")
        for i in range(min(await links.count(), 500)):
            link = links.nth(i)
            try:
                href = urljoin(page.url, await link.get_attribute("href") or "")
                if (await link.is_visible() and await link.is_enabled() and _safe_public_url(href)
                        and _host(href) == _host(page.url) and urlparse(href).path.lower().rstrip('/') == '/contact-info.html'):
                    return link, href
            except Exception: continue
        return None, ""
    _score, control, href = max(matches, key=lambda item: item[0])
    return control, href


def _search_mode_from_hint(hint: str) -> str:
    hint = (hint or "").casefold()
    if "supplier" in hint: return "suppliers"
    if "product" in hint: return "products"
    return ""


async def _official_website_link(page):
    """Find the exact Website control in the Showroom row—not the adjacent MIC showroom URL."""
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    showroom_labels = page.get_by_text(re.compile(r"^\s*Showroom\s*:?\s*$", re.I))
    for label_index in range(min(await showroom_labels.count(), 20)):
        label = showroom_labels.nth(label_index)
        try:
            if not await label.is_visible(): continue
            row = label
            for _ in range(7):
                row = row.locator("xpath=..").first
                row_text = re.sub(r"\s+", " ", (await row.inner_text(timeout=350)).strip()).lower()
                # Ensure we are in the actual Showroom value row, not a page-wide footer/container.
                if "showroom" not in row_text or "website" not in row_text:
                    continue
                controls = row.locator("a,button,[role=button]")
                for i in range(min(await controls.count(), 30)):
                    control = controls.nth(i)
                    if not await control.is_visible(): continue
                    control_text = re.sub(r"\s+", " ", (await control.inner_text(timeout=250)).strip()).casefold()
                    aria = (await control.get_attribute("aria-label") or "").strip().casefold()
                    title = (await control.get_attribute("title") or "").strip().casefold()
                    if not _is_exact_website_control(control_text, aria, title): continue
                    raw_href = await control.get_attribute("href") or ""
                    # Select by the exact visible Website control, never by the adjacent URL text.
                    if raw_href:
                        href = urljoin(page.url, raw_href)
                        # Permit a MIC click-through URL on this exact Website control; the
                        # navigation result is checked after clicking. Never select the adjacent
                        # Showroom URL because its visible label is not exactly "Website".
                        scheme = urlparse(href).scheme.lower()
                        if scheme in ("http", "https") and not _safe_public_url(href): continue
                        if scheme not in ("http", "https", "javascript"): continue
                        host = _host(href)
                        if any(x in host for x in ("facebook.com", "linkedin.com", "youtube.com", "instagram.com", "twitter.com", "alibaba.com", "globalsources.com")): continue
                    else:
                        href = ""
                    return control, href
        except Exception: continue
    return None, ""


def _is_external_supplier_website(url: str, mic_contact_url: str) -> bool:
    return _safe_public_url(url) and not _is_mic(url) and _host(url) != _host(mic_contact_url)


@timing.timed("Resolve external destination and readiness", result_hint="resolved")
async def _wait_for_external_destination(page, source_url: str, timeout: int = 12000) -> bool:
    try:
        with timing.measure("Wait for external website URL"):
            await page.wait_for_url(lambda current: _is_external_supplier_website(current, source_url), wait_until="domcontentloaded", timeout=timeout)
    except Exception:
        # Failed/blocked DNS or navigation still permits the exact labeled href
        # to be retried below; do not silently reinterpret it as a verified site.
        pass
    if _is_external_supplier_website(page.url, source_url):
        with timing.measure("External website network idle wait") as readiness:
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
                readiness.status("NETWORK_IDLE")
            except PlaywrightTimeout:
                readiness.status("NETWORK_IDLE_TIMEOUT")
        return _is_external_supplier_website(page.url, source_url)
    return False


@timing.timed("Open supplier website")
async def _open_external_supplier_website(page, context, control, website_href: str):
    """Click the exact Showroom-row Website control, then resolve its final external destination."""
    source_url = page.url
    try:
        destination = await _click_and_resolve_page(page, context, control)
        if await _wait_for_external_destination(destination, source_url):
            return destination
    except Exception:
        # Navigation errors do not prove the website is absent. Retry only the
        # exact profile-linked href; the request guard remains in force.
        destination = page

    # Some Made-in-China Website controls use a redirect.do URL that needs the contact
    # page as Referer, session cookies, and time for its HTTP/JavaScript redirect chain.
    # Retry only the href on the exact labeled Website control; never use the adjacent URL.
    href = urljoin(source_url, website_href or "")
    if website_href and _safe_public_url(href) and href.split("#", 1)[0] != source_url.split("#", 1)[0]:
        fallback = await context.new_page()
        try:
            with timing.measure("Website fallback navigation to DOM content loaded"):
                await fallback.goto(href, wait_until="domcontentloaded", timeout=45000, referer=source_url)
            with timing.measure("Website fallback network idle wait") as readiness:
                try:
                    await fallback.wait_for_load_state("networkidle", timeout=7000)
                    readiness.status("NETWORK_IDLE")
                except PlaywrightTimeout:
                    readiness.status("NETWORK_IDLE_TIMEOUT")
            if await _wait_for_external_destination(fallback, source_url, timeout=8000):
                return fallback
        except Exception:
            pass
        try:
            await fallback.close()
        except Exception:
            pass
    return destination


def _same_supplier_site(url: str, expected_host: str) -> bool:
    """Accept the supplier host and its www/ordinary subdomains, not unrelated domains."""
    host = _host(url).removeprefix("www.")
    expected = (expected_host or "").lower().removeprefix("www.")
    return bool(host and expected and (host == expected or host.endswith("." + expected)))


def _contact_link_score(label: str) -> int:
    text = re.sub(r"\s+", " ", label or "").strip().casefold()
    if not text or any(word in text for word in ("customer support", "technical support", "careers", "recruitment", "job application", "complaint", "returns")):
        return 0
    scores = {
        "contact us": 12, "contact sales": 11, "sales contact": 11,
        "get in touch": 10, "reach us": 9, "contact": 7,
        "inquiry": 8, "enquiry": 8, "quotation": 7, "quote": 6,
    }
    return max((score for phrase, score in scores.items() if phrase in text), default=0)


async def _business_contact_link(page, expected_host: str):
    """Find supplier-site contact navigation across anchor, button, and menu-style controls."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=12000)
    except PlaywrightTimeout:
        pass

    async def scan():
        controls = page.locator("a[href],button,[role=button],[role=menuitem]")
        matches = []
        for i in range(min(await controls.count(), 1000)):
            el = controls.nth(i)
            try:
                if not await el.is_visible() or not await el.is_enabled(): continue
                label = " ".join(((await el.inner_text(timeout=250)).strip(), await el.get_attribute("aria-label") or "", await el.get_attribute("title") or "", await el.get_attribute("data-label") or ""))
                score = _contact_link_score(label)
                if not score: continue
                href_attr = await el.get_attribute("href") or ""
                if href_attr and href_attr.strip() not in ("#", "/#") and not href_attr.lower().startswith(("javascript:", "mailto:", "tel:")):
                    href = urljoin(page.url, href_attr)
                    if not _safe_public_url(href) or _is_mic(href) or not _same_supplier_site(href, expected_host): continue
                    score += 4
                else:
                    tag = (await el.evaluate("e=>e.tagName.toLowerCase()")).casefold()
                    role = await el.get_attribute("role") or ""
                    onclick = await el.get_attribute("onclick") or ""
                    if tag not in ("button", "a") and role not in ("button", "menuitem") and not onclick:
                        continue
                matches.append((score, el))
            except Exception:
                continue
        return max(matches, key=lambda item: item[0])[1] if matches else None

    result = await scan()
    if result: return result

    # Desktop menus often reveal Contact Us only on hover over About/Company.
    parents = page.locator("nav a,nav button,header a,header button,[role=navigation] a,[role=navigation] button")
    for i in range(min(await parents.count(), 100)):
        parent = parents.nth(i)
        try:
            label = (await parent.inner_text(timeout=200)).strip()
            if await parent.is_visible() and re.fullmatch(r"(?:about(?: us)?|company|who we are)\s*[+▼▾]?(?:\s*)", label, re.I):
                await parent.hover(timeout=2500)
                result = await scan()
                if result: return result
        except Exception: continue

    # Some company sites put Contact Us in a collapsed navigation menu. Expand only
    # clearly identified navigation/menu controls, then scan the newly visible items.
    menus = page.locator("button[aria-label*='menu' i],button[title*='menu' i],[role=button][aria-label*='menu' i],nav button[aria-expanded='false'],[role=navigation] button[aria-expanded='false']")
    for i in range(min(await menus.count(), 12)):
        menu = menus.nth(i)
        try:
            if not await menu.is_visible() or not await menu.is_enabled(): continue
            await menu.click(timeout=2500)
            result = await scan()
            if result: return result
        except Exception:
            continue
    return None


async def _visible_navigation_summary(page, limit: int = 25) -> str:
    """Collect a short diagnostic list of visible navigation controls without clicking them."""
    controls = page.locator("nav a,nav button,[role=navigation] a,[role=navigation] button,header a,header button")
    found = []
    for i in range(min(await controls.count(), 160)):
        control = controls.nth(i)
        try:
            if not await control.is_visible(): continue
            label = re.sub(r"\s+", " ", (await control.inner_text(timeout=150)).strip())
            label = label or (await control.get_attribute("aria-label") or await control.get_attribute("title") or "").strip()
            href = await control.get_attribute("href") or ""
            if not label and not href: continue
            item = f"{label[:70]}{(' → ' + href[:160]) if href else ''}"
            if item not in found: found.append(item)
            if len(found) >= limit: break
        except Exception:
            continue
    return "; ".join(found)


async def _challenge(page) -> bool:
    try:
        text = (await page.locator("body").inner_text(timeout=2000)).lower()
    except Exception:
        text = ""
    if any(token in text for token in ("verify you are human", "security verification", "enter the code", "captcha", "verification code", "verify code", "valid code", "one-time password", "otp verification", "sign in to continue", "log in to continue", "session expired")):
        return True
    # Some forms expose the challenge only via an input placeholder or name.
    # Read visible attributes only; never interact with or solve the control.
    try:
        controls = page.locator('input[placeholder*="code" i],input[aria-label*="code" i],input[name*="code" i],input[id*="code" i],input[name*="captcha" i],input[id*="captcha" i],input[placeholder*="captcha" i],input[aria-label*="captcha" i],input[title*="code" i],input[title*="captcha" i],input[placeholder*="otp" i],input[aria-label*="otp" i],input[title*="otp" i],input[name*="otp" i],input[id*="otp" i]')
        for index in range(min(await controls.count(), 100)):
            control = controls.nth(index)
            if not await control.is_visible(): continue
            attrs = {key.replace('-', '_'): await control.get_attribute(key) or '' for key in ('placeholder','aria-label','name','id','title')}
            if _is_verification_field(attrs): return True
    except Exception:
        pass
    return False


@timing.timed("Diagnostic screenshot", campaign_arg=2)
async def _save_screenshot(page, path: str, campaign_id: str, stage: str, supplier_id: int | None = None):
    """Screenshots are diagnostics; failure to capture one must not abort supplier navigation."""
    try:
        await page.screenshot(path=path, full_page=False, timeout=10000)
    except Exception as e:
        db.log(campaign_id, f"Diagnostic screenshot failed; continuing workflow: {e}", stage, "WARNING", supplier_id)



async def _record_website_challenge(page, campaign: dict, supplier_id: int, website: str,
                                    contact_url: str, *, on_contact_page: bool):
    """Save a verification stop first, then inspect already-visible evidence only.

    The detector reads the DOM and may scroll; it never fills, submits, solves a
    challenge, or follows a link. Failures leave the verification stop intact.
    """
    campaign_id = campaign["id"]
    update = {"status": "HUMAN_VERIFICATION_REQUIRED", "website_url": website,
              "contact_page_url": contact_url, "stage": "Verification required",
              "error": "Human verification challenge detected on " + ("contact page." if on_contact_page else "supplier website.")}
    if on_contact_page: update["inquiry_form_url"] = page.url
    db.update_supplier(supplier_id, **update)
    db.log(campaign_id, "Human verification required; no challenge or inquiry was submitted. Inspecting visible form evidence only.", "FORM", "WARNING", supplier_id)
    try:
        emails = await _emails_from_page(page, (campaign.get("reply_email", ""),))
        merged = _merge_supplier_emails(db.get_supplier(supplier_id).get("supplier_emails", []), emails)
        db.update_supplier(supplier_id, supplier_emails=merged)
    except Exception as exc:
        db.log(campaign_id, f"Could not capture public emails from verification page: {type(exc).__name__}", "FORM", "WARNING", supplier_id)
    try:
        detection = await InquiryFormDetector().detect(page, campaign)
        form_map = detection.get("fields") or {}
        candidate = (form_map.get("__form__") or {}).get("score") is not None
        if candidate: form_map["__form__"]["verification_required"] = True
        existing = db.get_supplier(supplier_id).get("form_map") or {}
        # Never destroy previously saved form evidence if this scan finds none.
        if candidate or not existing:
            update = {"form_map": form_map}
            if candidate and not on_contact_page: update["inquiry_form_url"] = page.url
            db.update_supplier(supplier_id, **update)
        diagnostic = json.dumps(detection.get("diagnostics", {}), ensure_ascii=False, separators=(",", ":"))
        db.log(campaign_id, f"Verification-page form inspection status={detection.get('status')}; {detection.get('summary', '')} Diagnostics: {diagnostic}", "FORM", "WARNING", supplier_id)
        if candidate:
            await _save_screenshot(page, f"data/{campaign_id}-supplier-{supplier_id}-inquiry-form.png", campaign_id, "FORM", supplier_id)
    except Exception as exc:
        db.log(campaign_id, f"Verification-page form inspection failed; verification status retained: {type(exc).__name__}: {str(exc)[:250]}", "FORM", "WARNING", supplier_id)

def _skip_duplicate_website(supplier: dict, campaign_id: str, website: str, contact_url: str) -> bool:
    sid = supplier['id']
    attempts = db.send_attempts(campaign_id)
    duplicate = next((other for other in db.suppliers(campaign_id) if other["id"] != sid and other["website_url"] and _host(other["website_url"]) == _host(website) and (other.get("submission_timestamp") or attempts.get(other["id"]) or other["status"] in ("INQUIRY_FORM_FOUND", "PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "MANUAL_ACTION_REQUIRED", "HUMAN_VERIFICATION_REQUIRED", "READY_FOR_SUBMISSION", "SUBMISSION_UNCONFIRMED", "SUBMITTED"))), None)
    if duplicate:
        db.update_supplier(sid, status="SKIPPED", website_url=website, contact_page_url=contact_url, error=f"Duplicate official website already recorded for supplier #{duplicate['id']}", stage="Duplicate supplier skipped")
        db.log(campaign_id, f"Duplicate website; skipping outreach because supplier record #{duplicate['id']} already has an inquiry", "DEDUPLICATION", "WARNING", sid)
        return True
    return False


@timing.timed("Supplier website and form workflow", campaign_arg=3, supplier_arg=2)
async def _process_supplier_website(context, website_page, supplier: dict, campaign_id: str, contact_url: str, *, preserve_existing: bool = False, response_statuses=None, blocked_navigations=None):
    """Inspect an already corroborated supplier site using the shared form workflow."""
    c = db.campaign(campaign_id)
    if not c: return
    sid = supplier['id']
    website = website_page.url
    if not _safe_public_url(website): raise RuntimeError("Website link did not resolve to a safe public HTTP(S) website")
    if await _challenge(website_page):
        await _record_website_challenge(website_page, c, sid, website, contact_url, on_contact_page=False)
        await prepare_discovered_supplier(sid)
        return
    if _skip_duplicate_website(supplier, campaign_id, website, contact_url): return
    homepage_emails = await _emails_from_page(website_page, (c.get("reply_email", ""),))
    supplier_emails = _merge_supplier_emails(db.get_supplier(sid).get("supplier_emails", []), homepage_emails)
    db.update_supplier(sid, status="WEBSITE_FOUND", website_url=website, contact_page_url=contact_url, supplier_emails=supplier_emails, stage="External supplier website opened")
    db.log(campaign_id, f"Opened supplier website: {website}; captured {len(homepage_emails)} additional public email address(es)", "WEBSITE", supplier_id=sid)
    homepage = website_page.url
    if _is_mic(homepage): raise RuntimeError("Supplier website redirected back to Made-in-China")
    await _save_screenshot(website_page, f"data/{campaign_id}-supplier-{sid}-official-home.png", campaign_id, "WEBSITE", sid)
    business_link = await _business_contact_link(website_page, _host(homepage))
    if business_link:
        link_label = " ".join(((await business_link.inner_text(timeout=300)).strip(), await business_link.get_attribute("aria-label") or "", await business_link.get_attribute("title") or "")).strip()
        db.log(campaign_id, f"Found supplier-site contact navigation control: {link_label or '(labeled control)'}", "OFFICIAL_CONTACT", supplier_id=sid)
        form_page = await _click_and_resolve_page(website_page, context, business_link)
        if blocked_navigations: raise RuntimeError("Supplier contact navigation attempted to leave the supplier site")
        if _is_mic(form_page.url) or not _same_supplier_site(form_page.url, _host(homepage)):
            raise RuntimeError(f"Supplier Contact Us navigation left the supplier's official website domain: {form_page.url}")
        contact_form_url = form_page.url
        db.update_supplier(sid, inquiry_form_url=contact_form_url)
        db.log(campaign_id, f"Clicked the official site's Contact Us / inquiry navigation: {contact_form_url}", "OFFICIAL_CONTACT", supplier_id=sid)
    else:
        nav_summary = await _visible_navigation_summary(website_page)
        error_detail = "No visible same-site Contact Us, contact, get-in-touch, inquiry, enquiry, or quote navigation control was identified"
        db.update_supplier(sid, status="FORM_NOT_FOUND", website_url=website, contact_page_url=contact_url, stage="Official Contact Us link not found", error=error_detail)
        db.log(campaign_id, f"No qualifying supplier-site contact navigation was found; no unrelated form was used. Visible nav controls: {nav_summary or '(none detected)'}", "OFFICIAL_CONTACT", "WARNING", sid)
        return
    return await _process_supplier_contact_page(form_page, supplier, campaign_id, website, contact_url, preserve_existing=preserve_existing, response_statuses=response_statuses)


@timing.timed("Contact page form workflow", campaign_arg=2, supplier_arg=1)
async def _process_supplier_contact_page(form_page, supplier: dict, campaign_id: str, website: str, contact_url: str, *, preserve_existing: bool = False, response_statuses=None):
    """Freshly inspect a known supplier contact page, then use normal send safeguards."""
    c = db.campaign(campaign_id)
    if not c: return None
    sid = supplier['id']
    contact_form_url = form_page.url
    if await _challenge(form_page):
        await _record_website_challenge(form_page, c, sid, website, contact_url, on_contact_page=True)
        await prepare_discovered_supplier(sid)
        return "HUMAN_VERIFICATION_REQUIRED"
    if response_statuses is not None and response_statuses.get(form_page.url, 200) >= 400:
        raise RuntimeError("Supplier contact page returned an HTTP error; no form was used")
    form_emails = await _emails_from_page(form_page, (c.get("reply_email", ""),))
    supplier_emails = _merge_supplier_emails(db.get_supplier(sid).get("supplier_emails", []), form_emails)
    db.update_supplier(sid, supplier_emails=supplier_emails)
    if form_emails:
        db.log(campaign_id, f"Captured {len(form_emails)} additional public email address(es) from the supplier Contact Us page", "CONTACT_EMAILS", supplier_id=sid)
    with timing.measure("Form detection") as detector_span:
        detection = await InquiryFormDetector().detect(form_page, c)
        detector_span.status(detection)
    form_map = detection["fields"]
    detection_status = detection["status"]
    if detection_status == "HUMAN_VERIFICATION_REQUIRED" or await _challenge(form_page):
        # A challenge can appear while the detector waits for a dynamic form.
        # Keep the mapping; preparation may fill safe fields but must never send.
        form_map.setdefault("__form__", {})["verification_required"] = True
        detection_status = "HUMAN_VERIFICATION_REQUIRED"
    diag = detection.get("diagnostics", {})
    diag_summary = json.dumps(diag, ensure_ascii=False, separators=(",", ":"))
    candidate = (form_map.get("__form__") or {}).get("score") is not None
    if preserve_existing and not candidate:
        previous = db.get_supplier(sid) or {}
        if previous.get("form_map"):
            form_map = previous["form_map"]
    if detection_status == "HUMAN_VERIFICATION_REQUIRED":
        form_map.setdefault("__form__", {})["verification_required"] = True
        detection["summary"] = "Human verification detected; no inquiry was sent. " + detection["summary"]
    stage_by_status = {
        "HUMAN_VERIFICATION_REQUIRED": "Verification required; form inspection complete",
        "INQUIRY_FORM_FOUND": "Official inquiry form found and validated for preparation",
        "FORM_FOUND_FIELD_MAPPING_INCOMPLETE": "Form found; required field mapping incomplete",
        "FORM_FOUND_NEEDS_REVIEW": "Form candidate found; confidence requires review",
        "FORM_FOUND_VALIDATION_FAILED": "Form candidate found; browser validation failed",
        "FORM_FOUND_DESTINATION_UNVERIFIED": "Form found; submission destination requires review",
        "FORM_INACCESSIBLE": "Potential embedded form is inaccessible",
        "FORM_NOT_FOUND": "No likely official inquiry form found",
    }
    db.update_supplier(sid, website_url=website, contact_page_url=contact_url, inquiry_form_url=contact_form_url,
                       form_map=form_map, status=detection_status, stage=stage_by_status.get(detection_status, detection_status),
                       error=detection["summary"][:600])
    level = "INFO" if candidate else "WARNING"
    db.log(campaign_id, f"Form detector status={detection_status}; {detection['summary']} Diagnostics: {diag_summary}",
           "FORM", level, sid)
    if candidate:
        await _save_screenshot(form_page, f"data/{campaign_id}-supplier-{sid}-inquiry-form.png", campaign_id, "FORM", sid)
    if candidate:
        await prepare_discovered_supplier(sid)
    return detection_status


@timing.timed("Supplier website search fallback", campaign_arg=1)
async def _run_website_search_fallback(context, campaign_id: str, supplier_ids: list[int], *, preserve_existing: bool = False):
    """Batch-search only suppliers whose profile website could not be opened."""
    if not supplier_ids: return
    for offset in range(0, len(supplier_ids), website_search.BATCH_SIZE):
        if not await _discovery_can_continue(campaign_id): return
        group = [db.get_supplier(sid) for sid in supplier_ids[offset:offset+website_search.BATCH_SIZE]]
        group = [s for s in group if s and s['status'] == 'WEBSITE_NOT_FOUND' and (not s.get('submission_timestamp') or _retry_override_active(s))]
        if not group: continue
        try:
            with timing.measure("Website search batch request"):
                results = await website_search.search_batch(group)
        except Exception as exc:
            db.log(campaign_id, str(exc), "WEBSITE_SEARCH", "WARNING")
            return
        db.log(campaign_id, f"Searched for {len(group)} supplier(s) in one Tavily query; matching websites still require corroboration.", "WEBSITE_SEARCH")
        for supplier in group:
            if not await _discovery_can_continue(campaign_id): return
            sid = supplier['id']
            with timing.measure("Supplier website fallback processing", campaign_id, sid) as supplier_span:
                candidates = website_search.candidates_for(supplier, results)
                candidates = [r for r in candidates if _safe_public_url(r['url']) and not _is_mic(r['url'])]
                candidate_urls = list(dict.fromkeys(r['url'] for r in candidates))[:5]
                verified = []
                for url in candidate_urls:
                    candidate_page = await context.new_page()
                    try:
                        await _safe_goto(candidate_page, url)
                        if _is_mic(candidate_page.url) or not _safe_public_url(candidate_page.url) or await _challenge(candidate_page): continue
                        # Never trust search snippets as proof of ownership.
                        text = await candidate_page.locator("body").inner_text(timeout=5000)
                        evidence = website_search.corroborate(supplier, text, candidate_page.url)
                        if evidence:
                            verified.append((candidate_page.url, evidence))
                    except Exception:
                        pass
                    finally:
                        try: await candidate_page.close()
                        except Exception: pass
                # Multiple conflicting candidates are reviewed rather than arbitrarily chosen.
                hosts = {_host(url) for url, _ in verified}
                if len(hosts) == 1:
                    url, evidence = verified[0]
                    website_page = await context.new_page()
                    try:
                        await _safe_goto(website_page, url)
                        if not _same_supplier_site(website_page.url, _host(url)):
                            raise RuntimeError("Corroborated candidate changed domain on reopening")
                        if await _challenge(website_page):
                            raise RuntimeError("Human verification appeared on candidate website")
                        refreshed_text = await website_page.locator("body").inner_text(timeout=5000)
                        evidence = website_search.corroborate(supplier, refreshed_text, website_page.url)
                        if not evidence:
                            raise RuntimeError("Search candidate could not be re-corroborated after reopening")
                        db.update_supplier(sid, website_source="Tavily search; corroborated site", website_evidence="; ".join(evidence))
                        db.log(campaign_id, f"Search-discovered website corroborated from public details: {website_page.url}; {'; '.join(evidence)}", "WEBSITE_SEARCH", supplier_id=sid)
                        await _process_supplier_website(context, website_page, supplier, campaign_id, supplier.get('contact_page_url') or '', preserve_existing=preserve_existing)
                    except Exception as exc:
                        db.update_supplier(sid, status="WEBSITE_REVIEW_REQUIRED", error=f"Search candidate could not be safely inspected ({type(exc).__name__})", stage="Search candidate needs review")
                    finally:
                        for p in list(context.pages):
                            if p is website_page:
                                try: await p.close()
                                except Exception: pass
                elif candidate_urls:
                    details = dict(supplier.get('contact_details') or {})
                    details['website_candidates'] = candidate_urls
                    db.update_supplier(sid, status="WEBSITE_REVIEW_REQUIRED", contact_details=details,
                                       website_source="Tavily search; unverified", website_evidence="Company-name search results only; ownership not established",
                                       error="Website candidates require manual verification; no automatic inquiry will be sent.", stage="Search candidates need review")
                    db.log(campaign_id, f"{len(candidate_urls)} search candidate(s) need manual verification; no website was selected.", "WEBSITE_SEARCH", "WARNING", sid)
                else:
                    db.log(campaign_id, "No clearly name-matched candidate website was found in the batch search.", "WEBSITE_SEARCH", "WARNING", sid)
                supplier_span.supplier_status()



def _saved_retry_site(supplier: dict) -> bool:
    """Legacy profile-linked sites may lack provenance; explicitly unverified sites cannot be trusted."""
    url = supplier.get("website_url") or ""
    source = (supplier.get("website_source") or "").strip().casefold()
    return bool(_safe_public_url(url) and not _is_mic(url) and
                (not source or source in ("made-in-china profile website link", "tavily search; corroborated site")))


def _navigation_failure_reason(exc: Exception, blocks: list[tuple[str, str]]) -> str:
    if blocks:
        reason, origin = blocks[-1]
        messages = {'different_site':'top-level navigation left the saved supplier site',
                    'unsafe_url':'navigation URL was not safe and public',
                    'dns_no_records':'DNS returned no addresses', 'dns_non_public_address':'DNS resolved to a non-public address',
                    'dns_timeout':'DNS lookup timed out', 'dns_resolution_failed':'DNS resolution failed'}
        return messages.get(reason, 'navigation was blocked by a safety guard') + (f' ({origin})' if origin else '')
    error = str(exc)
    match = re.search(r'net::(ERR_[A-Z_]+)', error)
    return ('browser navigation ' + match.group(1)) if match else ('browser navigation failed (' + type(exc).__name__ + ')')


@timing.timed("Saved-site retry", campaign_arg=1, supplier_arg=2)
async def _retry_saved_site(context, campaign_id: str, supplier: dict):
    """Retry on the saved site only, with guarded top-level navigation and a fresh form scan."""
    sid = supplier['id']
    website = supplier['website_url']
    host = _host(website)
    contact_url = supplier.get('contact_page_url') or ''  # MIC profile evidence, not form URL
    statuses = {}
    blocked = []
    async def route_guard(route):
        request = route.request
        try:
            top_navigation = request.is_navigation_request() and request.frame == request.frame.page.main_frame
        except Exception:
            # An early popup navigation may not have an accessible frame yet.
            top_navigation = request.is_navigation_request()
        if top_navigation and not _safe_public_url(request.url):
            blocked.append(('unsafe_url', _diagnostic_origin(request.url)))
            await route.abort('blockedbyclient')
            return
        if top_navigation and (_is_mic(request.url) or not _same_supplier_site(request.url, host)):
            blocked.append(('different_site', _diagnostic_origin(request.url)))
            await route.abort('blockedbyclient')
            return
        reason = await _guard_route(route)
        if top_navigation and isinstance(reason, str) and reason:
            blocked.append((reason, _diagnostic_origin(request.url)))
    def record_response(response):
        try:
            request = response.request
            if request.is_navigation_request() and request.frame == request.frame.page.main_frame:
                statuses[response.url] = response.status
        except Exception:
            pass
    await context.route('**/*', route_guard)
    context.on('response', record_response)
    page = None
    try:
        if _skip_duplicate_website(supplier, campaign_id, website, contact_url): return
        page = await context.new_page()
        saved = supplier.get('inquiry_form_url') or ''
        if saved and _safe_public_url(saved) and not _is_mic(saved) and _same_supplier_site(saved, host):
            response = None
            opened = False
            try:
                response = await _safe_goto(page, saved)
                opened = True
            except Exception as exc:
                if any(reason == 'different_site' for reason, _ in blocked) or (page.url and page.url != 'about:blank' and not _same_supplier_site(page.url, host)):
                    raise RuntimeError('Saved contact navigation left the supplier site; stopped safely') from exc
                detail = _navigation_failure_reason(exc, blocked)
                db.log(campaign_id, f'Saved contact page could not be opened ({detail}); checking the saved supplier website.', 'RETRY', 'WARNING', sid)
                blocked.clear()
            if opened:
                if blocked or not _safe_public_url(page.url) or not _same_supplier_site(page.url, host) or _is_mic(page.url):
                    raise RuntimeError('Saved contact navigation left the supplier site; stopped safely')
                if response is not None: statuses[page.url] = response.status
                # A challenge is a stop, even on an HTTP error response.
                if await _challenge(page):
                    await _process_supplier_contact_page(page, supplier, campaign_id, website, contact_url, preserve_existing=True, response_statuses=statuses)
                    return
                if statuses.get(page.url, 200) < 400:
                    outcome = await _process_supplier_contact_page(page, supplier, campaign_id, website, contact_url, preserve_existing=True, response_statuses=statuses)
                    if outcome != 'FORM_NOT_FOUND': return
                db.log(campaign_id, 'Saved contact page unavailable or no form found; checking the saved supplier website.', 'RETRY', 'WARNING', sid)
        elif saved:
            db.log(campaign_id, 'Saved contact URL is unsafe or outside the saved supplier site; checking only the saved website.', 'RETRY', 'WARNING', sid)
        try:
            response = await _safe_goto(page, website)
        except Exception as exc:
            raise RuntimeError('Saved supplier website navigation stopped: ' + _navigation_failure_reason(exc, blocked)) from exc
        if blocked or not _safe_public_url(page.url) or _is_mic(page.url) or not _same_supplier_site(page.url, host):
            raise RuntimeError('Saved website navigation left the supplier site; stopped safely')
        if response is not None and response.status >= 400 and not await _challenge(page):
            raise RuntimeError('Saved supplier website returned an HTTP error')
        await _process_supplier_website(context, page, supplier, campaign_id, contact_url, preserve_existing=True, response_statuses=statuses, blocked_navigations=blocked)
        if blocked: raise RuntimeError('Supplier contact navigation attempted to leave the supplier site')
    finally:
        context.remove_listener('response', record_response)
        await context.unroute('**/*', route_guard)
        for p in list(context.pages):
            try: await p.close()
            except Exception: pass


def _claim_selected_supplier(campaign_id: str, supplier: dict, stage: str) -> bool:
    """Atomically claim only an explicit, still-unused selected retry grant."""
    sid = supplier['id']
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        cur = conn.execute("""UPDATE suppliers SET status=?,stage=?,error='',attempts=attempts+1,updated_at=?,retry_unobserved=1
             WHERE id=? AND campaign_id=? AND status=? AND updated_at=? AND COALESCE(stage,'')=? AND attempts=?
               AND COALESCE(website_url,'')=? AND COALESCE(website_source,'')=? AND COALESCE(inquiry_form_url,'')=?
               AND EXISTS (SELECT 1 FROM campaigns c, json_each(c.retry_selection) j, selected_retry_grants g
                    WHERE c.id=suppliers.campaign_id AND c.state='RUNNING' AND j.value=suppliers.id
                    AND g.supplier_id=suppliers.id AND g.campaign_id=c.id
                    AND COALESCE(suppliers.submission_timestamp,'')=g.baseline_timestamp AND COALESCE(suppliers.submission_confirmation,'')=g.baseline_confirmation
                    AND NOT EXISTS (SELECT 1 FROM send_attempts a WHERE a.supplier_id=g.supplier_id AND a.id>g.baseline_attempt_id))""",
             ('WEBSITE_FOUND' if stage == 'Opening saved supplier site' else 'PROFILE_OPENED',stage,db.now(),
              sid,campaign_id,supplier['status'],supplier['updated_at'],supplier.get('stage') or '',supplier.get('attempts',0),
              supplier.get('website_url') or '',supplier.get('website_source') or '',supplier.get('inquiry_form_url') or ''))
        if cur.rowcount:
            conn.execute("UPDATE selected_retry_grants SET claimed=1 WHERE supplier_id=? AND campaign_id=?", (sid,campaign_id))
        return bool(cur.rowcount)


async def _run_saved_retries(context, campaign_id: str, ids: list[int]) -> list[int] | None:
    """Claim and process direct-site records, returning the remaining MIC-only IDs."""
    existing = db.suppliers(campaign_id)
    chosen, rejected = select_retry_work(existing, db.send_attempts(campaign_id), ids)
    for sid, reason in rejected.items():
        db.log(campaign_id, f'Selected retry skipped supplier #{sid}: {reason}', 'RETRY', 'WARNING', sid if any(s['id'] == sid for s in existing) else None)
    direct = [s for s in chosen if _saved_retry_site(s)]
    remaining = []
    for supplier in chosen:
        if _saved_retry_site(supplier): continue
        profile = supplier.get('profile_url') or ''
        if _safe_public_url(profile) and _profile_url(profile): remaining.append(supplier['id'])
        else: db.log(campaign_id, f"Selected retry skipped supplier #{supplier['id']}: no safely identifiable supplier profile or verified saved site.", 'RETRY', 'WARNING', supplier['id'])
    for original in direct:
        if not await _discovery_can_continue(campaign_id): return None
        sid = original['id']
        eligible, rejected = select_retry_work(db.suppliers(campaign_id), db.send_attempts(campaign_id), [sid])
        if (not eligible or not _saved_retry_site(eligible[0]) or
                any(eligible[0].get(key) != original.get(key) for key in ('website_url', 'website_source', 'inquiry_form_url'))):
            db.log(campaign_id, f'Selected retry skipped supplier #{sid}: {rejected.get(sid, "saved website changed")}', 'RETRY', 'WARNING', sid)
            continue
        supplier = eligible[0]
        claimed = _claim_selected_supplier(campaign_id, supplier, 'Opening saved supplier site')
        if not claimed:
            db.log(campaign_id, f'Selected retry skipped supplier #{sid}: record or campaign changed', 'RETRY', 'WARNING', sid)
            continue
        with timing.measure("Supplier saved-site retry total", campaign_id, sid) as supplier_span:
            try:
                db.log(campaign_id, 'Retrying from saved supplier site; Made-in-China will not be used for this supplier.', 'RETRY', supplier_id=sid)
                await _retry_saved_site(context, campaign_id, supplier)
            except Exception as exc:
                current = db.get_supplier(sid)
                if current and current['status'] not in ('HUMAN_VERIFICATION_REQUIRED','SKIPPED','SUBMITTED','SUBMISSION_UNCONFIRMED','MANUAL_ACTION_REQUIRED'):
                    db.update_supplier(sid, status='FAILED', stage='Saved-site retry failed', error=str(exc)[:600])
                db.log(campaign_id, f'Saved-site retry stopped: {exc}', 'RETRY', 'ERROR', sid)
            finally:
                supplier_span.supplier_status()
                db.update_supplier(sid, processed_at=db.now())
    return remaining


async def _finish_selected_retry(campaign_id: str):
    with db.connect() as conn:
        result = conn.execute("UPDATE campaigns SET state='COMPLETED',retry_selection=NULL,error='',updated_at=? WHERE id=? AND state NOT IN ('STOPPED','PAUSED')", (db.now(), campaign_id))
        if result.rowcount:
            conn.execute("""UPDATE suppliers SET retry_unobserved=0 WHERE campaign_id=? AND EXISTS
                (SELECT 1 FROM selected_retry_grants g JOIN send_attempts a ON a.supplier_id=g.supplier_id AND a.id>g.baseline_attempt_id
                 WHERE g.supplier_id=suppliers.id)""", (campaign_id,))
    if result.rowcount: db.log(campaign_id, 'Selected supplier retry finished.', 'COMPLETE')


@timing.timed("Made-in-China search to Supplier List", campaign_arg=2)
async def _search_supplier_list(page, search_term: str, campaign_id: str):
    if not _safe_public_url(page.url) or not _is_mic(page.url):
        raise RuntimeError("Made-in-China search redirected outside the marketplace; stopped safely")
    if await _challenge(page):
        raise RuntimeError("Human verification appeared on Made-in-China search; stopped without bypassing it")

    # Support both MIC landing states shown in the user's screenshots:
    # a Products search header, or a dedicated Suppliers search screen.
    search_fields = page.locator("input[placeholder*='keyword' i],textarea[placeholder*='keyword' i],input[aria-label*='search' i]")
    search = None
    search_mode = ""
    for i in range(min(await search_fields.count(), 30)):
        candidate = search_fields.nth(i)
        try:
            if not await candidate.is_visible(): continue
            hint = " ".join((await candidate.get_attribute("placeholder") or "", await candidate.get_attribute("aria-label") or "", await candidate.get_attribute("name") or ""))
            mode = _search_mode_from_hint(hint)
            if mode:
                search, search_mode = candidate, mode
                break
        except Exception: continue
    if search is None:
        raise RuntimeError("Could not determine whether Made-in-China opened Products search or Suppliers search; stopping safely")
    if search_mode == "suppliers":
        # The Suppliers tab is the intended mode for this landing variant.
        if not await _click_exact_visible_text(page, "Suppliers"):
            db.log(campaign_id, "Supplier-specific search field is active; no separate Suppliers tab control was available", "SEARCH", "WARNING")
        # A tab click can replace the search field, so reacquire it after selection.
        refreshed = page.locator("input[placeholder*='supplier' i],textarea[placeholder*='supplier' i],input[placeholder*='keyword' i]").first
        if await refreshed.count() and await refreshed.is_visible(): search = refreshed
    db.log(campaign_id, f"Detected Made-in-China {search_mode} landing search; searching for {search_term}", "SEARCH")
    if not _safe_public_url(page.url) or not _is_mic(page.url):
        raise RuntimeError("Made-in-China search redirected outside the marketplace; stopped safely")
    await search.fill(search_term)
    if await _challenge(page):
        raise RuntimeError("Human verification appeared before Made-in-China search; stopped without bypassing it")
    with timing.measure("Search results transition and network idle"):
        if not await _click_exact_visible_text(page, "Search"):
            await search.press("Enter")
        try: await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PlaywrightTimeout: pass
        try: await page.wait_for_load_state("networkidle", timeout=7000)
        except PlaywrightTimeout: pass
    # Product-search results contain Supplier List; the dedicated supplier search can already show it.
    if not _safe_public_url(page.url) or not _is_mic(page.url) or await _challenge(page):
        raise RuntimeError("Search redirected or verification appeared; stopped safely")
    with timing.measure("Open Supplier List"):
        if not await _click_exact_visible_text(page, "Supplier List"):
            raise RuntimeError("Search completed, but the Supplier List tab was not found; no product advertisements were processed")
        try: await page.wait_for_load_state("domcontentloaded", timeout=12000)
        except PlaywrightTimeout: pass
    first_results_url = page.url
    return first_results_url


@timing.timed("Campaign worker", campaign_arg=0)
async def run_campaign(campaign_id: str, selected_supplier_ids: list[int] | None = None):
    c = db.campaign(campaign_id)
    if not c: return
    try:
        async with async_playwright() as p:
            with timing.measure("Campaign browser startup"):
                browser = await p.chromium.launch(headless=not c.get("show_browser", False))
            context = await browser.new_context(viewport={"width": 1440, "height": 1000}, locale="en-US", service_workers="block")
            await context.route("**/*", _guard_route)
            await context.route_web_socket("**/*", _block_websocket)
            Path("data").mkdir(parents=True, exist_ok=True)
            if selected_supplier_ids is not None:
                selected_supplier_ids = await _run_saved_retries(context, campaign_id, selected_supplier_ids)
                if selected_supplier_ids is None:
                    await context.close(); await browser.close(); return
                if not selected_supplier_ids:
                    await context.close(); await browser.close()
                    await _finish_selected_retry(campaign_id)
                    return
            page = await context.new_page()
            search_term = (c.get("product") or "").strip()
            db.log(campaign_id, f"Opening Made-in-China search for: {search_term}", "SEARCH")
            try:
                await _safe_goto(page, MIC, wait_for_mic_search=True)
                await _save_screenshot(page, f"data/{campaign_id}-search.png", campaign_id, "SEARCH")
            except Exception as e:
                db.log(campaign_id, f"Made-in-China navigation failed: {e}", "SEARCH", "ERROR")
                db.set_campaign_state(campaign_id, "FAILED", str(e)); await browser.close(); return

            first_results_url = await _search_supplier_list(page, search_term, campaign_id)
            await _save_screenshot(page, f"data/{campaign_id}-supplier-results.png", campaign_id, "DISCOVERY")
            if selected_supplier_ids is None:
                page_for_profile = await _collect_supplier_pages(page, campaign_id, first_results_url)
                if page_for_profile is None:
                    await context.close(); await browser.close()
                    return
            else:
                # Do not discover or update any unselected supplier records.
                page_for_profile = {}
            existing = db.suppliers(campaign_id)
            # Saved page hints allow resumed capped campaigns to reach earlier discoveries.
            # Every candidate is re-identified on a live supplier card before interaction.
            if selected_supplier_ids is None:
                _add_saved_listing_hints(page_for_profile, existing, c['product'])
            else:
                chosen, rejected = select_retry_work(existing, db.send_attempts(campaign_id), selected_supplier_ids)
                for sid, reason in rejected.items(): db.log(campaign_id, f"Selected retry skipped supplier #{sid}: {reason}", "RETRY", "WARNING", sid if any(s['id']==sid for s in existing) else None)
                for supplier in chosen:
                    hint = supplier.get('listing_page') if supplier.get('listing_product') == c['product'] else None
                    page_for_profile[_profile_key(supplier['profile_url'])] = hint if isinstance(hint, int) and hint >= 0 else 0
            # Only process records with a current listing or a saved same-search page hint.
            # Previously stored records are preserved, but unmatched legacy rows are not acted on.
            verified_ids = {s["id"] for s in existing if _profile_key(s["profile_url"]) in page_for_profile}
            old_unverified = sum(1 for s in existing if s["id"] not in verified_ids)
            if old_unverified and selected_supplier_ids is None:
                db.log(campaign_id, f"{old_unverified} older record(s) have no current-search listing or saved page hint; preserved without processing.", "DISCOVERY", "WARNING")
            if selected_supplier_ids is None:
                to_process, finished_count = _choose_supplier_work(existing, page_for_profile)
            else:
                to_process, finished_count = chosen, 0
            listing_page = page
            pending_website_search = []
            for supplier in to_process:
                c = db.campaign(campaign_id)
                if c and c["state"] == "PAUSED":
                    with timing.checkpoint_pause():
                        while c and c["state"] == "PAUSED":
                            await asyncio.sleep(1); c = db.campaign(campaign_id)
                if not c or c["state"] == "STOPPED": break
                if selected_supplier_ids is None and finished_count >= c["target_count"]: break
                sid = supplier["id"]
                if selected_supplier_ids is not None:
                    current = db.suppliers(campaign_id)
                    eligible, rejected = select_retry_work(current, db.send_attempts(campaign_id), [sid])
                    if not eligible:
                        db.log(campaign_id, f"Selected retry skipped supplier #{sid}: {rejected.get(sid, 'record changed')}", "RETRY", "WARNING", sid)
                        continue
                    supplier = eligible[0]
                    if _saved_retry_site(supplier):
                        db.log(campaign_id, f"Selected retry skipped supplier #{sid}: saved website changed during routing; retry again safely.", "RETRY", "WARNING", sid)
                        continue
                results_url = listing_page.url
                claimed = False
                with timing.measure("Supplier processing including recovery", campaign_id, sid) as supplier_span:
                    try:
                        profile_link = await _reidentify_supplier(listing_page, first_results_url, supplier, page_for_profile[_profile_key(supplier["profile_url"])])
                        if profile_link is None:
                            raise RuntimeError("Supplier name/profile link could not be re-identified on its Supplier List page; no Contact Now control will be used")
                        if not await _discovery_can_continue(campaign_id): break
                        results_url = listing_page.url
                        reset_route = supplier["status"] in ("SEARCH_CHANGED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "FORM_FOUND_FIELD_MAPPING_INCOMPLETE", "FORM_FOUND_NEEDS_REVIEW", "FORM_FOUND_VALIDATION_FAILED", "FORM_FOUND_DESTINATION_UNVERIFIED", "FORM_INACCESSIBLE")
                        changes = {"status": "PROFILE_OPENED", "stage": "Clicking supplier name to open profile", "error": "", "attempts": supplier.get("attempts", 0) + 1}
                        if reset_route and selected_supplier_ids is None:
                            changes.update(contact_page_url="", website_url="", inquiry_form_url="", contact_details={}, contact_email="", supplier_emails=[], country="", website_source="", website_evidence="")
                        if selected_supplier_ids is not None:
                            eligible, rejected = select_retry_work(db.suppliers(campaign_id), db.send_attempts(campaign_id), [sid])
                            if not eligible:
                                db.log(campaign_id, f"Selected retry skipped supplier #{sid}: {rejected.get(sid, 'record changed')}", "RETRY", "WARNING", sid)
                                continue
                            claimed_row = _claim_selected_supplier(campaign_id, eligible[0], changes['stage'])
                            if not claimed_row:
                                db.log(campaign_id, f"Selected retry skipped supplier #{sid}: record changed during re-identification", "RETRY", "WARNING", sid)
                                continue
                        else:
                            db.update_supplier(sid, **changes)
                        claimed = True
                        db.log(campaign_id, f"Clicking supplier name/profile link for {supplier['name']}", "SUPPLIER_PROFILE", supplier_id=sid)
                        profile_page = await _open_supplier_profile(listing_page, context, profile_link, supplier, results_url)
                        if (profile_page.url == results_url or not _is_mic(profile_page.url) or not _profile_url(profile_page.url)
                                or _host(profile_page.url) != _host(supplier["profile_url"])):
                            raise RuntimeError(f"Supplier name link and its profile URL did not open a Made-in-China supplier profile; destination: {profile_page.url}")
                        if await _challenge(profile_page):
                            db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected; no attempt to bypass.", stage="Verification required")
                            db.log(campaign_id, "Human verification required on supplier profile", "SUPPLIER_PROFILE", "WARNING", sid); continue
                        profile_emails = await _emails_from_page(profile_page, (c.get("reply_email", ""),))
                        if profile_emails: db.update_supplier(sid, supplier_emails=_merge_supplier_emails(supplier.get("supplier_emails", []), profile_emails))
                        await _save_screenshot(profile_page, f"data/{campaign_id}-supplier-{sid}-mic-profile.png", campaign_id, "SUPPLIER_PROFILE", sid)
                        contact_tab, contact_tab_href = await _supplier_contact_us_tab(profile_page)
                        if contact_tab is None:
                            raise RuntimeError("Exact Contact Us tab was not found in the supplier profile navigation; Contact Now was not used")
                        db.log(campaign_id, f"Clicking Contact Us tab on {supplier['name']} supplier profile (href: {contact_tab_href or '(tab control)'})", "MIC_CONTACT_US", supplier_id=sid)
                        contact_page = await _click_and_resolve_page(profile_page, context, contact_tab)
                        if not _is_mic(contact_page.url) or _host(contact_page.url) != _host(profile_page.url):
                            raise RuntimeError(f"Supplier Contact Us tab left the expected supplier storefront: {contact_page.url}")
                        if await _challenge(contact_page):
                            db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected; no attempt to bypass.", stage="Verification required")
                            db.log(campaign_id, "Human verification required on supplier Contact Us page", "MIC_CONTACT_US", "WARNING", sid); continue
                        contact_url = contact_page.url
                        await _save_screenshot(contact_page, f"data/{campaign_id}-supplier-{sid}-mic-contact.png", campaign_id, "MIC_CONTACT_US", sid)
                        profile_text = ""
                        try: profile_text = await contact_page.locator("body").inner_text(timeout=2500)
                        except Exception: pass
                        public_email = _public_email(profile_text, (c.get("reply_email", ""),))
                        supplier_emails = _merge_supplier_emails(db.get_supplier(sid).get("supplier_emails", []), await _emails_from_page(contact_page, (c.get("reply_email", ""),)))
                        country_match = re.search(r"(?im)(?:country(?:\s*/\s*region)?|location)\s*[:：]\s*([A-Za-z][A-Za-z .-]{1,45})", profile_text)
                        supplier_country = country_match.group(1).strip()[:100] if country_match else ""
                        contact_details = _extract_contact_details(profile_text)
                        if public_email: contact_details["email"] = public_email
                        if supplier_emails: contact_details["email_addresses"] = [item["email"] for item in supplier_emails]
                        if supplier_country: contact_details["country"] = supplier_country
                        if selected_supplier_ids is not None:
                            previous = db.get_supplier(sid) or {}
                            contact_details = {**(previous.get("contact_details") or {}), **contact_details}
                            public_email = public_email or previous.get("contact_email", "")
                            supplier_country = supplier_country or previous.get("country", "")
                        db.update_supplier(sid, status="CONTACT_PAGE_FOUND", contact_page_url=contact_url, contact_email=public_email,
                                           supplier_emails=supplier_emails, country=supplier_country, contact_details=contact_details, stage="Supplier Contact Us tab opened")
                        db.log(campaign_id, f"Supplier profile Contact Us page opened; captured {len(supplier_emails)} public email address(es) and {len(contact_details)} labeled public contact detail(s)", "CONTACT_DETAILS", supplier_id=sid)
                        website_control, website_href = await _official_website_link(contact_page)
                        if website_control is None:
                            db.update_supplier(sid, status="WEBSITE_NOT_FOUND", contact_page_url=contact_url, stage="External Website link not found")
                            db.log(campaign_id, "Exact Website link was not found in the Showroom row on the supplier profile's Contact Us page", "WEBSITE", "WARNING", sid)
                            pending_website_search.append(sid)
                            continue
                        try:
                            website_page = await _open_external_supplier_website(contact_page, context, website_control, website_href)
                            website = website_page.url
                        except Exception as exc:
                            db.update_supplier(sid, status="WEBSITE_NOT_FOUND", stage="Profile website navigation failed", error=f"Website navigation failed ({type(exc).__name__}); search fallback may help")
                            db.log(campaign_id, f"Profile website navigation failed ({type(exc).__name__}); queued for website search if configured.", "WEBSITE", "WARNING", sid)
                            pending_website_search.append(sid)
                            continue
                        if not _is_external_supplier_website(website, contact_url):
                            db.update_supplier(sid, status="WEBSITE_NOT_FOUND", contact_page_url=contact_url, website_url=(supplier.get("website_url", "") if selected_supplier_ids is not None else ""), stage="Website link did not resolve externally")
                            db.log(campaign_id, f"Clicked the exact Showroom-row Website control, but it did not resolve to an external supplier domain. Final URL: {website}; control href: {website_href or '(none)'}", "WEBSITE", "WARNING", sid)
                            pending_website_search.append(sid)
                            continue
                        db.update_supplier(sid, website_source="Made-in-China profile Website link", website_evidence="Linked from the supplier's profile contact page")
                        await _process_supplier_website(context, website_page, supplier, campaign_id, contact_url, preserve_existing=selected_supplier_ids is not None)
                    except Exception as e:
                        current = db.get_supplier(sid)
                        if current and current["status"] not in ("HUMAN_VERIFICATION_REQUIRED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "SKIPPED", "SUBMITTED", "SUBMISSION_UNCONFIRMED", "MANUAL_ACTION_REQUIRED"):
                            db.update_supplier(sid, status="FAILED", error=str(e)[:600], stage="Processing failed")
                        db.log(campaign_id, f"Supplier processing error: {e}", "ERROR", "ERROR", sid)
                    finally:
                        supplier_span.supplier_status()
                        current = db.get_supplier(sid)
                        if current and (selected_supplier_ids is None or claimed):
                            db.update_supplier(sid, processed_at=db.now())
                            if current["status"] not in ("DISCOVERED", "PROFILE_OPENED", "SEARCH_CHANGED"): finished_count += 1
                        # Keep the Supplier List visible for the next supplier, closing only auxiliary pages.
                        for extra_page in list(context.pages):
                            if extra_page is not listing_page:
                                try: await extra_page.close()
                                except Exception: pass
                        if listing_page.url != results_url:
                            try: await _safe_goto(listing_page, results_url)
                            except Exception as restore_error:
                                db.log(campaign_id, f"Could not restore Supplier List after {supplier['name']}: {restore_error}", "RECOVERY", "ERROR", sid)
            await _run_website_search_fallback(context, campaign_id, pending_website_search, preserve_existing=selected_supplier_ids is not None)
            await context.close(); await browser.close()
            c = db.campaign(campaign_id)
            if c and c["state"] not in ("STOPPED", "PAUSED"):
                if selected_supplier_ids is not None:
                    await _finish_selected_retry(campaign_id)
                else:
                    db.set_campaign_state(campaign_id, "COMPLETED", "")
                    db.log(campaign_id, "Supplier processing finished. Review send-click records and any items requiring attention.", "COMPLETE")
    except Exception as e:
        try:
            if 'browser' in locals(): await browser.close()
        except Exception: pass
        db.log(campaign_id, f"Automation worker failed: {e}", "ENGINE", "ERROR")
        db.set_campaign_state(campaign_id, "FAILED", str(e))


_PREPARED_SESSIONS: dict[int, dict] = {}
_PREPARED_LOCKS: dict[int, asyncio.Lock] = {}


def _prepared_lock(supplier_id: int) -> asyncio.Lock:
    return _PREPARED_LOCKS.setdefault(supplier_id, asyncio.Lock())


def campaign_has_review_activity(campaign_id: str, supplier_ids: list[int]) -> bool:
    """Prevent campaign edits while a review window or supplier operation is active."""
    return (any(session.get("campaign_id") == campaign_id for session in _PREPARED_SESSIONS.values()) or
            any(_PREPARED_LOCKS.get(sid) and _PREPARED_LOCKS[sid].locked() for sid in supplier_ids))



_MANUAL_CLICK_OBSERVER = r"""(root, config) => {
    // Capture only booleans, never buyer input or verification values.
    const target = () => root.querySelectorAll(config.selector)[config.index];
    if (!target()) return false;
    const visible = e => { const s=getComputedStyle(e), r=e.getBoundingClientRect();
        return e.isConnected && s.display!=='none' && s.visibility!=='hidden' && Number(s.opacity)!==0 && r.width>1 && r.height>1; };
    const required = e => {
        const labels=[...(e.labels||[])].map(l=>l.innerText||l.textContent||'');
        labels.push(e.getAttribute('placeholder')||'',e.getAttribute('aria-label')||'');
        return e.required || e.getAttribute('aria-required')==='true' || labels.some(t=>/(^\s*\*|\*\s*$|\(\s*(?:\*|required)\s*\)|\brequired\b)/i.test(t));
    };
    const filled = e => {
        if (!e || !visible(e) || e.disabled || e.getAttribute('aria-disabled')==='true') return false;
        const type=(e.type||'').toLowerCase();
        if (type==='radio') return !!e.name && [...root.querySelectorAll('input[type="radio"]')].some(r=>r.name===e.name && r.checked);
        if (type==='checkbox') return !!e.checked;
        return !!String(e.value ?? e.textContent ?? '').trim() && (!e.validity || e.validity.valid);
    };
    root.addEventListener('click', event => {
        if (!event.isTrusted || !event.composedPath().includes(target())) return;
        let complete = false;
        try {
            const mapped=(config.required_mappings||[]).map(x=>root.querySelectorAll(x.selector)[x.index]);
            const verification=(config.verification_mappings||[]).map(x=>root.querySelectorAll(x.selector)[x.index]);
            const controls=[...root.querySelectorAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]),textarea,select,[contenteditable="true"],[role="textbox"]')];
            complete=!!config.has_message_mapping && !config.has_unidentified_required && mapped.every(filled) && controls.filter(required).every(filled)
                && (!config.verification_required || verification.length>0 && verification.every(filled));
        } catch (_) {}
        try { Promise.resolve(window[config.binding]({kind:'click', url:location.href, required_complete:complete})).catch(() => {}); } catch (_) {}
    }, true);
    return true;
}"""


async def _install_manual_click_observer(supplier_id: int, session: dict) -> bool:
    """Best-effort tracking in a prepared, visible, same-site form only."""
    meta, context, page, frame, form = (session[k] for k in ("meta", "context", "page", "frame", "form"))
    selector = meta.get("submit_button_selector") or ""
    index = int(meta.get("submit_button_index", -1))
    if not selector or index < 0: return False
    binding = "__bbot_manual_" + uuid.uuid4().hex
    state = {"active": True, "suppress": False, "manual_seen": False}
    session["manual_monitor"] = state

    async def observed(source, event):
        if not isinstance(event, dict) or event.get("kind") != "click" or not state["active"] or state["suppress"]: return
        if source.get("page") is not page or source.get("frame") is not frame: return
        if _PREPARED_SESSIONS.get(supplier_id) is not session: return
        supplier = db.get_supplier(supplier_id)
        if not supplier or not _safe_public_url(event.get("url", "")) or not _same_supplier_site(event.get("url", ""), _host(supplier.get("website_url", ""))): return
        # Protect against an automatic click even if persistence fails.
        state["manual_seen"] = True
        complete = event.get("required_complete") is True
        outcome = "clicked" if complete else "needs_attention"
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT status,campaign_id FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
            if not current or current["status"] not in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "HUMAN_VERIFICATION_REQUIRED", "SUBMISSION_UNCONFIRMED", "SUBMITTED"): return
            conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES(?,?,'manual','observed',?,?)", (current["campaign_id"], supplier_id, outcome, db.now()))
            if current["status"] != "SUBMITTED":
                note = "Manual Send click observed with identifiable required fields complete; delivery not verified." if complete else "Manual Send click observed; required fields could not all be verified. Do not automatically retry."
                conn.execute("""UPDATE suppliers SET status=?,submission_timestamp=CASE WHEN COALESCE(submission_timestamp,'')='' THEN ? ELSE submission_timestamp END,
                              submission_confirmation=?,error='',stage=?,updated_at=? WHERE id=?""", ("SUBMITTED" if complete else "SUBMISSION_UNCONFIRMED", db.now(), note, "Send clicked; delivery not verified" if complete else "Send clicked; required fields need review", db.now(), supplier_id))
        db.log(supplier["campaign_id"], "Manual Send click observed; identifiable required fields " + ("were complete. Delivery is not verified." if complete else "could not all be verified; review before any further outreach."), "SUBMIT", "INFO" if complete else "WARNING", supplier_id)

    try:
        await context.expose_binding(binding, observed)
        mapped_required = [f for r,f in session["fields"].items() if not r.startswith("__") and (f.get("required") or r == "message")]
        unmapped_required = [f for f in meta.get("unclassified_fields", []) if f.get("required")]
        required = mapped_required + unmapped_required
        labels = {(f.get("label") or "").strip().casefold() for f in required if f.get("selector") and int(f.get("index", -1)) >= 0}
        unidentified_required = (any(not f.get("selector") or int(f.get("index", -1)) < 0 for f in required)
                                 or any(str(label).strip().casefold() not in labels for label in meta.get("required_unmapped_fields", [])))
        installed = await form.evaluate(_MANUAL_CLICK_OBSERVER, {"binding":binding,"selector":selector,"index":index,
            "required_mappings":[{"selector":f.get("selector", ""), "index":int(f.get("index", -1))} for f in required if f.get("selector")],
            "has_unidentified_required":unidentified_required,
            "has_message_mapping":bool((session["fields"].get("message") or {}).get("selector")),
            "verification_required":bool(meta.get("verification_required")),
            "verification_mappings":[{"selector":f.get("selector", ""), "index":int(f.get("index", 0))} for f in meta.get("verification_fields", [])]})
        if installed is not True:
            state["active"] = False
            return False
        return True
    except Exception:
        state["active"] = False
        return False


async def _enable_review_tracking(supplier_id: int, session: dict):
    """Record explicitly whether observation is available; never claim completeness."""
    installed = await _install_manual_click_observer(supplier_id, session)
    fields = session["fields"]
    fields["__form__"]["manual_tracking"] = "active" if installed else "unavailable"
    db.update_supplier(supplier_id, form_map=fields)
    if not installed:
        db.log(session["campaign_id"], "Manual click tracking could not be attached to this form. Manual actions may not be counted; inspect the supplier site directly.", "PREPARE", "WARNING", supplier_id)

async def _close_prepared_session(supplier_id: int):
    session = _PREPARED_SESSIONS.pop(supplier_id, None)
    if not session: return
    if session.get("manual_monitor"): session["manual_monitor"]["active"] = False
    for task in session.get("observation_tasks", ()): task.cancel()
    try: await session["browser"].close()
    except Exception: pass
    try: await session["playwright"].stop()
    except Exception: pass
    supplier = db.get_supplier(supplier_id)
    if supplier:
        fields = supplier.get("form_map") or {}
        meta = fields.get("__form__") or {}
        if meta.get("review_session_open"):
            meta["review_session_open"] = False
            # A person could have submitted through an unobservable control. Do
            # not make an exposed review form eligible for automatic retry.
            if supplier["status"] in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "INQUIRY_FORM_FOUND"):
                original = meta.get("review_restore_status") or meta.get("detected_status") or "INQUIRY_FORM_FOUND"
                meta["review_restore_status"] = original
                status = "HUMAN_VERIFICATION_REQUIRED" if original == "HUMAN_VERIFICATION_REQUIRED" else "MANUAL_ACTION_REQUIRED"
                db.update_supplier(supplier_id, form_map=fields, status=status, stage="Review browser closed; verify manual site actions before further outreach")
            else:
                db.update_supplier(supplier_id, form_map=fields)


async def close_all_prepared_sessions():
    for supplier_id in list(_PREPARED_SESSIONS):
        await _close_prepared_session(supplier_id)


async def close_prepared_sessions_for_campaign(campaign_id: str):
    for supplier_id, session in list(_PREPARED_SESSIONS.items()):
        if session.get("campaign_id") == campaign_id:
            await _close_prepared_session(supplier_id)


def _prepared_session_is_open(session: dict | None) -> bool:
    if not session: return False
    try: return session["browser"].is_connected() and not session["page"].is_closed()
    except Exception: return False


async def _bring_prepared_session_to_front(supplier_id: int) -> bool:
    session = _PREPARED_SESSIONS.get(supplier_id)
    if not _prepared_session_is_open(session): return False
    try:
        await session["page"].bring_to_front()
        return _prepared_session_is_open(session)
    except Exception:
        # A window-manager focus failure must not destroy a still-live review session.
        return _prepared_session_is_open(session)


async def close_prepared_one(supplier_id: int):
    """Close a user's prepared review window without sending and restore eligibility to prepare again."""
    lock = _prepared_lock(supplier_id)
    async with lock:
        supplier = db.get_supplier(supplier_id)
        if not supplier: raise ValueError("Supplier record not found")
        if supplier["status"] not in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "HUMAN_VERIFICATION_REQUIRED", "SUBMISSION_UNCONFIRMED", "SUBMITTED") or supplier_id not in _PREPARED_SESSIONS:
            raise ValueError("Supplier does not have an open review session")
        meta = (supplier.get("form_map") or {}).get("__form__", {})
        previous = meta.get("review_restore_status") or meta.get("detected_status") or "INQUIRY_FORM_FOUND"
        if supplier["status"] in ("SUBMISSION_UNCONFIRMED", "SUBMITTED", "HUMAN_VERIFICATION_REQUIRED"):
            restored = supplier["status"]
        else:
            restored = "HUMAN_VERIFICATION_REQUIRED" if previous == "HUMAN_VERIFICATION_REQUIRED" else "MANUAL_ACTION_REQUIRED"
            meta["review_restore_status"] = previous
        await _close_prepared_session(supplier_id)
        meta["review_session_open"] = False
        close_stage = "Review browser closed; manual actions may not be fully tracked"
        db.update_supplier(supplier_id, form_map=supplier.get("form_map") or {}, status=restored, stage=close_stage, error=supplier.get("error") or "")
        db.log(supplier["campaign_id"], "User closed the review browser. Manual site actions may not be fully tracked by Bbot.", "PREPARE", supplier_id=supplier_id)
        return db.get_supplier(supplier_id)



async def _preparation_can_continue(campaign_id: str) -> bool:
    if not await _discovery_can_continue(campaign_id): return False
    current = db.campaign(campaign_id)
    return bool(current and current.get("state") == "RUNNING")

def _same_form_fingerprint(old: dict, fresh: dict, *, same_locator: bool = False) -> bool:
    """Fail closed when a fresh scan cannot identify the previously selected form."""
    a, b = old.get("__form__", {}), fresh.get("__form__", {})
    old_roles = {r for r in old if not r.startswith("__")}
    new_roles = {r for r in fresh if not r.startswith("__")}
    if old_roles != new_roles or "message" not in new_roles: return False
    if any((old[r].get("label") or "").strip().casefold() != (fresh[r].get("label") or "").strip().casefold() for r in old_roles): return False
    if (b.get("scope_equivalent_candidates") != 1 or b.get("scope_duplicate_roles") != [] or b.get("score", 0) < 80 or not b.get("conventional")
            or not b.get("form_selector") or not b.get("submit_supported")): return False
    for key in ("frame_url", "frame_name", "destination_url", "destination_from_button"):
        if (a.get(key) or "") != (b.get(key) or ""): return False
    if (a.get("submit_label") or "").strip().casefold() != (b.get("submit_label") or "").strip().casefold(): return False
    if same_locator:
        for key in ("form_selector", "form_index", "submit_button_selector", "submit_button_index"):
            if a.get(key) != b.get(key): return False
        for role in old_roles:
            for key in ("selector", "index", "tag", "type", "required"):
                if old[role].get(key) != fresh[role].get(key): return False
    return True


def _verification_labels_match(old: dict, fresh: dict) -> tuple[bool, bool]:
    """Allow required-marker-only label changes only with a stable unique form identity."""
    old_roles = {r for r in old if not r.startswith('__')}
    new_roles = {r for r in fresh if not r.startswith('__')}
    if old_roles != new_roles:
        return False, False
    def exact(label): return (label or '').strip().casefold()
    if all(exact(old[r].get('label')) == exact(fresh[r].get('label')) for r in old_roles):
        return True, False
    def normalized(label):
        text = re.sub(r'\s+', ' ', (label or '').strip().casefold())
        text = re.sub(r'^(?:\*\s*)+', '', text)
        return re.sub(r'(?:\s*\*)+$', '', text).strip()
    if not all(normalized(old[r].get('label')) and normalized(old[r].get('label')) == normalized(fresh[r].get('label')) for r in old_roles):
        return False, False
    a, b = old.get('__form__', {}), fresh.get('__form__', {})
    if (not a.get('conventional') or not b.get('conventional') or b.get('scope_equivalent_candidates') != 1
            or b.get('scope_duplicate_roles') != [] or not b.get('form_selector') or not b.get('submit_supported')
            or not b.get('submit_button_selector') or not isinstance(b.get('submit_button_index'), int) or b['submit_button_index'] < 0):
        return False, False
    if any(a.get(key) != b.get(key) for key in ('form_selector','form_index','submit_button_selector','submit_button_index','submit_label')):
        return False, False
    for role in old_roles:
        left, right = old[role], fresh[role]
        # Only stable, explicit ID/name selectors qualify; generic ordinal selectors
        # can silently refer to a different control after a page changes.
        selector = left.get('selector') or ''
        if not (selector.startswith('[id=') or re.match(r'^(?:input|textarea|select)\[name=', selector)):
            return False, False
        if any(left.get(key) != right.get(key) for key in ('selector','index','tag','type','required')):
            return False, False
    return True, True


async def _boxless_form_controls(form, fields: dict, *, require_enabled_button: bool = False):
    """Verify scoped controls before allowing a uniquely re-scanned boxless form."""
    if not await form.count(): raise RuntimeError("The inquiry form scope disappeared")
    for role, info in fields.items():
        if role.startswith("__"): continue
        selector = info.get("selector") or ""
        index = int(info.get("index", -1))
        if not selector or index < 0: raise RuntimeError(f"The {role} control has no stable scoped identity")
        control = form.locator(selector).nth(index)
        if not await control.count() or not await control.is_visible() or not await control.is_enabled():
            raise RuntimeError(f"The scoped {role} control is not visible and enabled")
        identity = await control.evaluate(r"""e => {
            const labels = [...(e.labels || [])].map(l => (l.innerText || l.textContent || '').trim());
            for (const id of ((e.getAttribute('aria-labelledby') || '') + ' ' + (e.getAttribute('aria-describedby') || '')).split(/\s+/).filter(Boolean)) {
                const l = e.getRootNode().getElementById?.(id) || document.getElementById(id);
                if (l) labels.push((l.innerText || l.textContent || '').trim());
            }
            return {labels:[...new Set(labels.filter(Boolean))], placeholder:e.getAttribute('placeholder') || '',
                    aria_label:e.getAttribute('aria-label') || '', name:e.getAttribute('name') || '', id:e.id || '',
                    title:e.getAttribute('title') || '', tag:e.tagName.toLowerCase(), type:(e.getAttribute('type') || '').toLowerCase()};
        }""")
        if not isinstance(identity, dict) or _is_verification_field(identity):
            raise RuntimeError(f"The scoped {role} control identity is unsafe")
        label = " ".join(identity.get("labels") or []) or identity.get("placeholder") or identity.get("aria_label") or identity.get("name") or identity.get("id") or role
        if re.sub(r"\s+", " ", label).strip().casefold() != re.sub(r"\s+", " ", info.get("label") or role).strip().casefold():
            raise RuntimeError(f"The scoped {role} control label changed")
        if identity.get("tag") != info.get("tag"):
            raise RuntimeError(f"The scoped {role} control type changed")
        if identity.get("tag") == "input" and (identity.get("type") or "text") != (info.get("type") or "text"):
            raise RuntimeError(f"The scoped {role} input type changed")
    meta = fields.get("__form__", {})
    selector, index = meta.get("submit_button_selector") or "", int(meta.get("submit_button_index", -1))
    if not selector or index < 0: raise RuntimeError("The scoped Submit control is unidentified")
    button = form.locator(selector).nth(index)
    if not await button.count() or not await button.is_visible() or (require_enabled_button and not await button.is_enabled()):
        raise RuntimeError("The scoped Submit control is not visible or enabled")
    tag = await button.evaluate("e=>e.tagName.toLowerCase()")
    typ = (await button.get_attribute("type") or "").lower()
    if not ((tag == "button" and typ in ("", "submit", "button")) or (tag == "input" and typ in ("submit", "button"))):
        raise RuntimeError("The scoped Submit control is unsupported")
    label = await button.inner_text(timeout=200) if tag == "button" else await button.get_attribute("value") or ""
    label = (label or await button.get_attribute("aria-label") or "").strip().casefold()
    if not label or label != (meta.get("submit_label") or "").strip().casefold():
        raise RuntimeError("The scoped Submit control label changed")


def _diagnostic_selector(value, campaign: dict) -> str:
    """Expose only simple structural selectors, never arbitrary page text or buyer data."""
    if not isinstance(value, str) or not value: return ""
    if len(value) > 180 or not (re.fullmatch(r"#[A-Za-z_][A-Za-z0-9_-]{0,63}", value)
            or re.fullmatch(r'form\[name="[A-Za-z_][A-Za-z0-9_-]{0,63}"\]', value)
            or re.fullmatch(r"form", value)
            or re.fullmatch(r"html(?: > [a-z][a-z0-9-]*:nth-of-type\([0-9]+\))+(?: > [a-z][a-z0-9-]*:nth-of-type\([0-9]+\))*", value)):
        return "[redacted or non-structural selector]"
    if re.search(r"[0-9]{7,}|[a-fA-F0-9]{24,}", value): return "[redacted or non-structural selector]"
    private_keys = ('company','contact_name','first_name','last_name','reply_email','phone','address','address2','city','postal_code','inquiry_message')
    normalized = re.sub(r'[^a-z0-9]', '', value.casefold())
    for key in private_keys:
        secret = str(campaign.get(key) or '').strip().casefold()
        pieces = [secret] if key == 'inquiry_message' else [secret, *re.findall(r'[a-z0-9]+', secret)]
        for piece in pieces:
            candidate = re.sub(r'[^a-z0-9]', '', piece)
            if len(candidate) >= 4 and candidate in normalized:
                return "[redacted or non-structural selector]"
    return value


def _diagnostic_origin(url) -> str:
    # Do not expose paths, credentials, query strings or fragments, which may contain personal data.
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname: return ''
        return f"{parsed.scheme}://{parsed.hostname.lower()}"
    except Exception:
        return ''


def _diagnostic_form_meta(fields, campaign):
    fields = fields if isinstance(fields, dict) else {}
    meta = fields.get('__form__') or {}
    if not isinstance(meta, dict): meta = {}
    roles = {'name','first_name','last_name','email','phone','country','company','message','subject','website','address','city','region','postal_code','job_title'}
    index = meta.get('form_index')
    score = meta.get('score')
    selector = meta.get('form_selector') if isinstance(meta.get('form_selector'), str) else ''
    selector_kind = ('id' if selector.startswith('#') else 'form_name' if selector.startswith('form[name=') else
                     'form' if selector == 'form' else 'path' if selector.startswith('html > ') else 'other' if selector else 'missing')
    return {'selector':_diagnostic_selector(selector, campaign), 'selector_kind':selector_kind,
            'selector_length':min(len(selector), 4096), 'selector_has_escape':'\\' in selector,
            'selector_looks_like_dom_object':bool(re.search(r'object.{0,30}HTML(?:Input|Form|Select|TextArea|Button|Element)', selector, re.IGNORECASE)),
            'index':index if isinstance(index, int) and not isinstance(index, bool) else None,
            'frame_origin':_diagnostic_origin(meta.get('frame_url')),
            'score':score if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
            'conventional':meta.get('conventional') if isinstance(meta.get('conventional'), bool) else None,
            'roles':sorted(role for role in fields if role in roles)}


async def _log_preparation_diagnostics(supplier_id: int, trace: dict, exc: Exception):
    """Best-effort, read-only diagnostics; never inspect or record field values or DOM text."""
    if trace.get('logged'): return
    trace['logged'] = True
    try:
        supplier = db.get_supplier(supplier_id)
        if not supplier: return
        campaign = db.campaign(supplier['campaign_id']) or {}
        report = {'phase':trace.get('phase', 'preflight'), 'exception_type':type(exc).__name__,
                  'saved':_diagnostic_form_meta(trace.get('saved_fields') or supplier.get('form_map'), campaign)}
        fresh = trace.get('fresh_fields')
        if fresh is not None:
            report['fresh'] = _diagnostic_form_meta(fresh, campaign)
            status = trace.get('fresh_status', '')
            known_statuses = {'INQUIRY_FORM_FOUND','HUMAN_VERIFICATION_REQUIRED','FORM_NOT_FOUND','FORM_INACCESSIBLE',
                              'FORM_FOUND_FIELD_MAPPING_INCOMPLETE','FORM_FOUND_NEEDS_REVIEW','FORM_FOUND_VALIDATION_FAILED','FORM_FOUND_DESTINATION_UNVERIFIED'}
            report['fresh_detection_status'] = status if status in known_statuses else 'unknown'
        checks = trace.get('verification_checks')
        if isinstance(checks, dict):
            allowed_checks = {'score_sufficient','form_selector_present','verification_field_identified','message_present',
                              'roles_match','labels_match','marker_only_labels_accepted','frame_url_match','frame_name_match','destination_match'}
            report['verification_checks'] = {key:value for key,value in checks.items() if key in allowed_checks and isinstance(value, bool)}
        reason = trace.get('attention_reason')
        if reason in ('fill_failed','required_fields_unresolved','verification_required','review_required'):
            report['attention_reason'] = reason
        for key in ('initial_scope_count','initial_scope_visible','fresh_scope_count','fresh_scope_visible','response_status'):
            value = trace.get(key)
            if isinstance(value, (bool, int)): report[key] = value
        page, frame = trace.get('page'), trace.get('frame')
        if page is not None:
            try:
                report['page_origin'] = _diagnostic_origin(page.url)
                frames = list(page.frames)
                report['frame_count'] = len(frames)
                report['matching_frame_count'] = sum(1 for item in frames if frame is not None and item.url == frame.url and (item.name or '') == (frame.name or ''))
                report['selected_frame_is_main'] = frame is not None and frame == page.main_frame
            except Exception:
                report['frame_probe'] = 'unavailable'
        if frame is not None:
            report['probe_frame_origin'] = _diagnostic_origin(frame.url)
            async def probe():
                result = {}
                # Current total matches are separate from the decision-time scoped counts above.
                for name, fields in (('saved', trace.get('saved_fields')), ('fresh', fresh)):
                    if not isinstance(fields, dict): continue
                    meta = fields.get('__form__') or {}
                    selector = meta.get('form_selector') if isinstance(meta, dict) else None
                    if not isinstance(selector, str) or not selector: continue
                    try:
                        count = await frame.locator(selector).count()
                        if isinstance(count, int): result[name + '_selector_matches_now'] = count
                    except Exception:
                        result[name + '_selector_probe'] = 'unavailable'
                try:
                    # Only geometry/visibility and counts; no element attributes, values, or text.
                    forms = await frame.evaluate(r"""() => [...document.querySelectorAll('form')].slice(0,20).map((e, index) => {
                        const r=e.getBoundingClientRect(), s=getComputedStyle(e);
                        return {index, width:Math.round(r.width), height:Math.round(r.height),
                                displayed:s.display!=='none', visibility:s.visibility, opacity_zero:Number(s.opacity)===0};
                    })""")
                    if isinstance(forms, list):
                        result['form_geometry'] = []
                        for item in forms[:20]:
                            if not isinstance(item, dict): continue
                            geometry = {k:v for k,v in item.items() if k in ('index','width','height') and isinstance(v, (int, float)) and not isinstance(v, bool) and -100000 <= v <= 100000}
                            geometry.update({k:item[k] for k in ('displayed','opacity_zero') if isinstance(item.get(k), bool)})
                            if item.get('visibility') in ('visible','hidden','collapse'): geometry['visibility'] = item['visibility']
                            result['form_geometry'].append(geometry)
                except Exception:
                    result['geometry_probe'] = 'unavailable'
                return result
            try: report.update(await asyncio.wait_for(probe(), timeout=2))
            except Exception: report['scope_probe'] = 'unavailable'
        db.log(supplier['campaign_id'], 'Preparation diagnostics (no field values): ' + json.dumps(report, ensure_ascii=False, separators=(',', ':')), 'PREPARE_DIAGNOSTICS', 'WARNING', supplier_id)
    except Exception:
        # Diagnostics must never interfere with safeguards or the original error.
        pass


@timing.timed("Form preparation", supplier_arg=0)
async def prepare_one(supplier_id: int, *, automatic: bool = False, background: bool = False):
    """Prepare campaign values for review or an authorized automatic send."""
    async with _prepared_lock(supplier_id):
        trace = {'phase':'preflight'}
        try:
            return await _prepare_one_locked(supplier_id, automatic=automatic, background=background, trace=trace)
        except Exception as exc:
            await _log_preparation_diagnostics(supplier_id, trace, exc)
            raise


async def _prepare_one_locked(supplier_id: int, *, automatic: bool = False, background: bool = False, trace: dict):
    s = db.get_supplier(supplier_id)
    if not s: raise ValueError("Supplier record not found")
    if s["status"] in ("SUBMISSION_UNCONFIRMED", "SUBMITTED") and supplier_id in _PREPARED_SESSIONS:
        if await _bring_prepared_session_to_front(supplier_id): return s
        await _close_prepared_session(supplier_id)
        raise ValueError("The attempted inquiry's browser is closed; it will not be retried")
    if s["status"] in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW", "HUMAN_VERIFICATION_REQUIRED") and supplier_id in _PREPARED_SESSIONS:
        session = _PREPARED_SESSIONS.get(supplier_id)
        if await _bring_prepared_session_to_front(supplier_id): return s
        if session: await _close_prepared_session(supplier_id)
        meta = (s.get("form_map") or {}).get("__form__", {})
        restored = meta.get("review_restore_status") or meta.get("detected_status") or "INQUIRY_FORM_FOUND"
        db.update_supplier(supplier_id, status=restored, stage="Review browser session ended; prepare again if eligible")
        s = db.get_supplier(supplier_id)
    elif s["status"] in ("PREPARED_FOR_REVIEW", "PREPARATION_NEEDS_REVIEW"):
        meta = (s.get("form_map") or {}).get("__form__", {})
        restored = meta.get("review_restore_status") or meta.get("detected_status") or "INQUIRY_FORM_FOUND"
        db.update_supplier(supplier_id, status=restored, stage="Review browser session ended; prepare again if eligible")
        s = db.get_supplier(supplier_id)
    if s.get("submission_timestamp") and not (_retry_override_active(s) or (not automatic and not background and _retry_grant_token(s, allow_review=True))):
        raise ValueError("An attempted inquiry requires an explicit selected retry before preparation")
    if s["status"] not in ("INQUIRY_FORM_FOUND", "FORM_FOUND_FIELD_MAPPING_INCOMPLETE", "FORM_FOUND_NEEDS_REVIEW", "FORM_FOUND_VALIDATION_FAILED", "MANUAL_ACTION_REQUIRED", "HUMAN_VERIFICATION_REQUIRED"):
        raise ValueError(f"Supplier form is not eligible for preparation (status: {s['status']})")
    c = db.campaign(s["campaign_id"])
    if not c: raise ValueError("Campaign not found")
    if automatic:
        if not c.get("auto_submit_authorized") or not c.get("submission_authorized") or c.get("state") != "RUNNING":
            raise PermissionError("Automatic sending is not authorized for an active campaign")
    elif background:
        if c.get("state") != "RUNNING": raise ValueError("Campaign is not running; no background preparation started")
    elif not c.get("show_browser"):
        raise ValueError("Visible browser mode must be enabled in the campaign before preparing supplier contact details")
    fields = _refresh_saved_form_values(s["form_map"] or {}, c)
    meta = fields.get("__form__", {})
    trace['saved_fields'] = fields
    if background and (meta.get("score", 0) < 80 or not fields.get("message", {}).get("selector") or not meta.get("form_selector")):
        raise ValueError("A high-confidence scoped inquiry message field is required for automatic preparation")
    if not meta.get("destination_safe_public_http"):
        raise ValueError("The form destination is not a public HTTP(S) URL; preparation is blocked")
    if not s.get("inquiry_form_url") or not _safe_public_url(s["inquiry_form_url"]):
        raise ValueError("The supplier Contact Us form URL is not a safe public HTTP(S) URL")
    if await _bring_prepared_session_to_front(supplier_id):
        return db.get_supplier(supplier_id)
    if supplier_id in _PREPARED_SESSIONS:
        await _close_prepared_session(supplier_id)
    db.update_supplier(supplier_id, stage="Opening supplier form for preparation", error="")
    pw = browser = page = None
    challenge_seen = s["status"] == "HUMAN_VERIFICATION_REQUIRED" or bool(meta.get("verification_required"))
    try:
        trace['phase'] = 'opening_browser'
        pw = await async_playwright().start()
        with timing.measure("Form preparation browser startup"):
            browser = await pw.chromium.launch(headless=not c.get("show_browser", False) if (automatic or background) else False)
        context = await browser.new_context(service_workers="block")
        await context.route_web_socket("**/*", _block_websocket)
        if automatic or background:
            async def restrict_auto_route(route): await _guard_automatic_route(route, s["inquiry_form_url"])
            await context.route("**/*", restrict_auto_route)
        else:
            await context.route("**/*", _guard_route)
        page = await context.new_page()
        trace['page'] = page
        trace['phase'] = 'opening_contact_page'
        response = await _safe_goto(page, s["inquiry_form_url"])
        if response is not None and isinstance(response.status, int): trace['response_status'] = response.status
        if not _safe_public_url(page.url) or not _same_supplier_site(page.url, _host(s["website_url"])) or _is_mic(page.url):
            raise RuntimeError("The supplier contact page redirected outside the saved supplier site")
        challenge_seen = bool(await _challenge(page) or s["status"] == "HUMAN_VERIFICATION_REQUIRED" or meta.get("verification_required"))
        if response is not None and response.status >= 400 and not challenge_seen:
            raise RuntimeError("The supplier contact page returned an HTTP error; no form was prepared")
        if challenge_seen:
            # Never type into an interstitial or a possibly stale mapping. Only a
            # freshly reidentified high-confidence form with a distinct visible
            # verification input may be prepared, without touching that input.
            trace['phase'] = 'verification_rescan'
            latest = await InquiryFormDetector().detect(page, c)
            fresh = latest.get("fields") or {}
            trace.update(phase='verification_rescan', fresh_fields=fresh, fresh_status=latest.get('status', ''))
            fresh_meta = fresh.get("__form__") or {}
            previous_roles = {role for role in fields if not role.startswith("__")}
            new_roles = {role for role in fresh if not role.startswith("__")}
            same_labels, marker_only_labels = _verification_labels_match(fields, fresh)
            checks = {
                'score_sufficient': fresh_meta.get("score", 0) >= 80,
                'form_selector_present': bool(fresh_meta.get("form_selector")),
                'verification_field_identified': bool(fresh_meta.get("verification_fields")),
                'message_present': "message" in new_roles,
                'roles_match': previous_roles == new_roles,
                'labels_match': same_labels,
                'marker_only_labels_accepted': marker_only_labels,
                'frame_url_match': fresh_meta.get("frame_url") == (meta.get("frame_url") or page.url),
                'frame_name_match': (fresh_meta.get("frame_name") or "") == (meta.get("frame_name") or ""),
                'destination_match': fresh_meta.get("destination_url") == meta.get("destination_url"),
            }
            trace['verification_checks'] = checks
            if not all(value for key, value in checks.items() if key != 'marker_only_labels_accepted'):
                raise RuntimeError("Human verification blocks safe form re-identification; nothing was filled")
            verification_controls = {(f.get("selector"), int(f.get("index", 0))) for f in fresh_meta["verification_fields"]}
            if any((f.get("selector"), int(f.get("index", 0))) in verification_controls for r,f in fresh.items() if not r.startswith("__")):
                raise RuntimeError("A verification control overlaps a mapped field; nothing was filled")
            fields = _refresh_saved_form_values(fresh, c)
            meta = fields["__form__"]
            meta["verification_required"] = True
        trace['phase'] = 'locating_saved_form'
        expected_url = meta.get("frame_url") or page.url
        frame_name = meta.get("frame_name") or ""
        frame = next((candidate for candidate in page.frames if candidate.url == expected_url and (not frame_name or candidate.name == frame_name)), None)
        if frame is None:
            expected = urlparse(expected_url)
            frame = next((candidate for candidate in page.frames if _same_supplier_site(candidate.url, _host(s["website_url"])) and
                          urlparse(candidate.url).path == expected.path), None)
        if frame is None and _same_supplier_site(expected_url, _host(s["website_url"])):
            frame = page.main_frame
        trace['frame'] = frame
        if frame is None or not _same_supplier_site(frame.url, _host(s["website_url"])):
            raise RuntimeError("The saved inquiry form frame is unavailable or not on the verified supplier site")
        selector = meta.get("form_selector") or ""
        if not selector: raise RuntimeError("Saved record has no scoped supplier inquiry form")
        form_index = int(meta.get("form_index", 0))
        form = frame.locator(selector).nth(form_index) if selector == "form" else frame.locator(selector).first
        boxless_verified = False
        if await form.count() and not await form.is_visible():
            # Preserve the bounded wait for genuinely delayed controls. A form
            # with visible controls and no container box does not need that wait.
            try:
                message = fields.get("message", {})
                button_selector = meta.get("submit_button_selector") or ""
                button_index = int(meta.get("submit_button_index", -1))
                if not message.get("selector") or button_index < 0 or not button_selector:
                    raise ValueError("No scoped controls to probe")
                message_control = form.locator(message["selector"]).nth(int(message.get("index", 0)))
                button_control = form.locator(button_selector).nth(button_index)
                controls_visible = (await message_control.count() and await message_control.is_visible()
                                    and await button_control.count() and await button_control.is_visible())
                if not controls_visible: await form.wait_for(state="visible", timeout=6000)
            except Exception:
                pass
        initial_count = await form.count()
        initial_visible = await form.is_visible() if initial_count else False
        trace.update(initial_scope_count=initial_count, initial_scope_visible=initial_visible)
        if not initial_count or not initial_visible:
            # The form element can have no layout box while its controls are
            # visible. Always rescan before accepting a different locator.
            trace['phase'] = 'reidentifying_form'
            latest = latest if challenge_seen else await InquiryFormDetector().detect(page, c)
            fresh = latest.get("fields", {})
            trace.update(phase='reidentifying_form', fresh_fields=fresh, fresh_status=latest.get('status', ''))
            old_roles = {r for r in fields if not r.startswith("__")}
            fresh_roles = {r for r in fresh if not r.startswith("__")}
            same_labels = all((fields[r].get("label") or '').strip().casefold() == (fresh[r].get("label") or '').strip().casefold() for r in old_roles & fresh_roles)
            acceptable_status = "HUMAN_VERIFICATION_REQUIRED" if challenge_seen else "INQUIRY_FORM_FOUND"
            if latest.get("status") != acceptable_status or old_roles != fresh_roles or not same_labels:
                raise RuntimeError("The saved inquiry form could not be safely re-identified after reload")
            previous_fields = fields
            fields = _refresh_saved_form_values(fresh, c)
            meta = fields["__form__"]
            frame = next((f for f in page.frames if f.url == meta.get("frame_url") and (not meta.get("frame_name") or f.name == meta.get("frame_name"))), None)
            trace['frame'] = frame
            if frame is None or not _same_supplier_site(frame.url, _host(s["website_url"])):
                raise RuntimeError("The re-identified inquiry frame is not on the supplier site")
            selector = meta.get("form_selector") or ""
            if not selector: raise RuntimeError("The re-identified inquiry has no stable scope")
            form = frame.locator(selector).nth(int(meta.get("form_index", 0)))
            fresh_count = await form.count()
            trace['fresh_scope_count'] = fresh_count
            if not fresh_count:
                raise RuntimeError("The re-identified inquiry form scope is missing")
            fresh_visible = await form.is_visible()
            trace['fresh_scope_visible'] = fresh_visible
            if not fresh_visible:
                # Only a conventional form with one unambiguous high-confidence
                # match is eligible; controls still have to be scoped and usable.
                if not _same_form_fingerprint(previous_fields, fields, same_locator=True):
                    raise RuntimeError("The boxless inquiry form is ambiguous or changed; manual review required")
                if len([f for f in page.frames if f.url == meta.get("frame_url") and (f.name or "") == (meta.get("frame_name") or "")]) != 1:
                    raise RuntimeError("The boxless inquiry form frame is not unique")
                if selector != "form" and await frame.locator(selector).count() != 1:
                    raise RuntimeError("The boxless inquiry form selector is not unique")
                await _boxless_form_controls(form, fields)
                boxless_verified = True
                meta["boxless_scope_verified"] = True
                db.log(c["id"], "Form container has no visible box; a fresh unambiguous form and its visible scoped controls were verified.", "PREPARE", supplier_id=supplier_id)
        trace['phase'] = 'validating_and_filling'
        if _host(page.url) != _host(s["website_url"]): raise RuntimeError("Supplier page redirected to a different host; preparation stopped")
        if (automatic or background) and not await _preparation_can_continue(c["id"]):
            raise RuntimeError("Campaign stopped before preparation; no Send click was made")
        live_action = await form.get_attribute("action") or frame.url
        live_destination = urljoin(frame.url, live_action)
        saved_destination = meta.get("destination_url") or ""
        if not _safe_public_url(live_destination):
            raise RuntimeError("The live form action is unsafe; preparation stopped")
        if saved_destination and not meta.get("destination_from_button") and urlparse(live_destination)._replace(fragment="").geturl() != urlparse(saved_destination)._replace(fragment="").geturl():
            raise RuntimeError("The form action changed since detection; preparation stopped for destination review")
        prepared_values = {}
        errors = []
        blanks = []
        # Preserve partial progress even if the page disappears mid-fill.
        meta["prepared_values"] = prepared_values
        meta["prepared_at"] = db.now()
        meta["preparation_errors"] = errors
        for role, info in fields.items():
            if role.startswith("__") or not info.get("selector"): continue
            if (automatic or background) and not await _preparation_can_continue(c["id"]):
                errors.append("Campaign stopped during preparation; remaining fields were not filled")
                break
            value = info.get("value", "")
            index = int(info.get("index", 0))
            if index < 0:
                errors.append(f"{role}: mapped control has no stable scoped index; it was not touched")
                break
            locator = form.locator(info["selector"]).nth(index)
            required = bool(info.get("required")) or role == "message"
            is_select = info.get("tag") == "select" or info.get("type") in ("select", "select-one")
            try:
                exists = bool(await locator.count())
                if exists:
                    # DOM re-renders can shift generic selector indexes after the
                    # scan. Never type into a newly substituted verification input.
                    try:
                        identity = await locator.evaluate("""e => ({labels:[...(e.labels || [])].map(l => (l.innerText || l.textContent || '').trim()),
                            placeholder:e.getAttribute('placeholder') || '', aria_label:e.getAttribute('aria-label') || '',
                            name:e.getAttribute('name') || '', id:e.id || '', title:e.getAttribute('title') || ''})""")
                        if not isinstance(identity, dict): raise RuntimeError("No field identity returned")
                    except Exception:
                        errors.append(f"{role}: mapped control identity could not be verified; it was not touched")
                        break
                    if _is_verification_field(identity):
                        challenge_seen = True
                        errors.append(f"{role}: mapped control changed into a human verification field; it was not touched")
                        break
                if not exists:
                    if required: raise RuntimeError("mapped control is no longer present")
                    info["value"] = ""
                    info["value_reason"] = "Optional control was not present."
                    blanks.append(f"{info.get('label') or role}: {info['value_reason']}")
                    continue
                if not value:
                    # Do not leave a site's prefilled value (especially an unverified
                    # email) in a mapped field. A select needs a real empty option.
                    current = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea", "select") else await locator.inner_text(timeout=2000)
                    if current:
                        if is_select: await locator.select_option(value="", timeout=3000)
                        else: await locator.fill("", timeout=3000)
                    current = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea", "select") else await locator.inner_text(timeout=2000)
                    if current: raise RuntimeError("could not leave the field blank")
                    prepared_values[role] = ""
                    if not required:
                        info["value_reason"] = info.get("value_reason") or "No campaign value was available."
                        blanks.append(f"{info.get('label') or role}: {info['value_reason']}")
                    continue
                if not await locator.is_visible() or not await locator.is_enabled():
                    raise RuntimeError("mapped control is not currently visible and enabled")
                if is_select:
                    # Exact label only; no guessed dropdown choices.
                    await locator.select_option(label=value, timeout=3000)
                    labels = await locator.locator("option:checked").all_text_contents()
                    live_value = await locator.input_value(timeout=2000)
                    if len(labels) != 1 or labels[0].strip() != value:
                        raise RuntimeError("selected option did not exactly match the campaign value")
                else:
                    await locator.fill(value, timeout=3000)
                    live_value = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea") else await locator.inner_text(timeout=2000)
                    if live_value != value: raise RuntimeError("live field did not match the campaign value")
                prepared_values[role] = live_value
            except Exception as exc:
                if required:
                    errors.append(f"{role}: could not prepare required field ({type(exc).__name__}: {exc})")
                    continue
                # A failed optional fill may have partially changed the field. Only
                # continue after confirming it is actually blank.
                try:
                    remaining = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea", "select") else await locator.inner_text(timeout=2000)
                    if remaining:
                        if is_select: await locator.select_option(value="", timeout=3000)
                        else: await locator.fill("", timeout=3000)
                        remaining = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea", "select") else await locator.inner_text(timeout=2000)
                    if remaining: raise RuntimeError("field is not blank")
                    info["value"] = ""
                    info["value_reason"] = f"Optional field could not be confidently filled ({type(exc).__name__}); left blank."
                    prepared_values[role] = ""
                    blanks.append(f"{info.get('label') or role}: {info['value_reason']}")
                except Exception:
                    errors.append(f"{role}: optional field could not be safely cleared after a fill failure")
        blanks.extend(f"{f.get('label') or 'Unclassified field'}: Unmapped; no campaign value was filled."
                      for f in meta.get("unclassified_fields", []) if not f.get("required"))
        meta["optional_blanks"] = blanks
        # Give dependent controls and client-side validation a chance to update.
        await page.wait_for_timeout(500)
        if await _challenge(page): challenge_seen = True
        meta["prepared_values"] = prepared_values
        meta["prepared_at"] = db.now()
        if challenge_seen:
            meta["verification_required"] = True
        if errors and not (background or challenge_seen): raise RuntimeError("Some confidently mapped fields could not be verified: " + "; ".join(errors[:8]))
        # Verification, incomplete mappings, or a headless no-send run are
        # review-only. Record what was actually filled separately from drafts.
        incomplete = bool(errors or meta.get("missing_fields") or meta.get("required_unmapped_fields") or meta.get("validation_errors") or s["status"] not in ("INQUIRY_FORM_FOUND", "MANUAL_ACTION_REQUIRED"))
        if challenge_seen or (background and (incomplete or not c.get("show_browser"))):
            if errors or incomplete or challenge_seen:
                trace['attention_reason'] = ('verification_required' if challenge_seen else 'fill_failed' if errors else
                                             'required_fields_unresolved' if meta.get("missing_fields") or meta.get("required_unmapped_fields") else 'review_required')
                await _log_preparation_diagnostics(supplier_id, trace, RuntimeError("Preparation needs attention"))
            visible = bool(c.get("show_browser"))
            meta["preparation_errors"] = errors
            meta["review_session_open"] = visible
            if visible: meta["manual_tracking"] = "pending"
            meta["review_restore_status"] = "HUMAN_VERIFICATION_REQUIRED" if challenge_seen else s["status"]
            review_status = "HUMAN_VERIFICATION_REQUIRED" if challenge_seen else "PREPARATION_NEEDS_REVIEW" if visible else "MANUAL_ACTION_REQUIRED"
            reason = ("Human verification required; Bbot did not fill the verification field or click Send." if challenge_seen else
                      "Form requires review; Bbot did not click Send.")
            if errors: reason += " " + "; ".join(errors[:8])
            if meta.get("missing_fields") or meta.get("required_unmapped_fields"):
                reason += " Required fields remain unresolved."
            if visible:
                _PREPARED_SESSIONS[supplier_id] = {"playwright":pw,"browser":browser,"context":context,"page":page,"frame":frame,"form":form,
                                                   "fields":fields,"meta":meta,"campaign_id":c["id"],"review_only":True}
                stage = ("Preparation needs attention" if errors else "Prepared for human review") + "; visible browser remains open; Bbot did not click Send"
            else:
                await browser.close(); await pw.stop()
                stage = ("Preparation needs attention" if errors else "Prepared headlessly") + "; browser closed; human review needed; Bbot did not click Send"
            db.update_supplier(supplier_id, form_map=fields, status=review_status, stage=stage, error=reason[:600])
            if visible: await _enable_review_tracking(supplier_id, _PREPARED_SESSIONS[supplier_id])
            db.log(c["id"], f"{stage}. {reason}", "PREPARE", "WARNING", supplier_id)
            return db.get_supplier(supplier_id)
        _PREPARED_SESSIONS[supplier_id] = {"playwright":pw,"browser":browser,"context":context,"page":page,"frame":frame,
                                           "form":form,"meta":meta,"fields":fields,"prepared_values":prepared_values,
                                           "campaign_id":c["id"],"supplier_host":_host(s["website_url"]),"boxless_verified":boxless_verified,
                                           "retry_grant_token":_retry_grant_token(s, allow_review=not automatic and not background)}
        prepared_status = "PREPARED_FOR_REVIEW"
        prior_status = meta.pop("review_restore_status", None)
        meta["detected_status"] = (prior_status or "FORM_FOUND_NEEDS_REVIEW") if s["status"] == "MANUAL_ACTION_REQUIRED" else s["status"]
        # The detector may have observed a button disabled before filling.
        if meta.get("submit_button_selector") and int(meta.get("submit_button_index", -1)) >= 0:
            button = form.locator(meta["submit_button_selector"]).nth(int(meta["submit_button_index"]))
            meta["submit_button_enabled"] = bool(await button.count() and await button.is_visible() and await button.is_enabled())
        meta["prepared_at"] = db.now()
        meta["prepared_values"] = prepared_values
        stage = "Prepared for authorized automatic validation" if automatic else "Prepared in visible browser; stays open until you close it or approve sending"
        if c.get("show_browser"):
            meta["review_session_open"] = True
            meta["manual_tracking"] = "pending"
        db.update_supplier(supplier_id, form_map=fields, status=prepared_status, stage=stage, error="")
        if c.get("show_browser"): await _enable_review_tracking(supplier_id, _PREPARED_SESSIONS[supplier_id])
        db.log(c["id"], "Campaign-specific values filled; no Send control has been clicked." if automatic else "Campaign-specific contact and inquiry values were filled in the visible supplier form. The browser remains open for review; no Send control was clicked.", "PREPARE", supplier_id=supplier_id)
        return db.get_supplier(supplier_id)
    except Exception as exc:
        await _log_preparation_diagnostics(supplier_id, trace, exc)
        status = "HUMAN_VERIFICATION_REQUIRED" if challenge_seen or "verification" in str(exc).lower() else s["status"]
        if challenge_seen and "verification" not in str(exc).lower():
            exc = RuntimeError(f"Human verification is present; form could not be safely prepared: {exc}")
        review_session = {"playwright":pw,"browser":browser,"context":locals().get("context"),"page":page,"campaign_id":c["id"],"review_only":True}
        if (not automatic and (not background or c.get("show_browser")) or automatic and c.get("show_browser") and challenge_seen) and _prepared_session_is_open(review_session):
            # Keep a visible window for inspection, but never allow this session to submit.
            meta["review_restore_status"] = status
            meta["review_session_open"] = True
            candidate_form, candidate_frame = locals().get("form"), locals().get("frame")
            if candidate_form is not None and candidate_frame is not None:
                review_session.update(form=candidate_form, frame=candidate_frame, fields=fields, meta=meta)
            else:
                meta["manual_tracking"] = "unavailable"
            _PREPARED_SESSIONS[supplier_id] = review_session
            db.update_supplier(supplier_id, form_map=fields, status="HUMAN_VERIFICATION_REQUIRED" if status == "HUMAN_VERIFICATION_REQUIRED" and (automatic or background) else "PREPARATION_NEEDS_REVIEW", error=str(exc)[:600], stage="Preparation stopped; browser remains open for inspection, sending blocked")
            if candidate_form is not None and candidate_frame is not None:
                await _enable_review_tracking(supplier_id, review_session)
            db.log(c["id"], f"Form preparation stopped; browser left open for inspection and sending blocked: {exc}", "PREPARE", "WARNING", supplier_id)
            return db.get_supplier(supplier_id)
        _PREPARED_SESSIONS.pop(supplier_id, None)
        if browser:
            try: await browser.close()
            except Exception: pass
        if pw:
            try: await pw.stop()
            except Exception: pass
        db.update_supplier(supplier_id, form_map=fields, status=status, error=str(exc)[:600], stage="Preparation stopped; review browser is unavailable")
        db.log(c["id"], f"Form preparation stopped: {exc}", "PREPARE", "WARNING", supplier_id)
        raise



async def _live_form_issues(form, fields: dict) -> list[str]:
    """Inspect live visible required/validation signals without triggering submit.

    This is deliberately conservative: an unmapped non-empty dropdown may be a
    website default rather than the buyer's choice and must not be guessed.
    """
    mappings = [{"selector": f["selector"], "index": int(f.get("index", 0))}
                for role, f in fields.items() if not role.startswith("__") and f.get("selector")]
    return await form.evaluate(r"""(root, mappings) => {
        const visible = e => { const s=getComputedStyle(e), r=e.getBoundingClientRect();
            return e.isConnected && s.display!=='none' && s.visibility!=='hidden' && Number(s.opacity)!==0 && r.width>1 && r.height>1; };
        const text = e => (e.innerText || e.textContent || '').replace(/\s+/g,' ').trim();
        const label = e => [...(e.labels || [])].map(text).join(' ') || e.getAttribute('aria-label') || e.name || e.id || e.tagName.toLowerCase();
        const requiredMarker = e => [...(e.labels || [])].filter(visible).some(l => /(^\s*\*|\*\s*$|\(\s*(?:\*|required)\s*\)|\brequired\b)/i.test(text(l)));
        const issues = [];
        const deep = (node, selector) => {
            const result = [...node.querySelectorAll(selector)];
            for (const child of node.querySelectorAll('*')) if (child.shadowRoot) result.push(...deep(child.shadowRoot, selector));
            return result;
        };
        // Resolve saved scope indexes only in the light DOM; shadow controls
        // remain conservatively unmapped if their identity cannot be proven.
        const mapped = new Set(mappings.map(x => root.querySelectorAll(x.selector)[x.index]).filter(Boolean));
        for (const e of deep(root, 'input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]),textarea,select,[contenteditable="true"],[role="textbox"]')) {
            if (!visible(e) || e.disabled || e.getAttribute('aria-disabled')==='true') continue;
            const type=(e.type || '').toLowerCase();
            const empty = type==='radio' && e.name ? !deep(root, 'input[type="radio"]').some(r => r.name===e.name && r.checked) : type==='checkbox' || type==='radio' ? !e.checked : !(e.value ?? e.textContent ?? '').trim();
            const required=e.required || e.getAttribute('aria-required')==='true' || requiredMarker(e);
            if (required && empty) issues.push('Required field is empty: '+label(e));
            else if (e.matches(':invalid') || e.getAttribute('aria-invalid')==='true') issues.push('Invalid field: '+label(e));
            const hasValue = type==='checkbox' || type==='radio' ? e.checked : !!(e.value ?? e.textContent ?? '').trim();
            if (!mapped.has(e) && hasValue) issues.push('Unmapped field has a value that was not chosen by the campaign: '+label(e));
        }
        for (const e of deep(root, '[role="alert"], [aria-live="assertive"], .error, .field-error, .validation-error, .invalid-feedback')) {
            if (visible(e) && text(e)) issues.push('Visible validation message: '+text(e).slice(0,200));
        }
        return [...new Set(issues)].slice(0,20);
    }""", mappings)

@timing.timed("Send checks and click workflow (delivery not verified)", supplier_arg=0)
async def submit_one(supplier_id: int, *, automatic: bool = False):
    """Recheck a prepared form, claim and click at most once, and never auto-retry."""
    s = db.get_supplier(supplier_id)
    if not s: raise ValueError("Supplier record not found")
    c = db.campaign(s["campaign_id"])
    if not c or not c["submission_authorized"]: raise PermissionError("Campaign-level external submission authorization is not enabled")
    if automatic and (not c.get("auto_submit_authorized") or c.get("state") != "RUNNING"):
        raise PermissionError("Automatic sending is not authorized for an active campaign")
    if s["status"] != "PREPARED_FOR_REVIEW":
        raise ValueError(f"Supplier must be prepared and reviewed before sending (status: {s['status']}); submissions are never retried")
    reviewed_meta = (s.get("form_map") or {}).get("__form__", {})
    if reviewed_meta.get("detected_status") != "INQUIRY_FORM_FOUND" or reviewed_meta.get("validation_errors") or reviewed_meta.get("missing_fields") or reviewed_meta.get("required_unmapped_fields"):
        raise ValueError("The detected form is not send-ready; unresolved mappings, required values, or validation issues remain")
    lock = _prepared_lock(supplier_id)
    async with lock:
        session = _PREPARED_SESSIONS.get(supplier_id)
        if not session or session.get("review_only") or not _prepared_session_is_open(session):
            raise ValueError("A live visible prepared browser session is required before approving a send; re-prepare the form")
        page, frame, form, meta, fields = session["page"], session["frame"], session["form"], session["meta"], session["fields"]
        clicked = False
        try:
            if await _challenge(page): raise RuntimeError("Human verification challenge appeared; no send was attempted")
            if not await form.count(): raise RuntimeError("Prepared inquiry form scope is no longer present")
            if session.get("boxless_verified"):
                # A locator can retarget after a DOM change; rescan and compare
                # the form and every scoped locator again immediately before send.
                latest = await InquiryFormDetector().detect(page, c)
                fresh = latest.get("fields") or {}
                if latest.get("status") != "INQUIRY_FORM_FOUND" or not _same_form_fingerprint(fields, fresh, same_locator=True):
                    raise RuntimeError("The boxless inquiry form changed or became ambiguous; sending stopped")
                selector = meta.get("form_selector") or ""
                if len([f for f in page.frames if f.url == meta.get("frame_url") and (f.name or "") == (meta.get("frame_name") or "")]) != 1:
                    raise RuntimeError("The boxless inquiry form frame is not unique")
                if selector != "form" and await frame.locator(selector).count() != 1:
                    raise RuntimeError("The boxless inquiry form selector is not unique")
                await _boxless_form_controls(form, fields, require_enabled_button=True)
            elif not await form.is_visible():
                raise RuntimeError("Prepared inquiry form is no longer visible")
            if _host(page.url) != session["supplier_host"] or not _same_supplier_site(frame.url, session["supplier_host"]):
                raise RuntimeError("The live supplier page or form frame changed host; sending stopped")
            live_action = await form.get_attribute("action") or frame.url
            live_destination = urljoin(frame.url, live_action)
            if meta.get("destination_safe_public_http") is not True:
                raise RuntimeError("The reviewed destination is not a public HTTP(S) URL")
            if not _safe_public_url(live_destination):
                raise RuntimeError("The live form action is unsafe; sending stopped")
            if not meta.get("destination_from_button") and urlparse(live_destination)._replace(fragment="").geturl() != urlparse(meta.get("destination_url", ""))._replace(fragment="").geturl():
                raise RuntimeError("The live form destination changed after review; sending stopped")
            if meta.get("required_unmapped_fields"):
                raise RuntimeError("Required fields remain unmapped or lack verified campaign values: " + "; ".join(meta["required_unmapped_fields"][:8]))
            if meta.get("missing_fields"):
                raise RuntimeError("Required inquiry values are missing or unverified: " + ", ".join(meta["missing_fields"]))
            for role, info in fields.items():
                if role.startswith("__") or not info.get("selector"): continue
                expected = session["prepared_values"].get(role, "")
                locator = form.locator(info["selector"]).nth(int(info.get("index", 0)))
                if not await locator.count():
                    if info.get("required") or role == "message" or expected:
                        raise RuntimeError(f"Prepared {role} field is no longer present")
                    continue
                if not await locator.is_visible() and (info.get("required") or role == "message" or expected):
                    raise RuntimeError(f"Prepared {role} field is no longer visible")
                try:
                    value = await locator.input_value(timeout=2000) if info.get("tag") in ("input", "textarea", "select") else await locator.inner_text(timeout=2000)
                except Exception as exc: raise RuntimeError(f"Cannot verify the live {role} field") from exc
                if value != expected: raise RuntimeError(f"The reviewed {role} field changed after preparation; review again before sending")
                if (info.get("tag") == "select" or info.get("type") in ("select", "select-one")) and expected:
                    labels = await locator.locator("option:checked").all_text_contents()
                    if len(labels) != 1 or labels[0].strip() != info.get("value"):
                        raise RuntimeError(f"The reviewed {role} dropdown label changed after preparation")
            invalid = form.locator(":invalid")
            if await invalid.count(): raise RuntimeError(f"The live form still has {await invalid.count()} required or invalid fields; nothing was sent")
            if not fields.get("message", {}).get("value") or session["prepared_values"].get("message") != build_inquiry_message(c):
                raise RuntimeError("The exact campaign inquiry message is missing or changed")
            if fields.get("email", {}).get("value") and not c.get("email_verified"):
                raise RuntimeError("The reply email is no longer verified")
            if fields.get("phone", {}).get("value") and not c.get("phone_verified"):
                raise RuntimeError("The phone is no longer verified")
            live_issues = await _live_form_issues(form, fields)
            if live_issues: raise RuntimeError("Live form needs attention: " + "; ".join(live_issues[:8]))
            if not meta.get("submit_supported"):
                raise RuntimeError("No supported, enabled inquiry submit control was validated")
            target_label = (meta.get("submit_label") or "").strip().casefold()
            button_selector = meta.get("submit_button_selector") or ""
            button_index = int(meta.get("submit_button_index", -1))
            if not button_selector or button_index < 0: raise RuntimeError("The detector did not save a unique scoped Send/Submit control")
            submit = form.locator(button_selector).nth(button_index)
            if not await submit.count() or not await submit.is_visible() or not await submit.is_enabled():
                raise RuntimeError("The reviewed Send/Submit control is no longer available and enabled")
            tag = await submit.evaluate("e=>e.tagName.toLowerCase()")
            typ = (await submit.get_attribute("type") or "").lower()
            if not ((tag == "button" and typ in ("", "submit", "button")) or (tag == "input" and typ in ("submit", "button"))):
                raise RuntimeError("The reviewed control is no longer a supported native submit button")
            label = ((await submit.inner_text(timeout=200)) if tag == "button" else (await submit.get_attribute("value") or ""))
            label = (label or await submit.get_attribute("aria-label") or "").strip().casefold()
            if not target_label or label != target_label: raise RuntimeError("The Send/Submit control label changed after review")
            button_action = await submit.get_attribute("formaction") or ""
            if button_action:
                button_destination = urljoin(frame.url, button_action)
                if not _safe_public_url(button_destination):
                    raise RuntimeError("The Send control now targets an unsafe destination")
                if urlparse(button_destination)._replace(fragment="").geturl() != urlparse(meta.get("destination_url", ""))._replace(fragment="").geturl():
                    raise RuntimeError("The Send control destination changed after review")
            if session.get("manual_monitor", {}).get("manual_seen"):
                raise RuntimeError("A manual Send click was observed; Bbot will not submit this inquiry")
            if session.get("manual_monitor"): session["manual_monitor"]["suppress"] = True
            # Durably claim immediately before the irreversible click. A crash after this point
            # is conservatively unconfirmed and cannot be retried automatically.
            with db.connect() as conn:
                condition = " AND EXISTS (SELECT 1 FROM campaigns c WHERE c.id=suppliers.campaign_id AND c.state='RUNNING' AND c.submission_authorized=1 AND c.auto_submit_authorized=1)" if automatic else " AND EXISTS (SELECT 1 FROM campaigns c WHERE c.id=suppliers.campaign_id AND c.submission_authorized=1)"
                # Existing attempts are permitted only under the one-use grant
                # bound to this prepared browser. A later ledger entry consumes it.
                retry_condition = """ OR (retry_unobserved=1 AND EXISTS (SELECT 1 FROM selected_retry_grants g
                    WHERE g.supplier_id=suppliers.id AND g.campaign_id=suppliers.campaign_id AND g.claimed=1 AND g.token=?
                    AND COALESCE(suppliers.submission_timestamp,'')=g.baseline_timestamp AND COALESCE(suppliers.submission_confirmation,'')=g.baseline_confirmation
                    AND NOT EXISTS (SELECT 1 FROM send_attempts a WHERE a.supplier_id=g.supplier_id AND a.id>g.baseline_attempt_id)"""
                if automatic:
                    retry_condition += " AND EXISTS (SELECT 1 FROM campaigns c, json_each(c.retry_selection) j WHERE c.id=suppliers.campaign_id AND c.state='RUNNING' AND j.value=suppliers.id)"
                retry_condition += "))"
                cur = conn.execute("""UPDATE suppliers SET status='SUBMISSION_UNCONFIRMED',submission_timestamp=CASE WHEN COALESCE(submission_timestamp,'')='' THEN ? ELSE submission_timestamp END,stage='Send attempted; outcome not yet known',updated_at=?
                    WHERE id=? AND status='PREPARED_FOR_REVIEW' AND ((COALESCE(submission_timestamp,'')='' AND NOT EXISTS (SELECT 1 FROM send_attempts WHERE supplier_id=suppliers.id)
                    AND lower(COALESCE(submission_confirmation,'')) NOT LIKE '%bbot send click completed%' AND lower(COALESCE(submission_confirmation,'')) NOT LIKE '%manual send click observed%')""" + retry_condition + ")" + condition, (db.now(), db.now(), supplier_id, session.get('retry_grant_token')))
                if cur.rowcount != 1: raise ValueError("Campaign stopped or authorization changed, or supplier was already attempted; no click was made")
                cur = conn.execute("INSERT INTO send_attempts(campaign_id,supplier_id,actor,click_state,outcome,timestamp) VALUES(?,?,'bbot','uncertain','unconfirmed',?)", (c["id"], supplier_id, db.now()))
                attempt_id = cur.lastrowid
            clicked = True
            with timing.measure("Send control click (delivery not verified)"):
                await submit.click(timeout=7000, no_wait_after=True)
            evidence = "Bbot Send click completed after required-field checks; delivery not verified."
            with db.connect() as conn:
                conn.execute("UPDATE send_attempts SET click_state='observed',outcome='clicked',confirmation=? WHERE id=?", (evidence, attempt_id))
                conn.execute("UPDATE suppliers SET status='SUBMITTED',submission_confirmation=?,stage='Send clicked; delivery not verified',updated_at=? WHERE id=?", (evidence, db.now(), supplier_id))
            db.log(c["id"], evidence, "SUBMIT", supplier_id=supplier_id)
            await _close_prepared_session(supplier_id)
        except Exception as exc:
            current = db.get_supplier(supplier_id)
            if current.get("status") == "SUBMITTED":
                db.log(c["id"], "This attempt will not be clicked again without a new explicit retry selection.", "SUBMIT", "WARNING", supplier_id)
                await _close_prepared_session(supplier_id)
            elif clicked or (current.get("submission_timestamp") and not _retry_override_active(current)
                             and not (not automatic and session.get('retry_grant_token') and session.get('retry_grant_token') == _retry_grant_token(current, allow_review=True))):
                db.update_supplier(supplier_id, status="SUBMISSION_UNCONFIRMED", error=str(exc)[:600], stage="Send outcome requires manual review")
                db.log(c["id"], f"Post-approval send outcome requires manual review; it will not be retried: {exc}", "SUBMIT", "ERROR", supplier_id)
                await _close_prepared_session(supplier_id)
            else:
                # No click occurred, so it is safe to require a fresh prepare/review; never silently send on retry.
                restore_status = ("HUMAN_VERIFICATION_REQUIRED" if "human verification" in str(exc).lower() else
                                  "MANUAL_ACTION_REQUIRED" if automatic else (meta.get("detected_status") or "INQUIRY_FORM_FOUND"))
                db.update_supplier(supplier_id, status=restore_status, error=str(exc)[:600], stage="Send checks stopped before click; manual attention required" if automatic else "Approval checks failed before click; review and prepare again")
                db.log(c["id"], f"Bbot send checks stopped before its submit click; manual site actions may not be fully tracked: {exc}", "SUBMIT", "WARNING", supplier_id)
                await _close_prepared_session(supplier_id)
        return db.get_supplier(supplier_id)


async def _wait_for_auto_campaign(campaign_id: str) -> bool:
    """Pause at safe checkpoints; stopping or withdrawing authorization prevents a click."""
    campaign = db.campaign(campaign_id)
    if campaign and campaign["state"] == "PAUSED" and campaign.get("auto_submit_authorized"):
        with timing.checkpoint_pause():
            while campaign and campaign["state"] == "PAUSED" and campaign.get("auto_submit_authorized"):
                await asyncio.sleep(1)
                campaign = db.campaign(campaign_id)
    return bool(campaign and campaign["state"] == "RUNNING" and campaign.get("submission_authorized") and campaign.get("auto_submit_authorized"))


@timing.timed("Automatic preparation and send workflow (delivery not verified)", supplier_arg=0)
async def automatic_submit_supplier(supplier_id: int):
    """Process one eligible supplier only under explicit campaign auto-send authorization."""
    supplier = db.get_supplier(supplier_id)
    if not supplier or supplier["status"] != "INQUIRY_FORM_FOUND" or (supplier.get("submission_timestamp") and not _retry_override_active(supplier)):
        return supplier
    campaign_id = supplier["campaign_id"]
    if not await _wait_for_auto_campaign(campaign_id): return supplier
    try:
        prepared = await prepare_one(supplier_id, automatic=True)
        if prepared["status"] in ("HUMAN_VERIFICATION_REQUIRED", "PREPARATION_NEEDS_REVIEW"):
            return prepared  # No Send click: verification/review is for a person.
        if prepared["status"] != "PREPARED_FOR_REVIEW":
            raise RuntimeError("The form could not be prepared for automatic submission")
        if not await _wait_for_auto_campaign(campaign_id):
            await _close_prepared_session(supplier_id)
            current = db.get_supplier(supplier_id)
            if current and current["status"] == "PREPARED_FOR_REVIEW":
                db.update_supplier(supplier_id, status="INQUIRY_FORM_FOUND", stage="Campaign stopped before send; no Bbot click was made")
            return db.get_supplier(supplier_id)
        return await submit_one(supplier_id, automatic=True)
    except Exception as exc:
        current = db.get_supplier(supplier_id)
        if current and current["status"] not in ("SUBMITTED", "SUBMISSION_UNCONFIRMED") and (not current.get("submission_timestamp") or _retry_override_active(current)):
            await _close_prepared_session(supplier_id)
            status = "HUMAN_VERIFICATION_REQUIRED" if current["status"] == "HUMAN_VERIFICATION_REQUIRED" else "MANUAL_ACTION_REQUIRED"
            db.update_supplier(supplier_id, status=status, error=str(exc)[:600], stage="Automatic preparation stopped; manual attention required")
            db.log(campaign_id, f"Automatic preparation stopped before sending; manual attention required: {exc}", "AUTO_SEND", "WARNING", supplier_id)
        return db.get_supplier(supplier_id)


async def prepare_discovered_supplier(supplier_id: int):
    """Prepare a newly detected safe form, irrespective of browser/send settings."""
    supplier = db.get_supplier(supplier_id)
    if not supplier or (supplier.get("submission_timestamp") and not _retry_override_active(supplier)): return supplier
    campaign_id = supplier["campaign_id"]
    if not await _preparation_can_continue(campaign_id): return supplier
    campaign = db.campaign(campaign_id)
    meta = (supplier.get("form_map") or {}).get("__form__", {})
    if (meta.get("score", 0) < 80 or not meta.get("form_selector") or
            not (supplier.get("form_map") or {}).get("message", {}).get("selector")):
        if supplier["status"] == "HUMAN_VERIFICATION_REQUIRED":
            db.update_supplier(supplier_id, stage="Verification blocks form preparation or no high-confidence inquiry form was found")
        return db.get_supplier(supplier_id)
    if supplier["status"] == "INQUIRY_FORM_FOUND" and campaign.get("auto_submit_authorized") and campaign.get("submission_authorized"):
        result = await automatic_submit_supplier(supplier_id)
        campaign = db.campaign(campaign_id)
        if not (result and result.get("status") == "INQUIRY_FORM_FOUND" and (not result.get("submission_timestamp") or _retry_override_active(result)) and
                campaign and campaign.get("state") == "RUNNING" and
                not (campaign.get("auto_submit_authorized") and campaign.get("submission_authorized"))):
            return result
        # Authorization may be revoked while waiting to send. Preparation itself
        # is still requested, but must now follow the no-send review path.
    try:
        return await prepare_one(supplier_id, background=True)
    except Exception as exc:
        current = db.get_supplier(supplier_id)
        if current and (not current.get("submission_timestamp") or _retry_override_active(current)):
            status = "HUMAN_VERIFICATION_REQUIRED" if current["status"] == "HUMAN_VERIFICATION_REQUIRED" else "MANUAL_ACTION_REQUIRED"
            db.update_supplier(supplier_id, status=status, error=str(exc)[:600], stage="Form could not be safely prepared; manual attention required")
            db.log(campaign_id, f"Form preparation stopped before any send; manual attention required: {exc}", "PREPARE", "WARNING", supplier_id)
        return db.get_supplier(supplier_id)
