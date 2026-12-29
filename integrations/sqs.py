"""Use the native producer and SDK worker against an isolated ElasticMQ server."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3

if __package__:
    from . import _live as live
else:
    import _live as live

from service import sqs


@contextmanager
def broker(home, java, jar, caddy):
    private, public = live.ports()
    origin = f"https://127.0.0.1:{public}"
    node = home / "application-local.conf"
    node.write_text(f'''include classpath("application.conf")
node-address {{ protocol = "https", host = "127.0.0.1", port = {public} }}
rest-sqs {{ bind-hostname = "127.0.0.1", bind-port = {private} }}
rest-stats.enabled = false
aws {{ region = "us-east-1", accountId = "000000000000" }}
''')
    proxy = home / "Caddyfile"
    proxy.write_text(f'''{{
    admin off
    auto_https off
    persist_config off
}}
{origin} {{
    bind 127.0.0.1
    tls server.pem server.key
    reverse_proxy 127.0.0.1:{private}
}}
''')
    jvm = [java, "-XX:-UsePerfData", f"-Duser.home={home}", f"-Djava.io.tmpdir={home}",
           f"-Dconfig.file={node}", "-jar", jar]

    def ready(port):
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True

    with live.server(home, jvm) as queue:
        live.wait(lambda: ready(private), "ElasticMQ did not start", queue)
        with live.server(home, [caddy, "run", "--config", proxy]) as tls:
            live.wait(lambda: ready(public), "Caddy did not start", tls)
            yield origin + "/000000000000/"


def create_queues(api, base, fifo):
    suffix = ".fifo" if fifo else ""
    common = {"FifoQueue": "true"} if fifo else {}
    dead = "failed" + suffix
    name = "jobs" + suffix
    sqs.request(api, "create_queue", QueueName=dead, Attributes=common)
    arn = sqs.request(api, "get_queue_attributes", base + dead, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    policy = json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 2})
    result = sqs.request(api, "create_queue", QueueName=name, Attributes={**common, "RedrivePolicy": policy})
    live.require(result["QueueUrl"] == base + name, "Queue URL outside the expected local origin")
    return base + name


def check_dead_letter(home, api, standard, dead):
    live.command(home, "queue:push", "broken", "synthetic")
    try:
        live.command(home, "queue:work", "--limit", "1")
    except ValueError as error:
        live.require("job attempt" in str(error), "Unexpected SQS worker failure")
    else:
        raise RuntimeError("The invalid job was acknowledged")

    def exhausted():
        # Consume the remaining allowed receipt without acknowledging it.
        sqs.request(api, "receive_message", standard, VisibilityTimeout=0)
        messages = sqs.request(api, "receive_message", dead, VisibilityTimeout=30).get("Messages", [])
        if not messages:
            return False
        message, = messages
        job = sqs.decode(message["Body"])
        live.require((job["name"], job["payload"]) == ("broken", "synthetic"), "Incorrect dead letter")
        sqs.request(api, "delete_message", dead, ReceiptHandle=message["ReceiptHandle"])
        return True

    live.wait(exhausted, "Exhausted message did not reach the dead-letter queue")


def exercise(home, database, base):
    os.environ.update(VELA_QUEUE_DRIVER="sqs", VELA_SQS_REGION="us-east-1", VELA_ENV="testing",
                      AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                      AWS_SHARED_CREDENTIALS_FILE=os.devnull, VELA_SQS_CA=str(home / "ca.pem"),
                      VELA_SQS_ACCESS_KEY=secrets.token_hex(10), VELA_SQS_SECRET_KEY=secrets.token_hex(20),
                      VELA_SQS_QUEUE_URL=base + "jobs")
    with closing(sqs.client(sqs.settings()[2])) as api, closing(sqlite3.connect(database)) as db:
        standard = create_queues(api, base, False)
        fifo = create_queues(api, base, True)

        def journal():
            return [r[0] for r in db.execute("SELECT message FROM _vx_notifications ORDER BY id")]

        def counts():
            return [r["count"] for r in json.loads(live.command(home, "queue:stats"))]

        live.vela(home, "send", database, "blocked", rejected=True, VELA_ENV="production")
        live.vela(home, "send", database, "blocked", rejected=True, VELA_SQS_CA=str(home / "missing.pem"))
        live.require(live.vela(home, "send", database, "Café 🌋"), "Native producer returned no ID")
        plan = [{"name": "receipt", "payload": value} for value in ("two", "three")]
        response = json.loads(live.command(home, "queue:push-many", json.dumps(plan)))
        live.require(not response["failed"] and len(response["sent"]) == 2, "Incomplete SQS batch")
        live.require(counts() == [3, 0, 0], "Incorrect queue counts before work")
        live.command(home, "queue:work", "--concurrency", "2")
        live.require(sorted(journal()) == sorted(["Café 🌋:1", "two:1", "three:1"]), "Incorrect job results")
        live.require(counts() == [0, 0, 0], "Jobs were not acknowledged")

        # Release an outstanding receipt as if the first consumer stopped before processing.
        live.vela(home, "send", database, "redelivered")
        message, = sqs.request(api, "receive_message", standard, VisibilityTimeout=30)["Messages"]
        sqs.request(api, "change_message_visibility", standard, ReceiptHandle=message["ReceiptHandle"],
                    VisibilityTimeout=0)
        live.command(home, "queue:work")
        live.require(journal()[-1] == "redelivered:2", "Job attempt number was lost")
        check_dead_letter(home, api, standard, base + "failed")

        os.environ.update(VELA_SQS_QUEUE_URL=fifo, VELA_SQS_GROUP_ID="ledger")
        for _ in range(2):
            live.vela(home, "unique", database)
        live.vela(home, "send", database, "second")
        live.command(home, "queue:work")
        live.require(journal()[4:] == ["first:1", "second:1"] and counts() == [0, 0, 0],
                     "FIFO order or deduplication failed")


def run():
    jar = live.tool("VELA_TEST_ELASTICMQ", executable=False)
    caddy = live.tool("VELA_TEST_CADDY")
    java = Path(os.environ["JAVA_HOME"]) / "bin/java" if os.getenv("JAVA_HOME") else shutil.which("java")
    live.require(java and Path(java).is_file(), "Set JAVA_HOME to a Java 21 runtime")
    with live.workspace("sqs", "services") as (home, _), broker(home, java, jar, caddy) as base:
        database = home / "app.sqlite3"
        live.services.prepare(database)
        exercise(home, database, base)
    live.report("sqs", "ElasticMQ", ["TLS", "native push", "batch", "worker", "visibility", "dead letter",
                                     "FIFO deduplication"])


if __name__ == "__main__":
    live.main("sqs", "ElasticMQ", run)
