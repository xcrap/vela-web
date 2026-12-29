"""Deliver Slack text and Block Kit outbox entries to an operator-selected destination."""

import json
import os
import re

from . import delivery

BOT_URL = "https://slack.com/api/chat.postMessage"
LIMIT = 262144
TIMESTAMP = re.compile(r"[0-9]{1,20}\.[0-9]{1,9}")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def valid(value, limit):
    return (isinstance(value, str) and 0 < len(value.encode()) <= limit
            and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", value))


def plain(item, limit):
    return (isinstance(item, dict) and item.keys() == {"type", "text"}
            and item["type"] == "plain_text" and valid(item["text"], limit))


def public_url(url):
    # These are published to Slack, never fetched by the delivery worker.
    if not isinstance(url, str) or not 12 <= len(url) <= 3000 or not url.startswith("https://"):
        return False
    host, _, path = url[8:].partition("/")
    labels = host.split(".")
    return (len(host) <= 253 and host not in ("hooks.slack.com", "hooks.slack-gov.com")
            and len(labels) >= 2 and all(LABEL.fullmatch(s) for s in labels)
            and labels[-1][0].isalpha() and re.fullmatch(r"[!-~]*", path) is not None
            and not re.search(r'[\\"><]|%(?![0-9A-Fa-f]{2})', path))


def image(item):
    return (isinstance(item, dict) and item.keys() == {"type", "image_url", "alt_text"}
            and item["type"] == "image" and public_url(item["image_url"]) and valid(item["alt_text"], 2000))


def confirmation(dialog):
    keys = {"title", "text", "confirm", "deny"}
    return (isinstance(dialog, dict) and dialog.keys() in (keys, keys | {"style"})
            and dialog.get("style", "primary") in ("primary", "danger")
            and plain(dialog["title"], 100) and plain(dialog["text"], 300)
            and plain(dialog["confirm"], 30) and plain(dialog["deny"], 30))


def action(item):
    if (not isinstance(item, dict) or not isinstance(item.get("action_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", item["action_id"])):
        return False
    kind = item.get("type")
    keys = {"type", "action_id"}
    if kind == "button":
        if not plain(item.get("text"), 75) or item.get("style", "primary") not in ("primary", "danger"):
            return False
        if "confirm" in item and not confirmation(item["confirm"]):
            return False
        fields = item.keys() - {"style", "confirm"}
        return ((fields == keys | {"text", "value"} and valid(item["value"], 2000))
                or (fields == keys | {"text", "url"} and public_url(item["url"])))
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
    if kind == "image":
        return image(item)
    if kind == "section" and item.keys() == {"type", "text", "accessory"}:
        extra = item["accessory"]
        return plain(item["text"], 3000) and (image(extra) or action(extra))
    if kind == "section" and item.keys() == {"type", "fields"}:
        fields = item["fields"]
        return isinstance(fields, list) and 1 <= len(fields) <= 10 and all(plain(v, 2000) for v in fields)
    if kind == "context" and item.keys() == {"type", "elements"}:
        elements = item["elements"]
        return isinstance(elements, list) and len(elements) == 1 and plain(elements[0], 3000)
    if kind == "actions" and item.keys() == {"type", "elements"}:
        elements = item["elements"]
        return (isinstance(elements, list) and 1 <= len(elements) <= 25 and all(map(action, elements))
                and len({element["action_id"] for element in elements}) == len(elements))
    return (kind in ("header", "section") and item.keys() == {"type", "text"}
            and plain(item["text"], 150 if kind == "header" else 3000))


def payload(row):
    # Never reinterpret a JSON-shaped legacy text message as an envelope.
    text, blocks = row["body"], []
    thread = {}
    if row["channel"] == "slack.v1":
        if not isinstance(text, str) or len(text.encode()) > LIMIT:
            raise ValueError("body")
        data = json.loads(text)
        if (not isinstance(data, dict) or data.keys() - {"thread_ts", "reply_broadcast"} != {"v", "text", "blocks"}
                or type(data["v"]) is not int or data["v"] != 1):
            raise ValueError("envelope")
        if "thread_ts" in data:
            if not isinstance(data["thread_ts"], str) or not TIMESTAMP.fullmatch(data["thread_ts"]):
                raise ValueError("thread timestamp")
            thread["thread_ts"] = data["thread_ts"]
        if "reply_broadcast" in data:
            if not thread or type(data["reply_broadcast"]) is not bool:
                raise ValueError("thread broadcast")
            thread["reply_broadcast"] = data["reply_broadcast"]
        text, blocks = data["text"], data["blocks"]
        if not isinstance(blocks, list) or len(blocks) > 50 or not all(map(block, blocks)):
            raise ValueError("blocks")
    elif row["channel"] != "slack":
        raise ValueError("channel")
    if not valid(text, 4000):
        raise ValueError("text")
    body = {"text": text, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False, **thread}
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
            and isinstance(ts, str) and TIMESTAMP.fullmatch(ts)):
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
            if not channel and body.get("reply_broadcast"):
                raise ValueError("thread broadcasts require a bot")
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
