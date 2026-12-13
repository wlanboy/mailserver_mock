"""Minimaler SMTP-Mock: EHLO/HELO, AUTH LOGIN/PLAIN, MAIL/RCPT/DATA, RSET, NOOP, QUIT."""
import logging
import socketserver
import time
from collections.abc import Callable
from typing import Any

from . import config, connection, storage, users

# DATA wird in Stücken dieser Größe gelesen, damit überlange Zeilen nicht
# komplett im Speicher landen, bevor die Größenprüfung greift.
_DATA_CHUNK = 64 * 1024
_SIZE_EXCEEDED = "552 5.3.4 Message size exceeds fixed maximum message size"
_AUTH_REQUIRED = "530 Authentication required"

# Rückgabewert eines Handlers, der die Verbindung beenden will (QUIT, Fehler-User).
_CLOSE = object()


class _ClientGone(Exception):
    """Client hat die Verbindung mitten in einem mehrzeiligen Dialog geschlossen."""

logger = logging.getLogger(__name__)


def _format_error(cfg: dict[str, Any], default_code: str, default_enhanced: str, default_message: str) -> str:
    code = cfg.get("code", default_code)
    enhanced = cfg.get("enhanced_code", default_enhanced)
    message = cfg.get("message", default_message)
    return f"{code} {enhanced} {message}".strip()


def _parse_mail_from(arg: str) -> tuple[str, int | None]:
    """Trennt ``<adresse> SIZE=n ...`` in Adresse und angekündigte Größe (oder None)."""
    arg = arg.strip()
    if arg.startswith("<") and ">" in arg:
        end = arg.index(">") + 1
        address, params = arg[:end], arg[end:]
    else:
        address, _, params = arg.partition(" ")
    size = None
    for param in params.split():
        key, _, value = param.partition("=")
        if key.upper() == "SIZE" and value.isdigit():
            size = int(value)
    return address, size


class SMTPHandler(socketserver.StreamRequestHandler):
    # setup() setzt damit settimeout() auf dem Client-Socket.
    timeout = config.SMTP_TIMEOUT

    auth: bool
    quota_error: dict[str, Any] | None
    mail_from: str
    rcpt_to: list[str]

    # --- Ein-/Ausgabe ---------------------------------------------------------

    def _write(self, msg: str) -> None:
        self.wfile.write((msg + "\r\n").encode("utf-8"))

    def _read(self) -> str | None:
        """Liest eine Kommandozeile, dekodiert.

        ``None`` bei Verbindungsende, ``""`` bei einer zu langen Zeile (die
        ``500``-Antwort ist dann schon gesendet).
        """
        line, too_long = connection.read_line(self.rfile)
        if line is None:
            return None
        if too_long:
            self._write("500 5.5.2 Line too long")
            return ""
        return line.decode("utf-8", errors="replace")

    def _read_continuation(self) -> str | None:
        """Liest eine SASL-Antwort; ``None`` bei zu langer Zeile (500 schon gesendet)."""
        line = self._read()
        if line is None:
            raise _ClientGone
        return line or None

    def _read_data_chunk(self) -> bytes | None:
        """Liest im DATA-Modus bis zum Zeilenende, aber höchstens _DATA_CHUNK Bytes.

        Endet ein Stück mitten in einem CRLF, wird das LF noch nachgelesen, damit
        das Zeilenende nicht auf zwei Stücke verteilt ist.
        """
        chunk = self.rfile.readline(_DATA_CHUNK)
        if chunk.endswith(b"\r"):
            chunk += self.rfile.readline(1)
        return chunk or None

    # --- Sitzung ----------------------------------------------------------------

    def handle(self) -> None:
        try:
            self._session()
        except (_ClientGone, ConnectionError):
            # Client hat die Verbindung geschlossen oder zurückgesetzt, auch mitten in einer Antwort.
            pass
        except TimeoutError:
            logger.info("client idle for %ss, closing connection", self.timeout)
            try:
                self._write("421 4.4.2 localhost Error: timeout exceeded")
            except OSError:
                pass

    def _reset_transaction(self) -> None:
        self.mail_from = ""
        self.rcpt_to = []

    def _session(self) -> None:
        self.auth = False
        self.quota_error = None
        self._reset_transaction()
        self._write("220 localhost ESMTP ready")

        while True:
            line = self._read()
            if line is None:
                return
            cmd = line.strip()
            if cmd == "":
                continue
            verb, _, args = cmd.partition(" ")
            handler = _COMMANDS.get(verb.upper())
            if handler is None:
                logger.warning("unhandled command line=%r", cmd)
                self._write("502 Command not implemented")
                continue
            if handler(self, args.strip()) is _CLOSE:
                return

    def _transaction_allowed(self) -> bool:
        if config.SMTP_AUTH_REQUIRED and not self.auth:
            self._write(_AUTH_REQUIRED)
            return False
        return True

    # --- Kommandos ------------------------------------------------------------
    # Alle Handler bekommen den Rest der Zeile nach dem Verb, siehe _COMMANDS.

    def _cmd_ehlo(self, args: str) -> None:
        self._write("250-localhost greets you")
        self._write("250-AUTH LOGIN PLAIN")
        self._write(f"250-SIZE {config.SMTP_MAX_MESSAGE_SIZE}")
        self._write("250 OK")

    def _cmd_helo(self, args: str) -> None:
        self._write("250 localhost")

    def _cmd_noop(self, args: str) -> None:
        self._write("250 OK")

    def _cmd_rset(self, args: str) -> None:
        self._reset_transaction()
        self._write("250 OK")

    def _cmd_quit(self, args: str) -> object:
        self._write("221 Bye")
        return _CLOSE

    def _cmd_auth(self, args: str) -> object:
        mechanism, _, initial = args.partition(" ")
        mechanism = mechanism.upper()
        if mechanism == "LOGIN":
            credentials = self._sasl_login()
        elif mechanism == "PLAIN":
            credentials = self._sasl_plain(initial.strip())
        else:
            self._write("504 5.5.4 Unrecognized authentication type")
            return None
        if credentials is None:
            return None
        return self._login(*credentials)

    def _sasl_login(self) -> tuple[str, str] | None:
        """AUTH LOGIN: Benutzer und Passwort einzeln per 334-Challenge abfragen."""
        values = []
        for challenge in (connection.SASL_LOGIN_USER, connection.SASL_LOGIN_PASS):
            self._write(f"334 {challenge}")
            response = self._read_continuation()
            if response is None:
                return None
            values.append(connection.b64decode_text(response))
        return values[0], values[1]

    def _sasl_plain(self, initial: str) -> tuple[str, str] | None:
        """AUTH PLAIN mit Initial-Response oder als SASL-Continuation (z. B. Jakarta Mail)."""
        if " " in initial:
            self._write("501 Syntax error")
            return None
        if not initial:
            self._write("334 ")
            response = self._read_continuation()
            if response is None:
                return None
            initial = response.strip()
        credentials = connection.parse_sasl_plain(initial)
        if credentials is None:
            self._write("535 Authentication failed")
        return credentials

    def _login(self, username: str, password: str) -> object:
        """Prüft Zugangsdaten gegen users.json und wendet Test-Fehlerverhalten an."""
        self.auth = False
        self.quota_error = None
        account = users.find_user(username)
        if account is None or account.get("password") != password:
            self._write("535 Authentication failed")
            return None

        behavior = account.get("behavior", "normal")
        if behavior in ("normal", "quota"):
            self.auth = True
            if behavior == "quota":
                self.quota_error = account.get("smtp", {})
            self._write("235 Authentication successful")
            return None

        # too_many / timeout: verzögerte temporäre Fehlerantwort, danach Verbindungsabbau
        time.sleep(float(account.get("delay_seconds", 0)))
        message = _format_error(
            account.get("smtp", {}), "421", "4.7.0", "Service not available, closing transmission channel"
        )
        self._write(message)
        return _CLOSE

    def _cmd_mail(self, args: str) -> None:
        if not args.upper().startswith("FROM:"):
            self._write("501 Syntax error: MAIL FROM:<address> expected")
            return
        if not self._transaction_allowed():
            return
        address, size = _parse_mail_from(args[len("FROM:"):])
        if size is not None and size > config.SMTP_MAX_MESSAGE_SIZE:
            self._write(_SIZE_EXCEEDED)
            return
        self.mail_from = address
        self.rcpt_to = []
        self._write("250 OK")

    def _cmd_rcpt(self, args: str) -> None:
        if not args.upper().startswith("TO:"):
            self._write("501 Syntax error: RCPT TO:<address> expected")
            return
        if not self._transaction_allowed():
            return
        self.rcpt_to.append(args[len("TO:"):])
        self._write("250 OK")

    def _cmd_data(self, args: str) -> object:
        if not self._transaction_allowed():
            return None
        if self.mail_from == "":
            self._write("503 Bad sequence of commands: MAIL FROM required")
            return None
        if not self.rcpt_to:
            self._write("503 Bad sequence of commands: RCPT TO required")
            return None
        self._write("354 End data with <CR><LF>.<CR><LF>")

        received = self._receive_data()
        if received is None:
            return _CLOSE
        data, size = received
        if size > config.SMTP_MAX_MESSAGE_SIZE:
            logger.warning("rejected message: size exceeds %d bytes", config.SMTP_MAX_MESSAGE_SIZE)
            self._write(_SIZE_EXCEEDED)
        elif self.quota_error is not None:
            self._write(_format_error(self.quota_error, "552", "5.2.2", "Mailbox full, quota exceeded"))
        else:
            self._store(data)
            self._write("250 Message accepted")
        self._reset_transaction()
        return None

    def _receive_data(self) -> tuple[bytes, int] | None:
        """Liest den DATA-Block bis zur Zeile mit dem einzelnen Punkt.

        Liefert ``(nachricht, größe)`` oder ``None`` bei Verbindungsende. Die
        Rohbytes werden verarbeitet, nur das Zeilenende wird normalisiert:
        Leerzeilen, Einrückungen, Leerzeichen am Zeilenende und 8-Bit-Zeichen in
        beliebigem Charset bleiben erhalten. Ab Überschreiten der Maximalgröße
        wird weitergelesen, aber nichts mehr gepuffert.
        """
        pieces: list[bytes] = []
        size = 0
        at_line_start = True
        while True:
            chunk = self._read_data_chunk()
            if chunk is None:
                return None
            # Ein Stück ohne Zeilenende ist der Anfang einer überlangen Zeile,
            # der Rest folgt im nächsten Stück.
            complete = chunk.endswith(b"\n")
            line = chunk.removesuffix(b"\n").removesuffix(b"\r") if complete else chunk
            line_start, at_line_start = at_line_start, complete
            if line_start and complete and line == b".":
                return b"".join(pieces), size
            # RFC 5321 §4.5.2 Dot-Stuffing: hebt das Escaping des Clients wieder auf.
            if line_start and line.startswith(b"."):
                line = line[1:]
            piece = line + b"\r\n" if complete else line
            size += len(piece)
            if size > config.SMTP_MAX_MESSAGE_SIZE:
                pieces = []
            else:
                pieces.append(piece)

    def _store(self, data: bytes) -> None:
        msg_id = storage.save_mail(self.mail_from, self.rcpt_to, data)
        headers = storage.parse_lenient(storage.load_mail(msg_id))
        logger.info(
            "incoming id=%s from=%s to=%s subject=%r",
            msg_id,
            headers.get("From", self.mail_from),
            headers.get("To", ", ".join(self.rcpt_to)),
            headers.get("Subject", ""),
        )


_COMMANDS: dict[str, Callable[[SMTPHandler, str], object]] = {
    "EHLO": SMTPHandler._cmd_ehlo,
    "HELO": SMTPHandler._cmd_helo,
    "NOOP": SMTPHandler._cmd_noop,
    "RSET": SMTPHandler._cmd_rset,
    "QUIT": SMTPHandler._cmd_quit,
    "AUTH": SMTPHandler._cmd_auth,
    "MAIL": SMTPHandler._cmd_mail,
    "RCPT": SMTPHandler._cmd_rcpt,
    "DATA": SMTPHandler._cmd_data,
}


class SMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_smtp(host: str | None = None, port: int | None = None) -> SMTPServer:
    address = (host or config.SMTP_HOST, port if port is not None else config.SMTP_PORT)
    return SMTPServer(address, SMTPHandler)
