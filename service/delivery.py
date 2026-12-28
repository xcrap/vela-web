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


class DeliveryError(Exception):
    """Retry only when the relay is known to have rejected the submission."""


def tls(ca):
    try:
        context = ssl.create_default_context(cafile=os.getenv(ca) or None)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context
    except (OSError, ValueError):
        raise ValueError(f"Cannot initialize TLS. Check {ca}.") from None


def smtp_sender():
    host, sender = os.getenv("VELA_SMTP_HOST"), os.getenv("VELA_MAIL_FROM")
    user, password = os.getenv("VELA_SMTP_USER"), os.getenv("VELA_SMTP_PASSWORD")
    port = int(os.getenv("VELA_SMTP_PORT", "465"))
    if not host or not sender or not 1 <= port <= 65535 or bool(user) != bool(password):
        raise ValueError("Set VELA_SMTP_HOST, VELA_MAIL_FROM and optional TLS port and login pair")
    context = tls("VELA_SMTP_CA")

    def send(row):
        recipient = row["recipient"]
        if not all(re.fullmatch(r"[a-zA-Z0-9._+%-]+@[a-zA-Z0-9.-]+", a) for a in (sender, recipient)):
            raise DeliveryError("failed")
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = sender, recipient, row["subject"]
        message["Date"] = formatdate(row["created_at"], usegmt=True)
        message["Message-ID"] = f"<{row['envelope']}@{sender.rsplit('@', 1)[-1]}>"
        message.set_content(row["body"])
        submitted = False
        smtp = None
        try:
            smtp = smtplib.SMTP_SSL(host, port, context=context, timeout=15)
            if user:
                smtp.login(user, password)
            submitted = True
            smtp.send_message(message, from_addr=sender, to_addrs=[recipient])
        except smtplib.SMTPRecipientsRefused as exc:
            code = exc.recipients.get(recipient, (500,))[0]
            raise DeliveryError("retry" if 400 <= code < 500 else "failed") from None
        except smtplib.SMTPResponseException as exc:
            raise DeliveryError("retry" if 400 <= exc.smtp_code < 500 else "failed") from None
        except OSError:
            raise DeliveryError("uncertain" if submitted else "retry") from None
        finally:
            # Once DATA is accepted a lost QUIT reply must not cause another send.
            if smtp:
                try:
                    smtp.quit()
                except OSError:
                    smtp.close()
    return send


def webhook_sender(channel):
    """Accept an operator-supplied HTTPS endpoint. Neither payloads nor redirects choose the destination."""
    var = "VELA_SLACK_WEBHOOK" if channel == "slack" else "VELA_SMS_URL"
    try:
        endpoint = urlsplit(os.getenv(var, ""))
        port = endpoint.port
        if not endpoint.hostname or endpoint.scheme != "https" or endpoint.username is not None or endpoint.fragment:
            raise ValueError()
    except ValueError:
        raise ValueError(f"Set {var} to an HTTPS endpoint without embedded credentials or a fragment") from None
    path = (endpoint.path or "/") + ("?" + endpoint.query if endpoint.query else "")
    account, token, sender = (os.getenv("VELA_SMS_" + key) for key in ("ACCOUNT", "TOKEN", "FROM"))
    if channel == "sms" and (not sender or not token):
        raise ValueError("Set VELA_SMS_FROM and VELA_SMS_TOKEN")
    context = tls("VELA_NOTIFY_CA")

    def send(row):
        headers = {"Content-Type": "application/json", "Idempotency-Key": row["envelope"]}
        text = row["body"]
        if channel == "slack":
            body = json.dumps({"text": text, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False})
        elif not re.fullmatch(r"\+[1-9][0-9]{6,14}", row["recipient"]):
            raise DeliveryError("failed")
        elif account:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{account}:{token}".encode()).decode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode({"From": sender, "To": row["recipient"], "Body": text})
        else:
            headers["Authorization"] = "Bearer " + token
            body = json.dumps({"from": sender, "to": row["recipient"], "body": text})
        conn = http.client.HTTPSConnection(endpoint.hostname, port, context=context, timeout=15)
        submitted = False
        try:
            conn.connect()
            submitted = True
            conn.request("POST", path, body.encode(), headers)
            status = conn.getresponse().status
            if status == 429:
                raise DeliveryError("retry")
            if status >= 500:
                raise DeliveryError("uncertain")
            if not 200 <= status < 300:
                raise DeliveryError("failed")
        except (OSError, http.client.HTTPException):
            raise DeliveryError("uncertain" if submitted else "retry") from None
        finally:
            conn.close()
    return send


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
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.row_factory = sqlite3.Row
        if number is not None:
            row = db.execute("""SELECT * FROM _vx_mail WHERE id=? AND channel=?
                                AND state IN ('pending','private','failed')""", (number, channel)).fetchone()
            if not row:
                raise ValueError("Expected a pending or failed mail ID")
        else:
            row = db.execute("""SELECT * FROM _vx_mail WHERE channel=? AND state IN ('pending','private')
                                AND next_at<=unixepoch() ORDER BY id LIMIT 1""", (channel,)).fetchone()
        if row:
            db.execute("""UPDATE _vx_mail SET state='sending',attempts=attempts+1,next_at=unixepoch()+120
                          WHERE id=?""", (row["id"],))
        return row


def deliver(db, number=None, *, channel="mail", sender=None):
    if sender is None:
        sender = smtp_sender() if channel == "mail" else webhook_sender(channel)
    recover(db)
    row = claim(db, channel, number)
    if not row:
        return None
    attempt = row["attempts"] + 1
    try:
        sender(row)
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
    print(f"Outbox {row['id']} {channel} {state}", flush=True)
    return state


def worker(db, channel, limit, watch):
    sender = smtp_sender() if channel == "mail" else webhook_sender(channel)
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
