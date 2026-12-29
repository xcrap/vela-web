"""Bound Slack controls, signed dispatch and receipt replay on local fixtures."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from build import HERE, SCRATCH, compile_app
from service import redis, slack
from test_auth import AuthHarness
from test_services_production import certificates, secure_redis
import test_slack_actions as actions

PROGRAM = r"""import slack
import slackControls

fn main() {
    scope = slackControls.Scope("A10", "T10", "C12")
    if arg(1) == "job" {
        pick = slackControls.fromJob(scope, arg(2))?
        print(pick.name + "|" + pick.user + "|" + pick.record + "|" + pick.value)
        return
    }
    if arg(1) == "register" {
        routes = stringVector()
        slackControls.on(mut routes, "assign", "users_select", "assignIncident")?
        slackControls.on(mut routes, arg(2), arg(3), arg(4))?
        return
    }
    labels = stringVector()
    values = stringVector()
    push(mut labels, "Urgent")
    push(mut values, "high")
    id = arg(2)
    if arg(1) == "link" {
        click = slack.linkButton("open", "Open", "https://example.test/incident")
        print(slack.envelope(slack.accessory(slack.message("Review"), "Incident", slackControls.bind(click, id)))?)
        return
    }
    row = slack.row()
    row = slack.append(row, slackControls.bind(slack.primary(slack.actionButton("ack", "Claim", "claim")), id))
    row = slack.append(row, slackControls.bind(slack.usersMenu("assign", "Assign to"), id))
    row = slack.append(row, slackControls.bind(slack.conversationsMenu("share", "Forward to"), id))
    row = slack.append(row, slackControls.bind(slack.selectMenu("priority", "Priority", labels, values), id))
    row = slack.append(row, slackControls.bind(slack.overflowMenu("manage.incident", labels, values), id))
    print(slack.envelope(slack.actions(slack.message("Review incident"), row))?)
}
"""


class ControlBindings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name)
        cls.client = cls.app / "client"
        for name in ("slack", "slackControls", "services"):
            shutil.copyfile(HERE / f"starter/{name}.vel", cls.app / f"{name}.vel")
        (cls.app / "main.vel").write_text(PROGRAM)
        compile_app(cls.app, cls.client)

    def invoke(self, *args, error=False):
        result = subprocess.run([self.client, *args], cwd=self.app, text=True, capture_output=True,
                                timeout=15, env={"VELA_ENV": "testing", "HOME": str(self.app)})
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        return result.stdout.strip()

    def test_action_and_subject_are_separate_from_selection(self):
        envelope = self.invoke("controls", "incident_7")
        body = slack.payload({"channel": "slack.v1", "body": envelope})
        row = body["blocks"][0]["elements"]
        self.assertEqual([item["action_id"] for item in row],
                         ["v1.incident_7." + name for name in ("ack", "assign", "share", "priority", "manage.incident")])
        self.assertEqual(row[0]["style"], "primary")
        self.assertEqual(row[0]["value"], "claim")
        self.assertEqual(row[3]["options"][0]["value"], "high")
        self.assertEqual(row[1]["type"], "users_select")
        self.assertNotIn("value", row[1])
        self.invoke("controls", "x" * 128)
        for record in ("", "a.b", "bad|name", "x" * 129):
            self.invoke("controls", record, error=True)
        self.invoke("link", "7", error=True)

    def test_binding_and_job_validation(self):
        self.invoke("register", "assign2", "users_select", "assignAgain")
        for bad in (("assign", "button", "other"), ("name", "link", "other"),
                    ("bad / name", "users_select", "other"), ("good", "button", "bad / job")):
            self.invoke("register", *bad, error=True)
        item = {**actions.PROJECTED, "kind": "users_select", "action": "v1.7.assign", "value": "W20"}
        self.assertEqual(self.invoke("job", json.dumps(item)), "assign|U11|7|W20")
        for change in ({"action": "assign"}, {"action": "v1..assign"}, {"action": "v1.7."},
                       {"action": "v1.7"}, {"action": "v1." + "x" * 129 + ".assign"},
                       {"team": "T99"}, {"user": "T11"}, {"kind": "link"}, {"value": "C00"},
                       {"kind": "conversations_select"}, {"timestamp": "now"}):
            self.invoke("job", json.dumps({**item, **change}), error=True)


APP = r"""import services
import slack
import slackControls
import web

fn scope() -> slackControls.Scope {
    return slackControls.Scope("A10", "T10", "C12")
}

fn receive(db: string) -> Result {
    routes = stringVector()
    slackControls.on(mut routes, "assign", "users_select", "assignIncident")?
    slackControls.on(mut routes, "priority", "static_select", "setPriority")?
    slackControls.on(mut routes, "share", "conversations_select", "forwardIncident")?
    slackControls.on(mut routes, "ack", "button", "acknowledge")?
    slackControls.on(mut routes, "manage.incident", "overflow", "manageIncident")?
    for i in 0..26 {
        slackControls.on(mut routes, "batch" + text(i), "button", "acknowledge")?
    }
    return slackControls.dispatch(db, scope(), routes, fn[](s) {
        return s.user == "U11" && s.record == "7" && s.value != "denied"
    })
}

fn main() {
    if arg(1) == "--job" {
        pick = slackControls.fromJob(scope(), arg(3))?
        if pick.user != "U11" || pick.record != "7" { fail("Unexpected permission") }
        services.notifyOnce(arg(4), "operator", pick.name + " " + pick.record + " " + pick.value, services.jobId())?
        return
    }
    r = web.request()
    result = receive(r.database)
    if result.ok { web.send(web.html(200, "")) }
    else if result.error == "Slack control queue unavailable" { web.send(web.error(503, "Unavailable")) }
    else { web.send(web.error(403, "Rejected")) }
}
"""


def item(name, kind, **choice):
    return {"type": kind, "action_id": "v1.7." + name, "action_ts": "1751234567.000042", **choice}


ASSIGN = item("assign", "users_select", selected_user="U22")
PRIORITY = item("priority", "static_select", selected_option={"value": "high"})


def form(*items, **fields):
    return actions.form(dict(actions.PAYLOAD, actions=list(items), **fields))


class ControlDispatch(AuthHarness):
    source = APP
    send = actions.SlackActions.send
    jobs = actions.SlackActions.jobs
    work = actions.SlackActions.work
    redis_env = actions.SlackActions.redis_env

    def environment(self):
        return {**super().environment(), "VELA_SLACK_SIGNING_SECRET": actions.SECRET}

    def test_signed_multi_action_routing_and_replay(self):
        body = form(ASSIGN, PRIORITY, item("share", "conversations_select", selected_conversation="C21"),
                    item("ack", "button", value="claim"),
                    item("manage.incident", "overflow", selected_option={"value": "close"}))
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(self.send, [body] * 3))
        jobs = self.jobs()
        self.assertEqual([name for name, _ in jobs],
                         ["assignIncident", "setPriority", "forwardIncident", "acknowledge", "manageIncident"])
        self.assertEqual([data["value"] for _, data in jobs], ["U22", "high", "C21", "claim", "close"])
        for _, data in jobs:
            self.assertEqual(data.keys(), actions.PROJECTED.keys())
            self.work()
        self.send(body)
        self.assertEqual(self.jobs(), [])
        seen = self.db.execute("SELECT message FROM _vx_notifications ORDER BY id").fetchall()
        self.assertEqual(seen[0], ("assign 7 U22",))
        self.assertEqual(seen[-1], ("manage.incident 7 close",))

    def test_denial_or_invalid_sibling_prevents_all_dispatch(self):
        self.send(form(ASSIGN), 403, signed=form(PRIORITY))
        for change in ({"team": {"id": "T20"}}, {"channel": {"id": "C21"}},
                       {"api_app_id": "A99"}, {"user": {"id": "U13"}}, {"type": "view_submission"}):
            self.send(form(ASSIGN, **change), 403)
        for sibling in (ASSIGN, {}, json.dumps(PRIORITY), item("share", "conversations_select", selected_conversation="U22"),
                        item("ack", "button", value="denied"), item("other", "button", value="claim"),
                        item("priority", "button", value="high"), item("open", "button", url="https://example.test"),
                        dict(PRIORITY, action_id="v1.8.priority"), dict(PRIORITY, action_id="priority")):
            self.send(form(ASSIGN, sibling), 403)
        self.send(form(), 403)
        self.assertEqual(self.jobs(), [])
        self.send(form(ASSIGN))
        self.assertEqual(self.jobs()[0][0], "assignIncident")

    def test_limit_is_checked_before_the_first_job(self):
        controls = [item(f"batch{i}", "button", value="claim") for i in range(26)]
        self.send(form(*controls), 403)
        self.assertEqual(self.jobs(), [])
        self.send(form(*controls[:25]))
        self.assertEqual(len(self.jobs()), 25)

    def test_queue_retry_keeps_first_receipt(self):
        body = form(ASSIGN, PRIORITY)
        self.db.execute("CREATE TRIGGER reject BEFORE INSERT ON _vx_jobs WHEN NEW.name='setPriority' "
                        "BEGIN SELECT RAISE(ABORT,'no'); END")
        self.send(body, 503)
        self.assertEqual([name for name, _ in self.jobs()], ["assignIncident"])
        self.db.execute("DROP TRIGGER reject")
        self.send(body)
        self.assertEqual([name for name, _ in self.jobs()], ["assignIncident", "setPriority"])

    @unittest.skipUnless(os.getenv("VELA_TEST_REDIS_SERVER"), "set VELA_TEST_REDIS_SERVER for Redis 7+ TLS")
    def test_redis_shared_receipts(self):
        with tempfile.TemporaryDirectory(dir=self.app) as path:
            home = Path(path)
            certificates(home)
            with secure_redis(home) as port, patch.dict(os.environ, self.redis_env(home, port), clear=True):
                redis.install()
                body = form(ASSIGN, PRIORITY)
                for _ in range(2):
                    self.start_worker(dict(os.environ))
                    self.send(body)
                for expected in ("assignIncident", "setPriority"):
                    job = json.loads(redis.call("queue:reserve"))
                    self.assertEqual(job["name"], expected)
                    self.assertEqual(json.loads(job["payload"]).keys(), actions.PROJECTED.keys())
                self.assertEqual(redis.call("queue:reserve"), "")
        self.assertEqual(self.jobs(), [])
