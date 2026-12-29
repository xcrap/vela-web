"""Deliver Slack text and Block Kit outbox entries to an operator-selected destination."""

import json
import os
import re

from . import delivery

BOT_URL = "https://slack.com/api/chat.postMessage"
LIMIT = 262144


def valid(value, limit):
    return (isinstance(value, str) and 0 < len(value.encode()) <= limit
            and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value))


def plain(item, limit):
    return (isinstance(item, dict) and item.keys() == {"type", "text"}
            and item["type"] == "plain_text" and valid(item["text"], limit))


def block(item):
    if not isinstance(item, dict):
        return False
    kind = item.get("type")
    if kind == "divider":
        return len(item) == 1
    if kind == "section" and item.keys() == {"type", "fields"}:
        fields = item["fields"]
        return isinstance(fields, list) and 1 <= len(fields) <= 10 and all(plain(v, 2000) for v in fields)
    if kind == "context" and item.keys() == {"type", "elements"}:
        elements = item["elements"]
        return isinstance(elements, list) and len(elements) == 1 and plain(elements[0], 3000)
    return (kind in ("header", "section") and item.keys() == {"type", "text"}
            and plain(item["text"], 150 if kind == "header" else 3000))


def payload(row):
    # Never reinterpret a JSON-shaped legacy text message as an envelope.
    text, blocks = row["body"], []
    if row["channel"] == "slack.v1":
        if not isinstance(text, str) or len(text.encode()) > LIMIT:
            raise ValueError("body")
        data = json.loads(text)
        if (not isinstance(data, dict) or data.keys() != {"v", "text", "blocks"}
                or type(data["v"]) is not int or data["v"] != 1):
            raise ValueError("envelope")
        text, blocks = data["text"], data["blocks"]
        if not isinstance(blocks, list) or len(blocks) > 50 or not all(map(block, blocks)):
            raise ValueError("blocks")
    elif row["channel"] != "slack":
        raise ValueError("channel")
    if not valid(text, 4000):
        raise ValueError("text")
    body = {"text": text, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}
    if blocks:
        body["blocks"] = blocks
    return body


def outcome(status, data, channel):
    if status == 429:
        return "retry"
    if status >= 500 or status in (408, 409):
        return "uncertain"
    if not 200 <= status < 300:
        return "failed"
    if not channel:  # Existing incoming webhooks acknowledge with a successful HTTP status.
        return "sent"
    try:
        result = json.loads(data)
    except (ValueError, RecursionError):
        return "uncertain"
    if not isinstance(result, dict):
        return "uncertain"
    error = result.get("error")
    if result.get("ok") is False and isinstance(error, str) and error:
        if error in ("ratelimited", "rate_limited"):
            return "retry"
        if error in ("fatal_error", "internal_error", "request_timeout"):
            return "uncertain"
        return "failed"
    ts = result.get("ts")
    if (result.get("ok") is True and error is None and result.get("channel") == channel
            and isinstance(ts, str) and re.fullmatch(r"[0-9]{1,20}\.[0-9]{1,9}", ts)):
        return "sent"
    return "uncertain"


def sender():
    provider = os.getenv("VELA_SLACK_PROVIDER") or "webhook"
    channel = ""
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if provider == "webhook":
        endpoint = delivery.https_url("VELA_SLACK_WEBHOOK")
    elif provider == "bot":
        endpoint = delivery.https_url("VELA_SLACK_BOT_URL", BOT_URL)
        token = os.getenv("VELA_SLACK_BOT_TOKEN", "")
        channel = os.getenv("VELA_SLACK_CHANNEL", "")
        if not re.fullmatch(r"[!-~]{1,2048}", token):
            raise ValueError("Set VELA_SLACK_BOT_TOKEN to the bot credential without spaces")
        if not re.fullmatch(r"[CGD][A-Z0-9]{1,63}", channel):
            raise ValueError("Set VELA_SLACK_CHANNEL to the destination conversation ID")
        headers["Authorization"] = "Bearer " + token
    else:
        raise ValueError("Set VELA_SLACK_PROVIDER to webhook or bot")
    context = delivery.tls("VELA_NOTIFY_CA")

    def send(row):
        try:
            body = payload(row)
        except (ValueError, TypeError, RecursionError):
            raise delivery.DeliveryError("failed") from None
        if channel:
            body["channel"] = channel
        reply = delivery.post(endpoint, context, json.dumps(body, ensure_ascii=False).encode(),
                              {**headers, "Idempotency-Key": row["envelope"]}, LIMIT if channel else 0)
        state = outcome(*reply, channel)
        if state != "sent":
            raise delivery.DeliveryError(state)
        return "slack-" + provider

    return send
