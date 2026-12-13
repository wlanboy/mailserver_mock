"""Gemeinsame Hilfen für SMTP und IMAP: Zeilenlimits und SASL-Dekodierung."""
import base64
import binascii
from io import BufferedIOBase

# Obergrenze für eine Kommandozeile inklusive Zeilenende. RFC 5321 verlangt nur
# 512 Bytes, RFC 3501 setzt keine feste Grenze; 8 KiB reichen für alle
# unterstützten Kommandos und begrenzen den Speicher pro Verbindung.
MAX_LINE = 8192

# Server-Challenges des SASL-Mechanismus LOGIN ("Username:" / "Password:").
SASL_LOGIN_USER = "VXNlcm5hbWU6"
SASL_LOGIN_PASS = "UGFzc3dvcmQ6"


def read_line(rfile: BufferedIOBase, limit: int = MAX_LINE) -> tuple[bytes | None, bool]:
    """Liest eine Zeile mit höchstens ``limit`` Bytes.

    Rückgabe ``(line, too_long)``. ``line`` ist ``None`` bei Verbindungsende.
    Ist die Zeile zu lang, wird der Rest bis zum Zeilenende gelesen und
    verworfen; ``line`` enthält dann nur den Anfang (z. B. für das IMAP-Tag).
    """
    line = rfile.readline(limit + 1)
    if not line:
        return None, False
    if len(line) <= limit or line.endswith(b"\n"):
        return line, False
    while (chunk := rfile.readline(limit)) and not chunk.endswith(b"\n"):
        pass
    return line, True


def b64decode_text(value: str) -> str:
    """Dekodiert eine SASL-Antwort; ungültiges Base64 ergibt ``""``."""
    try:
        return base64.b64decode(value.strip(), validate=False).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError):
        return ""


def parse_sasl_plain(response: str) -> tuple[str, str] | None:
    """Zerlegt eine base64-kodierte PLAIN-Antwort (RFC 4616) in Benutzer und Passwort.

    Format: ``authzid NUL authcid NUL passwd``. Liefert ``None`` bei falschem Aufbau.
    """
    fields = b64decode_text(response).split("\x00")
    if len(fields) != 3:
        return None
    return fields[1], fields[2]
