"""Safe inquiry-message preparation helpers."""


def build_inquiry_message(c: dict) -> str:
    """Return only the campaign creator's message, without generated additions."""
    return (c.get("inquiry_message") or "").strip()
