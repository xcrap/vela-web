"""Amazon SQS jobs. Only the configured AWS queue may receive credentials."""

from contextlib import closing
from hashlib import sha256
import json
import os
import re
from types import SimpleNamespace
from uuid import uuid4

from . import queue, sqs_delays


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


def request(api, method, url=None, **fields):
    try:
        if url is not None:
            fields["QueueUrl"] = url
        reply = getattr(api, method)(**fields)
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
    maximum = 31536000 if long_delays() else 900
    if group:
        if args.delay or (args.unique is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", args.unique)):
            raise ValueError("FIFO jobs require a valid deduplication key and no per-job delay")
        message.update(MessageGroupId=group, MessageDeduplicationId=args.unique or str(uuid4()))
    elif args.unique is not None or not 0 <= args.delay <= maximum:
        raise ValueError(f"Standard SQS accepts a delay up to {maximum} seconds and no unique key")
    elif args.delay:
        message["DelaySeconds"] = args.delay
    return message


def entries(plan, group):
    try:
        jobs = json.loads(plan)
    except (ValueError, RecursionError):
        raise ValueError("Invalid SQS job array") from None
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 10:
        raise ValueError("Expected 1 to 10 SQS jobs")
    result, unique = [], set()
    for i, item in enumerate(jobs):
        if not isinstance(item, dict) or set(item) - {"name", "payload", "timeout", "unique", "delay"}:
            raise ValueError("Unexpected SQS job fields")
        key, delay = item.get("unique"), item.get("delay", 0)
        if type(delay) is not int or (key is not None and (not isinstance(key, str) or key in unique)):
            raise ValueError("Invalid delay or repeated SQS deduplication key")
        if key is not None:
            unique.add(key)
        args = SimpleNamespace(name=item.get("name"), payload=item.get("payload", ""),
                               timeout=item.get("timeout", 30), delay=delay, unique=key,
                               debounce=False, tries=None)
        result.append(dict(Id=str(i), **send(args, group)))
    return result


def send_many(api, url, messages):
    reply = request(api, "send_message_batch", url, Entries=messages)
    # SQS may accept a subset even on HTTP 200. Neither SDK retry nor an
    # automatic retry of the whole request can safely reconstruct that subset.
    accepted, rejected = reply.get("Successful", []), reply.get("Failed", [])
    if not isinstance(accepted, list) or not isinstance(rejected, list):
        raise ValueError("SQS batch result unconfirmed")
    ids = [row.get("Id") for row in accepted + rejected if isinstance(row, dict)]
    if (len(accepted) + len(rejected) != len(messages) or not all(isinstance(i, str) for i in ids)
            or sorted(ids) != [m["Id"] for m in messages]):
        raise ValueError("SQS batch result unconfirmed")
    sent = {row["Id"]: message_id(row) for row in accepted}
    print(json.dumps({"sent": sent, "failed": [int(row["Id"]) for row in rejected]}))
    if rejected:
        raise ValueError("SQS rejected some jobs. Check failed indexes before retrying.")


def redrive_policy(api, url):
    attrs = request(api, "get_queue_attributes", url, AttributeNames=["RedrivePolicy"])
    try:
        policy = json.loads(attrs["Attributes"]["RedrivePolicy"])
        count = policy["maxReceiveCount"]
        if (re.fullmatch(r"[1-9][0-9]{0,3}", str(count)) and int(count) <= 1000 and
                re.fullmatch(r"arn:aws(?:-cn|-us-gov)?:sqs:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9._-]{1,80}",
                             policy["deadLetterTargetArn"])):
            return int(count), policy["deadLetterTargetArn"]
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    raise ValueError("Set a dead-letter queue and valid SQS redrive policy before starting workers")


def redrive(api, args, url, region):
    # A move processes the entire DLQ. Check its ownership and bound the
    # destination to this configured queue, including when cancelling a move.
    _, source = redrive_policy(api, url)
    origin, account, name = url.rsplit("/", 2)
    partition = "aws-cn" if region.startswith("cn-") else "aws-us-gov" if region.startswith("us-gov-") else "aws"
    prefix = f"arn:{partition}:sqs:{region}:{account}:"
    target, dead = prefix + name, source.rsplit(":", 1)[1]
    if not source.startswith(prefix) or dead == name or dead.endswith(".fifo") != name.endswith(".fifo"):
        raise ValueError("Expected a matching dead-letter queue in this account and region")
    queues = request(api, "list_dead_letter_source_queues", f"{origin}/{account}/{dead}", MaxResults=2)
    if queues.get("NextToken") or queues.get("queueUrls") != [url]:
        raise ValueError("A dedicated SQS dead-letter queue is required for redrive")
    if args.command == "queue:redrive":
        reply = request(api, "start_message_move_task", SourceArn=source, DestinationArn=target,
                        MaxNumberOfMessagesPerSecond=args.rate)
        if not isinstance(reply.get("TaskHandle"), str) or not reply["TaskHandle"]:
            raise ValueError("SQS redrive start unconfirmed")
        print("Started SQS redrive")
        return
    rows = request(api, "list_message_move_tasks", SourceArn=source, MaxResults=10).get("Results", [])
    if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
        raise ValueError("Invalid SQS redrive task list")
    rows = [item for item in rows if item.get("SourceArn") == source and item.get("DestinationArn") == target]
    if args.command == "queue:redrive-status":
        summary = ("Status", "StartedTimestamp", "MaxNumberOfMessagesPerSecond",
                   "ApproximateNumberOfMessagesMoved", "ApproximateNumberOfMessagesToMove")
        print(json.dumps([{k: row[k] for k in summary if k in row} for row in rows]))
        return
    running = [item.get("TaskHandle") for item in rows if item.get("Status") == "RUNNING"]
    if len(running) != 1 or not isinstance(running[0], str) or not running[0]:
        raise ValueError("Expected a running move into this queue")
    request(api, "cancel_message_move_task", TaskHandle=running[0])
    print("Requested SQS redrive cancellation")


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


def long_delays():
    return os.environ.get("VELA_SQS_LONG_DELAYS") == "1"


def run(args, app, database, program):
    if args.command in ("queue:scheduled", "queue:resolve", "queue:unschedule"):
        url, group, _ = settings()
        if group or not long_delays():
            raise ValueError("Long delays require an enabled standard SQS queue")
        return sqs_delays.manage(database, url, args)
    if args.command not in ("queue:push", "queue:push-many", "queue:stats", "queue:work",
                            "queue:redrive", "queue:redrive-status", "queue:redrive-cancel"):
        raise ValueError("SQS supports push, push-many, stats, work and redrive commands")
    if args.command == "queue:redrive" and not 1 <= args.rate <= 500:
        raise ValueError("Expected an SQS redrive rate from 1 to 500")
    url, group, options = settings()
    fields = send(args, group) if args.command == "queue:push" else {}
    messages = entries(args.plan, group) if args.command == "queue:push-many" else None
    staged = messages or [fields]
    if any(entry.get("DelaySeconds", 0) > 900 for entry in staged):
        return sqs_delays.stage(database, url, staged)
    with closing(client(options)) as api:
        if args.command == "queue:push":
            print("Queued SQS message " + message_id(request(api, "send_message", url, **fields)))
        elif args.command == "queue:push-many":
            send_many(api, url, messages)
        elif args.command.startswith("queue:redrive"):
            redrive(api, args, url, options["region_name"])
        elif args.command == "queue:stats":
            stats(api, url)
        else:
            limit, _ = redrive_policy(api, url)

            def deliver(name, payload, timeout):
                body = json.dumps(job(name, payload, timeout), ensure_ascii=False, separators=(",", ":"))
                return message_id(request(api, "send_message", url, MessageBody=body))

            def work():
                if not group and long_delays() and sqs_delays.release(database, url, deliver):
                    return True, False
                return attempt(api, url, limit, 2 if args.watch else 0, app, database, program)

            queue.work(app, database, program, args, False, external=work)
