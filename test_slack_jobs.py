"""Signed action handoff to an isolated local worker and a private TLS fixture."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from service import queue
from test_auth import AuthHarness, SODIUM
from test_services import fixture
from test_services_production import certificates
from test_slack_actions import ACTION, FORM, PAYLOAD, PROJECTED, SECRET, form, signature
from test_slack_responses import Gateway, PATH, URL


APP = r"""import json
import services
import slack
import slackJobs
import testing
import web

fn receive(request: web.Request) -> web.Response {
    found = slack.interaction()
    if !found.ok { return web.error(403, "Invalid action") }
    a = found.value
    if a.app != "A10" || a.team != "T10" || a.channel != "C12" || a.user != "U11" ||
        a.action != "review" || a.kind != "button" { return web.error(403, "Denied") }
    if a.value == "changed" { a.value = "forged" }
    if a.value == "fake" {
        enabled = testing.fake("queue")
        if !enabled.ok { return web.error(500, "Cannot fake queue") }
    }
    queued = slackJobs.queue(request.database, a, "reviewInvoice")
    if !queued.ok { return web.error(422, queued.error) }
    if a.value == "both" {
        immediate = slack.reply(a, slack.message("Already queued"))
        if immediate.ok { return web.error(500, "Unexpected direct response") }
    }
    return web.html(200, "")
}

fn run(database: string, data: string) -> Result {
    if json.getString(data, "user")? != "U11" { return failure("Denied") }
    operation = json.getString(data, "value")?
    m = slack.message("Reviewed")
    if operation == "update" { return slackJobs.update(database, slack.section(m, "Paid")) }
    if operation == "delete" { return slackJobs.delete(database) }
    if operation == "twice" { slackJobs.reply(database, m)? }
    if operation == "prevent" { testing.preventStrayRequests()? }
    return slackJobs.reply(database, m)
}

fn main() {
    if arg(1) == "--job-stdin" {
        run(arg(4), services.jobInput()?)?
        return
    }
    if arg(1) == "--job" {
        run(arg(4), arg(3))?
        return
    }
    web.send(receive(web.request()))
}
"""


@unittest.skipUnless(SODIUM, "Slack job responses require libsodium")
class SlackJobs(AuthHarness):
    source = APP

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tls = certificates(cls.app)

    def setUp(self):
        server = fixture(Gateway)
        self.gateway = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.gateway.context = self.tls
        self.gateway.status, self.gateway.reply = 200, b"ok"
        super().setUp()

    def environment(self):
        return {**super().environment(), "VELA_SLACK_SIGNING_SECRET": SECRET, "VELA_SLACK_RESPONSES": "1",
                "VELA_SLACK_JOB_RESPONSES": "1", "VELA_SLACK_BOT_TOKEN": "synthetic-bot",
                "VELA_SLACK_RESPONSE_TEST_PORT": str(self.gateway.server_address[1]),
                "VELA_SLACK_RESPONSE_TEST_CA": str(self.app / "ca.pem")}

    def private(self, text):
        for value in (SECRET, "private-response-token", "hooks.slack.com", "synthetic-bot",
                      "provider-detail", "private-token", self.environment()["VELA_APP_KEY"]):
            self.assertNotIn(value, text)

    def send(self, value="reply", status=200, *, index=1, url=URL, signed=True, user="U11"):
        stamp = str(int(time.time()))
        action = dict(ACTION, value=value, action_ts=f"1751234567.{index:06d}")
        body = form(dict(PAYLOAD, actions=[action], response_url=url, user={"id": user}))
        headers = {"Content-Type": FORM, "X-Slack-Request-Timestamp": stamp,
                   "X-Slack-Signature": signature(body if signed else b"other", stamp)}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=15)) as client:
            client.request("POST", "/api/slack/interactions", body, headers)
            reply = client.getresponse()
            raw = reply.read().decode()
            self.private(raw)
            self.assertEqual(reply.status, status, raw[:200])
            if status == 200:
                self.assertEqual(raw, "")

    def work(self, failed=False, **settings):
        env = {**self.environment(), **settings}
        with patch.dict(os.environ, env, clear=True), redirect_stdout(io.StringIO()) as log:
            result = queue.local_attempt(self.db, self.app, self.database, self.program, False)
        self.private(log.getvalue())
        self.assertEqual(result, (True, failed))

    def reserved(self):
        job = queue.reserve(self.db)
        with patch.dict(os.environ, self.environment(), clear=True):
            lease = queue._slack_lease(self.db, job)
        self.assertIsNotNone(lease)
        return job, lease

    def invoke(self, job, lease, *, name=None, **settings):
        env = {**self.environment(), "VELA_JOB_ID": f"job:{job.number}", "VELA_JOB_ATTEMPT": str(job.attempt),
               "VELA_SLACK_JOB_LEASE": lease, **settings}
        result = subprocess.run([self.program, "--job-stdin", name or job.name, "", self.database],
                                cwd=self.app, env=env, input=job.payload, text=True, capture_output=True, timeout=30)
        self.private(result.stdout + result.stderr)
        self.assertNotIn(lease, result.stdout + result.stderr)
        return result.returncode

    def test_signed_handoff_duplicate_rotation_and_private_delivery(self):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.send, ["both"] * 4))
        self.assertFalse(self.gateway.commands)
        (name, data, sealed, expiry), = self.db.execute("""SELECT name,payload,sealed,expires_at
            FROM _vx_jobs JOIN _vx_slack_replies ON job_id=id""")
        self.assertEqual(name, "reviewInvoice")
        self.assertEqual(json.loads(data), dict(PROJECTED, value="both", timestamp="1751234567.000001"))
        self.assertTrue(sealed.startswith("v1."))
        self.assertTrue(time.time() < expiry <= time.time() + 1800)
        self.private("\n".join(self.db.iterdump()))
        self.work(VELA_APP_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                  VELA_APP_PREVIOUS_KEYS=self.environment()["VELA_APP_KEY"])
        self.send("both")
        self.assertFalse(self.db.execute("SELECT id FROM _vx_jobs").fetchall())
        self.assertFalse(self.db.execute("SELECT job_id FROM _vx_slack_replies").fetchall())
        (request, headers, body), = self.gateway.commands
        self.assertEqual(request, f"POST {PATH} HTTP/1.1")
        self.assertFalse(set(headers) & {"authorization", "cookie", "x-slack-signature", "traceparent"})
        self.assertEqual(body, {"text": "Reviewed", "response_type": "ephemeral", "replace_original": False,
                                "mrkdwn": False, "unfurl_links": False, "unfurl_media": False})

    def test_replace_delete_and_one_attempt_per_job(self):
        for index, value in enumerate(("update", "delete", "twice")):
            self.send(value, index=index)
            self.work(failed=value == "twice")
        update, delete, reply = [item[2] for item in self.gateway.commands]
        self.assertTrue(update["replace_original"])
        self.assertEqual(update["blocks"][0]["text"]["text"], "Paid")
        self.assertEqual(delete, {"delete_original": True})
        self.assertEqual(reply["response_type"], "ephemeral")

    def test_disabled_or_unverified_jobs_do_not_queue(self):
        self.send(status=403, signed=False)
        self.send(status=403, user="U22")
        self.send("changed", 422)
        self.send("fake", 422)
        self.send(status=422, url=URL + "#fragment")
        self.send(status=422, url=URL.replace("A10", "A20"))
        for change in ({"VELA_QUEUE_DRIVER": "redis"}, {"VELA_SLACK_RESPONSES": "0"},
                       {"VELA_SLACK_JOB_RESPONSES": "0"}, {"VELA_APP_KEY": "invalid"},
                       {"VELA_SLACK_RESPONSE_TEST_CA": ""}):
            with self.subTest(change=change):
                self.start_worker({**self.environment(), **change})
                self.send(status=422)
        self.assertFalse(self.db.execute("SELECT id FROM _vx_jobs").fetchall())
        self.assertFalse(self.gateway.commands)

    def test_queue_and_claim_rollback_before_network(self):
        self.send()
        self.db.execute("CREATE TRIGGER reject BEFORE INSERT ON _vx_slack_replies BEGIN SELECT RAISE(IGNORE); END")
        self.send(status=422, index=2)
        for table in ("_vx_jobs", "_vx_slack_actions", "_vx_slack_replies"):
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM " + table).fetchone(), (1,))
        self.db.execute("DROP TRIGGER reject")
        self.send(index=2)
        job, lease = self.reserved()
        self.db.execute("CREATE TRIGGER reject BEFORE DELETE ON _vx_slack_replies BEGIN SELECT RAISE(ABORT,'no'); END")
        self.assertNotEqual(self.invoke(job, lease), 0)
        self.assertFalse(self.gateway.commands)
        self.db.execute("DROP TRIGGER reject")
        self.assertEqual(self.invoke(job, lease), 0)
        self.assertEqual(len(self.gateway.commands), 1)

    def test_current_child_only_racing_reservation_and_cancellation(self):
        self.send()
        first, old = self.reserved()
        with patch.dict(os.environ, self.environment(), clear=True):
            self.assertIsNone(queue._slack_lease(self.db, first))
        self.assertNotEqual(self.invoke(first, old, name="differentJob"), 0)
        self.assertNotEqual(self.invoke(first, old, VELA_JOB_ATTEMPT="2"), 0)
        self.assertNotEqual(self.invoke(first, old, VELA_SLACK_JOB_RESPONSES="0"), 0)
        wrong = f"{first.generation}:{os.getpid()}:" + "0" * 64
        self.assertNotEqual(self.invoke(first, old, VELA_SLACK_JOB_LEASE=wrong), 0)
        with self.db:
            self.db.execute("UPDATE _vx_jobs SET available_at=0")
        second, current = self.reserved()
        self.assertNotEqual(self.invoke(first, old), 0)
        self.assertFalse(self.gateway.commands)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.invoke(second, current), range(2)))
        self.assertEqual(results.count(0), 1)
        self.send(index=2)
        job, lease = self.reserved()
        with self.db:
            self.db.execute("DELETE FROM _vx_jobs WHERE id=?", (job.number,))
        self.assertNotEqual(self.invoke(job, lease), 0)
        self.assertFalse(self.db.execute("SELECT job_id FROM _vx_slack_replies").fetchall())
        self.assertEqual(len(self.gateway.commands), 1)

    def test_worker_binding_and_retry_before_claim(self):
        self.send()
        with patch("os.getpid", return_value=os.getpid() + 1):
            job, old = self.reserved()
        self.assertNotEqual(self.invoke(job, old), 0)
        with redirect_stdout(io.StringIO()):
            queue.finish(self.db, job, "worker unavailable")
        self.assertEqual(self.db.execute("SELECT lease FROM _vx_slack_replies").fetchone(), (None,))
        self.assertFalse(self.gateway.commands)
        with self.db:
            self.db.execute("UPDATE _vx_jobs SET available_at=0")
        self.work()
        self.assertEqual(len(self.gateway.commands), 1)

    def test_lease_failure_is_local_to_the_reserved_job(self):
        self.send()
        for attempt, refusal in enumerate(("ABORT,'provider-detail'", "IGNORE"), start=1):
            self.db.execute(f"""CREATE TRIGGER reject_lease BEFORE UPDATE OF lease ON _vx_slack_replies
                WHEN NEW.lease IS NOT NULL BEGIN SELECT RAISE({refusal}); END""")
            with self.db:
                self.db.execute("UPDATE _vx_jobs SET available_at=0")
            with patch.object(queue, "execute") as execute:
                self.work(failed=True)
                execute.assert_not_called()
            error, attempts, lease = self.db.execute("""SELECT error,attempts,lease FROM _vx_jobs
                JOIN _vx_slack_replies ON job_id=id""").fetchone()
            self.assertEqual((error, attempts, lease), ("Slack response lease unavailable", attempt, None))
            self.db.execute("DROP TRIGGER reject_lease")
        self.assertFalse(self.gateway.commands)
        with self.db:
            self.db.execute("INSERT INTO _vx_jobs(name,payload,available_at) VALUES('other','{}',0)")
        with patch.object(queue, "execute", return_value=("", None)) as execute:
            self.work()
            self.assertEqual(execute.call_args.args[3], "other")
            self.assertIsNone(execute.call_args.kwargs["reply_lease"])
        with self.db:
            self.db.execute("UPDATE _vx_jobs SET available_at=0")
        self.work()
        self.assertEqual(len(self.gateway.commands), 1)

    def test_unconfirmed_delivery_is_never_replayed(self):
        self.gateway.status, self.gateway.reply = 307, b"provider-detail"
        self.send()
        self.work(failed=True)
        self.assertFalse(self.db.execute("SELECT job_id FROM _vx_slack_replies").fetchall())
        self.gateway.status, self.gateway.reply = 200, b"ok"
        with self.db:
            self.db.execute("UPDATE _vx_jobs SET available_at=0")
        self.work(failed=True)
        self.send()
        self.assertEqual(len(self.gateway.commands), 1)

    def test_tampering_expiry_and_fake_transport_fail_closed(self):
        for index, change in enumerate((
                "UPDATE _vx_slack_replies SET expires_at=0",
                "UPDATE _vx_slack_replies SET expires_at=expires_at+60",
                "UPDATE _vx_slack_replies SET sealed='v1.bad'",
                "UPDATE _vx_jobs SET payload=replace(payload,'reply','delete')",
                "UPDATE _vx_jobs SET name='differentJob'")):
            with self.subTest(change=change):
                self.send(index=index)
                with self.db:
                    self.db.execute(change)
                self.work(failed=True)
                with self.db:
                    self.db.execute("DELETE FROM _vx_jobs")
        self.send("prevent", index=10)
        self.work(failed=True)
        self.assertFalse(self.gateway.commands)


if __name__ == "__main__":
    unittest.main()
