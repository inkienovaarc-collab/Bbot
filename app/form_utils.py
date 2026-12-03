"""Shared safe inquiry-preparation helpers."""


def build_inquiry_message(c: dict) -> str:
    custom = (c.get("inquiry_message") or "").strip()
    body = (f"Hello,\n\n{c.get('company') or 'Proxima Group'} represents a purchasing client interested in {c.get('product')}. Please share your quotation, product details, lead time, and applicable minimum order quantity.\n\n" + custom).strip()
    details = []
    if c.get("specs"): details.append(f"Specifications: {c['specs']}")
    if c.get("moq"): details.append(f"Target MOQ: {c['moq']}")
    if c.get("purchasing_info"): details.append(c["purchasing_info"])
    if c.get("requirements"): details.append(f"Supplier requirements to confirm: {c['requirements']}")
    if details: body += "\n\nPurchasing details:\n" + "\n".join(details)
    return body
