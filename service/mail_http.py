"""Validate outbox envelopes, HTTP mail payloads and provider replies."""

import base64
import json
import re

ENDPOINTS = {"resend": "https://api.resend.com/emails", "postmark": "https://api.postmarkapp.com/email"}
CREDENTIALS = {"resend": "VELA_RESEND_KEY", "postmark": "VELA_POSTMARK_TOKEN"}
REPLY_LIMIT = 65536
MAILBOX = r"[a-zA-Z0-9._+%-]+@[a-zA-Z0-9.-]+"
MEDIA = r"[A-Za-z0-9][A-Za-z0-9.+_-]*/[A-Za-z0-9][A-Za-z0-9.+_-]*"
# starter/mail.vel writes this channel. Ordinary 'mail' rows stay plain text, so
# text inside an application body can never become recipients or attachments.
VERSIONED = "mail.v1"
FIELDS = {"v", "to", "cc", "bcc", "reply_to", "text", "html", "attachments"}
RECIPIENTS, REPLIES, FILES, FILE_BYTES = 50, 5, 10, 524288
RESERVED = {"FIRST_NAME", "LAST_NAME", "EMAIL", "UNSUBSCRIBE_URL"}


def distinct(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def check_template(template):
    if (not isinstance(template, dict) or set(template) != {"id", "variables"}
            or not isinstance(template["id"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", template["id"])
            or not isinstance(template["variables"], dict) or len(template["variables"]) > 128):
        raise ValueError("template")
    for key, value in template["variables"].items():
        if key in RESERVED or not re.fullmatch(r"[A-Za-z0-9_]{1,50}", key):
            raise ValueError("template key")
        if isinstance(value, str) and len(value) <= 2000:
            value.encode("utf-8")
            continue
        if type(value) not in (int, float) or not abs(value) <= 2**53 - 1:
            raise ValueError("template value")


def message(row):
    """Validate one outbox row as a message. Raise ValueError for anything that must never be sent."""
    subject = row["subject"]
    if not isinstance(subject, str) or not 0 < len(subject) <= 998 or re.search(r"[\x00-\x1f\x7f]", subject):
        raise ValueError("subject")
    if row["channel"] != VERSIONED:
        if not isinstance(row["body"], str):
            raise ValueError("body")
        mail = {"to": [row["recipient"]], "cc": [], "bcc": [], "reply_to": [], "text": row["body"], "html": "",
                "attachments": []}
    else:
        if not isinstance(row["body"], str) or len(row["body"].encode()) > 1048576 or len(subject.encode()) > 998:
            raise ValueError("envelope size")
        mail = json.loads(row["body"], object_pairs_hook=distinct)
        if not (isinstance(mail, dict) and mail.keys() in (FIELDS, FIELDS | {"template"})
                and type(mail["v"]) is int and mail["v"] == 1
                and all(isinstance(mail[key], str) for key in ("text", "html"))):
            raise ValueError("envelope")
        if "template" in mail:
            if mail["text"] or mail["html"]:
                raise ValueError("template with body")
            check_template(mail["template"])
        elif not (mail["text"] or mail["html"]):
            raise ValueError("empty body")
    lists = [mail[key] for key in ("to", "cc", "bcc", "reply_to")]
    if not all(isinstance(items, list) and all(isinstance(address, str) and len(address) <= 254
                                               and re.fullmatch(MAILBOX, address) for address in items)
               for items in lists):
        raise ValueError("address")
    people = [address.lower() for address in mail["to"] + mail["cc"] + mail["bcc"]]
    if not mail["to"] or len(people) > RECIPIENTS or len(set(people)) < len(people) or len(mail["reply_to"]) > REPLIES:
        raise ValueError("recipients")
    if mail["to"][0] != row["recipient"]:
        raise ValueError("primary recipient")
    if not isinstance(mail["attachments"], list) or len(mail["attachments"]) > FILES:
        raise ValueError("attachments")
    files = []
    for item in mail["attachments"]:
        if not (isinstance(item, dict) and item.keys() == {"filename", "type", "content"}
                and all(isinstance(value, str) for value in item.values())):
            raise ValueError("attachment")
        name, kind = item["filename"], item["type"]
        if (not 0 < len(name.encode()) <= 255 or re.search(r'[\x00-\x1f\x7f"\\/]', name) or len(kind) > 127
                or not re.fullmatch(MEDIA, kind) or kind.split("/")[0].lower() in ("multipart", "message")):
            raise ValueError("attachment")
        data = base64.b64decode(item["content"], validate=True)
        if not data:
            raise ValueError("attachment")
        files.append((name, kind, data))
    if sum(len(data) for _, _, data in files) > FILE_BYTES:
        raise ValueError("attachments")
    return {**mail, "subject": subject, "attachments": files}


def request(provider, row, mail, sender, key, stream):
    """Return headers and a JSON body. Bcc travels only in the provider's own field, never as a header."""
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "vela-web"}
    tag = str(row["id"])
    files = [(name, kind, base64.b64encode(data).decode()) for name, kind, data in mail["attachments"]]
    if provider == "resend":
        # Resend replays its first reply when a retry reuses the outbox envelope.
        headers["Authorization"] = "Bearer " + key
        headers["Idempotency-Key"] = row["envelope"]
        text = "text"
        message = {"from": sender, "to": mail["to"], "subject": mail["subject"],
                   "tags": [{"name": "vela_outbox", "value": tag}]}
        optional = {"html": mail["html"], "cc": mail["cc"], "bcc": mail["bcc"], "reply_to": mail["reply_to"],
                    "attachments": [{"filename": name, "content": data, "content_type": kind}
                                    for name, kind, data in files]}
    else:
        # Postmark has no idempotency key. Ambiguous replies stay uncertain until reconciled.
        headers["X-Postmark-Server-Token"] = key
        text = "TextBody"
        message = {"From": sender, "To": ", ".join(mail["to"]), "Subject": mail["subject"],
                   "MessageStream": stream, "TrackOpens": False, "TrackLinks": "None",
                   "Metadata": {"vela_outbox": tag}}
        optional = {"HtmlBody": mail["html"], "Cc": ", ".join(mail["cc"]), "Bcc": ", ".join(mail["bcc"]),
                    "ReplyTo": ", ".join(mail["reply_to"]),
                    "Attachments": [{"Name": name, "Content": data, "ContentType": kind} for name, kind, data in files]}
    # A message without HTML always carries its text, so a plain row keeps its original request.
    if "template" in mail:
        if provider != "resend":
            raise ValueError("Resend template requires Resend")
        message["template"] = mail["template"]
    elif mail["text"] or not mail["html"]:
        message[text] = mail["text"]
    message.update((name, value) for name, value in optional.items() if value)
    return headers, json.dumps(message).encode()


def outcome(provider, status, data):
    """Only a 2xx reply carrying the provider's message ID confirms acceptance."""
    if 200 <= status < 300:
        try:
            reply = json.loads(data, object_pairs_hook=distinct)
        except (ValueError, RecursionError):
            return "uncertain"
        if not isinstance(reply, dict):
            return "uncertain"
        if provider == "resend":
            accepted = reply.get("id")
        elif provider == "ses":
            accepted = reply.get("MessageId")
            if status != 200 or not isinstance(accepted, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,256}", accepted):
                return "uncertain"
        else:
            code = reply.get("ErrorCode")
            accepted = reply.get("MessageID") if type(code) is int and code == 0 else None
        return "sent" if isinstance(accepted, str) and accepted else "uncertain"
    if status == 429:
        return "retry"
    # A 408 or 409 can follow a request the provider is still processing.
    if 300 <= status < 500 and status not in (408, 409):
        return "failed"
    return "uncertain"
