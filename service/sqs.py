"""Amazon SQS jobs. Only the configured AWS queue may receive credentials."""

from contextlib import closing
from hashlib import sha256
import json
import os
import re
from uuid import uuid4

from . import queue


def settings():
    def read(name, pattern, default=None):
        value = os.getenv("VELA_SQS_" + name, default)
        if value is None or not re.fullmatch(pattern, value):
            raise ValueError("Invalid VELA_SQS_" + name)
        return value

    region = read("REGION", r"[a-z][a-z0-9-]{1,61}[a-z0-9]")
    url = read("QUEUE_URL", r"https://[a-z0-9.:-]+/[0-9]{12}/[A-Za-z0-9_-]{1,80}(?:[.]fifo)?")
    origin, _, name = url.rsplit("/", 2)
    domain = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    local = os.getenv("VELA_ENV") == "testing" and re.fullmatch(r"https://127[.]0[.]0[.]1:[1-9][0-9]{0,4}", origin)
    if len(name) > 80 or (not local and origin != f"https://sqs.{region}.{domain}"):
        raise ValueError("Expected a regional AWS SQS queue URL")
    group = read("GROUP_ID", r"[A-Za-z0-9._:-]{1,128}") if name.endswith(".fifo") else None
    return url, group, dict(endpoint_url=origin, region_name=region,
                            aws_access_key_id=read("ACCESS_KEY", r"[A-Za-z0-9_-]{1,128}"),
                            aws_secret_access_key=read("SECRET_KEY", r"[!-~]{1,512}"),
                            aws_session_token=read("SESSION_TOKEN", r"[!-~]{0,8192}", "") or None,
                            verify=(os.getenv("VELA_SQS_CA") or True) if local else True)


def client(options):
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        raise ValueError("SQS management requires boto3. See the SQS worker guide.") from None
    try:
        config = Config(signature_version="v4", connect_timeout=3, read_timeout=8, proxies={},
                        ignore_configured_endpoint_urls=True, retries={"total_max_attempts": 1})
        return boto3.session.Session().client("sqs", config=config, **options)
    except Exception:
        raise ValueError("SQS initialization failed. Check boto3 and the SQS settings.") from None


def request(api, method, url, **fields):
    try:
        reply = getattr(api, method)(QueueUrl=url, **fields)
        if isinstance(reply, dict) and reply["ResponseMetadata"]["HTTPStatusCode"] == 200:
            return reply
    except Exception:
        # The SDK error can include the request, receipt, endpoint or credentials.
        pass
    raise ValueError(f"SQS {method} unconfirmed. Verify state before retrying.")


def job(name, payload, timeout):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name)
            or not isinstance(payload, str) or "\x00" in payload or len(payload.encode()) > 16384
            or type(timeout) is not int or not 1 <= timeout <= 3600):
        raise ValueError("Invalid SQS job name, payload or timeout")
    return {"v": 1, "name": name, "payload": payload, "timeout": timeout}


def send(args, group):
    if args.debounce or args.tries is not None:
        raise ValueError("SQS uses queue redrive policy for attempts and cannot debounce jobs")
    body = job(args.name, args.payload, args.timeout)
    message = {"MessageBody": json.dumps(body, ensure_ascii=False, separators=(",", ":"))}
    if group:
        if args.delay or (args.unique is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.unique)):
            raise ValueError("FIFO jobs require a valid deduplication key and no per-job delay")
        message.update(MessageGroupId=group, MessageDeduplicationId=args.unique or str(uuid4()))
    elif args.unique is not None or not 0 <= args.delay <= 900:
        raise ValueError("Standard SQS accepts a delay up to 900 seconds and no unique key")
    elif args.delay:
        message["DelaySeconds"] = args.delay
    return message


def redrive(api, url):
    attrs = request(api, "get_queue_attributes", url, AttributeNames=["RedrivePolicy"])
    try:
        policy = json.loads(attrs["Attributes"]["RedrivePolicy"])
        count = policy["maxReceiveCount"]
        if (re.fullmatch(r"[1-9][0-9]{0,3}", str(count)) and int(count) <= 1000 and
                re.fullmatch(r"arn:aws(?:-cn|-us-gov)?:sqs:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9._-]{1,80}",
                             policy["deadLetterTargetArn"])):
            return int(count)
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    raise ValueError("Set a dead-letter queue and valid SQS redrive policy before starting workers")


def decode(body):
    if not isinstance(body, str) or len(body.encode()) > 100000:
        raise ValueError("Invalid SQS message body")
    data = json.loads(body)
    if (not isinstance(data, dict) or set(data) != {"v", "name", "payload", "timeout"}
            or type(data["v"]) is not int or data["v"] != 1):
        raise ValueError("Invalid SQS message schema")
    return job(data["name"], data["payload"], data["timeout"])


def message_id(message):
    value = message.get("MessageId")
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", value):
        raise ValueError("SQS message ID unavailable. Verify state before retrying.")
    return value


def attempt(api, url, limit, wait, app, database, program):
    response = request(api, "receive_message", url, MaxNumberOfMessages=1, WaitTimeSeconds=wait,
                       VisibilityTimeout=60, MessageSystemAttributeNames=["ApproximateReceiveCount"])
    messages = response.get("Messages", [])
    if messages == []:
        return None
    if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict):
        raise ValueError("Invalid SQS receive response")
    message = messages[0]
    identifier = message_id(message)
    receipt = message.get("ReceiptHandle")
    fields = message.get("Attributes")
    number = fields.get("ApproximateReceiveCount") if isinstance(fields, dict) else None
    if (not isinstance(receipt, str) or not 1 <= len(receipt) <= 4096
            or not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", number)):
        raise ValueError("Invalid SQS receipt or attempt count")
    attempt_no = int(number)
    try:
        item = decode(message.get("Body"))
    except (TypeError, ValueError, RecursionError):
        item = None
    error = "invalid message" if item is None else "redrive pending"
    if item is not None and attempt_no <= limit:
        # Extend the receipt before starting work. A lost extension reply must
        # never start a handler that could race another consumer.
        request(api, "change_message_visibility", url, ReceiptHandle=receipt, VisibilityTimeout=item["timeout"] + 30)
        token = f"sqs:{sha256(url.encode()).hexdigest()}:{identifier}"
        _, error = queue.execute(app, database, program, item["name"], item["payload"], item["timeout"],
                                 token=token, attempt=attempt_no, private=True)
    if error:
        # SQS redrive moves exhausted or malformed messages into the DLQ.
        request(api, "change_message_visibility", url, ReceiptHandle=receipt,
                VisibilityTimeout=queue.backoff(attempt_no))
    else:
        request(api, "delete_message", url, ReceiptHandle=receipt)
    print(f"SQS {identifier} attempt {number}: {error or 'completed'}", flush=True)
    return True, bool(error)


def stats(api, url):
    names = {"ready": "ApproximateNumberOfMessages", "reserved": "ApproximateNumberOfMessagesNotVisible",
             "delayed": "ApproximateNumberOfMessagesDelayed"}
    fields = request(api, "get_queue_attributes", url, AttributeNames=list(names.values())).get("Attributes")
    if not isinstance(fields, dict) or not all(re.fullmatch(r"[0-9]{1,20}", str(fields.get(n))) for n in names.values()):
        raise ValueError("Missing SQS queue counts")
    print(json.dumps([{"state": state, "count": int(fields[name])} for state, name in names.items()]))


def run(args, app, database, program):
    if args.command not in ("queue:push", "queue:stats", "queue:work"):
        raise ValueError("SQS supports queue:push, queue:stats and queue:work")
    url, group, options = settings()
    fields = send(args, group) if args.command == "queue:push" else {}
    with closing(client(options)) as api:
        if args.command == "queue:push":
            print("Queued SQS message " + message_id(request(api, "send_message", url, **fields)))
        elif args.command == "queue:stats":
            stats(api, url)
        else:
            limit = redrive(api, url)
            queue.work(app, database, program, args, False, external=lambda: attempt(
                api, url, limit, 2 if args.watch else 0, app, database, program))
