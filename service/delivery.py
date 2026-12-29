"""One explicitly selected outbox channel per worker. No implicit network sends."""

import base64
from email.message import EmailMessage
from email.utils import formatdate
import http.client
import json
import os
import re
import smtplib
import sqlite3
import ssl
import time
from urllib.parse import urlencode, urlsplit

from . import mail_http

MAILBOX = mail_http.MAILBOX


class DeliveryError(Exception):
    """Retry only when the relay is known to have rejected the submission."""


class SetupError(DeliveryError):
    """The transport failed before anything was submitted. Mail may fail over to the next provider."""


def tls(ca):
    try:
        context = ssl.create_default_context(cafile=os.getenv(ca) or None)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context
    except (OSError, ValueError):
        raise ValueError(f"Cannot initialize TLS. Check {ca}.") from None


def https_url(var, default=""):
    """Operator configuration chooses the destination. Neither payloads nor redirects do."""
    try:
        url = urlsplit(os.getenv(var) or default)
        target = (url.path or "/") + ("?" + url.query if url.query else "")
        if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9._:-]+", url.hostname or "")
                or url.username is not None or url.fragment or url.port == 0
                or not re.fullmatch(r"[\x21-\x7e]+", target)):
            raise ValueError()
    except ValueError:
        raise ValueError(f"Set {var} to an HTTPS endpoint without embedded credentials or a fragment") from None
    return url.hostname, url.port or 443, target


def post(endpoint, context, body, headers, limit=0):
    """POST once. A failed connection sent nothing. Any later failure is ambiguous."""
    host, port, target = endpoint
    conn = http.client.HTTPSConnection(host, port, context=context, timeout=15)
    try:
        try:
            conn.connect()
        except OSError:
            raise SetupError("retry") from None
        try:
            conn.request("POST", target, body, headers)
            response = conn.getresponse()
            data = response.read(limit + 1) if limit and 200 <= response.status < 300 else b""
        except (OSError, http.client.HTTPException):
            raise DeliveryError("uncertain") from None
        return response.status, data if len(data) <= limit else b""
    finally:
        conn.close()


def compose(row, mail, sender):
    """Build headers from checked fields only. Bcc recipients appear in the SMTP envelope, never in a header."""
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, ", ".join(mail["to"]), mail["subject"]
    for header, key in (("Cc", "cc"), ("Reply-To", "reply_to")):
        if mail[key]:
            message[header] = ", ".join(mail[key])
    message["Date"] = formatdate(row["created_at"], usegmt=True)
    message["Message-ID"] = f"<{row['envelope']}@{sender.rsplit('@', 1)[-1]}>"
    if mail["text"] or not mail["html"]:
        message.set_content(mail["text"])
        if mail["html"]:
            message.add_alternative(mail["html"], subtype="html")
    else:
        message.set_content(mail["html"], subtype="html")
    for name, kind, data in mail["attachments"]:
        major, minor = kind.split("/")
        message.add_attachment(data, maintype=major, subtype=minor, filename=name)
    return message


def smtp_sender():
    host, sender = os.getenv("VELA_SMTP_HOST"), os.getenv("VELA_MAIL_FROM")
    user, password = os.getenv("VELA_SMTP_USER"), os.getenv("VELA_SMTP_PASSWORD")
    port = int(os.getenv("VELA_SMTP_PORT", "465"))
    if not host or not sender or not 1 <= port <= 65535 or bool(user) != bool(password):
        raise ValueError("Set VELA_SMTP_HOST, VELA_MAIL_FROM and optional TLS port and login pair")
    context = tls("VELA_SMTP_CA")

    def send(row, mail):
        if not re.fullmatch(MAILBOX, sender):
            raise DeliveryError("failed")
        message = compose(row, mail, sender)
        recipients = mail["to"] + mail["cc"] + mail["bcc"]
        submitted = False
        smtp = None
        refused = {}
        try:
            smtp = smtplib.SMTP_SSL(host, port, context=context, timeout=15)
            if user:
                smtp.login(user, password)
            submitted = True
            refused = smtp.send_message(message, from_addr=sender, to_addrs=recipients)
        except smtplib.SMTPRecipientsRefused as exc:
            # Nothing was accepted. Retry only when every refusal was temporary.
            codes = [reply[0] for reply in exc.recipients.values()]
            raise DeliveryError("retry" if codes and all(400 <= code < 500 for code in codes) else "failed") from None
        except smtplib.SMTPResponseException as exc:
            raise DeliveryError("retry" if 400 <= exc.smtp_code < 500 else "failed") from None
        except OSError:
            # A lost connection before MAIL FROM submitted nothing.
            raise (DeliveryError("uncertain") if submitted else SetupError("retry")) from None
        finally:
            # Once DATA is accepted a lost QUIT reply must not cause another send.
            if smtp:
                try:
                    smtp.quit()
                except OSError:
                    smtp.close()
        if refused:
            # The relay accepted the other recipients, so the message is never submitted again.
            print(f"Outbox {row['id']} mail smtp refused {len(refused)} recipient(s)", flush=True)
    return send


def provider_sender(name):
    """Check all mail transports before claiming a row."""
    if name == "ses":
        from . import mail_ses
        return mail_ses.sender()
    prefix, var = "VELA_" + name.upper(), mail_http.CREDENTIALS[name]
    endpoint = https_url(prefix + "_URL", mail_http.ENDPOINTS[name])
    key, sender = os.getenv(var, ""), os.getenv("VELA_MAIL_FROM", "")
    stream = os.getenv("VELA_POSTMARK_STREAM") or "outbound"
    if not re.fullmatch(r"[\x21-\x7e]{1,512}", key):
        raise ValueError(f"Set {var} to the provider credential without spaces")
    if not re.fullmatch(MAILBOX, sender):
        raise ValueError("Set VELA_MAIL_FROM to one plain ASCII mailbox")
    if name == "postmark" and not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", stream):
        raise ValueError("Set VELA_POSTMARK_STREAM to a message stream ID")
    context = tls(prefix + "_CA")

    def send(row, mail):
        headers, body = mail_http.request(name, row, mail, sender, key, stream)
        state = mail_http.outcome(name, *post(endpoint, context, body, headers, mail_http.REPLY_LIMIT))
        if state != "sent":
            raise DeliveryError(state)
    return send


def mail_sender():
    """Try providers in the configured order. Fail over only while nothing can have been submitted."""
    chain = [name.strip() for name in (os.getenv("VELA_MAIL_PROVIDERS") or "smtp").split(",")]
    if len(set(chain)) < len(chain) or not set(chain) <= {"smtp", "ses", *mail_http.ENDPOINTS}:
        raise ValueError("Set VELA_MAIL_PROVIDERS to distinct names from smtp, resend, postmark and ses")
    senders = [(name, smtp_sender() if name == "smtp" else provider_sender(name)) for name in chain]

    def send(row):
        # Check the whole message once, before any provider is contacted.
        try:
            mail = mail_http.message(row)
        except (TypeError, ValueError, RecursionError):
            raise DeliveryError("failed") from None
        # A provider template can only be rendered by its owning transport.
        available = [(name, attempt) for name, attempt in senders if "template" not in mail or name == "resend"]
        if not available:
            raise DeliveryError("failed")
        for index, (name, attempt) in enumerate(available, 1):
            try:
                attempt(row, mail)
                return name
            except SetupError:
                print(f"Outbox {row['id']} mail {name} unreachable", flush=True)
                if index == len(available):
                    raise
    return send


def webhook_sender(channel):
    """Accept an operator-supplied HTTPS endpoint. Neither payloads nor redirects choose the destination."""
    if channel == "slack":
        from . import slack
        return slack.sender()
    endpoint = https_url("VELA_SMS_URL")
    account, token, sender = (os.getenv("VELA_SMS_" + key) for key in ("ACCOUNT", "TOKEN", "FROM"))
    if channel == "sms" and (not sender or not token):
        raise ValueError("Set VELA_SMS_FROM and VELA_SMS_TOKEN")
    context = tls("VELA_NOTIFY_CA")

    def send(row):
        headers = {"Content-Type": "application/json", "Idempotency-Key": row["envelope"]}
        text = row["body"]
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", row["recipient"]):
            raise DeliveryError("failed")
        elif account:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{account}:{token}".encode()).decode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode({"From": sender, "To": row["recipient"], "Body": text})
        else:
            headers["Authorization"] = "Bearer " + token
            body = json.dumps({"from": sender, "to": row["recipient"], "body": text})
        status = post(endpoint, context, body.encode(), headers)[0]
        if status == 429:
            raise DeliveryError("retry")
        if status >= 500:
            raise DeliveryError("uncertain")
        if not 200 <= status < 300:
            raise DeliveryError("failed")
    return send


PHONE = r"\+[1-9][0-9]{6,14}"
TELNYX_URL = "https://api.telnyx.com/v2/messages"


def telnyx_outcome(status, data):
    """Only a 2xx reply carrying a Telnyx message ID confirms acceptance."""
    if 200 <= status < 300:
        try:
            reply = json.loads(data)
        except (ValueError, RecursionError):
            return "uncertain"
        message = reply.get("data") if isinstance(reply, dict) else None
        accepted = message.get("id") if isinstance(message, dict) else None
        return "sent" if isinstance(accepted, str) and accepted else "uncertain"
    if status == 429:
        return "retry"
    # A 408 or 409 can follow a request Telnyx is still processing.
    if 300 <= status < 500 and status not in (408, 409):
        return "failed"
    return "uncertain"


def telnyx_sender():
    """Telnyx Messaging over verified HTTPS. The API key comes only from the worker environment."""
    endpoint = https_url("VELA_TELNYX_URL", TELNYX_URL)
    key, sender = os.getenv("VELA_TELNYX_API_KEY", ""), os.getenv("VELA_SMS_FROM", "")
    profile = os.getenv("VELA_TELNYX_PROFILE", "")
    if not re.fullmatch(r"[\x21-\x7e]{1,512}", key):
        raise ValueError("Set VELA_TELNYX_API_KEY to the Telnyx API key without spaces")
    if not re.fullmatch(PHONE, sender):
        raise ValueError("Set VELA_SMS_FROM to an international number with a leading plus")
    if profile and not re.fullmatch(r"[0-9a-fA-F-]{36}", profile):
        raise ValueError("Set VELA_TELNYX_PROFILE to a messaging profile ID")
    context = tls("VELA_TELNYX_CA")

    def send(row):
        recipient, text = row["recipient"], row["body"]
        if (not isinstance(recipient, str) or not re.fullmatch(PHONE, recipient) or recipient == sender
                or not isinstance(text, str) or not 0 < len(text) <= 1600):
            raise DeliveryError("failed")
        fields = {"from": sender, "to": recipient, "text": text}
        if profile:
            fields["messaging_profile_id"] = profile
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Authorization": "Bearer " + key}
        reply = post(endpoint, context, json.dumps(fields).encode(), headers, mail_http.REPLY_LIMIT)
        state = telnyx_outcome(*reply)
        if state != "sent":
            raise DeliveryError(state)
        return "telnyx"
    return send


def channel_sender(channel):
    if channel == "mail":
        return mail_sender()
    provider = os.getenv("VELA_SMS_PROVIDER", "") if channel == "sms" else ""
    if provider not in ("", "webhook", "telnyx"):
        raise ValueError("Set VELA_SMS_PROVIDER to webhook or telnyx")
    return telnyx_sender() if provider == "telnyx" else webhook_sender(channel)


def recover(db):
    # A worker may have died after sending but before recording a receipt.
    # Require explicit reconciliation instead of blindly resending.
    with db:
        db.execute("""UPDATE _vx_mail SET state='uncertain'
                      WHERE state='sending' AND next_at<=unixepoch()""")
        db.execute("""UPDATE _vx_mail SET state='expired',body=''
                      WHERE private=1 AND state NOT IN ('sent','expired','sending')
                      AND created_at<=unixepoch()-900""")


def claim(db, channel, number):
    # Structured envelopes are only parsed when their own channel claims them.
    kinds = (channel, {"mail": mail_http.VERSIONED, "slack": "slack.v1"}.get(channel, channel))
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.row_factory = sqlite3.Row
        if number is not None:
            row = db.execute("""SELECT * FROM _vx_mail WHERE id=? AND channel IN (?,?)
                                AND state IN ('pending','private','failed')""", (number, *kinds)).fetchone()
            if not row:
                raise ValueError("Expected a pending or failed mail ID")
        else:
            row = db.execute("""SELECT * FROM _vx_mail WHERE channel IN (?,?) AND state IN ('pending','private')
                                AND next_at<=unixepoch() ORDER BY id LIMIT 1""", kinds).fetchone()
        if row:
            db.execute("""UPDATE _vx_mail SET state='sending',attempts=attempts+1,next_at=unixepoch()+120
                          WHERE id=?""", (row["id"],))
        return row


def deliver(db, number=None, *, channel="mail", sender=None):
    if sender is None:
        sender = channel_sender(channel)
    recover(db)
    row = claim(db, channel, number)
    if not row:
        return None
    attempt = row["attempts"] + 1
    provider = None
    try:
        provider = sender(row)
        state = "sent"
    except DeliveryError as exc:
        state = exc.args[0]
    except (OSError, ValueError, UnicodeError):
        state = "failed"
    if state == "retry":
        state = "pending" if attempt < 3 else "failed"
    with db:
        changed = db.execute("""UPDATE _vx_mail SET state=?,next_at=unixepoch()+?,
            body=CASE WHEN private=1 AND ?='sent' THEN '' ELSE body END
            WHERE id=? AND attempts=? AND state='sending'""",
            (state, min(600, 5 ** min(4, attempt)), state, row["id"], attempt))
        if not changed.rowcount:
            raise ValueError("Outbox lease expired. Reconcile this item with the relay.")
    print(f"Outbox {row['id']} {channel} {state}" + (f" via {provider}" if provider else ""), flush=True)
    return state


def worker(db, channel, limit, watch):
    sender = channel_sender(channel)
    while True:
        failures = 0
        for _ in range(limit):
            state = deliver(db, channel=channel, sender=sender)
            if not state:
                break
            failures += state != "sent"
        if not watch:
            if failures:
                raise ValueError(f"{failures} outbox attempt(s) unconfirmed. Inspect mail:list.")
            return
        time.sleep(1)
