"""Alle Einstellungen aus Umgebungsvariablen, mit Defaults, an einer Stelle.

Die Werte werden einmal beim Import gelesen. Die übrigen Module greifen zur
Laufzeit über ``config.<NAME>`` darauf zu, damit Tests einzelne Werte mit
``unittest.mock.patch.object(config, ...)`` ändern können.
"""
import os
from pathlib import Path


def _str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in ("false", "0", "no", "off")


def _timeout(name: str, default: float) -> float | None:
    """Socket-Timeout in Sekunden; ``0`` schaltet es ab (``None``)."""
    value = float(os.environ.get(name, str(default)))
    return value if value > 0 else None


# --- SMTP --------------------------------------------------------------------
SMTP_HOST = _str("SMTP_HOST", "127.0.0.1")
SMTP_PORT = _int("SMTP_PORT", 1025)
# RFC 5321 §4.5.3.2 empfiehlt mindestens 5 Minuten pro Kommando bzw. DATA-Block.
SMTP_TIMEOUT = _timeout("SMTP_TIMEOUT", 300)
# Größte angenommene Mail in Bytes (nach Dot-Unstuffing), wird per SIZE angekündigt.
SMTP_MAX_MESSAGE_SIZE = _int("SMTP_MAX_MESSAGE_SIZE", 10 * 1024 * 1024)
# Mit false nimmt der Server MAIL/RCPT/DATA auch ohne AUTH an (wie MailHog/Mailpit).
# AUTH bleibt angekündigt und funktioniert weiter, inklusive Test-Verhalten aus users.json.
SMTP_AUTH_REQUIRED = _bool("SMTP_AUTH_REQUIRED", True)

# --- IMAP --------------------------------------------------------------------
IMAP_HOST = _str("IMAP_HOST", "127.0.0.1")
IMAP_PORT = _int("IMAP_PORT", 1143)
# RFC 3501 §5.4: Autologout frühestens nach 30 Minuten Inaktivität. Das passt
# auch zu IDLE, das Clients laut RFC 2177 spätestens alle 29 Minuten erneuern.
IMAP_TIMEOUT = _timeout("IMAP_TIMEOUT", 1800)

# --- HTTP --------------------------------------------------------------------
HTTP_HOST = _str("HTTP_HOST", "127.0.0.1")
HTTP_PORT = _int("HTTP_PORT", 8025)

# --- Ablage und Benutzer -----------------------------------------------------
MAIL_DIR = Path(_str("MAIL_DIR", "mails"))
USERS_FILE = Path(_str("USERS_FILE", "users.json"))
# Nur wenn USERS_FILE fehlt: einzelner Normal-User.
MAIL_USER = _str("MAIL_USER", "testuser")
MAIL_PASS = _str("MAIL_PASS", "testpass")
