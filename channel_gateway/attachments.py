from __future__ import annotations

from urllib.parse import urlparse


def qxt_media_id(attachment: dict, frontend_id: str):
    if attachment.get("storage") != "qxt" or attachment.get("frontend_id") != frontend_id:
        raise ValueError("attachment channel does not match the request")
    media_id = attachment.get("media_id")
    if not str(media_id or "").strip():
        raise ValueError("QXT attachment requires media_id")
    return media_id


def attachment_from_content_url(content: str, prefix: str) -> dict[str, str] | None:
    text = content.strip()
    if not text:
        return None
    if any(ch.isspace() for ch in text):
        return None
    if not prefix:
        return None
    if not text.startswith(prefix):
        return None

    parsed = urlparse(text)
    if not parsed.netloc:
        return None

    return {
        "url": text,
        "source": "content_url",
    }
