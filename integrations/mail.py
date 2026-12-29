"""Deliver a compiled Vela message to a private, TLS-only Mailpit sink."""

from contextlib import closing
from email import policy
from email.parser import BytesParser
from http.client import HTTPSConnection
import json
import os
import secrets
import sqlite3
import ssl

if __package__:
    from . import _live as live
else:
    import _live as live


def run():
    mailpit = live.tool("VELA_TEST_MAILPIT")
    with live.workspace("mail", "mail", "services") as (home, _):
        database = home / "app.sqlite3"
        live.services.prepare(database)
        live.vela(home, database)
        live.vela(home, database)
        smtp, api = live.ports()
        password = secrets.token_hex(16)
        auth = home / "users"
        auth.write_text(f"sender:{password}\n")
        os.environ.update(VELA_SMTP_HOST="127.0.0.1", VELA_SMTP_PORT=str(smtp),
                          VELA_SMTP_USER="sender", VELA_SMTP_PASSWORD=password,
                          VELA_MAIL_FROM="app@example.test", VELA_SMTP_CA=str(home / "ca.pem"))
        cmd = [mailpit, "--disable-version-check", "--smtp-disable-rdns",
               "--listen", f"127.0.0.1:{api}", "--smtp", f"127.0.0.1:{smtp}",
               "--smtp-require-tls", "--smtp-auth-file", auth, "--smtp-strict-rfc-headers",
               "--smtp-allowed-recipients", r"^[a-z]+@example\.test$",
               "--smtp-tls-cert", home / "server.pem", "--smtp-tls-key", home / "server.key",
               "--ui-tls-cert", home / "server.pem", "--ui-tls-key", home / "server.key"]
        context = ssl.create_default_context(cafile=home / "ca.pem")

        def get(path):
            with closing(HTTPSConnection("127.0.0.1", api, context=context, timeout=5)) as client:
                client.request("GET", "/api/v1/" + path)
                reply = client.getresponse()
                live.require(reply.status == 200, "Mailpit API request failed")
                return reply.read()

        with live.server(home, cmd) as process, closing(sqlite3.connect(database)) as db:
            live.wait(lambda: get("messages"), "Mailpit did not start", process)
            live.require(json.loads(get("messages"))["total"] == 0, "Expected an empty inbox")
            rows = db.execute("SELECT id,envelope FROM _vx_mail").fetchall()
            live.require(len(rows) == 1, "Duplicate Vela queueOnce message")
            number, envelope = rows[0]
            # A different private trust root must fail before SMTP submission.
            wrong = home / "other"
            wrong.mkdir()
            live.certificates(wrong)
            os.environ["VELA_SMTP_CA"] = str(wrong / "ca.pem")
            try:
                live.command(home, "mail:send", str(number))
            except ValueError as error:
                live.require("Delivery unconfirmed" in str(error), "Unexpected worker error")
            else:
                raise RuntimeError("SMTP accepted an untrusted certificate")
            live.require(db.execute("SELECT state,attempts FROM _vx_mail").fetchall() == [("pending", 1)],
                         "The TLS failure did not leave the message retryable")
            live.require(json.loads(get("messages"))["total"] == 0, "Sent despite TLS failure")
            os.environ["VELA_SMTP_CA"] = str(home / "ca.pem")
            live.require("sent via smtp" in live.command(home, "mail:send", str(number)), "SMTP failed")
            live.command(home, "mail:work", "--limit", "1")
            state = db.execute("SELECT state,attempts FROM _vx_mail").fetchall()
            live.require(state == [("sent", 2)], "Unexpected outbox state")
            live.wait(lambda: json.loads(get("messages"))["total"], "Missing message", process)
            inbox = json.loads(get("messages"))
            live.require(inbox["total"] == 1, "Duplicate SMTP delivery")
            item = inbox["messages"][0]
            live.require([v["Address"] for v in item["Bcc"]] == ["audit@example.test"], "Missing Bcc envelope")
            raw = get("message/" + item["ID"] + "/raw")
            message = BytesParser(policy=policy.default).parsebytes(raw)
            fields = {"From": "app@example.test", "To": "ana@example.test", "Cc": "billing@example.test",
                      "Reply-To": "help@example.test", "Subject": "Invoice nº 42",
                      "Message-ID": f"<{envelope}@example.test>"}
            live.require(all(message[key] == value for key, value in fields.items()), "Incorrect SMTP headers")
            # Mailpit reconstructs Bcc from the SMTP envelope and prepends it
            # to its own Received line. The original MIME headers follow it.
            origin = raw.partition(b"\r\nFrom:")[2]
            live.require(origin and b"audit@example.test" not in origin, "Bcc leaked into original MIME")
            for kind, body in (("plain", "Olá Ana\n.Entry"), ("html", "<p>Olá <b>Ana</b></p>")):
                part = message.get_body((kind,))
                live.require(part and part.get_content().replace("\r\n", "\n").strip() == body, f"Bad {kind} body")
            file, = message.iter_attachments()
            live.require(file.get_filename() == "receipt.bin" and file.get_payload(decode=True) == bytes([0, 254, 17, 255]),
                         "Incorrect binary attachment")
    live.report("mail", "Mailpit", ["queueOnce", "TLS rejection and retry", "authenticated SMTPS",
                                   "Bcc", "MIME", "attachment", "no resend"])


if __name__ == "__main__":
    live.main("mail", "Mailpit", run)
