"""Lightweight DOM-based discovery and validation for supplier inquiry forms.

This module deliberately separates candidate discovery from submission. It never
fills fields or clicks a submit control; it only inspects accessible, visible DOM.
"""
from __future__ import annotations

import asyncio
import ipaddress
import re
from urllib.parse import urlparse, urljoin

from playwright.async_api import TimeoutError as PlaywrightTimeout

from .form_utils import build_inquiry_message



def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _safe_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".lan", ".home", ".test")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True
    except Exception:
        return False


# A deep DOM walk includes open shadow roots. Closed roots are intentionally not
# traversed; the browser does not expose their internals to page JavaScript.
_DOM_SCAN = r"""() => {
 const deep = (root, selector) => {
   const out=[];
   const visit=node=>{
     if (!node) return;
     if (node.querySelectorAll) {
       for (const el of node.querySelectorAll('*')) {
         try { if (el.matches(selector)) out.push(el); } catch (_) {}
         if (el.shadowRoot) visit(el.shadowRoot);
       }
     }
   };
   visit(root); return out;
 };
 const visible = el => {
   if (!el || !el.isConnected) return false;
   const s=getComputedStyle(el), r=el.getBoundingClientRect();
   return s.display!=='none' && s.visibility!=='hidden' && Number(s.opacity)!==0 && r.width>1 && r.height>1;
 };
 const allFields=deep(document, 'input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="reset"]),textarea,select,[contenteditable="true"],[role="textbox"]');
 const buttons=deep(document, 'button,input[type="submit"],input[type="button"],[role="button"],a[role="button"]');
 const forms=deep(document, 'form');
 const shownFields=allFields.filter(visible);
 const shownButtons=buttons.filter(visible);
 const fieldSelector=el=>{
   const tag=el.tagName.toLowerCase();
   if (el.id) return '[id='+JSON.stringify(el.id)+']';
   if (el.matches('[contenteditable="true"]')) return '[contenteditable="true"]';
   if (el.matches('[role="textbox"]')) return '[role="textbox"]';
   if (el.getAttribute('name')) return tag+'[name='+JSON.stringify(el.getAttribute('name'))+']';
   return tag;
 };
 const submitSelectorFor=el=>{
   if (el.id) return '#'+CSS.escape(el.id);
   const tag=el.tagName.toLowerCase(), type=attr(el,'type').toLowerCase();
   if (tag==='input') return 'input[type='+JSON.stringify(type)+']';
   if (tag==='button') return type ? 'button[type='+JSON.stringify(type)+']' : 'button:not([type])';
   return tag;
 };
 const nthIndex=(list, el)=>list.indexOf(el);
 const rootOf=el=>el.getRootNode();
 const parentOf=el=>el.parentElement || (rootOf(el).host || null);
 const ancestors=el=>{const a=[];let n=el;for(let i=0;n&&i<9;i++,n=parentOf(n))a.push(n);return a};
 const textOf=el=>{
   try { return (el.innerText || el.textContent || '').replace(/\s+/g,' ').trim().slice(0,1800); }
   catch (_) { return ''; }
 };
 const attr=(el,k)=>el.getAttribute(k)||'';
 const fieldInfo=el=>{
   const root=rootOf(el);
   const labels=[];
   try { for (const l of (el.labels||[])) if (textOf(l)) labels.push(textOf(l)); } catch (_) {}
   const labelledBy=attr(el,'aria-labelledby').split(/\s+/).filter(Boolean);
   const describedBy=attr(el,'aria-describedby').split(/\s+/).filter(Boolean);
   for (const id of [...labelledBy,...describedBy]) {
     let label='';
     try { label=(root.getElementById && root.getElementById(id)) || document.getElementById(id); } catch (_) {}
     if (label && textOf(label)) labels.push(textOf(label));
   }
   try { const l=el.closest('label'); if(l&&textOf(l)) labels.push(textOf(l)); } catch (_) {}
   const parent=el.parentElement;
   const nearby=parent ? textOf(parent) : '';
   const tag=el.tagName.toLowerCase();
   const type=(attr(el,'type') || (tag==='textarea'?'textarea':tag==='select'?'select':'text')).toLowerCase();
   const selector=fieldSelector(el);
   const allOfType=deep(document, selector);
   return {
     tag, type, role:attr(el,'role'), contenteditable:attr(el,'contenteditable')==='true', selector, index:nthIndex(allOfType,el),
     id:attr(el,'id'), name:attr(el,'name'), placeholder:attr(el,'placeholder'),
     aria_label:attr(el,'aria-label'), aria_labelledby:attr(el,'aria-labelledby'), aria_describedby:attr(el,'aria-describedby'),
     title:attr(el,'title'), labels:[...new Set(labels)].slice(0,4), nearby,
     required:!!el.required || attr(el,'aria-required')==='true',
     enabled:!el.disabled && attr(el,'aria-disabled')!=='true',
     readonly:!!el.readOnly || attr(el,'contenteditable')==='false',
     position:shownFields.indexOf(el)
   };
 };
 const candidates=new Set(forms.filter(form=>shownFields.some(field=>form===field || form.contains(field))));
 for (const group of deep(document,'[role="form"],fieldset')) {
   if (shownFields.some(field=>group===field || group.contains(field))) candidates.add(group);
 }
 for (const field of shownFields) {
   for (const node of ancestors(field)) {
     if (!node || !node.matches || node.matches('html,body')) continue;
     const fs=shownFields.filter(x=>node===x || node.contains(x));
     if (fs.length<2 || fs.length>30) continue;
     const bs=shownButtons.filter(x=>node===x || node.contains(x));
     const hasArea=fs.some(x=>x.tagName==='TEXTAREA' || x.getAttribute('contenteditable')==='true' || x.getAttribute('role')==='textbox');
     const contactSignal=/contact|inquiry|enquiry|quote|quotation|sales|send message/i.test(textOf(node));
     const sendControl=bs.some(b=>/send|submit|inquiry|enquiry|quote|message/i.test((textOf(b)+' '+attr(b,'aria-label')+' '+attr(b,'value')).trim()));
     if (fs.length>=3 || (fs.length>=2 && (bs.length>0 || hasArea)) ||
         (fs.length===1 && bs.length>0 && sendControl && (hasArea || contactSignal))) candidates.add(node);
   }
 }
 const selectorForRoot=(node, all)=>{
   const id=attr(node,'id');
   if (id) return {css:'#'+CSS.escape(id), index:0};
   const name=attr(node,'name');
   if (name && node.tagName==='FORM') return {css:'form[name='+JSON.stringify(name)+']', index:0};
   if (node.tagName==='FORM') return {css:'form', index:nthIndex(all,node)};
   // Deterministic DOM path for a JS-driven inquiry group without a form tag.
   const parts=[]; let cur=node;
   while (cur && cur.nodeType===1 && cur!==document.documentElement) {
     let i=1, prev=cur.previousElementSibling;
     while(prev){if(prev.tagName===cur.tagName)i++;prev=prev.previousElementSibling;}
     parts.unshift(cur.tagName.toLowerCase()+':nth-of-type('+i+')'); cur=cur.parentElement;
   }
   return {css:parts.length?'html > '+parts.join(' > '):'', index:0};
 };
 const candidateRows=[];
 const formIndex=el=>nthIndex(forms,el);
 for (const root of candidates) {
   const nearestForm=root.tagName==='FORM' ? root : (root.closest ? root.closest('form') : null);
   if (nearestForm && root!==nearestForm) continue;
   if (root.tagName!=='FORM' && deep(root,'form').length) continue;
   const scope=nearestForm || root;
   const fs=shownFields.filter(x=>scope===x || scope.contains(x));
   const bs=shownButtons.filter(x=>scope===x || scope.contains(x));
   if (!fs.length) continue;
   const form=nearestForm;
   const actionOwner=form || root;
   let action=attr(actionOwner,'action');
   const sendCandidates=bs.filter(b=>/send|submit|inquiry|enquiry|quote|request|message|contact\s+us/i.test((textOf(b)+' '+attr(b,'aria-label')+' '+attr(b,'value')).trim()));
   const submitButton=sendCandidates.find(b=>!b.disabled && attr(b,'aria-disabled')!=='true') || sendCandidates[0];
   const destinationFromButton=!!(submitButton && attr(submitButton,'formaction'));
   if (destinationFromButton) action=attr(submitButton,'formaction');
   let destination='';
   try { destination=new URL(action || location.href, location.href).href; } catch (_) { destination=''; }
   const formSelector=selectorForRoot(form || root,forms);
   const rootText=[textOf(root),attr(root,'aria-label'),attr(root,'title'),attr(root,'name'),attr(root,'class'),attr(root,'role')].filter(Boolean).join(' ').slice(0,2200);
   candidateRows.push({
     conventional:!!form, form_selector:formSelector.css, form_index:formSelector.index,
     root_tag:root.tagName.toLowerCase(), root_id:attr(root,'id'),
     context:rootText, action, destination, destination_from_button:destinationFromButton,
     fields:fs.map((el,position)=>{const info=fieldInfo(el);info.group_position=position;info.group_field_count=fs.length;info.scope_index=allFields.filter(x=>(scope===x || scope.contains(x)) && fieldSelector(x)===info.selector).indexOf(el);return info;}),
     buttons:bs.map(b=>({
       tag:b.tagName.toLowerCase(),type:attr(b,'type'),text:(textOf(b)||attr(b,'aria-label')||attr(b,'value')).slice(0,140),
       enabled:!b.disabled && attr(b,'aria-disabled')!=='true'
     })).slice(0,20),
     submit_label:submitButton ? (textOf(submitButton)||attr(submitButton,'aria-label')||attr(submitButton,'value')).slice(0,140) : '',
     submit_button_enabled:!!(submitButton && !submitButton.disabled && attr(submitButton,'aria-disabled')!=='true'),
     submit_button_tag:submitButton ? submitButton.tagName.toLowerCase() : '',
     submit_button_type:submitButton ? attr(submitButton,'type').toLowerCase() : '',
     submit_button_selector:submitButton ? submitSelectorFor(submitButton) : '',
     submit_button_index:submitButton ? deep(scope,submitSelectorFor(submitButton)).indexOf(submitButton) : -1
   });
 }
 const bodyText=document.body ? textOf(document.body) : '';
 const customElements=deep(document,'*').filter(e=>e.tagName.includes('-'));
 const openShadowRoots=deep(document,'*').filter(e=>!!e.shadowRoot).length;
 return {
   url:location.href, page_context:bodyText.slice(0,2600),
   counts:{visible_fields:shownFields.length, visible_inputs:shownFields.filter(e=>e.tagName==='INPUT').length,
     visible_textareas:shownFields.filter(e=>e.tagName==='TEXTAREA').length,
     visible_selects:shownFields.filter(e=>e.tagName==='SELECT').length,
     visible_buttons:shownButtons.length, interactable_fields:shownFields.filter(e=>!e.disabled && attr(e,'aria-disabled')!=='true' && !e.readOnly && attr(e,'contenteditable')!=='false').length,
     disabled_fields:shownFields.filter(e=>e.disabled || attr(e,'aria-disabled')==='true').length,
     conventional_forms:forms.filter(form=>shownFields.some(field=>form===field || form.contains(field))).length,
     custom_elements:customElements.length, open_shadow_roots:openShadowRoots},
   candidates:candidateRows.slice(0,50)
 };
}"""

_WORD_PATTERNS = {
    "email": re.compile(r"\b(?:e[ -]?mail|email address)\b", re.I),
    "message": re.compile(r"\b(?:message|inquir(?:y|ies)|enquir(?:y|ies)|need|needs|requirement|requirements|details?|describe|description|comments?|specifications?|product requirements|your request|type your need|tell us more)\b", re.I),
    "name": re.compile(r"\b(?:name|full name|contact person|your name)\b", re.I),
    "company": re.compile(r"\b(?:company(?:\s+name)?|business\s+name|organization(?:\s+name)?|organisation(?:\s+name)?|corporate\s+name)\b", re.I),
    "phone": re.compile(r"\b(?:phone|telephone|mobile|whatsapp|tel)\b", re.I),
    "country": re.compile(r"\b(?:country|nation)\b", re.I),
    "job_title": re.compile(r"\b(?:job\s+title|position|title)\b", re.I),
    "address2": re.compile(r"\b(?:address\s+line\s*2|apt(?:artment)?|suite|unit)\b", re.I),
    "address": re.compile(r"\b(?:(?:street|company|business|mailing)\s+)?address(?:\s+line\s*1)?\b(?!\s*2)", re.I),
    "city": re.compile(r"\b(?:city|town)\b", re.I),
    "state": re.compile(r"\b(?:state|province|region)\b", re.I),
    "postal_code": re.compile(r"\b(?:zip(?:\s+code)?|postal\s+code)\b", re.I),
    "website": re.compile(r"\b(?:company\s+website|business\s+website|website|web\s+site)\b", re.I),
    "product": re.compile(r"\b(?:product|item|interested in)\b", re.I),
    "subject": re.compile(r"\b(?:subject|topic)\b", re.I),
    "quantity": re.compile(r"\b(?:quantity|qty|moq|order volume)\b", re.I),
}
_UNRELATED = re.compile(r"\b(?:newsletter|subscribe|search|log ?in|sign ?in|password|forgot password|career|recruitment|job application|technical support|customer service|complaint|return request)\b", re.I)
_CONTACT_CONTEXT = re.compile(r"\b(?:contact|inquir(?:y|ies)|enquir(?:y|ies)|quote|quotation|get in touch|send message|sales)\b", re.I)
_SEND = re.compile(r"\b(?:send|submit|send message|submit inquiry|send inquiry|request quote|get a quote|get quote|contact us)\b", re.I)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _field_required(field: dict) -> bool:
    """Use explicit HTML/ARIA requirements or a field-specific required marker."""
    if field.get("required"): return True
    hints = [*(field.get("labels") or []), field.get("placeholder", ""), field.get("aria_label", "")]
    return any(re.search(r"(?:^\s*\*|\*\s*$|\(\s*(?:\*|required)\s*\)|\brequired\b)", str(h or ""), re.I) for h in hints)


_VERIFICATION_FIELD = re.compile(
    r"\b(?:captcha|re[ -]?captcha|hcaptcha|verify\s*(?:code|image)|verification\s*(?:code|image)|security\s*code|one[ -]?time\s*(?:password|code)|otp)\b",
    re.I,
)


def _is_verification_field(field: dict) -> bool:
    # Do not include nearby container text: it can contain other fields' labels.
    hints = [*(field.get("labels") or []), *(field.get(key, "") for key in
             ("placeholder", "aria_label", "aria_labelledby", "name", "id", "title"))]
    # Common machine names such as verify_code and captchaInput.
    return any(_VERIFICATION_FIELD.search(re.sub(r"[_-]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(h or "")))) for h in hints)


def classify_field(field: dict, candidate_context: str = "", group_roles: set[str] | None = None) -> tuple[str | None, str]:
    """Return (role, source); uses explicit semantics first, then safe structure."""
    tag = _normalize(field.get("tag"))
    typ = _normalize(field.get("type"))
    if _is_verification_field(field): return None, "human-verification-control"
    role_attr = _normalize(field.get("role"))
    if typ in {"hidden","submit","button","reset","image","checkbox","radio","password","search","file","date","color","range"}:
        return None, "non-inquiry-control-type"
    labels = " ".join(field.get("labels") or [])
    hint = _normalize(" ".join((labels, field.get("placeholder", ""), field.get("aria_label", ""),
                                field.get("aria_labelledby", ""), field.get("aria_describedby", ""), field.get("name", ""),
                                field.get("id", ""), field.get("title", ""), field.get("nearby", ""))))
    if typ == "email" or _WORD_PATTERNS["email"].search(hint): return "email", "attribute-or-label"
    if typ in ("tel", "telephone") or _WORD_PATTERNS["phone"].search(hint): return "phone", "attribute-or-label"
    # Composite labels such as “Name / Company Name” have two plausible meanings.
    # Never select one interpretation from an ambiguous supplier label.
    has_name = bool(re.search(r"\b(?:your name|full name|contact name|contact person|first name|last name)\b", hint))
    has_company = bool(re.search(r"\b(?:company|business|organization|organisation)\b", hint))
    ambiguous_name_company = has_name and has_company or bool(re.search(r"\bname\s*(?:/|&|\bor\b)\s*(?:company|business)\b|\b(?:company|business)\s*(?:/|&|\bor\b)\s*name\b", hint))
    if ambiguous_name_company: return None, "ambiguous-name-company-label"
    if re.search(r"\b(?:business|company)\s+type\b", hint): return None, "business-type-not-company"
    if re.search(r"\b(?:first|given)\s+name\b", hint): return "first_name", "attribute-or-label"
    if re.search(r"\b(?:last|family|surname)\s+name\b", hint): return "last_name", "attribute-or-label"
    for role in ("message", "company", "name", "job_title", "address2", "address", "city", "state", "postal_code", "website", "country", "product", "subject", "quantity"):
        if _WORD_PATTERNS[role].search(hint): return role, "attribute-or-label"
    # A textarea is a strong message signal only in a contact/business group that
    # also has a reply address or a contact-name signal. This avoids mapping
    # arbitrary feedback boxes, search and newsletter forms as inquiry messages.
    if tag == "textarea" or typ == "textarea" or role_attr == "textbox" or field.get("contenteditable"):
        roles = group_roles or set()
        if _CONTACT_CONTEXT.search(candidate_context) or "email" in roles or "name" in roles or "company" in roles:
            return "message", "textarea-structure-inferred"
    # Empty-label text fields can be inferred by input semantics and position;
    # avoid guessing among multiple generic inputs.
    if typ == "email": return "email", "input-type"
    return None, "unclassified"


def score_candidate(candidate: dict, page_context: str = "") -> dict:
    fields = candidate.get("fields") or []
    context = _normalize(" ".join((candidate.get("context", ""), page_context)))
    preliminary = set()
    for f in fields:
        role, _ = classify_field(f, context, preliminary)
        if role: preliminary.add(role)
    classified = []
    roles: set[str] = set()
    for field in fields:
        role, source = classify_field(field, context, preliminary)
        item = dict(field)
        item["required"] = _field_required(field)
        item["role"] = role or "unclassified"
        item["classification_source"] = source
        classified.append(item)
        if role: roles.add(role)
    # Infer one otherwise-unlabeled plain-text input as the contact name only
    # when the same small group already has strong email + inquiry-message evidence.
    generic_text = [f for f in classified if f["role"] == "unclassified" and f.get("classification_source") == "unclassified" and f.get("tag") == "input"
                    and _normalize(f.get("type")) in ("text", "")]
    if ("email" in roles and "message" in roles and not roles.intersection({"name", "first_name", "last_name"}) and len(generic_text) == 1
            and int(generic_text[0].get("group_position", 99)) <= 2):
        generic_text[0]["role"] = "name"
        generic_text[0]["classification_source"] = "single-unlabeled-text-field-in-contact-group"
        roles.add("name")
    score = 0
    has_name_role = bool(roles.intersection({"name", "first_name", "last_name"}))
    for role, points in (("email",25),("message",25),("company",10)):
        if role in roles: score += points
    if has_name_role: score += 10
    has_send = bool(candidate.get("submit_label")) or any(_SEND.search(_normalize(b.get("text"))) for b in candidate.get("buttons", []))
    submit_button_enabled = candidate.get("submit_button_enabled", bool(candidate.get("submit_label")))
    submit_button_tag = candidate.get("submit_button_tag", "button" if candidate.get("submit_label") else "")
    submit_button_type = _normalize(candidate.get("submit_button_type", ""))
    submit_supported = ((submit_button_tag == "button" and submit_button_type in ("", "submit", "button")) or
                        (submit_button_tag == "input" and submit_button_type in ("submit", "button")))
    if has_send: score += 15
    has_contact_context = bool(_CONTACT_CONTEXT.search(context))
    if has_contact_context: score += 10
    related_roles = set(roles)
    if has_name_role: related_roles.add("name")
    related = len(related_roles.intersection({"email","message","name","company","phone"})) >= 2 and len(fields) >= 3
    if related: score += 10
    candidate_text = _normalize(candidate.get("context", ""))
    unrelated = bool(_UNRELATED.search(candidate_text))
    unrelated_only = unrelated and not ("email" in roles and "message" in roles)
    # Generic page-wide context is deliberately not enough to disqualify a form;
    # candidate-local unrelated terms reduce confidence, and forms without a
    # complete email/message pair are excluded as newsletter/login/support noise.
    if unrelated: score -= 45
    score = max(0, min(100, score))
    return {
        **candidate, "fields": classified, "roles": sorted(roles), "score": score,
        "confidence": "high" if score >= 80 else "medium" if score >= 60 else "low",
        "has_send": has_send, "submit_button_enabled":submit_button_enabled,
        "submit_button_tag":submit_button_tag, "submit_supported":submit_supported,
        "has_contact_context": has_contact_context,
        "related_group": related, "unrelated_context": unrelated, "unrelated_only":unrelated_only,
        "mapped_fields": {f["role"]: f for f in classified if f.get("role") != "unclassified"},
    }


def _same_origin(left: str, right: str) -> bool:
    try:
        if left == "about:blank": return True
        a, b = urlparse(left), urlparse(right)
        def port(p): return p.port or (443 if p.scheme == "https" else 80)
        return a.scheme.lower() == b.scheme.lower() and (a.hostname or "").lower() == (b.hostname or "").lower() and port(a) == port(b)
    except Exception:
        return False


class InquiryFormDetector:
    """Bounded, no-submit discovery and validation over a page's accessible DOM."""
    def __init__(self, timeout_seconds: float = 4.0, retry_interval: float = 0.8):
        self.timeout_seconds = max(1.0, min(float(timeout_seconds), 8.0))
        self.retry_interval = max(0.25, min(float(retry_interval), 1.5))

    async def _inspect_frame(self, frame, top_url: str) -> dict:
        snapshot = await frame.evaluate(_DOM_SCAN)
        frame_url = frame.url
        frame_origin_same = _same_origin(frame_url, top_url)
        page_context = " ".join((snapshot.get("page_context", ""), snapshot.get("url", frame.url)))
        scored = [score_candidate(row, page_context) for row in snapshot.get("candidates", [])]
        return {"frame_url": frame_url, "frame_origin_same": frame_origin_same,
                "counts": snapshot.get("counts", {}), "candidates": scored,
                "page_context": snapshot.get("page_context", "")}

    async def detect(self, page, campaign: dict) -> dict:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeout:
            pass
        try:
            await page.wait_for_selector("body", state="attached", timeout=4000)
        except PlaywrightTimeout:
            return self._result("FORM_NOT_FOUND", "Contact page did not expose a document body before the bounded scan timeout.", {})

        started = asyncio.get_running_loop().time()
        latest = []
        frame_notes = {}
        observed_candidates = []
        observed_keys = set()
        scroll_done = False
        while True:
            inspected = []
            frames = list(page.frames)
            top_url = page.url
            frame_notes = {}
            for frame_index, frame in enumerate(frames):
                url = frame.url or ""
                note = {"url": url[:240], "name": (frame.name or "")[:100], "same_origin": _same_origin(url, top_url), "is_main_frame": frame == page.main_frame}
                try:
                    element = await frame.frame_element()
                    note["visible"] = await element.is_visible()
                    note["title"] = (await element.get_attribute("title") or "")[:120]
                    note["visible_boundary"] = await element.bounding_box() if note["visible"] else None
                except Exception:
                    note["visible"] = False
                if not note["same_origin"]:
                    note["access"] = "cross-origin frame metadata only; document not inspected"
                    frame_notes[f"{url}|{frame.name}|{frame_index}"] = note
                    continue
                try:
                    detail = await self._inspect_frame(frame, top_url)
                    detail["name"] = frame.name or ""
                    inspected.append(detail)
                    note["access"] = "inspected"
                    note["counts"] = detail["counts"]
                except Exception as exc:
                    note["access"] = f"same-origin frame inspection failed: {type(exc).__name__}: {str(exc)[:180]}"
                frame_notes[f"{url}|{frame.name}|{frame_index}"] = note
            latest = inspected
            candidates = [dict(candidate, frame_url=detail["frame_url"], frame_name=detail.get("name", ""),
                               frame_origin_same=detail["frame_origin_same"], page_context=detail.get("page_context", ""))
                          for detail in inspected for candidate in detail["candidates"]]
            for item in candidates:
                key=(item.get("frame_url"),item.get("form_selector"),item.get("form_index"),item.get("root_id"),item.get("context","")[:100])
                if key not in observed_keys:
                    observed_keys.add(key)
                    observed_candidates.append(item)
            candidates = [c for c in candidates if not c.get("unrelated_only")]
            best = max(candidates, key=lambda c: c["score"], default=None)
            if best and best["score"] >= 80 and best.get("submit_button_enabled") and best.get("submit_supported") and "message" in best["mapped_fields"]:
                break
            elapsed = asyncio.get_running_loop().time() - started
            if elapsed >= self.timeout_seconds: break
            if not scroll_done:
                try:
                    await page.evaluate("window.scrollTo(0, Math.max(document.documentElement.scrollHeight, document.body.scrollHeight))")
                    scroll_done = True
                except Exception:
                    scroll_done = True
            await page.wait_for_timeout(min(self.retry_interval * 1000, max(50, (self.timeout_seconds-elapsed)*1000)))

        all_candidates = [dict(candidate, frame_url=detail["frame_url"], frame_name=detail.get("name", ""),
                               frame_origin_same=detail["frame_origin_same"], page_context=detail.get("page_context", ""))
                          for detail in latest for candidate in detail["candidates"]]
        accepted = [c for c in all_candidates if not c.get("unrelated_only")]
        best = max(accepted, key=lambda c: c["score"], default=None)
        counts = {"visible_inputs":0,"visible_textareas":0,"visible_selects":0,"visible_buttons":0,
                  "interactable_fields":0,"disabled_fields":0,"conventional_forms":0,"custom_elements":0,
                  "open_shadow_roots":0,"accessible_iframes":0,"inaccessible_iframes":0}
        for note in frame_notes.values():
            if not note.get("is_main_frame") and note.get("same_origin") and note.get("access")=="inspected": counts["accessible_iframes"] += 1
            elif not note.get("is_main_frame") and not note.get("same_origin") and note.get("visible"): counts["inaccessible_iframes"] += 1
        for detail in latest:
            for key in ("visible_inputs","visible_textareas","visible_selects","visible_buttons","interactable_fields","disabled_fields","conventional_forms","custom_elements","open_shadow_roots"): 
                counts[key] += int(detail.get("counts",{}).get(key,0))
        diagnostics = {"counts":counts,"frames":list(frame_notes.values())[:25],
                      "candidate_count":len(all_candidates), "observed_candidate_count":len(observed_candidates),
                      "candidates":[{"score":c["score"],"confidence":c["confidence"],"roles":c.get("roles",[]),
                                     "unrelated_context":c.get("unrelated_context",False),"conventional":c.get("conventional",False),
                                     "submit_label":c.get("submit_label",""),"submit_button_enabled":c.get("submit_button_enabled",False),
                                     "submit_supported":c.get("submit_supported",False),"context":c.get("context","")[:180],
                                     "unclassified_fields":[(" ".join(f.get("labels") or []) or f.get("placeholder") or f.get("aria_label") or f.get("name") or f.get("id") or "(no accessible label)")[:120]
                                                            for f in c.get("fields",[]) if f.get("role")=="unclassified"][:12]}
                                    for c in observed_candidates[:20]],
                      "scan_seconds":round(asyncio.get_running_loop().time()-started,2),
                      "limitations":["Cross-origin iframe documents are not inspected; only their URL/title/visible boundary are recorded.",
                                     "Closed shadow-root internals are not exposed to the DOM scanner; open shadow roots are traversed."]}
        if not best:
            if counts["inaccessible_iframes"]:
                return self._result("FORM_INACCESSIBLE", "No accessible candidate was identified; one or more cross-origin iframe documents were not inspected.", diagnostics)
            reason = "No visible, grouped contact-form candidate survived unrelated-form filtering."
            return self._result("FORM_NOT_FOUND", reason, diagnostics)

        # Discovery yields a candidate independently of whether mapping succeeds.
        mapped = best["mapped_fields"]
        campaign_name = " ".join(part for part in (campaign.get("first_name", "").strip(), campaign.get("last_name", "").strip()) if part)
        if not campaign_name:
            campaign_name = (campaign.get("contact_name") or "").strip()
        values = {
            "name": campaign_name, "first_name": (campaign.get("first_name") or "").strip(),
            "last_name": (campaign.get("last_name") or "").strip(),
            "company": (campaign.get("company") or "").strip(),
            "email": (campaign.get("reply_email") or "").strip() if campaign.get("email_verified") else "",
            "phone": (campaign.get("phone") or "").strip() if campaign.get("phone_verified") else "",
            "country": (campaign.get("country") or "").strip(), "product": (campaign.get("product") or "").strip(),
            "job_title": (campaign.get("job_title") or "").strip(), "address": (campaign.get("address") or "").strip(),
            "address2": (campaign.get("address2") or "").strip(),
            "city": (campaign.get("city") or "").strip(), "state": (campaign.get("region") or campaign.get("state_region") or "").strip(),
            "postal_code": (campaign.get("postal_code") or "").strip(), "website": (campaign.get("website") or "").strip(),
        }
        values["message"] = build_inquiry_message(campaign)
        # The exact inquiry message is essential. Reply email is only required
        # when the supplier's own form marks its email field as required.
        missing = ["message"] if "message" not in mapped or not values.get("message") else []
        required_unmapped = []
        for field in best.get("fields", []):
            label = (" ".join(field.get("labels") or []) or field.get("placeholder") or field.get("aria_label") or field.get("name") or field.get("id") or "(no accessible label)")[:160]
            role = field.get("role")
            value = values.get(role, "") if role else ""
            if field.get("required") and (not role or not value):
                required_unmapped.append(label)
        required_unmapped = list(dict.fromkeys(required_unmapped))
        status = ""
        # Validation verifies live locators, interactability, and a supported send control.
        validation_errors = []
        frame = next((f for f in page.frames if f.url == best["frame_url"]), None)
        if frame is None:
            validation_errors.append("candidate frame disappeared before validation")
        else:
            for role, field in mapped.items():
                try:
                    locator = frame.locator(field["selector"]).nth(int(field.get("index",0)))
                    if field.get("required") or role == "message":
                        if not await locator.count() or not await locator.is_visible(): validation_errors.append(f"{role} field is no longer visible")
                        elif not await locator.is_enabled(): validation_errors.append(f"{role} field is disabled")
                        elif field.get("readonly"): validation_errors.append(f"{role} field is read-only")
                except Exception as exc:
                    if field.get("required") or role == "message":
                        validation_errors.append(f"{role} field could not be validated ({type(exc).__name__})")
        if not best.get("has_send"):
            validation_errors.append("no visible inquiry send/submit control was identified")
        elif not best.get("submit_supported"):
            validation_errors.append("the identified send control is not a supported form button")
        # A boxless form is usable only if the fresh scan can distinguish its
        # role set from every other high-confidence inquiry form on the page.
        equivalent_candidates = sum(1 for candidate in accepted
                                    if candidate.get("score", 0) >= 80
                                    and set(candidate.get("mapped_fields", {})) == set(mapped))
        role_counts = {}
        for field in best.get("fields", []):
            role = field.get("role")
            if role and role != "unclassified": role_counts[role] = role_counts.get(role, 0) + 1
        duplicate_roles = sorted(role for role, count in role_counts.items() if count > 1)
        meta = {"scope_equivalent_candidates": equivalent_candidates,
                "scope_duplicate_roles": duplicate_roles,
                "score":best["score"], "confidence":best["confidence"], "conventional":best["conventional"],
                "form_selector":best["form_selector"], "form_index":best["form_index"],
                "frame_url":best["frame_url"], "frame_name":best.get("frame_name",""), "frame_origin_same":best["frame_origin_same"],
                "destination_url":urljoin(best["frame_url"], best.get("destination") or best["frame_url"]),
                "destination_kind":"submit-button-formaction" if best.get("destination_from_button") else "form-action" if best.get("conventional") and best.get("action") else "unknown-javascript-or-page-handler",
                "destination_from_button":best.get("destination_from_button",False),
                "destination_host":urlparse(urljoin(best["frame_url"], best.get("destination") or best["frame_url"])).hostname or "",
                "missing_fields":missing, "required_unmapped_fields":required_unmapped, "validation_errors":validation_errors,
                "unclassified_fields":[{"tag":f.get("tag",""),"type":f.get("type",""),"required":f.get("required",False),
                                        "selector":f.get("selector", ""),"index":f.get("scope_index",f.get("index",-1)),
                                        "label":(" ".join(f.get("labels") or []) or f.get("placeholder") or f.get("aria_label") or f.get("name") or f.get("id") or "(no accessible label)")[:160]}
                                       for f in best.get("fields",[]) if f.get("role")=="unclassified"][:20],
                "submit_label":best.get("submit_label", ""), "submit_button_enabled":best.get("submit_button_enabled",False),
                "submit_button_tag":best.get("submit_button_tag",""), "submit_button_type":best.get("submit_button_type",""),
                "submit_button_selector":best.get("submit_button_selector",""), "submit_button_index":best.get("submit_button_index",-1),
                "submit_supported":best.get("submit_supported",False), "roles":best.get("roles",[]),
                "related_group":best.get("related_group",False), "unrelated_context":best.get("unrelated_context",False),
                "verification_required":any(f.get("classification_source") == "human-verification-control" for f in best.get("fields", [])),
                "verification_fields":[{"selector":f.get("selector", ""), "index":f.get("scope_index", f.get("index", 0)),
                                        "label":(" ".join(f.get("labels") or []) or f.get("placeholder") or f.get("name") or f.get("id") or "Verification")[:160]}
                                       for f in best.get("fields", []) if f.get("classification_source") == "human-verification-control"]}
        destination = meta["destination_url"]
        destination_safe = _safe_public_url(destination)
        destination_same_origin = _same_origin(destination, best["frame_url"])
        meta["destination_safe_public_http"] = destination_safe
        meta["destination_same_origin"] = destination_same_origin
        if meta["verification_required"]:
            status = "HUMAN_VERIFICATION_REQUIRED"
        elif missing or required_unmapped:
            status = "FORM_FOUND_FIELD_MAPPING_INCOMPLETE"
        elif validation_errors:
            status = "FORM_FOUND_VALIDATION_FAILED"
        elif not destination_safe:
            status = "FORM_FOUND_DESTINATION_UNVERIFIED"
        elif not best.get("form_selector"):
            status = "FORM_FOUND_NEEDS_REVIEW"
        elif best["score"] < 80:
            status = "FORM_FOUND_NEEDS_REVIEW"
        else:
            status = "INQUIRY_FORM_FOUND"
        # Detection stores campaign-scoped draft values only; browser filling is a separate, reviewed action.
        fields = {role:{"selector":value["selector"],"index":value.get("scope_index",value.get("index",0)),"frame_index":value.get("index",0),"value":values.get(role, ""),
                        "label":(" ".join(value.get("labels") or []) or value.get("placeholder") or value.get("aria_label") or value.get("name") or value.get("id") or role)[:180],
                        "type":value.get("type",""),"tag":value.get("tag",""),"classification_source":value.get("classification_source",""),
                        "required":value.get("required",False),
                        "value_reason":("Campaign email is not marked verified." if role=="email" and not campaign.get("email_verified") else
                                        "Campaign phone is not marked verified." if role=="phone" and not campaign.get("phone_verified") else
                                        "No value was provided for this campaign field." if not values.get(role) else "")}
                       for role,value in mapped.items()}
        if "message" in fields: fields["message"]["value"] = build_inquiry_message(campaign)
        fields["__form__"] = meta
        fields["__diagnostics__"] = diagnostics
        detail_parts = [f"Form candidate score {best['score']}/100 ({best['confidence']} confidence).",
                        f"Classified fields: {', '.join(best.get('roles',[])) or 'none'}."]
        if meta["verification_required"]: detail_parts.append("Human verification control detected; no verification or submission was attempted.")
        if missing: detail_parts.append("Required inquiry values are missing or unverified: " + ", ".join(missing) + ".")
        if required_unmapped: detail_parts.append("Required supplier fields were not safely mapped or have no verified campaign value: " + "; ".join(required_unmapped[:8]) + ".")
        if meta["unclassified_fields"]:
            detail_parts.append("Unclassified visible fields: " + "; ".join(f"{f['tag']} {f['label']}" for f in meta["unclassified_fields"][:8]) + ".")
        if validation_errors: detail_parts.append("Validation: " + "; ".join(validation_errors) + ".")
        if best.get("has_send") and not best.get("submit_button_enabled"):
            detail_parts.append("Send control is currently disabled; it will be checked again after filling.")
        if meta["destination_kind"] == "unknown-javascript-or-page-handler": detail_parts.append("The actual script submission destination is unknown and may be a third party.")
        elif not destination_same_origin: detail_parts.append(f"Form destination is external ({urlparse(destination).hostname or 'unknown'}).")
        diagnostics["selected_candidate"] = {"score":best["score"],"confidence":best["confidence"],"roles":best.get("roles",[]),
                                               "submit_label":best.get("submit_label",""),"destination":destination[:300],
                                               "conventional":best.get("conventional",False),"missing_fields":missing,
                                               "unclassified_fields":meta["unclassified_fields"],"validation_errors":validation_errors}
        return {"status":status,"summary":" ".join(detail_parts),"fields":fields,"diagnostics":diagnostics}

    @staticmethod
    def _result(status: str, summary: str, diagnostics: dict) -> dict:
        return {"status":status,"summary":summary,"fields":{"__diagnostics__":diagnostics},"diagnostics":diagnostics}

