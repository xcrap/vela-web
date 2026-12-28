"""Resend and Postmark request shapes and reply checks. delivery.py owns transport and retries."""

import json

ENDPOINTS = {"resend": "https://api.resend.com/emails", "postmark": "https://api.postmarkapp.com/email"}
CREDENTIALS = {"resend": "VELA_RESEND_KEY", "postmark": "VELA_POSTMARK_TOKEN"}
REPLY_LIMIT = 65536


def request(provider, row, sender, key, stream):
    """Return headers and a JSON body for one plain-text message."""
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "vela-web"}
    tag = str(row["id"])
    if provider == "resend":
        # Resend replays its first reply when a retry reuses the outbox envelope.
        headers["Authorization"] = "Bearer " + key
        headers["Idempotency-Key"] = row["envelope"]
        message = {"from": sender, "to": [row["recipient"]], "subject": row["subject"], "text": row["body"],
                   "tags": [{"name": "vela_outbox", "value": tag}]}
    else:
        # Postmark has no idempotency key. Ambiguous replies stay uncertain until reconciled.
        headers["X-Postmark-Server-Token"] = key
        message = {"From": sender, "To": row["recipient"], "Subject": row["subject"], "TextBody": row["body"],
                   "MessageStream": stream, "TrackOpens": False, "TrackLinks": "None",
                   "Metadata": {"vela_outbox": tag}}
    return headers, json.dumps(message).encode()


def outcome(provider, status, data):
    """Only a 2xx reply carrying the provider's message ID confirms acceptance."""
    if 200 <= status < 300:
        try:
            reply = json.loads(data)
        except (ValueError, RecursionError):
            return "uncertain"
        if not isinstance(reply, dict):
            return "uncertain"
        if provider == "resend":
            accepted = reply.get("id")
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
