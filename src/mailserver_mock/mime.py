"""Dekodierte Sicht auf eine Mail: Header nach RFC 2047, Text- und HTML-Body.

Gemeinsam genutzt von HTTP-API (Anzeige) und IMAP-SEARCH (Textsuche). Für die
Auslieferung an IMAP-Clients ist das ungeeignet, dafür gibt es die Rohbytes.
"""
from email import message_from_bytes, policy
from email.message import EmailMessage, Message
from email.utils import getaddresses


def parse(raw: bytes) -> EmailMessage:
    message = message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)  # policy.default liefert EmailMessage
    return message


def header(msg: Message, name: str) -> str | None:
    """Liest einen Header dekodiert (RFC 2047); kaputte Header fallen auf den Rohwert zurück."""
    try:
        value = msg.get(name)
    except Exception:  # noqa: BLE001 - defekte Encoded-Words o. Ä., der Rohwert reicht dann
        value = msg.get_all(name, failobj=[None])[0]
    return None if value is None else str(value)


def addresses(msg: Message, name: str) -> list[dict[str, str]]:
    try:
        values = msg.get_all(name) or []
        return [{"name": n, "address": a} for n, a in getaddresses([str(v) for v in values]) if a or n]
    except Exception:  # noqa: BLE001 - unparsebarer Adress-Header, wie ein fehlender behandeln
        return []


def part_content(part: Message | None) -> str | None:
    """Dekodierter Inhalt eines Text-Parts (Transfer-Encoding und Charset)."""
    if part is None:
        return None
    try:
        return part.get_content()  # type: ignore[attr-defined]  # EmailMessage
    except Exception:  # noqa: BLE001 - unbekanntes Charset o. Ä., auf UTF-8 zurückfallen
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            return payload.decode("utf-8", errors="replace")
        return None if payload is None else str(payload)


def bodies(msg: EmailMessage) -> tuple[str | None, str | None]:
    """Bevorzugter Text- und HTML-Body (``multipart/alternative`` usw.)."""
    try:
        text_part = msg.get_body(preferencelist=("plain",))
        html_part = msg.get_body(preferencelist=("html",))
    except Exception:  # noqa: BLE001 - kaputte MIME-Struktur, dann wie Nicht-MIME behandeln
        text_part = html_part = None
    text = part_content(text_part)
    html = part_content(html_part)
    if text is None and html is None and not msg.is_multipart():
        # Nicht-MIME-Mail ohne Content-Type: als Text behandeln.
        text = part_content(msg)
    return text, html


def all_text(msg: Message) -> str:
    """Alle Text-Parts außer Anhängen, dekodiert und aneinandergehängt (für die Suche)."""
    if not msg.is_multipart():
        return part_content(msg) or ""
    texts = []
    for part in msg.walk():
        if part.get_content_maintype() != "text" or part.get_content_disposition() == "attachment":
            continue
        texts.append(part_content(part) or "")
    return "\n".join(texts)


def attachments(msg: EmailMessage) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    try:
        for part in msg.iter_attachments():
            payload = part.get_payload(decode=True)
            result.append({
                "filename": part.get_filename(),
                "content_type": part.get_content_type(),
                "size": len(payload) if isinstance(payload, bytes) else 0,
            })
    except Exception:  # noqa: BLE001 - kaputte MIME-Struktur, bisher gefundene Anhänge reichen
        pass
    return result
