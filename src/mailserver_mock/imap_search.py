"""SEARCH-Kriterien parsen und auswerten (RFC 3501 §6.4.4).

``parse`` baut aus den Argumenten ein Prädikat über ``Candidate``-Objekten.
Unbekannte oder unvollständige Kriterien werfen ``SearchError``, der Server
antwortet dann mit ``BAD``. Stillschweigendes Überspringen würde z. B. aus
``NOT SEEN`` ein ``SEEN`` machen.

Textkriterien vergleichen ohne Rücksicht auf Groß-/Kleinschreibung gegen den
dekodierten Inhalt: RFC-2047-Header, Base64/Quoted-Printable und Charsets der
Text-Parts werden aufgelöst.
"""
import time
from collections.abc import Callable
from datetime import date
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from functools import cached_property

from . import mime, storage

_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1
)}
_FLAG_KEYS = {
    "ANSWERED": "\\Answered",
    "DELETED": "\\Deleted",
    "DRAFT": "\\Draft",
    "FLAGGED": "\\Flagged",
    "SEEN": "\\Seen",
}
_HEADER_KEYS = {"FROM": "From", "TO": "To", "CC": "Cc", "BCC": "Bcc", "SUBJECT": "Subject"}
_SUPPORTED_CHARSETS = {"US-ASCII", "UTF-8"}


class SearchError(ValueError):
    """Syntaxfehler oder nicht unterstütztes Kriterium."""


class BadCharset(SearchError):
    """``CHARSET`` mit einem anderen Zeichensatz als US-ASCII/UTF-8."""


class Candidate:
    """Eine Mail während der Suche; Inhalt und Flags werden erst bei Bedarf geladen."""

    def __init__(self, seq: int, uid: int, max_seq: int, max_uid: int) -> None:
        self.seq = seq
        self.uid = uid
        self.max_seq = max_seq
        self.max_uid = max_uid

    @cached_property
    def flags(self) -> list[str]:
        return storage.load_flags(self.uid)

    @cached_property
    def raw(self) -> bytes:
        return storage.load_mail(self.uid)

    @cached_property
    def message(self) -> EmailMessage:
        return mime.parse(self.raw)

    @cached_property
    def internal_date(self) -> date:
        """Empfangsdatum (mtime der .eml) in UTC, wie INTERNALDATE in FETCH."""
        try:
            mtime = storage.mail_path(self.uid).stat().st_mtime
        except OSError:
            mtime = time.time()
        return date(*time.gmtime(mtime)[:3])

    @cached_property
    def sent_date(self) -> date | None:
        """Datum aus dem Date-Header, ohne Uhrzeit und Zeitzone (RFC 3501 §6.4.4)."""
        value = mime.header(self.message, "Date")
        if not value:
            return None
        try:
            return parsedate_to_datetime(value).date()
        except (TypeError, ValueError):
            return None

    def header_text(self, name: str) -> str:
        """Alle Werte eines Headers, nach RFC 2047 dekodiert."""
        try:
            return " ".join(str(v) for v in self.message.get_all(name) or [])
        except Exception:  # noqa: BLE001 - kaputte Encoded-Words: Rohwerte durchsuchen
            return " ".join(str(v) for k, v in self.message.raw_items() if k.lower() == name.lower())

    def body_text(self) -> str:
        return mime.all_text(self.message)

    def full_text(self) -> str:
        headers = " ".join(f"{k}: {self.header_text(k)}" for k in dict.fromkeys(self.message.keys()))
        return headers + "\n" + self.body_text()


Predicate = Callable[[Candidate], bool]


def tokenize(args: str) -> list[str]:
    """Zerlegt in Atome, Quoted-Strings (ohne Anführungszeichen) und Klammern.

    Literale ``{n}`` hat der Server vorher schon in Quoted-Strings umgewandelt.
    Quoted-Strings behalten ein Präfix ``"``, damit ``"("`` nicht als Klammer gilt.
    """
    tokens: list[str] = []
    i = 0
    while i < len(args):
        c = args[i]
        if c in " \t":
            i += 1
        elif c in "()":
            tokens.append(c)
            i += 1
        elif c == '"':
            i += 1
            value = []
            while i < len(args) and args[i] != '"':
                if args[i] == "\\" and i + 1 < len(args):
                    i += 1
                value.append(args[i])
                i += 1
            if i >= len(args):
                raise SearchError("unterminated quoted string")
            i += 1
            tokens.append('"' + "".join(value))
        else:
            start = i
            while i < len(args) and args[i] not in ' \t()"':
                i += 1
            tokens.append(args[start:i])
    return tokens


def _parse_date(value: str) -> date:
    try:
        day, month, year = value.split("-")
        return date(int(year), _MONTHS[month.upper()], int(day))
    except (KeyError, ValueError) as exc:
        raise SearchError(f"invalid date {value!r}") from exc


def _parse_seq_set(value: str, maximum: int) -> set[int]:
    """Sequence-Set nach RFC 3501 §9 (``1``, ``2:4``, ``3:*``, ``1,5:7``)."""
    result: set[int] = set()
    for part in value.split(","):
        bounds = []
        for bound in part.split(":"):
            if bound == "*":
                bounds.append(maximum)
            elif bound.isdigit() and int(bound) > 0:
                bounds.append(int(bound))
            else:
                raise SearchError(f"invalid sequence set {value!r}")
        if len(bounds) == 1:
            result.add(bounds[0])
        elif len(bounds) == 2:
            low, high = sorted(bounds)
            result.update(range(low, high + 1))
        else:
            raise SearchError(f"invalid sequence set {value!r}")
    return result


def _is_seq_set(token: str) -> bool:
    return bool(token) and token[0] != '"' and all(c.isdigit() or c in ":,*" for c in token)


class _Parser:
    def __init__(self, tokens: list[str]) -> None:
        self.tokens = tokens
        self.pos = 0

    def _next(self, what: str = "argument") -> str:
        if self.pos >= len(self.tokens):
            raise SearchError(f"missing {what}")
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def _string(self) -> str:
        token = self._next("string")
        if token in ("(", ")"):
            raise SearchError("string expected")
        return token.removeprefix('"')

    def _number(self) -> int:
        token = self._next("number")
        if not token.isdigit():
            raise SearchError(f"number expected, got {token!r}")
        return int(token)

    def parse_all(self) -> Predicate:
        if self.pos < len(self.tokens) and self.tokens[self.pos].upper() == "CHARSET":
            self.pos += 1
            charset = self._string().upper()
            if charset not in _SUPPORTED_CHARSETS:
                raise BadCharset(charset)
        keys = []
        while self.pos < len(self.tokens):
            keys.append(self.parse_key())
        if not keys:
            raise SearchError("missing search criteria")
        return lambda c: all(k(c) for k in keys)

    def parse_key(self) -> Predicate:
        token = self._next("search key")
        if token == "(":
            keys = []
            while self.pos < len(self.tokens) and self.tokens[self.pos] != ")":
                keys.append(self.parse_key())
            self._next("')'")
            if not keys:
                raise SearchError("empty parenthesized list")
            return lambda c: all(k(c) for k in keys)
        if token == ")":
            raise SearchError("unexpected ')'")
        if token.startswith('"'):
            raise SearchError(f"unexpected string {token[1:]!r}")

        key = token.upper()
        if key == "ALL":
            return lambda c: True
        if key in _FLAG_KEYS:
            flag = _FLAG_KEYS[key]
            return lambda c: flag in c.flags
        if key.startswith("UN") and key[2:] in _FLAG_KEYS:
            flag = _FLAG_KEYS[key[2:]]
            return lambda c: flag not in c.flags
        if key in ("KEYWORD", "UNKEYWORD"):
            keyword = self._string()
            if key == "KEYWORD":
                return lambda c: keyword in c.flags
            return lambda c: keyword not in c.flags
        if key == "NEW":
            # NEW = RECENT UNSEEN. Ohne \Recent-Tracking zählt jede ungelesene Mail.
            return lambda c: "\\Seen" not in c.flags
        if key == "OLD":
            return lambda c: True  # kein \Recent-Tracking: jede Mail ist "old"
        if key == "RECENT":
            return lambda c: False
        if key == "NOT":
            inner = self.parse_key()
            return lambda c: not inner(c)
        if key == "OR":
            left, right = self.parse_key(), self.parse_key()
            return lambda c: left(c) or right(c)
        if key == "UID":
            value = self._next("UID set")
            return lambda c: c.uid in _parse_seq_set(value, c.max_uid)
        if key in _HEADER_KEYS:
            name, needle = _HEADER_KEYS[key], self._string().casefold()
            return lambda c: needle in c.header_text(name).casefold()
        if key == "HEADER":
            name, needle = self._string(), self._string().casefold()
            # Leerer Suchstring: jede Mail, die das Feld überhaupt hat.
            return lambda c: name in c.message and needle in c.header_text(name).casefold()
        if key == "BODY":
            needle = self._string().casefold()
            return lambda c: needle in c.body_text().casefold()
        if key == "TEXT":
            needle = self._string().casefold()
            return lambda c: needle in c.full_text().casefold()
        if key in ("SINCE", "BEFORE", "ON"):
            day = _parse_date(self._string())
            return _date_predicate(key, day, lambda c: c.internal_date)
        if key in ("SENTSINCE", "SENTBEFORE", "SENTON"):
            day = _parse_date(self._string())
            return _date_predicate(key.removeprefix("SENT"), day, lambda c: c.sent_date)
        if key in ("LARGER", "SMALLER"):
            size = self._number()
            if key == "LARGER":
                return lambda c: len(c.raw) > size
            return lambda c: len(c.raw) < size
        if _is_seq_set(token):
            # Validierung jetzt, damit Syntaxfehler auch bei leerer Mailbox auffallen.
            _parse_seq_set(token, 1)
            return lambda c: c.seq in _parse_seq_set(token, c.max_seq)
        raise SearchError(f"unsupported search key {token}")


def _date_predicate(op: str, day: date, get: Callable[[Candidate], date | None]) -> Predicate:
    def check(c: Candidate) -> bool:
        value = get(c)
        if value is None:
            return False
        if op == "SINCE":
            return value >= day
        if op == "BEFORE":
            return value < day
        return value == day

    return check


def parse(args: str) -> Predicate:
    """Baut das Prädikat; wirft ``SearchError`` bzw. ``BadCharset``."""
    return _Parser(tokenize(args)).parse_all()


def search(args: str, uids: list[int]) -> list[Candidate]:
    """Liefert alle passenden Mails in Sequenzreihenfolge."""
    predicate = parse(args)
    max_seq, max_uid = len(uids), (uids[-1] if uids else 0)
    candidates = [Candidate(n, uid, max_seq, max_uid) for n, uid in enumerate(uids, start=1)]
    return [c for c in candidates if predicate(c)]
