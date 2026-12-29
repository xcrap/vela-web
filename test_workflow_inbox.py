"""Workflow inbox entries, suspension and signed resume links over the compiled worker."""

import argparse
from contextlib import redirect_stdout
import io
import os
import time
import unittest
from unittest.mock import patch

import services
from test_auth import AuthHarness

APP = r"""import json
import web
import workflow
import workflowInbox

fn reply(result: Result) -> web.Response {
    if !result.ok { return web.error(422, result.error) }
    return web.data(200, json.quote(result.value))
}

fn document(result: Result) -> web.Response {
    if !result.ok { return web.error(422, result.error) }
    return web.data(200, result.value)
}

fn field(body: string, name: string) -> string {
    found = json.getString(body, name)
    if found.ok { return found.value }
    return ""
}

fn yes(flag: bool) -> string {
    if flag { return "true" }
    return "false"
}

fn handle(r: web.Request) -> web.Response {
    if r.path == "/resume" { return workflowInbox.respond(r) }
    run = web.query("run")
    if r.path == "/inbox" { return document(workflow.inbox(r.database, run)) }
    if r.path == "/status" { return document(workflow.status(r.database, run)) }
    if r.path == "/entry" { return reply(workflow.entry(r.database, run, web.query("signal"))) }
    if r.path == "/suspension" {
        found = workflow.suspension(r.database, run)
        if !found.ok { return web.error(422, found.error) }
        s = found.value
        return web.data(200, "{\"signal\":" + json.quote(s.signal) + ",\"deadline\":" + text(s.deadline) +
            ",\"paused\":" + yes(s.paused) + ",\"delivered\":" + yes(s.delivered) + "}")
    }
    key = field(r.body, "key")
    signal = field(r.body, "signal")
    if r.path == "/start" {
        plan = json.raw(r.body, "plan")
        if !plan.ok { return web.error(400, plan.error) }
        return reply(workflow.start(r.database, key, plan.value))
    }
    if r.path == "/link" {
        seconds = 300
        if field(r.body, "expire") == "now" { seconds = 0 }
        return reply(workflowInbox.link(r.database, "/resume", key, signal, field(r.body, "payload"), seconds))
    }
    if r.path == "/withdraw" { return reply(workflow.withdraw(r.database, key, signal)) }
    if r.path == "/pause" { return reply(workflow.pause(r.database, key)) }
    if r.path == "/unpause" { return reply(workflow.unpause(r.database, key)) }
    return web.error(404, "Not found")
}

fn main() {
    web.send(handle(web.request()))
}
"""


class WorkflowInbox(AuthHarness):
    source = APP

    def setUp(self):
        env = patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith("VELA_")}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.parser = argparse.ArgumentParser()
        services.add_commands(self.parser.add_subparsers(dest="command"))

    def work(self):
        args = self.parser.parse_args(["queue:work", str(self.app)])
        with redirect_stdout(io.StringIO()):
            services.run(args, self.app, self.database, self.program)

    def get(self, path, status=200):
        return self.request(status, path)[1]

    def post(self, path, status=200, **data):
        return self.request(status, path, data=data)[1]

    def link(self, signal, payload, status=200, **extra):
        url = self.post("/link", status, key="order", signal=signal, payload=payload, **extra)
        if status != 200:
            return url["error"]
        origin = f"http://127.0.0.1:{self.port}"
        self.assertTrue(url.startswith(f"{origin}/resume?run=order&signal={signal}&payload="), url)
        return url[len(origin):]

    def suspension(self):
        s = self.get("/suspension?run=order")
        return s["signal"], s["paused"], s["delivered"], s["deadline"]

    def test_inbox_suspension_and_signed_links(self):
        self.post("/start", key="order", plan=[{"wait": "approved", "timeout": 600}, {"wait": "shipped"}])
        self.assertEqual(self.get("/suspension?run=order", 422)["error"], "workflow not suspended")
        self.work()
        signal, paused, delivered, deadline = self.suspension()
        self.assertEqual((signal, paused, delivered), ("approved", False, False))
        self.assertLessEqual(abs(deadline - int(time.time()) - 600), 5)

        self.assertIn("Unknown or completed wait", self.link("refunded", "x", 422))
        self.assertEqual(self.link("approved", "", 422, expire="now"), "invalid workflow link")
        self.assertEqual(self.post("/link", 422, key="", signal="approved")["error"], "invalid workflow link")
        approve = self.link("approved", "São Jorge & co")
        self.request(403, approve.replace("payload=", "payload=x"))
        self.request(403, approve + "&extra=1")
        self.request(403, "/resume?run=order&signal=approved&payload=forged")
        self.request(405, approve, data={})
        self.assertEqual(self.get("/inbox?run=order"), [])
        self.assertEqual(self.get(approve), {"run": "order", "signal": "approved"})
        self.assertEqual(self.get(approve, 409)["error"], "workflow signal already delivered")

        ship = self.link("shipped", "box 7")
        self.get(ship)
        self.assertEqual(self.get("/inbox?run=order"), [{"name": "approved", "payload": "São Jorge & co"},
                                                        {"name": "shipped", "payload": "box 7"}])
        self.assertEqual(self.suspension()[:3], ("approved", False, True))

        # The entry that woke the run stays. An early entry can be withdrawn once.
        self.assertIn("invalid workflow state", self.post("/withdraw", 422, key="order", signal="approved")["error"])
        self.post("/withdraw", key="order", signal="shipped")
        self.assertIn("invalid workflow state", self.post("/withdraw", 422, key="order", signal="shipped")["error"])
        self.assertEqual(self.get("/entry?run=order&signal=shipped", 422)["error"], "no workflow inbox entry")
        self.assertEqual(self.get("/entry?run=order&signal=approved"), "São Jorge & co")

        self.work()
        self.assertEqual(self.get("/inbox?run=order"), [])
        self.assertIn("Unknown or completed wait", self.get(approve, 409)["error"])
        self.assertEqual(self.suspension(), ("shipped", False, False, 0))

        # A delivery while paused is kept and restores the run as ready.
        self.post("/pause", key="order")
        self.assertEqual(self.suspension()[:3], ("shipped", True, False))
        self.get(ship)
        self.assertEqual(self.suspension()[:3], ("shipped", True, True))
        self.work()
        self.assertEqual(self.get("/status?run=order")["state"], "paused")
        self.post("/unpause", key="order")
        self.work()
        self.assertEqual(self.get("/status?run=order")["state"], "done")
        self.assertEqual(self.get("/suspension?run=order", 422)["error"], "workflow not suspended")
        self.assertIn("Unknown or completed wait", self.get(ship, 409)["error"])
        self.assertIn("Unknown or completed wait", self.link("shipped", "late", 422))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM _vx_signals").fetchone(), (0,))

    def test_unknown_run(self):
        for path in ("/inbox?run=missing", "/suspension?run=missing"):
            self.assertEqual(self.get(path, 422)["error"], "unknown workflow")
        self.assertEqual(self.get("/entry?run=missing&signal=a", 422)["error"], "no workflow inbox entry")
        self.assertIn("Unknown or completed wait", self.post("/link", 422, key="missing", signal="a")["error"])


if __name__ == "__main__":
    unittest.main()
