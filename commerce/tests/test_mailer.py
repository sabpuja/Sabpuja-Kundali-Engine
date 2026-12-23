"""KUN-COM-PROD-HARDEN-001: SMTP submission modes (login for Mailpit/providers, none for Google's IP-authorised
relay). A recording stand-in replaces smtplib.SMTP; no network, no real mailbox."""
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

from sabpuja_commerce import mailer

MSG = mailer.compose("Sabpuja <no-reply@example.invalid>", "buyer@example.invalid", 1001, "123456", 10)


class Recorder:
    calls = []

    def __init__(self, host, port, local_hostname=None, timeout=None):
        Recorder.calls.append(("connect", host, port, local_hostname, timeout))
        self.starttls_ok = True

    def data(self, m):
        Recorder.calls.append(("data",))
        return (250, b"queued")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context):
        Recorder.calls.append(("starttls", context.verify_mode, context.check_hostname, context.minimum_version))

    def login(self, user, password):
        Recorder.calls.append(("login", user))

    def send_message(self, msg):
        Recorder.calls.append(("send", msg["To"]))
        self.data(msg.as_bytes())   # like smtplib: MAIL and RCPT, then DATA

    def quit(self):
        Recorder.calls.append(("quit",))

    def close(self):
        Recorder.calls.append(("close",))


class Modes(unittest.TestCase):
    def setUp(self):
        Recorder.calls = []

    def send(self, m, ipv4=False):
        target = "sabpuja_commerce.mailer._IPv4SMTP" if ipv4 else "smtplib.SMTP"
        with mock.patch(target, Recorder):
            m.send(MSG)
        return Recorder.calls

    def test_login_mode_uses_starttls_then_login(self):
        import ssl
        calls = self.send(mailer.SmtpMailer("mailpit", 1025, "qa", "synthetic-password"))
        self.assertEqual([c[0] for c in calls], ["connect", "starttls", "login", "send", "data", "quit"])
        self.assertEqual(calls[1][1:], (ssl.CERT_REQUIRED, True, ssl.TLSVersion.TLSv1_2))

    def test_relay_mode_has_no_login_and_names_itself(self):
        m = mailer.SmtpMailer("smtp-relay.gmail.com", 587, auth="none", ehlo_name="kundali.example.com",
                              ipv4_only=True)
        calls = self.send(m, ipv4=True)
        self.assertEqual([c[0] for c in calls], ["connect", "starttls", "send", "data", "quit"])
        self.assertEqual(calls[0][1:4], ("smtp-relay.gmail.com", 587, "kundali.example.com"))

    def test_starttls_failure_never_sends_in_clear(self):
        class NoTLS(Recorder):
            def starttls(self, context):
                raise mailer.smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        with mock.patch("smtplib.SMTP", NoTLS), self.assertRaises(mailer.smtplib.SMTPException):
            mailer.SmtpMailer("relay.example", 587, auth="none").send(MSG)
        self.assertNotIn("send", [c[0] for c in Recorder.calls])

    def test_bad_settings_refused(self):
        for kw in (dict(auth="plain"), dict(auth="login"), dict(auth="none", ehlo_name="localhost"),
                   dict(auth="none", ehlo_name="bad_name.example")):
            with self.assertRaises(ValueError, msg=kw):
                mailer.SmtpMailer("relay.example", 587, **kw)

    def test_ipv4_only_connects_over_ipv4(self):
        seen = []
        with mock.patch("socket.getaddrinfo", lambda h, p, fam, typ: (seen.append(fam), [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", p))])[1]), \
                mock.patch("socket.create_connection", lambda addr, *a: (_ for _ in ()).throw(OSError("offline"))):
            with self.assertRaises(OSError):
                mailer._IPv4SMTP("relay.example", 587, timeout=1)
        self.assertEqual(seen, [socket.AF_INET])


class Failover(unittest.TestCase):
    """KUN-MAIL-FAILOVER-001: Resend first, ZeptoMail as backup."""

    def test_first_provider_used_when_it_works(self):
        a, b = mailer.MockMailer(), mailer.MockMailer()
        mailer.FailoverMailer([a, b]).send(MSG)
        self.assertEqual((len(a.sent), len(b.sent)), (1, 0))

    def test_backup_used_when_primary_fails_and_log_has_no_address_or_code(self):
        a, b = mailer.MockMailer(fail=True), mailer.MockMailer()
        with self.assertLogs("sabpuja_commerce.mailer", "WARNING") as logs:
            mailer.FailoverMailer([a, b]).send(MSG)
        self.assertEqual(len(b.sent), 1)
        text = "\n".join(logs.output)
        self.assertIn("MAIL_PROVIDER_FAILED provider=0 error=OSError", text)
        self.assertIn("MAIL_SENT_BY_FALLBACK provider=1", text)
        for secret in ("buyer@example.invalid", "123456"):
            self.assertNotIn(secret, text)

    def test_all_failing_raises_last_error(self):
        class Boom(mailer.MockMailer):
            def send(self, msg):
                raise TimeoutError("backup down")
        with self.assertLogs("sabpuja_commerce.mailer", "WARNING"), self.assertRaises(TimeoutError):
            mailer.FailoverMailer([mailer.MockMailer(fail=True), Boom()]).send(MSG)

    def test_failed_quit_after_acceptance_is_not_a_failure(self):
        class BadQuit(Recorder):
            def quit(self):
                raise mailer.smtplib.SMTPServerDisconnected("gone")
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", BadQuit):
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual([c[0] for c in Recorder.calls][-3:], ["send", "data", "close"])
        self.assertEqual(backup.sent, [])

    def test_failed_quit_and_failed_close_after_acceptance_is_not_a_failure(self):
        class BadBoth(Recorder):
            def quit(self):
                raise mailer.smtplib.SMTPServerDisconnected("gone")

            def close(self):
                raise OSError("close failed")
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", BadBoth):
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual(backup.sent, [])

    def test_lost_ack_after_data_is_uncertain_and_backup_not_invoked(self):
        for err in (mailer.smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
                    TimeoutError("timed out"), ConnectionResetError("reset")):
            class LostAck(Recorder):
                def data(self, m, err=err):
                    Recorder.calls.append(("data",))
                    raise err          # the body went out; the final 250 never arrived
            Recorder.calls = []
            backup = mailer.MockMailer()
            with mock.patch("smtplib.SMTP", LostAck), \
                    self.assertLogs("sabpuja_commerce.mailer", "WARNING") as logs, \
                    self.assertRaises(mailer.MailDeliveryUncertain):
                mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
            self.assertEqual(backup.sent, [], err)
            text = "\n".join(logs.output)
            self.assertIn("MAIL_DELIVERY_UNCERTAIN provider=0", text)
            for secret in ("buyer@example.invalid", "123456"):
                self.assertNotIn(secret, text)

    def test_disconnect_before_data_is_definite_and_backup_sends_once(self):
        class DropBeforeData(Recorder):
            def send_message(self, msg):
                raise mailer.smtplib.SMTPServerDisconnected("closed before MAIL FROM")
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", DropBeforeData), self.assertLogs("sabpuja_commerce.mailer", "WARNING"):
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual(len(backup.sent), 1)

    def test_primary_unreachable_backup_sends_once_with_same_message_id(self):
        def unreachable(*a, **k):
            raise ConnectionRefusedError("refused")
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", unreachable), self.assertLogs("sabpuja_commerce.mailer", "WARNING"):
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual(len(backup.sent), 1)
        self.assertEqual(backup.sent[0]["Message-ID"], MSG["Message-ID"])

    def test_recipient_refused_goes_to_backup(self):
        class Refuse(Recorder):
            def send_message(self, msg):
                raise mailer.smtplib.SMTPRecipientsRefused({"buyer@example.invalid": (550, b"no")})
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", Refuse), self.assertLogs("sabpuja_commerce.mailer", "WARNING") as logs:
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual(len(backup.sent), 1)
        self.assertNotIn("buyer@example.invalid", "\n".join(logs.output))

    def test_refused_message_goes_to_backup(self):
        class Refuse(Recorder):
            def data(self, m):
                raise mailer.smtplib.SMTPDataError(554, b"rejected")   # explicit refusal: nothing accepted
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP", Refuse), self.assertLogs("sabpuja_commerce.mailer", "WARNING"):
            mailer.FailoverMailer([mailer.SmtpMailer("smtp.resend.com", 587, "resend", "k"), backup]).send(MSG)
        self.assertEqual(len(backup.sent), 1)

    def test_empty_list_refused(self):
        with self.assertRaises(ValueError):
            mailer.FailoverMailer([])


class RealSmtplibAckLoss(unittest.TestCase):
    """Real smtplib against a scripted local server that reads the whole message after DATA and then drops the
    connection without the final 250. STARTTLS is stubbed (no certificate on 127.0.0.1); everything else is real."""

    def serve(self, drop_after_data: bool):
        import threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        seen = {"messages": 0}

        def run():
            conn, _ = srv.accept()
            f = conn.makefile("rwb")
            def say(line):
                f.write(line + b"\r\n")
                f.flush()
            say(b"220 test")
            while True:
                line = f.readline()
                if not line:
                    break
                cmd = line[:4].upper()
                if cmd in (b"EHLO", b"HELO"):
                    say(b"250 test")
                elif cmd == b"DATA":
                    say(b"354 go")
                    while f.readline() not in (b".\r\n", b""):
                        pass
                    seen["messages"] += 1
                    if drop_after_data:
                        conn.close()    # accepted, but the 250 is lost
                        break
                    say(b"250 queued")
                elif cmd == b"QUIT":
                    say(b"221 bye")
                    break
                else:
                    say(b"250 ok")
            conn.close()
            srv.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return srv.getsockname()[1], seen, t

    def test_ack_loss_is_uncertain_and_no_second_provider(self):
        port, seen, t = self.serve(drop_after_data=True)
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP.starttls", lambda self, context=None: (220, b"ok")), \
                self.assertLogs("sabpuja_commerce.mailer", "WARNING"), \
                self.assertRaises(mailer.MailDeliveryUncertain):
            mailer.FailoverMailer([mailer.SmtpMailer("127.0.0.1", port, auth="none", timeout=5), backup]).send(MSG)
        t.join(5)
        self.assertEqual((seen["messages"], len(backup.sent)), (1, 0))

    def test_normal_acceptance_sends_once(self):
        port, seen, t = self.serve(drop_after_data=False)
        backup = mailer.MockMailer()
        with mock.patch("smtplib.SMTP.starttls", lambda self, context=None: (220, b"ok")):
            mailer.FailoverMailer([mailer.SmtpMailer("127.0.0.1", port, auth="none", timeout=5), backup]).send(MSG)
        t.join(5)
        self.assertEqual((seen["messages"], len(backup.sent)), (1, 0))


class Headers(unittest.TestCase):
    def test_date_and_message_id_in_sender_domain(self):
        from email.utils import parsedate_to_datetime
        msg = mailer.compose("Sabpuja <noreply@sabpuja.example>", "buyer@example.invalid", 1001, "123456", 10)
        self.assertIsNotNone(parsedate_to_datetime(msg["Date"]))
        self.assertRegex(msg["Message-ID"], r"^<[^@<>]+@sabpuja\.example>$")
        self.assertNotEqual(msg["Message-ID"], mailer.compose("Sabpuja <noreply@sabpuja.example>", "b@x.invalid",
                                                              1, "1", 10)["Message-ID"])


class FromConfig(unittest.TestCase):
    def test_examples_build(self):
        root = Path(__file__).resolve().parents[1] / "integration"
        relay = json.loads((root / "smtp.google-relay.example.json").read_text())
        relay["ehlo_name"] = "kundali.example.com"
        m = mailer.from_config(relay)
        self.assertEqual((m._auth, m._ipv4, m._ehlo), ("none", True, "kundali.example.com"))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "pw").write_text("synthetic-password\n")
            login = json.loads((root / "smtp.example.json").read_text())
            login.update(username="qa", password_file=str(Path(d) / "pw"))
            m = mailer.from_config(login)
            self.assertEqual((m._auth, m._args[3]), ("login", "synthetic-password"))
            self.assertNotIn("synthetic-password", repr(m.__dict__.get("_auth")))

    def test_resend_zeptomail_example_builds_in_order(self):
        root = Path(__file__).resolve().parents[1] / "integration"
        cfg = json.loads((root / "smtp.resend-zeptomail.example.json").read_text())
        with tempfile.TemporaryDirectory() as d:
            for i, p in enumerate(cfg["providers"]):
                (Path(d) / f"pw{i}").write_text(f"synthetic-key-{i}\n")
                p["password_file"] = str(Path(d) / f"pw{i}")
            m = mailer.from_config(cfg)
        self.assertIsInstance(m, mailer.FailoverMailer)
        self.assertEqual([(x._args[0], x._args[2], x._args[3], x._auth) for x in m.mailers],
                         [("smtp.resend.com", "resend", "synthetic-key-0", "login"),
                          ("smtp.zeptomail.in", "emailapikey", "synthetic-key-1", "login")])

    def test_bad_provider_lists_refused(self):
        for cfg in ({"providers": []}, {"providers": "smtp.resend.com"},
                    {"host": "x.example", "port": 587, "providers": [{"host": "y", "port": 587, "auth": "none"}]}):
            with self.assertRaises(ValueError, msg=cfg):
                mailer.from_config(cfg)

    def test_relay_reads_no_password_file(self):
        m = mailer.from_config({"host": "smtp-relay.gmail.com", "port": 587, "auth": "none",
                                "password_file": "/nonexistent/never-read"})
        self.assertEqual(m._args[3], "")


if __name__ == "__main__":
    unittest.main()
