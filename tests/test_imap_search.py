"""IMAP-SEARCH: Parser, logische Verknüpfungen, dekodierte Textsuche, Fehler."""
import imaplib
import os
import time
import unittest

from support import (
    IMAP_HOST,
    IMAP_PORT,
    MULTIPART_MAIL,
    reset_mails,
    smtp_send_mail,
    start_servers,
)

from mailserver_mock import config, imap_search, storage

setUpModule = start_servers

_QP_MAIL = (
    "Subject: =?utf-8?b?w5xiZXJ3ZWlzdW5n?=\r\n"
    "From: Bank <bank@example.com>\r\n"
    "Message-ID: <qp@example.com>\r\n"
    "MIME-Version: 1.0\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "Content-Transfer-Encoding: quoted-printable\r\n"
    "\r\n"
    "Betrag: 100 Euro f=C3=BCr M=C3=BCller"
)


class ImapSearchTests(unittest.TestCase):
    """Drei Mails: 1 gelesen, 2 multipart (ungelesen, geflaggt), 3 QP-kodiert (ungelesen)."""

    def setUp(self):
        reset_mails()
        smtp_send_mail("<a@b>", "<c@d>", "Subject: erste\r\n\r\nplain body one")
        smtp_send_mail("<a@b>", "<c@d>", MULTIPART_MAIL)
        smtp_send_mail("<a@b>", "<c@d>", _QP_MAIL)
        storage.save_flags(1, ["\\Seen"])
        storage.save_flags(2, ["\\Flagged", "$Important"])
        self.client = imaplib.IMAP4(IMAP_HOST, IMAP_PORT)
        self.client.login("testuser", "testpass")
        self.client.select("INBOX")

    def tearDown(self):
        self.client.logout()

    def search(self, *criteria):
        typ, data = self.client.search(None, *criteria)
        self.assertEqual(typ, "OK", data)
        return data[0].decode().split()

    def test_not_and_or(self):
        self.assertEqual(self.search("NOT", "SEEN"), ["2", "3"])
        self.assertEqual(self.search("OR", "SEEN", "FLAGGED"), ["1", "2"])
        self.assertEqual(self.search("NOT", "OR", "SEEN", "FLAGGED"), ["3"])

    def test_parenthesized_list(self):
        self.assertEqual(self.search("OR", "(SEEN SUBJECT erste)", "(FLAGGED UNSEEN)"), ["1", "2"])

    def test_body_search_in_multipart(self):
        """Regressionstest: BODY durchsuchte bei Multipart die repr() der Part-Objekte."""
        self.assertEqual(self.search("BODY", "reset"), ["2"])
        self.assertEqual(self.search("BODY", "Alice"), ["2"])

    def test_decoded_header_and_body(self):
        self.assertEqual(self.search("SUBJECT", '"Grüße"'.encode()), ["2"])
        self.assertEqual(self.search("SUBJECT", "überweisung".encode()), ["3"])
        self.assertEqual(self.search("BODY", "müller".encode()), ["3"])
        self.assertEqual(self.search("FROM", "jürgen".encode()), ["2"])

    def test_text_searches_headers_and_body(self):
        self.assertEqual(self.search("TEXT", "qp@example.com"), ["3"])
        self.assertEqual(self.search("TEXT", "one"), ["1"])

    def test_header_and_keyword(self):
        self.assertEqual(self.search("HEADER", "Message-ID", "qp@"), ["3"])
        self.assertEqual(self.search("HEADER", "Cc", '""'), ["2"])
        self.assertEqual(self.search("KEYWORD", "$Important"), ["2"])
        self.assertEqual(self.search("UNKEYWORD", "$Important"), ["1", "3"])

    def test_size(self):
        size_2 = len(storage.load_mail(2))
        self.assertEqual(self.search("LARGER", str(size_2 - 1)), ["2"])
        self.assertEqual(self.search("SMALLER", str(size_2)), ["1", "3"])

    def test_dates(self):
        old = time.mktime((2026, 1, 15, 12, 0, 0, 0, 0, -1))
        os.utime(config.MAIL_DIR / "1.eml", (old, old))
        self.assertEqual(self.search("BEFORE", "1-Feb-2026"), ["1"])
        self.assertEqual(self.search("ON", "15-Jan-2026"), ["1"])
        self.assertEqual(self.search("SINCE", "1-Feb-2026"), ["2", "3"])
        # Date-Header von Mail 2: Tue, 03 Nov 2026
        self.assertEqual(self.search("SENTON", "3-Nov-2026"), ["2"])
        self.assertEqual(self.search("SENTBEFORE", "4-Nov-2026", "SENTSINCE", "3-Nov-2026"), ["2"])

    def test_sequence_sets_and_uid(self):
        self.assertEqual(self.search("2:*"), ["2", "3"])
        self.assertEqual(self.search("UID", "1,3"), ["1", "3"])
        typ, data = self.client.uid("SEARCH", "UNSEEN")
        self.assertEqual((typ, data), ("OK", [b"2 3"]))

    def test_charset(self):
        self.assertEqual(self.search("CHARSET", "UTF-8", "ALL"), ["1", "2", "3"])
        typ, data = self.client._simple_command("SEARCH", "CHARSET", "KOI8-R", "ALL")  # noqa: SLF001 - imaplib meldet NO sonst als Exception
        self.assertEqual(typ, "NO")
        self.assertIn(b"BADCHARSET", data[-1])

    def test_unknown_or_incomplete_criteria_are_rejected(self):
        """Regressionstest: Unbekanntes wurde übersprungen, aus NOT SEEN wurde SEEN."""
        for criteria in (("XYZZY",), ("SUBJECT",), ("OR", "SEEN"), ("(SEEN",), ("SINCE", "gestern"), ("0",)):
            with self.subTest(criteria=criteria), self.assertRaises(imaplib.IMAP4.error):
                self.client.search(None, *criteria)


class TokenizerTests(unittest.TestCase):
    def test_quoted_strings_and_parens(self):
        self.assertEqual(
            imap_search.tokenize('OR (SUBJECT "a (b) \\"c\\"") FROM x'),
            ["OR", "(", "SUBJECT", '"a (b) "c"', ")", "FROM", "x"],
        )

    def test_unterminated_quote(self):
        with self.assertRaises(imap_search.SearchError):
            imap_search.tokenize('SUBJECT "offen')


if __name__ == "__main__":
    unittest.main()
