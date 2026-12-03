from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from urllib.parse import urljoin, urlparse
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

from . import db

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


async def _guard_route(route):
    if not _safe_public_url(route.request.url):
        await route.abort("blockedbyclient")
    else:
        await route.continue_()


def _profile_key(url: str) -> str:
    """Normalize a profile URL for re-identification, ignoring tracking query strings."""
    try:
        parsed = urlparse(url)
        return f"{_host(url)}{re.sub(r'/+', '/', parsed.path or '/').rstrip('/') or '/'}".casefold()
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
    custom = (c.get("inquiry_message") or "").strip()
    body = (f"Hello,\n\n{c.get('company') or 'Proxima Group'} represents a purchasing client interested in {c.get('product')}. Please share your quotation, product details, lead time, and applicable minimum order quantity.\n\n" + custom).strip()
    details = []
    if c.get("specs"): details.append(f"Specifications: {c['specs']}")
    if c.get("moq"): details.append(f"Target MOQ: {c['moq']}")
    if c.get("purchasing_info"): details.append(c["purchasing_info"])
    if c.get("requirements"): details.append(f"Supplier requirements to confirm: {c['requirements']}")
    if details: body += "\n\nPurchasing details:\n" + "\n".join(details)
    return body


async def _safe_goto(page, url: str):
    if not _safe_public_url(url): raise ValueError("Blocked non-public or non-HTTP(S) navigation target")
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try: await page.wait_for_load_state("networkidle", timeout=7000)
    except PlaywrightTimeout: pass


async def _click_exact_visible_text(page, text: str) -> bool:
    candidates = page.get_by_text(text, exact=True)
    for i in range(min(await candidates.count(), 30)):
        el = candidates.nth(i)
        try:
            if await el.is_visible() and await el.is_enabled():
                await el.click(timeout=5000)
                try: await page.wait_for_load_state("domcontentloaded", timeout=10000)
                except PlaywrightTimeout: pass
                return True
        except Exception: continue
    return False


def _supplier_name_from_link_text(text: str, aria: str = "") -> str:
    name = re.sub(r"\s+", " ", (text or aria or "").strip())
    lowered = name.casefold()
    if len(name) < 3 or len(name) > 180 or lowered.startswith(("http://", "https://")):
        return ""
    if any(action in lowered for action in ("contact now", "contact us", "contact supplier", "send inquiry", "view profile")):
        return ""
    return name


async def _supplier_result_rows(page) -> list[dict]:
    """Find supplier-name links on Supplier List; Contact Now controls are deliberately ignored."""
    anchors = page.locator("a[href]")
    rows, seen = [], set()
    for i in range(min(await anchors.count(), 1500)):
        anchor = anchors.nth(i)
        try:
            if not await anchor.is_visible(): continue
            href = urljoin(page.url, await anchor.get_attribute("href") or "")
            if not _profile_url(href): continue
            visible_name = (await anchor.inner_text(timeout=250)).strip()
            aria_name = await anchor.get_attribute("aria-label") or ""
            name = _supplier_name_from_link_text(visible_name, aria_name)
            if not name: continue
            ancestor = anchor
            sponsored = False
            for _ in range(5):
                ancestor = ancestor.locator("xpath=..")
                card_text = re.sub(r"\s+", " ", (await ancestor.inner_text(timeout=250)).strip()).lower()
                card_meta = " ".join((await ancestor.get_attribute("class") or "", await ancestor.get_attribute("aria-label") or "")).lower()
                if re.search(r"\b(sponsored|advertisement|promoted)\b", card_text + " " + card_meta):
                    sponsored = True
                    break
            if sponsored: continue
            parsed_profile = urlparse(href)
            profile_url = parsed_profile._replace(query="", fragment="").geturl().rstrip("/")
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


async def _click_and_resolve_page(page, context, locator):
    """Click exactly once; return a popup page if one opens, otherwise the current page."""
    previous_url = page.url
    previous_pages = set(context.pages)
    popup_page = None
    try:
        async with page.expect_popup(timeout=3500) as popup:
            await locator.click(timeout=7000)
        popup_page = await popup.value
    except PlaywrightTimeout:
        # The click already happened. Never click a second time just because no popup opened.
        pass
    if popup_page is None:
        new_pages = [candidate for candidate in context.pages if candidate not in previous_pages]
        if new_pages:
            popup_page = new_pages[-1]
    destination = popup_page or page
    if destination is page and page.url != previous_url:
        try: await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeout: pass
    elif popup_page:
        try: await popup_page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PlaywrightTimeout: pass
    return destination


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
    if not matches: return None, ""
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


async def _wait_for_external_destination(page, source_url: str, timeout: int = 12000) -> bool:
    try:
        await page.wait_for_url(lambda current: _is_external_supplier_website(current, source_url), wait_until="domcontentloaded", timeout=timeout)
    except PlaywrightTimeout:
        pass
    if _is_external_supplier_website(page.url, source_url):
        try: await page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightTimeout: pass
        return _is_external_supplier_website(page.url, source_url)
    return False


async def _open_external_supplier_website(page, context, control, website_href: str):
    """Click the exact Showroom-row Website control, then resolve its final external destination."""
    source_url = page.url
    destination = await _click_and_resolve_page(page, context, control)
    if await _wait_for_external_destination(destination, source_url):
        return destination

    # Some Made-in-China Website controls use a redirect.do URL that needs the contact
    # page as Referer, session cookies, and time for its HTTP/JavaScript redirect chain.
    # Retry only the href on the exact labeled Website control; never use the adjacent URL.
    href = urljoin(source_url, website_href or "")
    if website_href and _safe_public_url(href) and href.split("#", 1)[0] != source_url.split("#", 1)[0]:
        fallback = await context.new_page()
        try:
            await fallback.goto(href, wait_until="domcontentloaded", timeout=45000, referer=source_url)
            try: await fallback.wait_for_load_state("networkidle", timeout=7000)
            except PlaywrightTimeout: pass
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
    return bool(host and expected and (host == expected or host.endswith("." + expected) or expected.endswith("." + host)))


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


async def _form_map(page, c: dict) -> dict:
    """Choose a visible, same-domain business form and map only its labeled fields."""
    await page.wait_for_load_state("domcontentloaded", timeout=12000)
    try:
        await page.wait_for_selector("body", state="attached", timeout=5000)
    except PlaywrightTimeout:
        return {}
    await page.evaluate("window.scrollTo(0, Math.max(document.documentElement?.scrollHeight || 0, document.body?.scrollHeight || 0))")
    business_words = ("inquiry", "enquiry", "quote", "quotation", "product", "sales", "procurement", "wholesale", "supplier", "business")
    unrelated_words = ("career", "recruitment", "job application", "technical support", "customer service", "complaint", "return request")
    forms = page.locator("form")
    selected = None
    selected_selector = ""
    selected_score = -1
    for i in range(min(await forms.count(), 50)):
        form = forms.nth(i)
        try:
            if not await form.is_visible(): continue
            action = await form.get_attribute("action") or page.url
            action = urljoin(page.url, action)
            if _host(action) != _host(page.url): continue
            text = (await form.inner_text(timeout=400)).lower()
            attrs = " ".join(str(await form.get_attribute(x) or "") for x in ("id", "name", "class", "action")).lower()
            context = text + " " + attrs
            if any(w in context for w in unrelated_words) and not any(w in context for w in business_words): continue
            fields = form.locator("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
            count = min(await fields.count(), 100)
            hints=[]
            for j in range(count):
                el=fields.nth(j)
                hints.append(" ".join(str(await el.get_attribute(x) or "") for x in ("name","id","placeholder","aria-label","type")).lower())
            blob=context+" "+" ".join(hints)
            score=sum(1 for w in business_words if w in blob)+sum(2 for w in ("message","email","inquiry","enquiry","quote") if w in blob)
            if any(w in context for w in business_words): score += 3
            if score > selected_score:
                ident=await form.get_attribute("id") or ""
                name=await form.get_attribute("name") or ""
                if ident: selector=f"form[id={json.dumps(ident)}]"
                elif name: selector=f"form[name={json.dumps(name)}]"
                else: selector=f"form:nth-of-type({i+1})"
                selected,selected_selector,selected_score=form,selector,score
        except Exception: continue
    if selected is None: return {}
    fields = selected.locator("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
    found = {}
    vals = {
      "name": c.get("contact_name", ""), "company": c.get("company", "Proxima Group"),
      "email": c.get("reply_email", ""), "phone": c.get("phone", ""), "country": c.get("country", ""),
      "product": c.get("product", ""), "subject": f"Inquiry: {c.get('product','')}".strip(),
      "message": _message(c), "quantity": c.get("moq", "")
    }
    synonyms = {
      "name": ("name", "contact person", "full name"), "company": ("company", "organization", "business name"),
      "email": ("email", "e-mail"), "phone": ("phone", "telephone", "mobile", "tel"),
      "country": ("country", "nation"), "product": ("product", "item", "interested in"),
      "subject": ("subject", "topic"), "message": ("message", "inquiry", "enquiry", "comment", "requirement"),
      "quantity": ("quantity", "qty", "moq", "order volume")
    }
    count=min(await fields.count(),100)
    for i in range(count):
        el=fields.nth(i)
        try:
            if not await el.is_visible(): continue
            typ=(await el.get_attribute("type") or "text").lower()
            if typ in ("file","password","checkbox","radio","search","date"): continue
            ident=await el.get_attribute("id") or ""
            name=await el.get_attribute("name") or ""
            placeholder=await el.get_attribute("placeholder") or ""
            aria=await el.get_attribute("aria-label") or ""
            label=""
            if ident:
                labs=page.locator("label")
                label=await labs.evaluate_all("(els,id)=>{const x=els.find(e=>e.htmlFor===id);return x?x.innerText:''}", ident)
            if not label:
                try: label=await el.locator("xpath=ancestor::label").inner_text(timeout=300)
                except Exception: pass
            hint=" ".join((name,ident,placeholder,aria,label,typ)).lower()
            key=None
            for group,words in synonyms.items():
                if group not in found and any(w in hint for w in words): key=group; break
            if not key: continue
            tag=await el.evaluate("e=>e.tagName.toLowerCase()")
            if ident: selector=f"[id={json.dumps(ident)}]"
            elif name: selector=f"[name={json.dumps(name)}]"
            else:
                nth=await el.evaluate("e=>Array.from(e.parentElement.querySelectorAll(e.tagName.toLowerCase())).indexOf(e)+1")
                selector=f"{tag}:nth-of-type({nth})"
            found[key]={"selector":selector,"value":vals.get(key,""),"label":(label or placeholder or name or ident)[:120],"type":typ}
        except Exception: continue
    if not found: return {}
    # Keep form identity separate from mapped fields; submission is scoped to this form only.
    found["__form__"]={"selector":selected_selector,"score":selected_score}
    return found


async def _challenge(page) -> bool:
    try:
        text = (await page.locator("body").inner_text(timeout=2000)).lower()
    except Exception: return False
    return any(token in text for token in ("verify you are human", "security verification", "enter the code", "captcha", "one-time password", "otp verification", "sign in to continue", "log in to continue", "session expired"))


async def _save_screenshot(page, path: str, campaign_id: str, stage: str, supplier_id: int | None = None):
    """Screenshots are diagnostics; failure to capture one must not abort supplier navigation."""
    try:
        await page.screenshot(path=path, full_page=False, timeout=10000)
    except Exception as e:
        db.log(campaign_id, f"Diagnostic screenshot failed; continuing workflow: {e}", stage, "WARNING", supplier_id)


async def run_campaign(campaign_id: str):
    c = db.campaign(campaign_id)
    if not c: return
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=not c.get("show_browser", False))
            context = await browser.new_context(viewport={"width": 1440, "height": 1000}, locale="en-US")
            await context.route("**/*", _guard_route)
            page = await context.new_page()
            Path("data").mkdir(parents=True, exist_ok=True)
            search_term = " ".join(x for x in (c.get("product", ""), c.get("location", "")) if x).strip()
            db.log(campaign_id, f"Opening Made-in-China search for: {search_term}", "SEARCH")
            try:
                await _safe_goto(page, MIC)
                await _save_screenshot(page, f"data/{campaign_id}-search.png", campaign_id, "SEARCH")
            except Exception as e:
                db.log(campaign_id, f"Made-in-China navigation failed: {e}", "SEARCH", "ERROR")
                db.set_campaign_state(campaign_id, "FAILED", str(e)); await browser.close(); return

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
            await search.fill(search_term)
            if not await _click_exact_visible_text(page, "Search"):
                await search.press("Enter")
            try: await page.wait_for_load_state("domcontentloaded", timeout=15000)
            except PlaywrightTimeout: pass
            try: await page.wait_for_load_state("networkidle", timeout=7000)
            except PlaywrightTimeout: pass
            # Product-search results contain Supplier List; the dedicated supplier search can already show it.
            if not await _click_exact_visible_text(page, "Supplier List"):
                raise RuntimeError("Search completed, but the Supplier List tab was not found; no product advertisements were processed")
            try: await page.wait_for_load_state("domcontentloaded", timeout=12000)
            except PlaywrightTimeout: pass
            results_url = page.url
            await _save_screenshot(page, f"data/{campaign_id}-supplier-results.png", campaign_id, "DISCOVERY")
            discovered_rows = await _supplier_result_rows(page)
            db.log(campaign_id, f"Supplier List inspected: {len(discovered_rows)} visible supplier-name profile links found; Contact Now controls were ignored", "DISCOVERY")
            if not discovered_rows:
                db.log(campaign_id, "No visible supplier-name profile links were identified on Supplier List; no Contact Now buttons were used", "DISCOVERY", "WARNING")
            existing_suppliers = db.suppliers(campaign_id)
            existing_by_profile = {_profile_key(s["profile_url"]): s for s in existing_suppliers}
            for row in discovered_rows[:max(c["target_count"] * 4, c["target_count"])]:
                profile_key = _profile_key(row["profile_url"])
                if profile_key in existing_by_profile: continue
                with db.connect() as conn:
                    cur = conn.execute("INSERT OR IGNORE INTO suppliers(campaign_id,name,profile_url,status,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (campaign_id, row["name"], row["profile_url"], "DISCOVERED", "Supplier name/profile link discovered", db.now(), db.now()))
                    inserted = cur.rowcount
                if inserted:
                    db.log(campaign_id, f"Discovered supplier profile link: {row['name']}", "DISCOVERY")
            existing = db.suppliers(campaign_id)
            retryable_statuses = ("DISCOVERED", "PROFILE_OPENED", "CONTACT_PAGE_FOUND", "WEBSITE_FOUND", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "FAILED")
            to_process = []
            for candidate in existing:
                if candidate["status"] not in retryable_statuses or candidate.get("attempts", 0) >= 2: continue
                if not _safe_public_url(candidate["profile_url"]) or not _profile_url(candidate["profile_url"]):
                    db.update_supplier(candidate["id"], status="SKIPPED", error="Stored result URL is not a valid Made-in-China supplier profile; no Contact Now link was used", stage="Invalid supplier profile URL")
                    db.log(campaign_id, f"Skipped {candidate['name']}: result URL is not a supplier profile ({candidate['profile_url']})", "DISCOVERY", "WARNING", candidate["id"])
                    continue
                to_process.append(candidate)
            pending_supplier_ids = {s["id"] for s in to_process}
            listing_page = page
            for supplier in to_process:
                c = db.campaign(campaign_id)
                while c and c["state"] == "PAUSED":
                    await asyncio.sleep(1); c = db.campaign(campaign_id)
                if not c or c["state"] == "STOPPED": break
                finished = [s for s in db.suppliers(campaign_id) if s["status"] not in ("DISCOVERED", "PROFILE_OPENED") and s["id"] not in pending_supplier_ids]
                if len(finished) >= c["target_count"]: break
                sid = supplier["id"]
                try:
                    if listing_page.url != results_url:
                        await _safe_goto(listing_page, results_url)
                    profile_link = await _find_supplier_profile_link(listing_page, supplier)
                    if profile_link is None:
                        raise RuntimeError("Supplier name/profile link could not be re-identified on Supplier List; no Contact Now control will be used")
                    reset_route = supplier["status"] in ("WEBSITE_NOT_FOUND", "FORM_NOT_FOUND")
                    changes = {"status": "PROFILE_OPENED", "stage": "Clicking supplier name to open profile", "error": "", "attempts": supplier.get("attempts", 0) + 1}
                    if reset_route:
                        changes.update(contact_page_url="", website_url="", inquiry_form_url="", contact_details={}, contact_email="", country="")
                    db.update_supplier(sid, **changes)
                    db.log(campaign_id, f"Clicking supplier name/profile link for {supplier['name']}", "SUPPLIER_PROFILE", supplier_id=sid)
                    profile_page = await _open_supplier_profile(listing_page, context, profile_link, supplier, results_url)
                    if profile_page.url == results_url or not _is_mic(profile_page.url) or not _profile_url(profile_page.url):
                        raise RuntimeError(f"Supplier name link and its profile URL did not open a Made-in-China supplier profile; destination: {profile_page.url}")
                    if await _challenge(profile_page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected; no attempt to bypass.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on supplier profile", "SUPPLIER_PROFILE", "WARNING", sid); continue
                    await _save_screenshot(profile_page, f"data/{campaign_id}-supplier-{sid}-mic-profile.png", campaign_id, "SUPPLIER_PROFILE", sid)
                    contact_tab, contact_tab_href = await _supplier_contact_us_tab(profile_page)
                    if contact_tab is None:
                        raise RuntimeError("Exact Contact Us tab was not found in the supplier profile navigation; Contact Now was not used")
                    db.log(campaign_id, f"Clicking Contact Us tab on {supplier['name']} supplier profile (href: {contact_tab_href or '(tab control)'})", "MIC_CONTACT_US", supplier_id=sid)
                    contact_page = await _click_and_resolve_page(profile_page, context, contact_tab)
                    if not _is_mic(contact_page.url):
                        raise RuntimeError(f"Supplier profile Contact Us tab left the Made-in-China supplier pages unexpectedly: {contact_page.url}")
                    if await _challenge(contact_page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected; no attempt to bypass.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on supplier Contact Us page", "MIC_CONTACT_US", "WARNING", sid); continue
                    contact_url = contact_page.url
                    await _save_screenshot(contact_page, f"data/{campaign_id}-supplier-{sid}-mic-contact.png", campaign_id, "MIC_CONTACT_US", sid)
                    profile_text = ""
                    try: profile_text = await contact_page.locator("body").inner_text(timeout=2500)
                    except Exception: pass
                    public_email = _public_email(profile_text, (c.get("reply_email", ""),))
                    country_match = re.search(r"(?im)(?:country(?:\s*/\s*region)?|location)\s*[:：]\s*([A-Za-z][A-Za-z .-]{1,45})", profile_text)
                    supplier_country = country_match.group(1).strip()[:100] if country_match else ""
                    contact_details = _extract_contact_details(profile_text)
                    if public_email: contact_details["email"] = public_email
                    if supplier_country: contact_details["country"] = supplier_country
                    db.update_supplier(sid, status="CONTACT_PAGE_FOUND", contact_page_url=contact_url, contact_email=public_email,
                                       country=supplier_country, contact_details=contact_details, stage="Supplier Contact Us tab opened")
                    db.log(campaign_id, f"Supplier profile Contact Us page opened; captured {len(contact_details)} labeled public contact detail(s)", "CONTACT_DETAILS", supplier_id=sid)
                    website_control, website_href = await _official_website_link(contact_page)
                    if website_control is None:
                        db.update_supplier(sid, status="WEBSITE_NOT_FOUND", contact_page_url=contact_url, stage="External Website link not found")
                        db.log(campaign_id, "Exact Website link was not found in the Showroom row on the supplier profile's Contact Us page", "WEBSITE", "WARNING", sid)
                        continue
                    website_page = await _open_external_supplier_website(contact_page, context, website_control, website_href)
                    website = website_page.url
                    if not _is_external_supplier_website(website, contact_url):
                        db.update_supplier(sid, status="WEBSITE_NOT_FOUND", contact_page_url=contact_url, website_url="", stage="Website link did not resolve externally")
                        db.log(campaign_id, f"Clicked the exact Showroom-row Website control, but it did not resolve to an external supplier domain. Final URL: {website}; control href: {website_href or '(none)'}", "WEBSITE", "WARNING", sid)
                        continue
                    if not _safe_public_url(website): raise RuntimeError("Website link did not resolve to a safe public HTTP(S) website")
                    if await _challenge(website_page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", website_url=website, error="Human verification challenge detected on supplier website.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on supplier website", "WEBSITE", "WARNING", sid); continue
                    duplicate = next((other for other in db.suppliers(campaign_id) if other["id"] != sid and other["website_url"] and _host(other["website_url"]) == _host(website) and other["status"] in ("INQUIRY_FORM_FOUND", "READY_FOR_SUBMISSION", "SUBMISSION_UNCONFIRMED", "SUBMITTED")), None)
                    if duplicate:
                        db.update_supplier(sid, status="SKIPPED", website_url=website, contact_page_url=contact_url, error=f"Duplicate official website already recorded for supplier #{duplicate['id']}", stage="Duplicate supplier skipped")
                        db.log(campaign_id, f"Duplicate website; skipping outreach because supplier record #{duplicate['id']} already has an inquiry", "DEDUPLICATION", "WARNING", sid)
                        continue
                    db.update_supplier(sid, status="WEBSITE_FOUND", website_url=website, contact_page_url=contact_url, stage="External supplier website opened")
                    db.log(campaign_id, f"Clicked the labeled Website link and opened external site: {website}", "WEBSITE", supplier_id=sid)
                    homepage = website_page.url
                    if _is_mic(homepage): raise RuntimeError("Supplier website redirected back to Made-in-China")
                    await _save_screenshot(website_page, f"data/{campaign_id}-supplier-{sid}-official-home.png", campaign_id, "WEBSITE", sid)
                    business_link = await _business_contact_link(website_page, _host(homepage))
                    if business_link:
                        link_label = " ".join(((await business_link.inner_text(timeout=300)).strip(), await business_link.get_attribute("aria-label") or "", await business_link.get_attribute("title") or "")).strip()
                        db.log(campaign_id, f"Found supplier-site contact navigation control: {link_label or '(labeled control)'}", "OFFICIAL_CONTACT", supplier_id=sid)
                        form_page = await _click_and_resolve_page(website_page, context, business_link)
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
                        continue
                    if await _challenge(form_page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", website_url=website, contact_page_url=contact_url, inquiry_form_url=contact_form_url, error="Human verification challenge detected on contact page.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on official Contact Us page", "FORM", "WARNING", sid); continue
                    form_map = await _form_map(form_page, c)
                    found_form = "message" in form_map and bool(form_map["message"].get("selector"))
                    db.update_supplier(sid, website_url=website, contact_page_url=contact_url, inquiry_form_url=contact_form_url,
                                       form_map=form_map, status="INQUIRY_FORM_FOUND" if found_form else "FORM_NOT_FOUND",
                                       stage="Official inquiry form prepared for review" if found_form else "No suitable official inquiry form found")
                    if found_form:
                        await _save_screenshot(form_page, f"data/{campaign_id}-supplier-{sid}-inquiry-form.png", campaign_id, "FORM", sid)
                        db.log(campaign_id, f"Official Contact Us form detected and mapped ({len([k for k in form_map if not k.startswith('__')])} fields). No inquiry was submitted.", "FORM", supplier_id=sid)
                    else:
                        db.log(campaign_id, "No suitable business inquiry form detected on official Contact Us page; no form was submitted", "FORM", "WARNING", sid)
                except Exception as e:
                    current = db.get_supplier(sid)
                    if current and current["status"] not in ("HUMAN_VERIFICATION_REQUIRED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND", "SKIPPED"):
                        db.update_supplier(sid, status="FAILED", error=str(e)[:600], stage="Processing failed")
                    db.log(campaign_id, f"Supplier processing error: {e}", "ERROR", "ERROR", sid)
                finally:
                    pending_supplier_ids.discard(sid)
                    # Keep the Supplier List visible for the next supplier, closing only auxiliary pages.
                    for extra_page in list(context.pages):
                        if extra_page is not listing_page:
                            try: await extra_page.close()
                            except Exception: pass
                    if listing_page.url != results_url:
                        try: await _safe_goto(listing_page, results_url)
                        except Exception as restore_error:
                            db.log(campaign_id, f"Could not restore Supplier List after {supplier['name']}: {restore_error}", "RECOVERY", "ERROR", sid)
            await context.close(); await browser.close()
            c = db.campaign(campaign_id)
            if c and c["state"] not in ("STOPPED", "PAUSED"):
                db.set_campaign_state(campaign_id, "COMPLETED", "")
                db.log(campaign_id, "Supplier discovery and form preparation run finished. No forms were submitted by the discovery worker.", "COMPLETE")
    except Exception as e:
        try:
            if 'browser' in locals(): await browser.close()
        except Exception: pass
        db.log(campaign_id, f"Automation worker failed: {e}", "ENGINE", "ERROR")
        db.set_campaign_state(campaign_id, "FAILED", str(e))


async def submit_one(supplier_id: int):
    s = db.get_supplier(supplier_id)
    if not s: raise ValueError("Supplier record not found")
    c = db.campaign(s["campaign_id"])
    if not c or not c["submission_authorized"]: raise PermissionError("Campaign-level external submission authorization is not enabled")
    if s["status"] not in ("INQUIRY_FORM_FOUND", "READY_FOR_SUBMISSION"):
        raise ValueError(f"Supplier is not ready for a business inquiry (status: {s['status']}); unresolved submissions are never retried")
    # Claim the irreversible action with a conditional write to prevent two clicks/requests racing.
    with db.connect() as conn:
        cur = conn.execute("UPDATE suppliers SET status='SUBMISSION_UNCONFIRMED',stage='Submission reserved; outcome not yet known',updated_at=? WHERE id=? AND status IN ('INQUIRY_FORM_FOUND','READY_FOR_SUBMISSION')", (db.now(), supplier_id))
        if cur.rowcount != 1: raise ValueError("Submission is already in progress or its status changed; it will not be retried")
    db.log(c["id"], "User explicitly authorized submission for this supplier. Opening saved supplier inquiry form.", "SUBMIT", supplier_id=supplier_id)
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=not c.get("show_browser", False))
            context = await browser.new_context()
            await context.route("**/*", _guard_route)
            page = await context.new_page()
            await _safe_goto(page, s["inquiry_form_url"])
            if await _challenge(page):
                db.update_supplier(supplier_id, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification required before submission.", stage="Submission blocked")
                db.log(c["id"], "Verification challenge blocked submission", "SUBMIT", "WARNING", supplier_id)
                await browser.close(); return db.get_supplier(supplier_id)
            fields = s["form_map"]
            form_meta = fields.get("__form__", {})
            form_selector = form_meta.get("selector")
            if not form_selector:
                raise RuntimeError("Saved record has no scoped business inquiry form; no data was entered")
            form = page.locator(form_selector).first
            if not await form.count() or not await form.is_visible():
                raise RuntimeError("The previously inspected inquiry form is no longer present")
            if _host(page.url) != _host(s["website_url"]):
                raise RuntimeError("Supplier site redirected to a different domain; submission stopped for review")
            mapped_fields = {k:v for k,v in fields.items() if not k.startswith("__")}
            for field, info in mapped_fields.items():
                selector, value = info.get("selector"), info.get("value", "")
                if not selector or value is None or value == "": continue
                locator = form.locator(selector).first
                if not await locator.count() or not await locator.is_visible(): continue
                try:
                    if info.get("type") == "select": await locator.select_option(label=value, timeout=2500)
                    else: await locator.fill(value, timeout=2500)
                except Exception: continue
            if await _challenge(page):
                db.update_supplier(supplier_id, status="HUMAN_VERIFICATION_REQUIRED", error="Verification challenge appeared while preparing the form.", stage="Submission blocked")
                await browser.close(); return db.get_supplier(supplier_id)
            # Verify the message value was filled before making the one irreversible external action.
            msg = mapped_fields.get("message", {})
            if not msg.get("selector") or await form.locator(msg["selector"]).first.input_value() != msg.get("value", ""):
                raise RuntimeError("Inquiry message could not be verified in the live form; submission was not attempted")
            invalid = form.locator(":invalid")
            if await invalid.count():
                raise RuntimeError(f"The form has {await invalid.count()} invalid or required fields after preparation; submission was not attempted")
            before_text = (await page.locator("body").inner_text(timeout=3000)).lower()
            buttons = form.locator("button[type=submit],input[type=submit],button")
            submit = None
            for i in range(min(await buttons.count(), 100)):
                b = buttons.nth(i)
                try:
                    if not await b.is_visible(): continue
                    text = ((await b.inner_text(timeout=200)) + " " + (await b.get_attribute("value") or "")).lower()
                    if any(w in text for w in ("send", "submit", "inquiry", "enquiry", "request quote", "get quote", "get free quote", "free quote", "quote")):
                        submit = b; break
                except Exception: continue
            if submit is None: raise RuntimeError("No business inquiry submit button found; form was not submitted")
            if "email" not in mapped_fields or not mapped_fields["email"].get("value"):
                raise RuntimeError("The prepared form has no mapped reply-email field; submission was not attempted")
            # Persist intent immediately before the one irreversible click. Never auto-retry after this point.
            db.update_supplier(supplier_id, status="SUBMISSION_UNCONFIRMED", submission_timestamp=db.now(), stage="Submission attempted; awaiting response")
            db.log(c["id"], "Verified inquiry fields; clicking the scoped form submit control once", "SUBMIT", supplier_id=supplier_id)
            await submit.click(timeout=7000)
            try: await page.wait_for_load_state("domcontentloaded", timeout=12000)
            except PlaywrightTimeout: pass
            await page.wait_for_timeout(1500)
            text = (await page.locator("body").inner_text(timeout=3000)).lower()
            markers = ("thank you", "successfully submitted", "inquiry has been sent", "message has been sent", "thank you for your inquiry", "we will contact you")
            success = any(x in text and x not in before_text for x in markers)
            marker = next((x for x in markers if x in text and x not in before_text), "")
            confirmation = f"New visible confirmation text detected: {marker}" if success else "No new unambiguous success indicator observed; click was attempted but delivery is unconfirmed"
            if success:
                await page.screenshot(path=f"data/{c['id']}-supplier-{supplier_id}-confirmation.png", full_page=True)
            db.update_supplier(supplier_id, status="SUBMITTED" if success else "SUBMISSION_UNCONFIRMED", submission_confirmation=confirmation, stage="Submission verified" if success else "Submission unconfirmed")
            db.log(c["id"], confirmation, "VERIFY", "INFO" if success else "WARNING", supplier_id)
            await browser.close()
    except Exception as e:
        try:
            if 'browser' in locals(): await browser.close()
        except Exception: pass
        # Do not retry: if click may have occurred, preserve unconfirmed state to avoid duplicates.
        current = db.get_supplier(supplier_id)
        status = "SUBMISSION_UNCONFIRMED" if current and current["submission_timestamp"] else "FAILED"
        db.update_supplier(supplier_id, status=status, error=str(e)[:600], stage="Submission outcome requires review")
        db.log(c["id"], f"Submission processing error: {e}", "SUBMIT", "ERROR", supplier_id)
    return db.get_supplier(supplier_id)
