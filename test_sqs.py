"""Loopback SQS protocol and a synthetic clock. No cloud account is used."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from threading import Lock, Thread
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
import services
from service import queue, sqs
from test_services_production import certificates


SOURCE = r"""
import services

fn main() {
    op = arg(1)
    if op == "--job-stdin" {
        data = services.jobInput()?
        if arg(2) != "receipt" { fail("private handler detail") }
        textValue = data + ":" + text(services.jobAttempt()) + ":" + services.jobId()
        services.notifyOnce(arg(4), "journal", textValue, services.jobId())?
        return
    }
    if op == "send" { print(services.enqueue(arg(2), "receipt", arg(3))?) }
    if op == "later" { print(services.delayed(arg(2), "receipt", arg(3), 15)?) }
    if op == "once" { print(services.unique(arg(2), "receipt", arg(3), "invoice-73")?) }
    if op == "long" { print(services.delayed(arg(2), "receipt", arg(3), 901)?) }
}
"""

# Opt in to the installed SDK against this same loopback server. A source
# checkout requires only the standard library for the worker contract tests.
SDK = os.getenv("VELA_TEST_SQS_SDK") == "1"
CONFIG = {"VELA_ENV": "testing", "VELA_QUEUE_DRIVER": "sqs", "VELA_SQS_REGION": "us-east-1",
          "VELA_SQS_ACCESS_KEY": "test-key", "VELA_SQS_SECRET_KEY": "test-secret",
          "VELA_SQS_SESSION_TOKEN": "fixture/sqs+token=", "VELA_S3_SECRET_KEY": "not-the-sqs-key",
          "AWS_EC2_METADATA_DISABLED": "true", "AWS_ACCESS_KEY_ID": "ignored", "AWS_SECRET_ACCESS_KEY": "ignored",
          "AWS_ENDPOINT_URL_SQS": "https://127.0.0.1:1"}


class Queue:
    def __init__(self):
        self.items, self.dead, self.actions = [], [], []
        self.now, self.serial, self.maximum = 0, 0, 2
        self.lock = Lock()
        self.failure = None
        self.reject, self.sources, self.moves = set(), [], []

    def close(self):
        pass

    def __getattr__(self, method):
        if method not in ("get_queue_attributes", "send_message", "receive_message",
                          "change_message_visibility", "delete_message", "send_message_batch",
                          "list_dead_letter_source_queues", "start_message_move_task",
                          "list_message_move_tasks", "cancel_message_move_task"):
            raise AttributeError(method)

        def call(**fields):
            operation = "".join(w.title() for w in method.split("_"))
            reply = self.handle(operation, fields)
            return dict(reply, ResponseMetadata={"HTTPStatusCode": 200})
        return call

    def handle(self, op, fields):
        with self.lock:
            self.actions.append((op, fields))
            if self.failure == op:
                raise RuntimeError("private receipt or credential")
            if op in ("SendMessage", "SendMessageBatch"):
                accepted, rejected = [], []
                for entry in fields.get("Entries", [fields]):
                    if entry.get("Id") in self.reject:
                        rejected.append({"Id": entry["Id"], "SenderFault": True,
                                         "Code": "Invalid", "Message": "private rejection"})
                        continue
                    self.serial += 1
                    item = dict(MessageId=f"example-{self.serial}", Body=entry["MessageBody"],
                                Attempts=0, Due=self.now + entry.get("DelaySeconds", 0))
                    self.items.append(item)
                    if op == "SendMessage":
                        return {"MessageId": item["MessageId"]}
                    accepted.append({"Id": entry["Id"], "MessageId": item["MessageId"]})
                return {"Successful": accepted, "Failed": rejected}
            if op == "ListDeadLetterSourceQueues":
                return {"queueUrls": self.sources}
            if op == "StartMessageMoveTask":
                self.moves.append(dict(fields, Status="RUNNING", TaskHandle="private-handle",
                                       StartedTimestamp=1720000000000, ApproximateNumberOfMessagesMoved=4))
                return {"TaskHandle": "private-handle"}
            if op == "ListMessageMoveTasks":
                return {"Results": self.moves}
            if op == "CancelMessageMoveTask":
                if fields["TaskHandle"] != self.moves[-1]["TaskHandle"]:
                    raise RuntimeError("Unknown task")
                self.moves[-1]["Status"] = "CANCELLING"
                return {"ApproximateNumberOfMessagesMoved": 4}
            if op == "GetQueueAttributes":
                counts = {"ApproximateNumberOfMessages": str(sum(i["Due"] <= self.now for i in self.items)),
                          "ApproximateNumberOfMessagesNotVisible": "0",
                          "ApproximateNumberOfMessagesDelayed": str(sum(i["Due"] > self.now for i in self.items))}
                if self.maximum:
                    counts["RedrivePolicy"] = json.dumps({
                        "maxReceiveCount": self.maximum,
                        "deadLetterTargetArn": "arn:aws:sqs:us-east-1:123456789012:dlq"})
                return {"Attributes": counts}
            if op == "ReceiveMessage":
                for item in self.items.copy():
                    if item["Due"] > self.now:
                        continue
                    if item["Attempts"] >= self.maximum:
                        self.dead.append(item)
                        self.items.remove(item)
                        continue
                    item["Attempts"] += 1
                    item["Due"] = self.now + fields["VisibilityTimeout"]
                    receipt = item["MessageId"] + "-private-" + str(item["Attempts"])
                    item["Receipt"] = receipt
                    return {"Messages": [{"MessageId": item["MessageId"], "ReceiptHandle": receipt,
                                           "Body": item["Body"],
                                           "Attributes": {"ApproximateReceiveCount": str(item["Attempts"])}}]}
                return {}
            item = next(i for i in self.items if i.get("Receipt") == fields["ReceiptHandle"] and i["Due"] > self.now)
            if op == "DeleteMessage":
                self.items.remove(item)
            elif op == "ChangeMessageVisibility":
                item["Due"] = self.now + fields["VisibilityTimeout"]
            else:
                raise ValueError("unexpected command")
            return {}


def verify(headers, body):
    """Independently verify both the native producer and SDK request signatures."""
    match = re.fullmatch(r"AWS4-HMAC-SHA256 Credential=test-key/([^,]+), SignedHeaders=([^,]+), Signature=([a-f0-9]{64})",
                         headers["authorization"])
    date = headers["x-amz-date"]
    scope = f"{date[:8]}/us-east-1/sqs/aws4_request"
    if (not match or match[1] != scope or headers["x-amz-security-token"] != CONFIG["VELA_SQS_SESSION_TOKEN"]
            or headers["content-type"] != "application/x-amz-json-1.0"):
        return False
    names = match[2].split(";")
    if not {"x-amz-security-token", "x-amz-target", "host", "content-type", "x-amz-date"} <= set(names):
        return False
    signed = "".join(f"{key}:{headers[key].strip()}\n" for key in names)
    canonical = "\n".join(["POST", "/", "", signed, match[2], sha256(body).hexdigest()])
    message = "\n".join(["AWS4-HMAC-SHA256", date, scope, sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + CONFIG["VELA_SQS_SECRET_KEY"]).encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    return hmac.compare_digest(match[3], hmac.digest(key, message.encode(), "sha256").hex())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        target = self.headers["X-Amz-Target"]
        if self.path != "/" or not verify(self.headers, body) or not target.startswith("AmazonSQS."):
            self.send_error(403)
            return
        try:
            result = self.server.backend.handle(target.split(".")[1], json.loads(body))
            self.send_response(200)
        except RuntimeError:
            result = {"message": "private receipt or credential", "__type": "TestError"}
            self.send_response(500)
        encoded = json.dumps(result).encode()
        self.send_header("Content-Type", "application/x-amz-json-1.0")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class SQS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="sqs-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        cls.program = cls.home / "compiled"
        shutil.copyfile(HERE / "starter/services.vel", cls.home / "services.vel")
        (cls.home / "main.vel").write_text(SOURCE)
        compile_app(cls.home, cls.program)
        cls.parser = argparse.ArgumentParser()
        services.add_commands(cls.parser.add_subparsers(dest="command"))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.socket = certificates(cls.home).wrap_socket(cls.server.socket, server_side=True)
        thread = Thread(target=cls.server.serve_forever, args=(0.03,))
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.db = self.home / (self._testMethodName + ".sqlite3")
        services.prepare(self.db)
        self.backend = self.server.backend = Queue()
        self.url = f"https://127.0.0.1:{self.server.server_port}/123456789012/jobs"
        env = patch.dict(os.environ, dict(CONFIG, VELA_SQS_QUEUE_URL=self.url,
                                         VELA_SQS_CA=str(self.home / "ca.pem"), HOME=str(self.home)), clear=True)
        env.start()
        self.addCleanup(env.stop)
        if not SDK:
            stub = patch.object(sqs, "client", return_value=self.backend)
            stub.start()
            self.addCleanup(stub.stop)

    def native(self, operation, payload, error=False):
        result = subprocess.run([self.program, operation, self.db, payload], cwd=self.home, text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode == 0, not error, result.stderr[:130])
        self.assertNotIn(CONFIG["VELA_SQS_SECRET_KEY"], result.stderr)
        return result.stdout.strip()

    def cli(self, operation, *args):
        values = self.parser.parse_args([operation, str(self.home), *args])
        with redirect_stdout(io.StringIO()) as output:
            services.run(values, self.home, self.db, self.program)
        return output.getvalue()

    def journal(self):
        db = sqlite3.connect(self.db)
        try:
            return [r[0] for r in db.execute("SELECT message FROM _vx_notifications ORDER BY id")]
        finally:
            db.close()

    def test_signed_native_send_and_parallel_workers(self):
        self.assertEqual(self.native("send", "Café 🌋"), "example-1")
        self.native("later", "Dusk")
        self.cli("queue:push", "receipt", "Dawn", "--timeout", "60")
        self.assertEqual([r["count"] for r in json.loads(self.cli("queue:stats"))], [2, 0, 1])
        self.cli("queue:work", "--concurrency", "2")
        self.assertEqual(sorted(msg.split(":")[0] for msg in self.journal()), ["Café 🌋", "Dawn"])
        self.assertEqual(len(self.backend.items), 1)
        self.backend.now += 16
        self.cli("queue:work")
        self.assertTrue(self.journal()[-1].startswith("Dusk:1:sqs:"))
        self.assertEqual(self.backend.items, [])
        self.assertEqual(sum(name == "DeleteMessage" for name, _ in self.backend.actions), 3)
        self.assertIn(90, [f["VisibilityTimeout"] for op, f in self.backend.actions if op == "ChangeMessageVisibility"])

    def test_expired_delivery_and_redrive(self):
        self.native("send", "one")
        self.backend.failure = "DeleteMessage"
        with patch.object(queue, "step_output", wraps=queue.step_output) as worker:
            with self.assertRaisesRegex(ValueError, "delete_message unconfirmed"):
                self.cli("queue:work")
            command, _, env, payload = worker.call_args.args[:4]
            self.assertFalse(any(k.startswith(("VELA_SQS_", "AWS_")) for k in env))
            self.assertEqual((command[1], command[3], payload), ("--job-stdin", "", b"one"))
        self.backend.failure = None
        self.backend.now += 61
        self.cli("queue:work")
        self.assertEqual(len(self.journal()), 1)
        self.cli("queue:push", "broken", "private")
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "job attempt"):
                self.cli("queue:work")
            self.backend.now += 10
        self.cli("queue:work")
        self.assertEqual(len(self.backend.dead), 1)
        self.assertEqual(len(self.backend.items), 0)

    def test_batch_partial_acceptance_and_validation(self):
        jobs = [{"name": "receipt", "payload": "one"}, {"name": "receipt", "payload": "two", "delay": 12}]
        report = json.loads(self.cli("queue:push-many", json.dumps(jobs)))
        self.assertEqual(report, {"sent": {"0": "example-1", "1": "example-2"}, "failed": []})
        self.assertEqual([msg["Due"] for msg in self.backend.items], [0, 12])
        self.backend.reject = {"0"}
        parsed = self.parser.parse_args(["queue:push-many", str(self.home), json.dumps(jobs)])
        with redirect_stdout(io.StringIO()) as output, self.assertRaisesRegex(ValueError, "rejected"):
            services.run(parsed, self.home, self.db)
        self.assertEqual(json.loads(output.getvalue()), {"sent": {"1": "example-3"}, "failed": [0]})
        for invalid in [[], jobs * 6, [jobs[0], {"name":"invalid job"}], [{"name":"x", "delay":True}]]:
            with self.assertRaises(ValueError):
                self.cli("queue:push-many", json.dumps(invalid))
        self.assertEqual([op for op, _ in self.backend.actions], ["SendMessageBatch"] * 2)
        self.assertEqual(len(self.backend.items), 3)

    def test_batch_fifo_and_ambiguous_reply(self):
        with patch.dict(os.environ, VELA_SQS_QUEUE_URL=self.url + ".fifo", VELA_SQS_GROUP_ID="shop"):
            jobs = [{"name":"receipt", "unique":"same"}] * 2
            with self.assertRaisesRegex(ValueError, "repeated"):
                self.cli("queue:push-many", json.dumps(jobs))
            self.backend.failure = "SendMessageBatch"
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                self.cli("queue:push-many", json.dumps(jobs[:1]))
            self.assertEqual(len(self.backend.actions), 1)
            entry = self.backend.actions[0][1]["Entries"][0]
            self.assertEqual((entry["MessageGroupId"], entry["MessageDeduplicationId"]), ("shop", "same"))

    def test_dead_letter_move_controls(self):
        self.backend.sources = [self.url, self.url + "-other"]
        with self.assertRaisesRegex(ValueError, "dedicated"):
            self.cli("queue:redrive")
        self.backend.sources = [self.url]
        with self.assertRaisesRegex(ValueError, "rate"):
            self.cli("queue:redrive", "--rate", "501")
        self.assertEqual(self.backend.moves, [])
        self.assertIn("Started", self.cli("queue:redrive", "--rate", "9"))
        row = self.backend.moves[0]
        self.assertEqual(row["DestinationArn"], "arn:aws:sqs:us-east-1:123456789012:jobs")
        self.assertEqual(row["SourceArn"], "arn:aws:sqs:us-east-1:123456789012:dlq")
        status = self.cli("queue:redrive-status")
        self.assertNotIn("private-handle", status)
        self.assertEqual(json.loads(status)[0]["MaxNumberOfMessagesPerSecond"], 9)
        self.assertIn("cancellation", self.cli("queue:redrive-cancel"))
        self.assertEqual(json.loads(self.cli("queue:redrive-status"))[0]["Status"], "CANCELLING")
        with self.assertRaisesRegex(ValueError, "running move"):
            self.cli("queue:redrive-cancel")
        self.assertEqual(sum(op == "CancelMessageMoveTask" for op, _ in self.backend.actions), 1)

    def adjust(self, assignment):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE _vx_sqs_delays SET " + assignment)

    @patch.dict(os.environ, VELA_SQS_LONG_DELAYS="1")
    def test_long_delay(self):
        self.native("long", "private 🌋")
        self.cli("queue:push", "receipt", "other", "--delay", "3000")
        rows = json.loads(self.cli("queue:scheduled"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[0]), {"name", "due", "claimed", "id"})
        self.assertIsNone(rows[0]["claimed"])
        self.assertGreater(rows[1]["due"], rows[0]["due"])
        self.cli("queue:unschedule", str(rows[1]["id"]))
        self.cli("queue:work", "--limit", "1")
        self.assertFalse(self.backend.items)
        self.adjust("due=0")
        with patch.dict(os.environ, VELA_SQS_QUEUE_URL=self.url + "-elsewhere"):
            self.assertEqual(json.loads(self.cli("queue:scheduled")), [])
            self.cli("queue:work", "--limit", "1")
            self.assertFalse(self.backend.items)
        self.cli("queue:work", "--limit", "1")
        self.assertEqual(json.loads(self.cli("queue:scheduled")), [])
        self.assertEqual(json.loads(self.backend.items[0]["Body"]), sqs.job("receipt", "private 🌋", 30))
        self.assertNotIn("DelaySeconds", self.backend.actions[-1][1])

    @patch.dict(os.environ, VELA_SQS_LONG_DELAYS="1")
    def test_uncertain_long_delay(self):
        for action in ("--accepted", "--retry"):
            self.cli("queue:push", "receipt", "later", "--delay", "1000", "--timeout", "45")
            self.adjust("due=0")
            self.backend.failure = "SendMessage"
            with self.assertRaisesRegex(ValueError, "Reconcile"):
                self.cli("queue:work", "--limit", "1")
            row, = json.loads(self.cli("queue:scheduled"))
            self.assertTrue(row["claimed"])
            key = str(row["id"])
            with self.assertRaises(ValueError):
                self.cli("queue:unschedule", key)
            with self.assertRaises(ValueError):
                self.cli("queue:resolve", key, action)
            self.adjust("claimed=unixepoch()-301")
            self.cli("queue:work", "--limit", "1")
            self.assertEqual(json.loads(self.cli("queue:scheduled"))[0]["id"], row["id"])
            self.cli("queue:resolve", key, action)
            self.backend.failure = None
            self.cli("queue:work", "--limit", "1")
            self.assertEqual(json.loads(self.cli("queue:scheduled")), [])
        self.assertEqual(len(self.backend.items), 1)
        self.assertEqual(json.loads(self.backend.items[0]["Body"])["timeout"], 45)
        self.assertEqual(sum(name == "SendMessage" for name, _ in self.backend.actions), 3)

    @patch.dict(os.environ, VELA_SQS_LONG_DELAYS="1")
    def test_concurrent_long_delays(self):
        jobs = [{"name": "receipt", "payload": str(i), "delay": 1000} for i in range(5)]
        self.cli("queue:push-many", json.dumps(jobs))
        self.adjust("due=0")
        sent = []

        def release(_):
            return sqs.sqs_delays.release(self.db, self.url, lambda *job: sent.append(job))

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(release, range(10))), 5)
        self.assertEqual(sorted(sent), [("receipt", str(i), 30) for i in range(5)])
        self.assertEqual(json.loads(self.cli("queue:scheduled")), [])

    def test_long_delay_limits(self):
        with self.assertRaises(ValueError):
            self.cli("queue:push", "receipt", "long", "--delay", "901")
        with patch.dict(os.environ, VELA_SQS_LONG_DELAYS="1"):
            with self.assertRaises(ValueError):
                self.cli("queue:push", "receipt", "long", "--delay", "31536001")
            with self.assertRaises(ValueError):
                self.cli("queue:push-many", '[{"name":"later","delay":901},{"name":"now"}]')
            self.native("long", "x" * 16385, error=True)
            with patch.dict(os.environ, VELA_SQS_QUEUE_URL=self.url + ".fifo", VELA_SQS_GROUP_ID="shop"):
                self.native("long", "invalid for FIFO", error=True)
                with self.assertRaises(ValueError):
                    self.cli("queue:push", "receipt", "long", "--delay", "901")
            self.assertEqual(json.loads(self.cli("queue:scheduled")), [])
            self.assertFalse(self.backend.actions)

    def test_fifo_and_rejections(self):
        self.native("once", "order", error=True)
        self.native("long", "over limit", error=True)
        with patch.dict(os.environ, VELA_SQS_QUEUE_URL=self.url + ".fifo", VELA_SQS_GROUP_ID="shop"):
            self.native("once", "order")
            self.native("later", "bad", error=True)
            self.cli("queue:push", "receipt", "ticket", "--unique", "ticket-5")
            sent = [f for op, f in self.backend.actions if op == "SendMessage"]
            self.assertEqual([msg["MessageDeduplicationId"] for msg in sent], ["invoice-73", "ticket-5"])
            self.assertTrue(all(msg["MessageGroupId"] == "shop" and "DelaySeconds" not in msg for msg in sent))
        with self.assertRaisesRegex(ValueError, "redrive"):
            self.cli("queue:push", "receipt", "bad", "--tries", "9")
        with self.assertRaisesRegex(ValueError, "SQS supports"):
            self.cli("queue:failed")

    def test_isolation_and_visibility_failures(self):
        self.native("send", "one")
        self.backend.maximum = 0
        with self.assertRaisesRegex(ValueError, "dead-letter"):
            self.cli("queue:work")
        self.backend.maximum = 2
        self.backend.failure = "ChangeMessageVisibility"
        with self.assertRaisesRegex(ValueError, "visibility unconfirmed"):
            self.cli("queue:work")
        self.assertEqual(self.journal(), [])
        self.assertEqual(len(self.backend.items), 1)
        self.backend.failure = "SendMessage"
        self.native("send", "two", error=True)
        with self.assertRaisesRegex(ValueError, "send_message unconfirmed"):
            self.cli("queue:push", "receipt", "three")
        self.assertEqual(sum(name == "SendMessage" for name, _ in self.backend.actions), 3)

    def test_reject_untrusted_endpoint_and_malformed_job(self):
        with patch.dict(os.environ, VELA_ENV="production"):
            self.native("send", "private", error=True)
            with self.assertRaisesRegex(ValueError, "regional AWS"):
                self.cli("queue:stats")
        with patch.dict(os.environ, VELA_SQS_SECRET_KEY=""):
            self.native("send", "private", error=True)
            with self.assertRaisesRegex(ValueError, "SECRET_KEY"):
                self.cli("queue:stats")
        self.assertEqual(self.backend.actions, [])
        self.native("send", "never")
        self.backend.items[0]["Body"] = '{"v":1,"name":"receipt","payload":"never","timeout":false}'
        with self.assertRaisesRegex(ValueError, "job attempt"):
            self.cli("queue:work")
        self.assertEqual(self.journal(), [])
        self.assertEqual(len(self.backend.items), 1)
