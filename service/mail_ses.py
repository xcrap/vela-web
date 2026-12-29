"""Submit outbox rows to the regional SES v2 SendEmail endpoint over verified HTTPS."""

import base64
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
import re

from . import mail_http


PATH = "/v2/email/outbound-emails"


def settings():
    def read(name, pattern):
        key = "VELA_SES_" + name
        value = os.getenv(key, "")
        if not re.fullmatch(pattern, value):
            raise ValueError(f"Invalid {key}")
        return value

    region = read("REGION", r"[a-z]{2}-[a-z][a-z-]{1,39}-[1-9][0-9]?")
    access = read("ACCESS_KEY", r"[A-Za-z0-9_-]{1,128}")
    secret = read("SECRET_KEY", r"[!-~]{1,512}")
    token = read("SESSION_TOKEN", r"[!-~]{0,8192}")
    config = read("CONFIGURATION_SET", r"[A-Za-z0-9_-]{0,64}")
    address = os.getenv("VELA_MAIL_FROM", "")
    if not re.fullmatch(mail_http.MAILBOX, address):
        raise ValueError("Set VELA_MAIL_FROM to one plain ASCII mailbox")
    host = f"email.{region}.amazonaws.com"
    endpoint = (host, 443, PATH)
    url = os.getenv("VELA_SES_URL", "")
    if url or os.getenv("VELA_SES_CA"):
        local = re.fullmatch(r"https://127\.0\.0\.1:([1-9][0-9]{0,4})" + PATH, url)
        if os.getenv("VELA_ENV") != "testing" or not local or int(local[1]) > 65535:
            raise ValueError("VELA_SES_URL and VELA_SES_CA require a testing HTTPS loopback endpoint")
        endpoint = ("127.0.0.1", int(local[1]), PATH)
    return endpoint, address, config, (region, access, secret, token)


def payload(row, mail, address, config):
    def text(data):
        return {"Charset": "UTF-8", "Data": data}

    dest = {"ToAddresses": mail["to"]}
    for field in ("Cc", "Bcc"):
        if mail[field.lower()]:
            dest[field + "Addresses"] = mail[field.lower()]
    body = {}
    if mail["text"] or not mail["html"]:
        body["Text"] = text(mail["text"])
    if mail["html"]:
        body["Html"] = text(mail["html"])
    simple = {"Subject": text(mail["subject"]), "Body": body}
    if mail["attachments"]:
        simple["Attachments"] = [
            {"FileName": name, "ContentType": kind, "ContentDisposition": "ATTACHMENT",
             "ContentTransferEncoding": "BASE64", "RawContent": base64.b64encode(data).decode()}
            for name, kind, data in mail["attachments"]]
    message = {"FromEmailAddress": address, "Destination": dest, "Content": {"Simple": simple},
               "EmailTags": [{"Name": "vela_outbox", "Value": str(row["id"])}]}
    if mail["reply_to"]:
        message["ReplyToAddresses"] = mail["reply_to"]
    if config:
        message["ConfigurationSetName"] = config
    return json.dumps(message).encode()


def signed_headers(endpoint, credentials, body, stamp):
    """Sign the exact bytes sent by delivery.post. This endpoint never has a query."""
    region, access, secret, token = credentials
    host, port, path = endpoint
    digest = sha256(body).hexdigest()
    headers = {"content-type": "application/json", "host": host if port == 443 else f"{host}:{port}",
               "x-amz-date": stamp, "x-amz-content-sha256": digest}
    if token:
        headers["x-amz-security-token"] = token
    names = ";".join(sorted(headers))
    fields = "".join(f"{key}:{headers[key]}\n" for key in sorted(headers))
    request = "\n".join(("POST", path, "", fields, names, digest))
    parts = (stamp[:8], region, "ses", "aws4_request")
    scope = "/".join(parts)
    to_sign = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, sha256(request.encode()).hexdigest()))
    key = ("AWS4" + secret).encode()
    for part in parts:
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, to_sign.encode(), "sha256").hex()
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
                                f"SignedHeaders={names}, Signature={signature}")
    return headers


def sender():
    from . import delivery

    endpoint, address, config, credentials = settings()
    context = delivery.tls("VELA_SES_CA")

    def send(row, mail):
        if "template" in mail:
            raise delivery.DeliveryError("failed")
        body = payload(row, mail, address, config)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = signed_headers(endpoint, credentials, body, stamp)
        status, reply = delivery.post(endpoint, context, body, headers, mail_http.REPLY_LIMIT)
        state = mail_http.outcome("ses", status, reply)
        if state != "sent":
            raise delivery.DeliveryError(state)
    return send
