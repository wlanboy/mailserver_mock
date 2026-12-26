"""Kleine HTTP-API und Web-UI nach dem Vorbild von MailHog/Mailpit.

Endpunkte:

- ``GET    /health``          Zustand von SMTP, IMAP und Mail-Verzeichnis (200 / 503)
- ``GET    /mails``           Liste aller Mails, neueste zuerst; Filter ``?to=``, ``?from=``, ``?subject=``
- ``GET    /mails/{id}``      Einzelne Mail mit Headern, Text-/HTML-Body und Anhangsliste
- ``GET    /mails/{id}/raw``  Rohe RFC-5322-Nachricht (``message/rfc822``)
- ``DELETE /mails``           Alle Mails löschen (Reset zwischen Tests)
- ``DELETE /mails/{id}``      Einzelne Mail löschen
- ``GET    /``                Web-UI (statische Dateien aus ``static/``)
- ``GET    /llms.txt``        Projektbeschreibung für LLMs (``text/plain``)

Die API liest nur aus dem Storage und setzt keine IMAP-Flags.
"""
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from . import config, mime, storage

HealthCheck = Callable[[], dict[str, bool]]
Summary = dict[str, Any]

STATIC_DIR = Path(__file__).parent / "static"

# Feste Whitelist statt Dateisystem-Lookup: kein Pfad aus dem Request landet im open().
_STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/llms.txt": ("llms.txt", "text/plain; charset=utf-8"),
}

# HTML-Mails werden im UI in einem <iframe sandbox srcdoc> gerendert, das diese
# Policy erbt: keine Skripte, keine externen Ressourcen (Tracking-Pixel), aber
# Inline-Styles, ohne die kaum eine HTML-Mail lesbar ist.
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)

_MAIL_RE = re.compile(r"^/mails/([1-9][0-9]*)(/raw)?$")
_SNIPPET_LEN = 160

logger = logging.getLogger(__name__)


def _undecodable_to_replacement(value: str) -> str:
    """Ersetzt Nicht-UTF-8-Bytes durch U+FFFD.

    ``raw_items`` liefert unkodierte 8-Bit-Header (z. B. ISO-8859-1) mit
    Surrogates, die ``json.dumps(...).encode()`` nicht kodieren kann.
    """
    return value.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def _received_at(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=UTC).isoformat(timespec="seconds")


def _load(msg_id: int) -> tuple[bytes, EmailMessage, os.stat_result] | None:
    """Liefert (raw, msg, stat) oder None, wenn die Mail nicht (mehr) existiert."""
    try:
        stat = storage.mail_path(msg_id).stat()
    except OSError:
        return None
    raw = storage.load_mail(msg_id)
    return raw, mime.parse(raw), stat


def _base_summary(msg_id: int, raw: bytes, msg: EmailMessage, text: str | None, mtime: float) -> Summary:
    """Teil der Zusammenfassung, der nur vom Inhalt der .eml abhängt (cachebar)."""
    return {
        "id": msg_id,
        "from": mime.addresses(msg, "From"),
        "to": mime.addresses(msg, "To"),
        "cc": mime.addresses(msg, "Cc"),
        "subject": mime.header(msg, "Subject") or "",
        "date": mime.header(msg, "Date"),
        "received": _received_at(mtime),
        "size": len(raw),
        "snippet": " ".join((text or "").split())[:_SNIPPET_LEN],
    }


def _with_flags(msg_id: int, base: Summary) -> Summary:
    """Flags ändern sich unabhängig von der .eml und werden immer frisch gelesen."""
    flags = storage.load_flags(msg_id)
    return {**base, "flags": flags, "seen": "\\Seen" in flags}


# Zusammenfassungen je ID, gültig solange mtime und Größe der .eml gleich bleiben.
# Die Web-UI pollt /mails regelmäßig; ohne Cache würde jede Abfrage alle Mails
# neu per MIME parsen.
_summary_cache: dict[int, tuple[tuple[int, int], Summary]] = {}
_cache_lock = threading.Lock()


def mail_summary(msg_id: int) -> Summary | None:
    try:
        stat = storage.mail_path(msg_id).stat()
    except OSError:
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _summary_cache.get(msg_id)
    if cached is not None and cached[0] == key:
        return _with_flags(msg_id, cached[1])

    loaded = _load(msg_id)
    if loaded is None:
        return None
    raw, msg, stat = loaded
    text, _ = mime.bodies(msg)
    base = _base_summary(msg_id, raw, msg, text, stat.st_mtime)
    with _cache_lock:
        _summary_cache[msg_id] = ((stat.st_mtime_ns, stat.st_size), base)
    return _with_flags(msg_id, base)


def mail_detail(msg_id: int) -> Summary | None:
    loaded = _load(msg_id)
    if loaded is None:
        return None
    raw, msg, stat = loaded
    text, html = mime.bodies(msg)
    detail = _with_flags(msg_id, _base_summary(msg_id, raw, msg, text, stat.st_mtime))
    detail.update({
        "headers": [[k, _undecodable_to_replacement(str(v))] for k, v in msg.raw_items()],
        "text": text,
        "html": html,
        "attachments": mime.attachments(msg),
    })
    return detail


def _matches(summary: Summary, filters: dict[str, str]) -> bool:
    def addr_text(key: str) -> str:
        return " ".join(f"{a['name']} {a['address']}" for a in summary[key]).lower()

    for key, needle in filters.items():
        if key == "subject":
            haystack = summary["subject"].lower()
        elif key == "to":
            haystack = addr_text("to") + " " + addr_text("cc")
        else:
            haystack = addr_text("from")
        if needle.lower() not in haystack:
            return False
    return True


def list_mails(filters: dict[str, str] | None = None) -> list[Summary]:
    filters = filters or {}
    ids = storage.list_ids()
    with _cache_lock:
        for stale in _summary_cache.keys() - set(ids):
            del _summary_cache[stale]
    result = []
    for msg_id in reversed(ids):
        summary = mail_summary(msg_id)
        if summary is not None and _matches(summary, filters):
            result.append(summary)
    return result


def default_health() -> dict[str, bool]:
    """Fallback, wenn kein Callback übergeben wurde: nur das Mail-Verzeichnis prüfen."""
    return {"mail_dir": _mail_dir_ok()}


def _mail_dir_ok() -> bool:
    d = config.MAIL_DIR
    return d.is_dir() and os.access(d, os.R_OK | os.W_OK | os.X_OK)


class HTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def version_string(self) -> str:
        return "mailserver-mock"

    # --- Antwort-Hilfen -----------------------------------------------------

    def _send(
        self,
        status: HTTPStatus,
        body: bytes = b"",
        content_type: str = "application/json",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str, allow: str | None = None) -> None:
        body = json.dumps({"error": message}).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", {"Allow": allow} if allow else None)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - Signatur der Basisklasse
        # Health-Probes laufen alle paar Sekunden, daher nur auf DEBUG.
        logger.debug("%s - %s", self.address_string(), format % args)

    # --- Routing ------------------------------------------------------------

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        path = url.path

        if path == "/health":
            return self._health()
        if path in _STATIC_FILES:
            return self._static(*_STATIC_FILES[path])
        if path == "/mails":
            query = parse_qs(url.query)
            filters = {k: query[k][0] for k in ("to", "from", "subject") if query.get(k, [""])[0]}
            mails = list_mails(filters)
            return self._json(HTTPStatus.OK, {"total": storage.count_mails(), "count": len(mails), "mails": mails})

        m = _MAIL_RE.match(path)
        if m:
            msg_id = int(m.group(1))
            if m.group(2):
                if not storage.mail_path(msg_id).exists():
                    return self._error(HTTPStatus.NOT_FOUND, f"mail {msg_id} not found")
                raw = storage.load_mail(msg_id)
                return self._send(HTTPStatus.OK, raw, "message/rfc822", {
                    "Content-Disposition": f'attachment; filename="{msg_id}.eml"',
                })
            detail = mail_detail(msg_id)
            if detail is None:
                return self._error(HTTPStatus.NOT_FOUND, f"mail {msg_id} not found")
            return self._json(HTTPStatus.OK, detail)

        if path.startswith("/mails/"):
            return self._error(HTTPStatus.NOT_FOUND, "invalid mail id")
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    do_HEAD = do_GET

    def do_DELETE(self) -> None:
        path = urlsplit(self.path).path
        if path == "/mails":
            deleted = storage.delete_all()
            logger.info("deleted all mails count=%d", deleted)
            return self._json(HTTPStatus.OK, {"deleted": deleted})
        m = _MAIL_RE.match(path)
        if m and not m.group(2):
            msg_id = int(m.group(1))
            if not storage.delete_mail(msg_id):
                return self._error(HTTPStatus.NOT_FOUND, f"mail {msg_id} not found")
            logger.info("deleted mail id=%d", msg_id)
            return self._send(HTTPStatus.NO_CONTENT)
        if path in _STATIC_FILES or path == "/health" or (m and m.group(2)):
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed", allow="GET, HEAD")
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        self._method_not_allowed()

    do_PUT = do_PATCH = do_POST

    def _method_not_allowed(self) -> None:
        path = urlsplit(self.path).path
        allow = "GET, HEAD, DELETE" if path == "/mails" or _MAIL_RE.match(path) else "GET, HEAD"
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed", allow=allow)

    # --- Endpunkte ----------------------------------------------------------

    def _health(self) -> None:
        checks = cast("HTTPServer", self.server).health_check()
        checks["mail_dir"] = checks.get("mail_dir", True) and _mail_dir_ok()
        ok = all(checks.values())
        payload = {
            "status": "ok" if ok else "error",
            "checks": {k: "up" if v else "down" for k, v in checks.items()},
            "mails": storage.count_mails() if checks["mail_dir"] else None,
        }
        self._json(HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE, payload)

    def _static(self, filename: str, content_type: str) -> None:
        try:
            body = (STATIC_DIR / filename).read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        headers = {"Content-Security-Policy": _CSP} if content_type.startswith("text/html") else None
        self._send(HTTPStatus.OK, body, content_type, headers)


class HTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        health_check: HealthCheck | None = None,
    ) -> None:
        super().__init__(address, handler)
        self.health_check: HealthCheck = health_check or default_health


def start_http(host: str | None = None, port: int | None = None, health_check: HealthCheck | None = None) -> HTTPServer:
    address = (host or config.HTTP_HOST, port if port is not None else config.HTTP_PORT)
    return HTTPServer(address, HTTPHandler, health_check)
