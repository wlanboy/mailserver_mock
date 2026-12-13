"""Minimaler IMAP4rev1-Mock: LOGIN, AUTHENTICATE, LIST, SELECT/EXAMINE, STATUS, FETCH,
UID, STORE, SEARCH, NOOP, CHECK, EXPUNGE, CLOSE, IDLE, LOGOUT."""
import logging
import re
import select
import shlex
import socketserver
import time
from collections.abc import Callable
from typing import Any

from . import config, connection, imap_fetch, imap_search, storage, users

# Während IDLE prüft der Server in diesem Abstand auf neue oder gelöschte Mails.
_IDLE_POLL_SECONDS = 1.0

_CAPABILITIES = "IMAP4rev1 AUTH=PLAIN AUTH=LOGIN SASL-IR IDLE"

logger = logging.getLogger(__name__)


class _ClientGone(Exception):
    """Client hat die Verbindung mitten in einem mehrzeiligen Dialog geschlossen."""


def _format_response_code(cfg: dict[str, Any], default_code: str, default_message: str) -> str:
    code = cfg.get("response_code", default_code)
    message = cfg.get("message", default_message)
    return f"[{code}] {message}"


def _parse_seq_id(s: str, max_id: int) -> int:
    if s == "*":
        return max_id
    try:
        return int(s)
    except ValueError:
        return 0


_SEQ_NUM = r"(?:[1-9][0-9]*|\*)"
_SEQ_SET_RE = re.compile(rf"^{_SEQ_NUM}(?::{_SEQ_NUM})?(?:,{_SEQ_NUM}(?::{_SEQ_NUM})?)*$")


def _parse_seq_set(seq_set: str, max_id: int) -> list[int]:
    """Parst IMAP-Sequence-Sets: "1", "1:*", "2:4", "1,3,5:7"."""
    ids = []
    for part in seq_set.split(","):
        part = part.strip()
        if ":" in part:
            range_parts = part.split(":")
            if len(range_parts) != 2:
                continue
            start = _parse_seq_id(range_parts[0], max_id)
            end = _parse_seq_id(range_parts[1], max_id)
            if start > end:
                start, end = end, start
            ids.extend(range(max(start, 1), min(end, max_id) + 1))
        else:
            i = _parse_seq_id(part, max_id)
            if 0 < i <= max_id:
                ids.append(i)
    return sorted(set(ids))


def _resolve_messages(seq_set: str, uids: list[int], is_uid: bool) -> list[tuple[int, int]]:
    """Bildet ein Sequence-Set auf (Sequenznummer, UID)-Paare ab.

    ``uids`` ist ``storage.list_ids()``: Sequenznummer n gehört zu ``uids[n-1]``.
    Bei ``is_uid`` bezieht sich das Set auf UIDs, ``*`` ist dann die höchste UID.
    UIDs ohne Mail (Lücken) werden übersprungen.
    """
    if is_uid:
        seq_of = {uid: n for n, uid in enumerate(uids, start=1)}
        wanted = _parse_seq_set(seq_set, uids[-1] if uids else 0)
        return [(seq_of[uid], uid) for uid in wanted if uid in seq_of]
    return [(n, uids[n - 1]) for n in _parse_seq_set(seq_set, len(uids))]


_LITERAL_RE = re.compile(r"\{(\d+)\}$")
# Gilt für die ganze Kommandozeile samt aller Literale, nicht pro Literal.
_MAX_LITERAL_SIZE = 64 * 1024


def _quote_literal(data: str) -> str:
    """Wandelt Literal-Inhalt in einen IMAP-Quoted-String um.

    Die Escapes (``\\`` und ``\"``) verstehen ``shlex.split`` im POSIX-Modus und
    der SEARCH-Tokenizer genauso wie ein IMAP-Parser, die Handler sehen danach
    nur noch Quoted-Strings.
    """
    return '"' + data.replace("\\", "\\\\").replace('"', '\\"') + '"'


_SYSTEM_FLAGS = "\\Answered \\Flagged \\Deleted \\Seen \\Draft"
_READ_WRITE = "READ-WRITE"
_READ_ONLY = "READ-ONLY"
_STORE_ACTIONS = ("FLAGS", "FLAGS.SILENT", "+FLAGS", "+FLAGS.SILENT", "-FLAGS", "-FLAGS.SILENT")

# Mindestzustand für ein Kommando (RFC 3501 §3): jederzeit, nach LOGIN oder
# nach SELECT/EXAMINE. Die Prüfung macht _session() vor dem Aufruf des Handlers.
_ANY = "any"
_AUTH = "authenticated"
_SELECTED = "selected"

# Rückgabewert eines Handlers, der die Verbindung beenden will (LOGOUT).
_CLOSE = object()


def _add_seen(flags: list[str]) -> list[str]:
    return flags if "\\Seen" in flags else [*flags, "\\Seen"]


class IMAPHandler(socketserver.StreamRequestHandler):
    # setup() setzt damit settimeout() auf dem Client-Socket.
    timeout = config.IMAP_TIMEOUT

    auth: bool
    quota_error: dict[str, Any] | None
    selected: str | None  # None, _READ_WRITE (SELECT) oder _READ_ONLY (EXAMINE)
    known_uids: list[int]  # UIDs, die der Client nach dem letzten Bericht kennt

    # --- Ein-/Ausgabe ---------------------------------------------------------

    def _write(self, msg: str) -> None:
        self.wfile.write((msg + "\r\n").encode("utf-8"))

    def _read(self) -> tuple[str | None, bool]:
        """Liest eine Zeile (höchstens connection.MAX_LINE Bytes) und meldet Überlänge mit.

        Rückgabe ``(line, too_long)``; ``line`` ist ``None`` bei Verbindungsende.
        """
        line, too_long = connection.read_line(self.rfile)
        if line is None:
            return None, False
        return line.decode("utf-8", errors="replace"), too_long

    def _read_continuation(self, tag: str) -> str | None:
        """Liest eine Client-Antwort auf ``+``; ``None`` bei zu langer Zeile (BAD gesendet)."""
        line, too_long = self._read()
        if line is None:
            raise _ClientGone
        if too_long:
            self._write(f"{tag} BAD Line too long")
            return None
        return line.strip()

    def _input_pending(self) -> bool:
        """True, wenn der Client etwas geschickt hat, ohne zu blockieren.

        Prüft zuerst den Lesepuffer von ``rfile`` (dort kann schon ein
        ``DONE`` liegen, das der Socket nicht mehr meldet), dann den Socket.
        """
        sock = self.connection
        sock.setblocking(False)
        try:
            if self.rfile.peek(1):  # type: ignore[attr-defined]  # BufferedReader
                return True
        finally:
            sock.settimeout(self.timeout)
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable)

    def _read_command(self) -> str | None:
        """Liest eine Kommandozeile samt synchronisierender Literale (``{n}``).

        Endet die Zeile auf ``{n}``, bestätigt der Server mit ``+ Ready``, liest
        genau n Bytes und danach den Rest der Zeile. Das Literal wird als
        Quoted-String in die Zeile eingesetzt. Gibt ``None`` bei Verbindungsende
        zurück und ``""``, wenn ein zu großes Literal abgelehnt wurde.
        """
        line, too_long = self._read()
        if line is None:
            return None
        tag = line.split(" ", 1)[0]
        if too_long:
            self._write(f"{tag or '*'} BAD Command line too long")
            return ""
        line = line.rstrip("\r\n")
        while match := _LITERAL_RE.search(line):
            size = int(match.group(1))
            if len(line) + size > _MAX_LITERAL_SIZE:
                self._write(f"{tag} BAD Literal too large")
                return ""
            self._write("+ Ready for literal data")
            self.wfile.flush()
            data = self.rfile.read(size)
            rest, too_long = self._read()
            if len(data) < size or rest is None:
                return None
            if too_long:
                self._write(f"{tag} BAD Command line too long")
                return ""
            literal = _quote_literal(data.decode("utf-8", errors="replace"))
            line = line[: match.start()] + literal + rest.rstrip("\r\n")
        return line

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
                self._write("* BYE Autologout; idle for too long")
            except OSError:
                pass

    def _session(self) -> None:
        self._write("* OK IMAP4rev1 Service Ready")

        self.auth = False
        self.quota_error = None
        self.selected = None
        self.known_uids = []

        while True:
            line = self._read_command()
            if line is None:
                return
            line = line.strip()
            if line == "":
                continue

            parts = line.split(" ", 2)
            if len(parts) < 2:
                continue
            tag = parts[0]
            cmd = parts[1].upper()
            args = parts[2] if len(parts) == 3 else ""

            entry = _COMMANDS.get(cmd)
            if entry is None:
                logger.warning("unhandled command cmd=%s args=%r", cmd, args)
                self._write(f"{tag} BAD Unknown command")
                continue
            handler, state = entry
            if state != _ANY and not self.auth:
                self._write(f"{tag} NO Authenticate first")
                continue
            if state == _SELECTED and self.selected is None:
                self._write(f"{tag} BAD No mailbox selected")
                continue
            if handler(self, tag, cmd, args) is _CLOSE:
                return

    # --- Kommandos ------------------------------------------------------------
    # Alle Handler haben die Signatur (tag, cmd, args), siehe _COMMANDS.

    def _cmd_capability(self, tag: str, cmd: str, args: str) -> None:
        self._write(f"* CAPABILITY {_CAPABILITIES}")
        self._write(f"{tag} OK CAPABILITY completed")

    def _cmd_login(self, tag: str, cmd: str, args: str) -> None:
        try:
            a = shlex.split(args)
        except ValueError:
            a = []
        if len(a) != 2:
            self._write(f"{tag} BAD LOGIN syntax")
            return
        self._login(tag, a[0], a[1])

    def _cmd_authenticate(self, tag: str, cmd: str, args: str) -> None:
        """SASL PLAIN (RFC 4616, auch mit Initial-Response nach RFC 4959) und LOGIN."""
        mechanism, _, initial = args.strip().partition(" ")
        mechanism = mechanism.upper()
        if mechanism == "PLAIN":
            if not initial:
                self._write("+ ")
                initial = self._read_continuation(tag)
                if initial is None:
                    return
            if initial == "*":
                self._write(f"{tag} BAD AUTHENTICATE cancelled")
                return
            credentials = connection.parse_sasl_plain(initial)
            if credentials is None:
                self._write(f"{tag} NO AUTHENTICATE failed")
                return
        elif mechanism == "LOGIN":
            values = []
            for challenge in (connection.SASL_LOGIN_USER, connection.SASL_LOGIN_PASS):
                self._write(f"+ {challenge}")
                response = self._read_continuation(tag)
                if response is None:
                    return
                if response == "*":
                    self._write(f"{tag} BAD AUTHENTICATE cancelled")
                    return
                values.append(connection.b64decode_text(response))
            credentials = (values[0], values[1])
        else:
            self._write(f"{tag} NO Unsupported authentication mechanism")
            return
        self._login(tag, *credentials, command="AUTHENTICATE")

    def _cmd_list(self, tag: str, cmd: str, args: str) -> None:
        self._write('* LIST (\\HasNoChildren) "/" "INBOX"')
        self._write(f"{tag} OK LIST completed")

    def _cmd_noop(self, tag: str, cmd: str, args: str) -> None:
        self._report_changes()
        self._write(f"{tag} OK NOOP completed")

    def _cmd_check(self, tag: str, cmd: str, args: str) -> None:
        self._report_changes()
        self._write(f"{tag} OK CHECK completed")

    def _cmd_close(self, tag: str, cmd: str, args: str) -> None:
        if self.selected == _READ_WRITE:
            self._expunge_deleted()  # CLOSE löscht ohne EXPUNGE-Antworten
        self.selected = None
        self.known_uids = []
        self._write(f"{tag} OK CLOSE completed")

    def _cmd_idle(self, tag: str, cmd: str, args: str) -> None:
        """RFC 2177: meldet neue und gelöschte Mails, bis der Client ``DONE`` schickt.

        Der Server prüft alle ``_IDLE_POLL_SECONDS`` die Mailbox. Ohne Eingabe
        endet IDLE nach IMAP_TIMEOUT mit ``* BYE`` (über TimeoutError in handle()).
        """
        self._write("+ idling")
        deadline = time.monotonic() + self.timeout if self.timeout else None
        while not self._input_pending():
            self._report_changes()
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError
            wait = _IDLE_POLL_SECONDS if remaining is None else min(_IDLE_POLL_SECONDS, remaining)
            select.select([self.connection], [], [], wait)
        line, _ = self._read()
        if line is None:
            raise _ClientGone
        if line.strip().upper() != "DONE":
            self._write(f"{tag} BAD Expected DONE")
            return
        self._report_changes()
        self._write(f"{tag} OK IDLE terminated")

    def _cmd_logout(self, tag: str, cmd: str, args: str) -> object:
        self._write("* BYE IMAP server logging out")
        self._write(f"{tag} OK LOGOUT completed")
        return _CLOSE

    def _login(self, tag: str, username: str, password: str, command: str = "LOGIN") -> None:
        account = users.find_user(username)
        if account is None or account.get("password") != password:
            self._write(f"{tag} NO {command} failed")
            return

        behavior = account.get("behavior", "normal")
        if behavior in ("normal", "quota"):
            self.auth = True
            if behavior == "quota":
                self.quota_error = account.get("imap", {})
            self._write(f"{tag} OK {command} completed")
            return

        # too_many / timeout: verzögerte temporäre Fehlerantwort statt Login-Erfolg
        time.sleep(float(account.get("delay_seconds", 0)))
        response = _format_response_code(account.get("imap", {}), "UNAVAILABLE", "Temporary failure, please try again later")
        self._write(f"{tag} NO {response}")

    def _cmd_select(self, tag: str, cmd: str, args: str) -> None:
        # Ein fehlgeschlagenes SELECT hebt die bisherige Auswahl auf (RFC 3501 §6.3.1).
        self.selected = None
        self.known_uids = []
        if self.quota_error is not None:
            self._write(f"{tag} NO {_format_response_code(self.quota_error, 'OVERQUOTA', 'Quota exceeded')}")
            return

        mode = _READ_ONLY if cmd == "EXAMINE" else _READ_WRITE
        uids = storage.list_ids()
        first_unseen = next(
            (n for n, uid in enumerate(uids, start=1) if "\\Seen" not in storage.load_flags(uid)),
            None,
        )
        permanent = f"{_SYSTEM_FLAGS} \\*" if mode == _READ_WRITE else ""

        self._write(f"* FLAGS ({_SYSTEM_FLAGS})")
        self._write(f"* OK [PERMANENTFLAGS ({permanent})] Flags permitted")
        self._write(f"* {len(uids)} EXISTS")
        self._write("* 0 RECENT")
        if first_unseen is not None:
            self._write(f"* OK [UNSEEN {first_unseen}] First unseen")
        self._write(f"* OK [UIDVALIDITY {storage.uid_validity()}] UIDs valid")
        self._write(f"* OK [UIDNEXT {storage.next_id()}] Predicted next UID")
        self.selected = mode
        self.known_uids = uids
        self._write(f"{tag} OK [{mode}] {cmd} completed")

    def _report_changes(self) -> None:
        """Meldet Mails, die seit dem letzten Bericht verschwunden oder neu sind.

        Das ist der Grund, warum Clients NOOP schicken: neue Mails tauchen als
        ``* <n> EXISTS`` auf, extern gelöschte als ``* <n> EXPUNGE``.
        """
        if self.selected is None:
            return
        current = storage.list_ids()
        present = set(current)
        # Absteigend melden, dann bleiben die Sequenznummern davor gültig.
        for seq in range(len(self.known_uids), 0, -1):
            if self.known_uids[seq - 1] not in present:
                self._write(f"* {seq} EXPUNGE")
        remaining = sum(1 for uid in self.known_uids if uid in present)
        if len(current) > remaining:
            self._write(f"* {len(current)} EXISTS")
        self.known_uids = current

    def _expunge_deleted(self) -> list[int]:
        """Löscht alle Mails mit \\Deleted, liefert die zu meldenden Sequenznummern.

        Jede EXPUNGE-Antwort verschiebt die folgenden Nummern sofort um eins
        (RFC 3501 §7.4.1), daher wird der Versatz mitgezählt.
        """
        uids = storage.list_ids()
        expunged: list[int] = []
        kept = []
        for seq, uid in enumerate(uids, start=1):
            if "\\Deleted" in storage.load_flags(uid) and storage.delete_mail(uid):
                expunged.append(seq - len(expunged))
            else:
                kept.append(uid)
        self.known_uids = kept
        return expunged

    def _cmd_expunge(self, tag: str, cmd: str, args: str) -> None:
        if self.selected == _READ_ONLY:
            self._write(f"{tag} NO Mailbox is read-only")
            return
        self._report_changes()  # Sequenznummern des Clients auf den aktuellen Stand bringen
        for seq in self._expunge_deleted():
            self._write(f"* {seq} EXPUNGE")
        self._write(f"{tag} OK EXPUNGE completed")

    def _cmd_status(self, tag: str, cmd: str, args: str) -> None:
        paren_start = args.find("(")
        paren_end = args.rfind(")")
        if paren_start == -1 or paren_end == -1 or paren_end < paren_start:
            self._write(f"{tag} BAD STATUS syntax")
            return

        mailbox = args[:paren_start].strip().strip('"') or "INBOX"
        items = args[paren_start + 1 : paren_end].split()

        uids = storage.list_ids()
        unseen = sum(1 for uid in uids if "\\Seen" not in storage.load_flags(uid))
        values = {
            "MESSAGES": len(uids),
            "RECENT": 0,
            "UIDNEXT": storage.next_id(),
            "UIDVALIDITY": storage.uid_validity(),
            "UNSEEN": unseen,
        }

        result = [f"{item.upper()} {values[item.upper()]}" for item in items if item.upper() in values]
        self._write(f'* STATUS "{mailbox}" ({" ".join(result)})')
        self._write(f"{tag} OK STATUS completed")

    def _cmd_uid(self, tag: str, cmd: str, args: str) -> None:
        sub, _, rest = args.strip().partition(" ")
        sub = sub.upper()
        if not sub:
            self._write(f"{tag} BAD UID syntax")
        elif sub == "FETCH":
            self._fetch(tag, rest, is_uid=True)
        elif sub == "SEARCH":
            self._search(tag, rest, is_uid=True)
        elif sub == "STORE":
            self._store(tag, rest, is_uid=True)
        else:
            logger.warning("unhandled UID subcommand sub=%s args=%r", sub, args)
            self._write(f"{tag} BAD UID command not supported")

    def _cmd_fetch(self, tag: str, cmd: str, args: str) -> None:
        self._fetch(tag, args)

    def _cmd_store(self, tag: str, cmd: str, args: str) -> None:
        self._store(tag, args)

    def _cmd_search(self, tag: str, cmd: str, args: str) -> None:
        self._search(tag, args)

    def _fetch(self, tag: str, args: str, is_uid: bool = False) -> None:
        fields = args.split(None, 1)
        if len(fields) < 2 or not _SEQ_SET_RE.match(fields[0]):
            self._write(f"{tag} BAD FETCH syntax")
            return
        try:
            items = imap_fetch.parse_items(fields[1])
        except ValueError as exc:
            self._write(f"{tag} BAD FETCH {exc}")
            return

        mark_seen = self.selected != _READ_ONLY and imap_fetch.marks_seen(items)
        log_content = imap_fetch.delivers_content(items)

        for seq, msg_id in _resolve_messages(fields[0], storage.list_ids(), is_uid):
            flags = storage.load_flags(msg_id)
            flags_changed = mark_seen and "\\Seen" not in flags
            if flags_changed:
                flags = storage.update_flags(msg_id, _add_seen)
                if flags is None:  # zwischendurch gelöscht
                    continue

            message = imap_fetch.StoredMessage(msg_id)
            self.wfile.write(imap_fetch.render(seq, message, flags, items, include_uid=is_uid, include_flags=flags_changed))

            if log_content:
                headers = storage.parse_lenient(message.raw)
                logger.info(
                    "outgoing id=%s from=%s to=%s subject=%r",
                    msg_id,
                    headers.get("From", "NIL"),
                    headers.get("To", "NIL"),
                    headers.get("Subject", ""),
                )
        self.wfile.flush()

        self._write(f"{tag} OK FETCH completed")

    def _store(self, tag: str, args: str, is_uid: bool = False) -> None:
        parts = args.split()
        if len(parts) < 3:
            self._write(f"{tag} BAD STORE syntax")
            return
        seq_set = parts[0]
        action = parts[1].upper()
        new_flags = " ".join(parts[2:]).strip("()").split()

        if not _SEQ_SET_RE.match(seq_set):
            self._write(f"{tag} BAD STORE invalid sequence set")
            return
        if action not in _STORE_ACTIONS:
            self._write(f"{tag} BAD STORE action")
            return
        if self.selected == _READ_ONLY:
            self._write(f"{tag} NO Mailbox is read-only")
            return

        def change(current: list[str]) -> list[str]:
            if action.startswith("+"):
                return list(dict.fromkeys(current + new_flags))
            if action.startswith("-"):
                return [f for f in current if f not in new_flags]
            return list(dict.fromkeys(new_flags))

        for seq, msg_id in _resolve_messages(seq_set, storage.list_ids(), is_uid):
            current = storage.update_flags(msg_id, change)
            if current is None or ".SILENT" in action:
                continue
            uid_part = f" UID {msg_id}" if is_uid else ""
            self._write(f"* {seq} FETCH (FLAGS ({' '.join(current)}){uid_part})")
        self._write(f"{tag} OK STORE completed")

    def _search(self, tag: str, args: str, is_uid: bool = False) -> None:
        """SEARCH nach RFC 3501 §6.4.4, Auswertung in imap_search.

        Die Antwort enthält Sequenznummern, bei ``UID SEARCH`` die UIDs.
        """
        try:
            matches = imap_search.search(args, storage.list_ids())
        except imap_search.BadCharset:
            self._write(f"{tag} NO [BADCHARSET (UTF-8 US-ASCII)] Unsupported charset")
            return
        except imap_search.SearchError as exc:
            self._write(f"{tag} BAD SEARCH {exc}")
            return
        numbers = " ".join(str(m.uid if is_uid else m.seq) for m in matches)
        self._write(f"* SEARCH {numbers}".rstrip())
        self._write(f"{tag} OK SEARCH completed")


_Handler = Callable[[IMAPHandler, str, str, str], object]
_COMMANDS: dict[str, tuple[_Handler, str]] = {
    "CAPABILITY": (IMAPHandler._cmd_capability, _ANY),
    "LOGIN": (IMAPHandler._cmd_login, _ANY),
    "AUTHENTICATE": (IMAPHandler._cmd_authenticate, _ANY),
    "LIST": (IMAPHandler._cmd_list, _ANY),
    "NOOP": (IMAPHandler._cmd_noop, _ANY),
    "LOGOUT": (IMAPHandler._cmd_logout, _ANY),
    "SELECT": (IMAPHandler._cmd_select, _AUTH),
    "EXAMINE": (IMAPHandler._cmd_select, _AUTH),
    "STATUS": (IMAPHandler._cmd_status, _AUTH),
    "IDLE": (IMAPHandler._cmd_idle, _AUTH),
    "UID": (IMAPHandler._cmd_uid, _SELECTED),
    "FETCH": (IMAPHandler._cmd_fetch, _SELECTED),
    "STORE": (IMAPHandler._cmd_store, _SELECTED),
    "SEARCH": (IMAPHandler._cmd_search, _SELECTED),
    "CHECK": (IMAPHandler._cmd_check, _SELECTED),
    "CLOSE": (IMAPHandler._cmd_close, _SELECTED),
    "EXPUNGE": (IMAPHandler._cmd_expunge, _SELECTED),
}


class IMAPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_imap(host: str | None = None, port: int | None = None) -> IMAPServer:
    address = (host or config.IMAP_HOST, port if port is not None else config.IMAP_PORT)
    return IMAPServer(address, IMAPHandler)
