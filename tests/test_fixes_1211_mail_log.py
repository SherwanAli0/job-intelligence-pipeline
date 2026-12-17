"""The run log and the addresses of the email (follow-up of 11 December 2026).

The line of a delivered email names the recipient by its first letter and its domain
(tests/test_fixes_1211_by_hand_rows.py). A failed send printed the server's answer as it came:
a refused recipient named the address in full, a refused sender or message the account, up to
three times and again in the "[Email] Failed" line. Now every address in such a text is shown
the same way; JOBHUNTER_LOG_RECIPIENT=full prints the answer as it came, as before.

No test makes a connection: the mail server is a fake, and the addresses are invented.
"""
import smtplib

import pytest

import notifier

SENDER = "sender.person@example.org"
TO = "first.last@example.net"


@pytest.fixture(autouse=True)
def _mail(monkeypatch):
    monkeypatch.delenv("JOBHUNTER_LOG_RECIPIENT", raising=False)
    monkeypatch.setenv("GMAIL_USER", SENDER)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.setenv("GMAIL_TO", TO)
    monkeypatch.setattr(notifier, "_SMTP_RETRY_WAITS", (0, 0, 0))


def _server(on_send=None, on_close=None):
    """A mail server whose sendmail raises `on_send()`, and whose closing raises `on_close()`."""
    class _Server:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            if on_close:
                raise on_close()
            return False

        def login(self, *a):
            pass

        def sendmail(self, sender, to, text):
            if on_send:
                raise on_send()
    return _Server


def _send(monkeypatch, capsys, **server) -> tuple:
    monkeypatch.setattr(smtplib, "SMTP_SSL", _server(**server))
    ok = notifier.send_email([])
    return ok, capsys.readouterr().out


REFUSALS = {
    "recipient refused": lambda: smtplib.SMTPRecipientsRefused({TO: (550, b"5.1.1 user unknown")}),
    "sender refused": lambda: smtplib.SMTPSenderRefused(552, b"5.2.2 mailbox full", SENDER),
    "message refused": lambda: smtplib.SMTPDataError(554, f"5.7.0 message from {SENDER} to {TO} rejected".encode()),
    "connection lost": lambda: OSError(f"connection closed while sending from {SENDER} to <{TO}>"),
    "address in capitals": lambda: smtplib.SMTPRecipientsRefused({TO.upper(): (550, b"5.1.1 user unknown")}),
}


class TestAFailedSendNamesNoAddressInFull:
    @pytest.mark.parametrize("refusal", list(REFUSALS))
    def test_neither_address_is_in_the_log(self, monkeypatch, capsys, refusal):
        ok, out = _send(monkeypatch, capsys, on_send=REFUSALS[refusal])
        assert ok is False
        assert out.count("[Email] attempt ") == 3 and "[Email] Failed: " in out
        for address in (SENDER, TO):
            assert address not in out.lower()
            assert address.split("@")[0] not in out.lower()

    def test_each_address_is_shown_by_its_first_letter_and_domain(self, monkeypatch, capsys):
        ok, out = _send(monkeypatch, capsys, on_send=REFUSALS["message refused"])
        assert ("[Email] Failed: (554, b'5.7.0 message from s***@example.org to f***@example.net rejected')"
                in out)
        assert "[Email] attempt 1/3 failed: (554, b'5.7.0 message from s***@example.org to f***@example.net" in out

    def test_a_refused_recipient_and_a_refused_sender(self, monkeypatch, capsys):
        _, out = _send(monkeypatch, capsys, on_send=REFUSALS["recipient refused"])
        assert "[Email] Failed: {'f***@example.net': (550, b'5.1.1 user unknown')}" in out
        _, out = _send(monkeypatch, capsys, on_send=REFUSALS["sender refused"])
        assert "[Email] Failed: (552, b'5.2.2 mailbox full', 's***@example.org')" in out

    def test_several_recipients_are_each_masked(self, monkeypatch, capsys):
        monkeypatch.setenv("GMAIL_TO", "a.person@example.org, b.person@example.net")
        refused = {"a.person@example.org": (550, b"no"), "b.person@example.net": (550, b"no")}
        _, out = _send(monkeypatch, capsys, on_send=lambda: smtplib.SMTPRecipientsRefused(refused))
        assert "a.person" not in out and "b.person" not in out
        assert "{'a***@example.org': (550, b'no'), 'b***@example.net': (550, b'no')}" in out

    def test_another_address_in_the_answer_is_masked_too(self, monkeypatch, capsys):
        answer = b"5.7.1 forwarding to other.mailbox@example.com refused"
        _, out = _send(monkeypatch, capsys, on_send=lambda: smtplib.SMTPDataError(550, answer))
        assert "other.mailbox" not in out and "o***@example.com" in out

    def test_an_error_while_closing_after_delivery_is_masked(self, monkeypatch, capsys):
        ok, out = _send(monkeypatch, capsys, on_close=lambda: smtplib.SMTPServerDisconnected(f"{TO}: gone"))
        assert ok is True
        assert "[Email] delivered; ignoring an error while closing: f***@example.net: gone" in out
        assert TO not in out

    def test_an_answer_without_an_address_is_printed_as_it_came(self, monkeypatch, capsys):
        login = lambda: smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")  # noqa: E731
        _, out = _send(monkeypatch, capsys, on_send=login)
        assert "[Email] Failed: (535, b'5.7.8 Username and Password not accepted')" in out


class TestTheSwitch:
    def test_full_prints_the_answer_as_it_came(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_LOG_RECIPIENT", "full")
        _, out = _send(monkeypatch, capsys, on_send=REFUSALS["message refused"])
        assert f"[Email] Failed: (554, b'5.7.0 message from {SENDER} to {TO} rejected')" in out
        _, out = _send(monkeypatch, capsys, on_send=REFUSALS["recipient refused"])
        assert f"[Email] attempt 1/3 failed: {{'{TO}': (550, b'5.1.1 user unknown')}}" in out


class TestTheMask:
    def test_a_longer_address_that_holds_a_shorter_one_leaks_no_part(self):
        text = "refused: ab@example.org and b@example.org"
        shown = notifier._error_for_log(text, "b@example.org", "ab@example.org")
        assert shown == "refused: a***@example.org and b***@example.org"

    @pytest.mark.parametrize("addresses", [(), (None,), ("",), ("no address",)])
    def test_without_addresses_only_the_pattern_masks(self, addresses):
        assert notifier._error_for_log("from x.y@example.org", *addresses) == "from x***@example.org"

    def test_a_text_without_an_address_is_kept(self):
        assert notifier._error_for_log(TimeoutError("timed out"), SENDER, TO) == "timed out"

    def test_an_error_whose_text_cannot_be_read_still_lets_the_next_attempt_run(self, monkeypatch, capsys):
        class Unprintable(OSError):
            def __str__(self):
                raise ValueError("no text")
        attempts = []

        def first_fails():
            attempts.append(1)
            if len(attempts) == 1:
                raise Unprintable()
        server = _server()
        server.sendmail = lambda self, sender, to, text: first_fails()
        monkeypatch.setattr(smtplib, "SMTP_SSL", server)
        assert notifier.send_email([]) is True
        out = capsys.readouterr().out
        assert "[Email] attempt 1/3 failed: Unprintable (its text is left out of the log)" in out
        assert "(attempt 2)" in out and len(attempts) == 2


class TestOtherShapesOfAnAddress:
    """Shapes the mask did not know (2026-12-17)."""

    @pytest.mark.parametrize("shape", [
        "first.last%40example.net", "first.last=40example.net", "first.last(at)example.net", "first.last [at] example.net",
        "first.last@localhost", "first.last@[192.0.2.1]", "user first.last unknown", "FIRST.LAST@EXAMPLE.NET",
    ])
    def test_the_account_name_is_not_printed(self, shape):
        shown = notifier._error_for_log(OSError(f"550 rejected: {shape} (policy)"), SENDER, TO)
        assert "first.last" not in shown.lower() and "f***" in shown.lower() and "(policy)" in shown

    def test_an_account_without_an_at_sign(self):
        shown = notifier._error_for_log(OSError("535 login of mailaccount7 refused"), "mailaccount7", TO)
        assert shown == "535 login of m*** refused"

    def test_a_long_text_is_cut_and_takes_no_time(self):
        import time
        begun = time.perf_counter()
        shown = notifier._error_for_log(OSError("refused " + "a" * 80_000), SENDER, TO)
        assert time.perf_counter() - begun < 1 and len(shown) <= notifier._ERROR_LOG_CHARS + 4

    def test_full_prints_it_all(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_LOG_RECIPIENT", "full")
        assert notifier._error_for_log(OSError("x first.last%40example.net"), SENDER, TO) == "x first.last%40example.net"
