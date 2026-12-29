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


def action(item):
    if (not isinstance(item, dict) or not isinstance(item.get("action_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", item["action_id"])):
        return False
    kind = item.get("type")
    keys = {"type", "action_id"}
    if kind == "button":
        return (item.keys() == keys | {"text", "value"} and plain(item["text"], 75)
                and valid(item["value"], 2000))
    if kind != "overflow":
        if not plain(item.get("placeholder"), 150):
            return False
        keys.add("placeholder")
    if kind in ("users_select", "conversations_select"):
        return item.keys() == keys
    if kind not in ("static_select", "overflow") or item.keys() != keys | {"options"}:
        return False
    options = item["options"]
    limit = 5 if kind == "overflow" else 100
    if not isinstance(options, list) or not 1 <= len(options) <= limit:
        return False
    seen = set()
    for option in options:
        if (not isinstance(option, dict) or option.keys() != {"text", "value"}
                or not plain(option["text"], 75) or not valid(option["value"], 150)
                or option["value"] in seen):
            return False
        seen.add(option["value"])
    return True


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
    if kind == "actions" and item.keys() == {"type", "elements"}:
        elements = item["elements"]
        return isinstance(elements, list) and len(elements) == 1 and action(elements[0])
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
