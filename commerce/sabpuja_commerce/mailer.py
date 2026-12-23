"""One-time code delivery. The message holds the code and the order number only, never birth data."""
from __future__ import annotations

from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import logging
import re
import smtplib
import socket
import ssl
import threading

SUBJECT = "Your Sabpuja Janam Kundali access code"
_log = logging.getLogger(__name__)


def compose(sender: str, to: str, order_number: int, code: str, ttl_minutes: int) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to, SUBJECT
    # RFC 5322 Date and a Message-ID in the sender's domain, set here so the DKIM signature covers them; large
    # receivers junk or refuse mail without them.
    domain = sender.rsplit("@", 1)[-1].strip(" >") if "@" in sender else None
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(
        f"Your access code for Sabpuja order #{order_number} is {code}.\n\n"
        f"It expires in {ttl_minutes} minutes and can be used once. If you did not ask for it, "
        "you can ignore this message; nobody can open your order without the code.\n\n"
        "Sabpuja will never ask for this code by phone or chat.\n")
    return msg


class MockMailer:
    """Offline test double: keeps sent messages in memory."""

    def __init__(self, fail: bool = False):
        self.sent: list[EmailMessage] = []
        self.fail = fail
        self._lock = threading.Lock()

    def send(self, msg: EmailMessage) -> None:
        if self.fail:
            raise OSError("mock delivery failure")
        with self._lock:
            self.sent.append(msg)


class _IPv4SMTP(smtplib.SMTP):
    """Connects over IPv4 only. Google's SMTP relay authorises by the sender's IPv4 address; an IPv6 path would be
    refused. The host name is kept for the STARTTLS certificate check."""

    def _get_socket(self, host, port, timeout):
        last = OSError("no IPv4 address")
        for *_, addr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
            try:
                return socket.create_connection(addr, timeout, self.source_address)
            except OSError as exc:
                last = exc
        raise last


class SmtpMailer:
    """SMTP submission with mandatory STARTTLS (TLS 1.2 or later) and certificate verification.

    auth "login": username and password (a provider account, or Mailpit in QA).
    auth "none": no SMTP AUTH; the relay authorises this host's IPv4 address (Google Workspace SMTP relay with
    "Only addresses in my SMTP relay servers" and TLS required). `ipv4_only` and `ehlo_name` exist for that case."""

    def __init__(self, host: str, port: int, username: str = "", password: str = "", timeout: float = 10.0,
                 auth: str = "login", ehlo_name: str | None = None, ipv4_only: bool = False):
        if auth not in ("login", "none"):
            raise ValueError("smtp auth must be login or none")
        if auth == "login" and not (username and password):
            raise ValueError("smtp auth login needs a username and a password file")
        if ehlo_name is not None and not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+",
                                                     ehlo_name):
            raise ValueError("ehlo_name must be a fully qualified host name")
        self._args = host, port, username, password, timeout
        self._auth, self._ehlo, self._ipv4 = auth, ehlo_name, ipv4_only

    def send(self, msg: EmailMessage) -> None:
        host, port, username, password, timeout = self._args
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        cls = _IPv4SMTP if self._ipv4 else smtplib.SMTP
        smtp = cls(host, port, local_hostname=self._ehlo, timeout=timeout)
        state = {"data": False}
        orig_data = smtp.data

        def data(m):
            state["data"] = True
            return orig_data(m)
        smtp.data = data
        try:
            smtp.starttls(context=ctx)     # raises if the server does not offer STARTTLS; never sent in clear
            if self._auth == "login":
                smtp.login(username, password)
            smtp.send_message(msg)
        except smtplib.SMTPResponseException:
            raise                          # an explicit SMTP refusal (incl. DATA rejected): nothing was accepted
        except Exception as exc:
            if state["data"]:
                # Lost connection or timeout once the message body was being sent: the server may have accepted it.
                raise MailDeliveryUncertain(type(exc).__name__) from exc
            raise
        finally:
            # A failed QUIT or close after the message was accepted must not raise: the send succeeded.
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001
                try:
                    smtp.close()
                except Exception:  # noqa: BLE001
                    pass


class MailDeliveryUncertain(Exception):
    """The connection failed while or after the message body was sent, so the provider may have accepted it.
    FailoverMailer never passes such a message to another provider, so a buyer cannot get two codes; the buyer can
    ask for a new code after the normal cooldown."""


class FailoverMailer:
    """Tries each mailer in order and stops at the first that accepts the message. It moves to the next provider
    only after a definite failure: no connection, TLS or login failure, or an explicit SMTP refusal. An uncertain
    outcome (MailDeliveryUncertain) stops the chain. The same message object, with the same Message-ID, goes to
    every provider tried. Only the provider's position and the error type are logged, never the address or code."""

    def __init__(self, mailers: list):
        if not mailers:
            raise ValueError("failover needs at least one provider")
        self.mailers = list(mailers)

    def send(self, msg: EmailMessage) -> None:
        last: Exception | None = None
        for i, m in enumerate(self.mailers):
            try:
                m.send(msg)
            except MailDeliveryUncertain:
                _log.warning("MAIL_DELIVERY_UNCERTAIN provider=%d; not trying another provider", i)
                raise
            except Exception as exc:  # noqa: BLE001 - definite failure: try the next provider
                last = exc
                if i + 1 < len(self.mailers):
                    _log.warning("MAIL_PROVIDER_FAILED provider=%d error=%s; trying provider=%d",
                                 i, type(exc).__name__, i + 1)
                continue
            if i:
                _log.warning("MAIL_SENT_BY_FALLBACK provider=%d", i)
            return
        raise last


def _one(cfg: dict) -> SmtpMailer:
    auth = cfg.get("auth", "login")
    password = ""
    if auth == "login":
        with open(cfg["password_file"], encoding="utf-8") as fh:
            password = fh.read().strip()
    return SmtpMailer(cfg["host"], int(cfg["port"]), cfg.get("username", ""), password, auth=auth,
                      ehlo_name=cfg.get("ehlo_name"), ipv4_only=bool(cfg.get("ipv4_only", False)))


def from_config(cfg: dict):
    """Build the mailer from smtp.json. A password is read from `password_file` only for auth "login".

    smtp.json is either one provider (host, port, ...) or {"providers": [primary, backup, ...]}, tried in order."""
    if "providers" in cfg:
        providers = cfg["providers"]
        if not isinstance(providers, list) or not providers or "host" in cfg:
            raise ValueError("smtp providers must be a non-empty list, without a top-level host")
        return FailoverMailer([_one(p) for p in providers])
    return _one(cfg)
