from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from urllib.parse import quote_plus, urljoin, urlparse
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


def _profile_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return _is_mic(url) and any(word in path for word in ("company/", "company-", "company_", "company_profile", "supplier/", "supplier-", "supplier_", "showroom/", "catalog/"))


def _public_email(page_text: str) -> str:
    import re
    found = re.findall(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", page_text)
    return next((x for x in found if not any(t in x.lower() for t in ("example.", "@domain.com"))), "")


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


async def _click_contact(page) -> bool:
    # Semantic text/accessible labels first; only choose actual anchor/button controls.
    candidates = page.locator("a,button,[role=button]")
    count = min(await candidates.count(), 500)
    for i in range(count):
        el = candidates.nth(i)
        try:
            text = re.sub(r"\s+", " ", (await el.inner_text(timeout=500)).strip()).lower()
            aria = (await el.get_attribute("aria-label") or "").lower()
            if ("contact us" in text or "contact supplier" in text or "contact us" in aria) and await el.is_visible():
                await el.click(timeout=5000)
                try: await page.wait_for_load_state("domcontentloaded", timeout=10000)
                except PlaywrightTimeout: pass
                return True
        except Exception: continue
    return False


async def _external_site(page) -> str:
    # Prefer explicit website links; reject marketplaces, social networks and directory domains.
    excluded = ("made-in-china.com", "facebook.com", "linkedin.com", "youtube.com", "instagram.com", "twitter.com", "whatsapp.com", "alibaba.com", "globalsources.com")
    links = page.locator("a[href^='http']")
    matches = []
    for i in range(min(await links.count(), 700)):
        el = links.nth(i)
        try:
            href = await el.get_attribute("href") or ""
            text = re.sub(r"\s+", " ", (await el.inner_text(timeout=300)).strip()).lower()
            text += " " + " ".join(((await el.get_attribute("aria-label")) or "", (await el.get_attribute("title")) or "")).lower()
            host = _host(href)
            if not host or not _safe_public_url(href) or _is_mic(href) or any(x in host for x in excluded): continue
            if any(k in text for k in ("website", "visit our", "company site", "official site", "web site")):
                matches.insert(0, href)
            elif re.fullmatch(r"(?:www\.)?[\w.-]+\.(?:com|net|org|cn|co|biz|io)(?:/.*)?", text):
                matches.append(href)
        except Exception: continue
    return matches[0] if matches else ""


async def _form_map(page, c: dict) -> dict:
    """Choose a visible, same-domain business form and map only its labeled fields."""
    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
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
                await page.screenshot(path=f"data/{campaign_id}-search.png", full_page=False)
            except Exception as e:
                db.log(campaign_id, f"Made-in-China navigation failed: {e}", "SEARCH", "ERROR")
                db.set_campaign_state(campaign_id, "FAILED", str(e)); await browser.close(); return

            # Use site search form if available; URL-based search as a fallback.
            search = page.locator("input[type=search],input[name*=search i],input[placeholder*=search i],input[aria-label*=search i]").first
            try:
                if await search.count() and await search.is_visible():
                    await search.fill(search_term)
                    form = search.locator("xpath=ancestor::form[1]")
                    if await form.count(): await form.press("Enter")
                    else: await search.press("Enter")
                    try: await page.wait_for_load_state("domcontentloaded", timeout=15000)
                    except PlaywrightTimeout: pass
                else:
                    await _safe_goto(page, "https://www.made-in-china.com/products-search/hot-china-products/" + quote_plus(search_term) + ".html")
            except Exception as e:
                db.log(campaign_id, f"Search interaction error: {e}", "SEARCH", "ERROR")

            # Collect real links from loaded search result DOM, favor company/supplier profiles.
            links = page.locator("a[href^='http'],a[href^='/']")
            candidates = []
            for i in range(min(await links.count(), 1500)):
                el = links.nth(i)
                try:
                    href = await el.get_attribute("href") or ""
                    abs_url = urljoin(page.url, href).split("#")[0]
                    if not _profile_url(abs_url): continue
                    name = re.sub(r"\s+", " ", (await el.inner_text(timeout=350)).strip())
                    if len(name) < 3 or len(name) > 140: continue
                    if name.lower() in ("view more", "contact us", "products"): continue
                    candidates.append((name, abs_url))
                except Exception: continue
            unique = []
            seen = set()
            for name, url in candidates:
                key = url.rstrip("/").lower()
                if key in seen: continue
                seen.add(key); unique.append((name, url))
            # Extract plausible supplier links when URL patterns differ: explicit supplier link anchors on site results.
            if not unique:
                db.log(campaign_id, "No supplier profile links could be reliably extracted from the live search results. Check site availability, query restrictions, or a changed page layout.", "DISCOVERY", "WARNING")
            known_names = {re.sub(r"\W+", " ", s["name"].lower()).strip() for s in db.suppliers(campaign_id)}
            for name, url in unique[:max(c["target_count"] * 4, c["target_count"])]:
                normalized_name = re.sub(r"\W+", " ", name.lower()).strip()
                if normalized_name in known_names: continue
                known_names.add(normalized_name)
                try:
                    with db.connect() as conn:
                        cur = conn.execute("INSERT OR IGNORE INTO suppliers(campaign_id,name,profile_url,status,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                            (campaign_id, name, url, "DISCOVERED", "Discovered from live results", db.now(), db.now()))
                        if cur.rowcount: db.log(campaign_id, f"Discovered supplier: {name}", "DISCOVERY")
                except Exception: pass
            existing = db.suppliers(campaign_id)
            to_process = [s for s in existing if s["status"] in ("DISCOVERED", "PROFILE_OPENED", "CONTACT_PAGE_FOUND", "WEBSITE_FOUND", "FAILED") and s.get("attempts", 0) < 2]
            for supplier in to_process:
                c = db.campaign(campaign_id)
                while c and c["state"] == "PAUSED":
                    await asyncio.sleep(1); c = db.campaign(campaign_id)
                if not c or c["state"] == "STOPPED": break
                if len([s for s in db.suppliers(campaign_id) if s["status"] not in ("DISCOVERED", "PROFILE_OPENED")]) >= c["target_count"]: break
                sid = supplier["id"]
                try:
                    db.update_supplier(sid, status="PROFILE_OPENED", stage="Opening supplier profile", error="", attempts=supplier.get("attempts", 0) + 1)
                    db.log(campaign_id, f"Opening profile: {supplier['name']}", "PROFILE", supplier_id=sid)
                    await _safe_goto(page, supplier["profile_url"])
                    if await _challenge(page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected; no attempt to bypass.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on supplier profile", "PROFILE", "WARNING", sid); continue
                    clicked = await _click_contact(page)
                    if clicked:
                        # Some profiles open Contact Us in a popup/new tab.
                        if len(context.pages) > 1:
                            page = context.pages[-1]
                        contact_url = page.url
                        db.update_supplier(sid, status="CONTACT_PAGE_FOUND", contact_page_url=contact_url, stage="Contact page opened")
                    else:
                        contact_url = page.url
                        db.log(campaign_id, "No visible Contact Us control found; checking profile page for public website link", "CONTACT", "WARNING", sid)
                    profile_text = ""
                    try: profile_text = await page.locator("body").inner_text(timeout=2500)
                    except Exception: pass
                    public_email = _public_email(profile_text)
                    country_match = re.search(r"(?im)(?:country(?:\s*/\s*region)?|location)\s*[:：]\s*([A-Za-z][A-Za-z .-]{1,45})", profile_text)
                    supplier_country = country_match.group(1).strip()[:100] if country_match else ""
                    website = await _external_site(page)
                    # If contact navigation led nowhere, scan supplier profile too.
                    if not website and contact_url != supplier["profile_url"]:
                        await page.go_back(wait_until="domcontentloaded", timeout=15000)
                        website = await _external_site(page)
                    if not website:
                        db.update_supplier(sid, status="WEBSITE_NOT_FOUND", contact_page_url=contact_url, contact_email=public_email, country=supplier_country, stage="Official website unavailable")
                        db.log(campaign_id, "No qualifying external official website link found", "WEBSITE", "WARNING", sid); continue
                    website = urljoin(website, "")
                    duplicate = next((other for other in db.suppliers(campaign_id) if other["id"] != sid and other["website_url"] and _host(other["website_url"]) == _host(website) and other["status"] in ("INQUIRY_FORM_FOUND", "READY_FOR_SUBMISSION", "SUBMISSION_UNCONFIRMED", "SUBMITTED")), None)
                    if duplicate:
                        db.update_supplier(sid, status="SKIPPED", website_url=website, contact_page_url=contact_url, error=f"Duplicate official website already recorded for supplier #{duplicate['id']}", stage="Duplicate supplier skipped")
                        db.log(campaign_id, f"Duplicate website; skipping outreach because supplier record #{duplicate['id']} already has an inquiry", "DEDUPLICATION", "WARNING", sid)
                        continue
                    db.update_supplier(sid, status="WEBSITE_FOUND", website_url=website, contact_page_url=contact_url, contact_email=public_email, country=supplier_country, stage="Official website found")
                    db.log(campaign_id, f"Official website candidate found: {website}", "WEBSITE", supplier_id=sid)
                    await _safe_goto(page, website)
                    if _is_mic(page.url):
                        raise RuntimeError("External website redirected back to Made-in-China; rejecting as non-official link")
                    if await _challenge(page):
                        db.update_supplier(sid, status="HUMAN_VERIFICATION_REQUIRED", error="Human verification challenge detected on supplier website.", stage="Verification required")
                        db.log(campaign_id, "Human verification required on supplier website", "WEBSITE", "WARNING", sid); continue
                    homepage = page.url
                    # Inspect semantic navigation links before falling back to forms on homepage.
                    nav = page.locator("a[href]")
                    contact_links = []
                    for i in range(min(await nav.count(), 500)):
                        el = nav.nth(i)
                        try:
                            text = (await el.inner_text(timeout=200)).strip().lower()
                            href = await el.get_attribute("href") or ""
                            if any(term in text for term in ("contact", "inquiry", "enquiry", "get a quote", "request a quote", "sales")):
                                u = urljoin(homepage, href)
                                if _host(u) == _host(homepage): contact_links.append(u)
                        except Exception: continue
                    form_map = await _form_map(page, c)
                    form_url = homepage
                    if not any(k in form_map for k in ("message", "email")):
                        for u in dict.fromkeys(contact_links):
                            try:
                                await _safe_goto(page, u)
                                if _is_mic(page.url) or _host(page.url) != _host(homepage): continue
                                fm = await _form_map(page, c)
                                if len(fm) > len(form_map): form_map, form_url = fm, page.url
                                if "message" in fm and "email" in fm: break
                            except Exception: continue
                    if _is_mic(form_url) or _host(form_url) != _host(homepage):
                        raise RuntimeError("Contact form URL did not remain on the supplier domain")
                    email = ""
                    if "email" in form_map:
                        # The campaign email is our reply-to; public supplier email is recorded only if present in page text.
                        pass
                    found_form = "message" in form_map and bool(form_map["message"].get("selector"))
                    db.update_supplier(sid, website_url=website, contact_page_url=contact_url, inquiry_form_url=form_url,
                                       form_map=form_map, status="INQUIRY_FORM_FOUND" if found_form else "FORM_NOT_FOUND",
                                       stage="Inquiry form inspected" if found_form else "No suitable business form found")
                    if found_form:
                        db.log(campaign_id, f"Business form detected and field mapping saved for review ({len(form_map)} fields). No inquiry was submitted.", "FORM", supplier_id=sid)
                    else:
                        db.log(campaign_id, "No suitable business inquiry form detected; no other form was used", "FORM", "WARNING", sid)
                except Exception as e:
                    current = db.get_supplier(sid)
                    if current and current["status"] not in ("HUMAN_VERIFICATION_REQUIRED", "WEBSITE_NOT_FOUND", "FORM_NOT_FOUND"):
                        db.update_supplier(sid, status="FAILED", error=str(e)[:600], stage="Processing failed")
                    db.log(campaign_id, f"Supplier processing error: {e}", "ERROR", "ERROR", sid)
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
                    if any(w in text for w in ("send", "submit", "inquiry", "enquiry", "request quote", "get quote")):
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
