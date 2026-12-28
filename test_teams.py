"""Private loopback tests for the optional Teams starter, including the real queue."""

from contextlib import redirect_stdout
from http.cookies import SimpleCookie
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from build import compile_app
from checks import exchange, multipart
from service.queue import local_attempt
from test_auth import ACCOUNT, AuthHarness, SCRATCH

ROOT = SCRATCH.parent
API = "/api/teams"
TEAM = API + "/1"
INVITES = TEAM + "/invitations"
INVOICES = TEAM + "/invoices"
ITEM = {"label": "Print <proofs>", "cents": 1250}


def scaffold(directory, typed=False):
    app = directory / "app"
    command = [ROOT / "vela", "web", "new", app, "--teams"]
    if typed:
        command.append("--typed")
    subprocess.run(command, cwd=ROOT, check=True, stdout=subprocess.DEVNULL, timeout=60)
    return app


class Teams(AuthHarness):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="teams-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = scaffold(Path(tmp.name))
        cls.program = cls.app / "server"
        compile_app(cls.app, cls.program)

    def visit(self, status, path, session=None, *, form=None, file=None):
        cookies = SimpleCookie(session[0]) if session else {}
        body = None
        headers = {}
        if file:
            body, headers["Content-Type"] = multipart({"_token": session[1], "file": file})
        elif form is not None:
            body = urlencode(dict(form, _token=session[1]))
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        reply, data = exchange(("127.0.0.1", self.port), cookies, "POST" if body else "GET",
                               path, body, headers)
        self.assertEqual(reply.status, status, data[:150])
        return reply.getheader("Location") or data.decode()

    def team(self):
        owner = self.register()
        _, body = self.request(201, API, *owner, {"name": "East <Survey>", "owner_id": 2})
        self.assertEqual(body["id"], 1)
        second, _ = self.request(201, "/auth/register", *self.session(), dict(ACCOUNT, email="guest@example.test"))
        return owner, self.session(second)

    def join(self, owner, member):
        _, invite = self.request(201, INVITES, *owner, {"user_id": 2})
        path = f"{INVITES}/{invite['id']}/accept"
        self.request(409, path, *owner, {})
        self.request(200, path, *member, {"role": "admin"})
        self.request(409, path, *member, {})

    def test_owner_session_membership_and_privacy(self):
        self.assertEqual(self.visit(303, "/teams"), "/account")
        self.request(401, API)
        owner, member = self.team()
        self.request(403, INVITES, owner[0], data={"user_id": 2})
        self.request(403, INVITES, owner[0], member[1], {"user_id": 2})
        _, key = self.request(201, "/auth/tokens", *owner, {"name": "demo"})
        self.request(401, TEAM, auth="Bearer " + key["token"])
        self.request(404, TEAM, member[0])
        self.request(404, INVOICES, *member, ITEM)
        self.join(owner, member)
        self.assertEqual(self.request(200, TEAM, member[0])[1]["team"]["role"], "member")
        self.request(403, INVOICES, *member, ITEM)
        route = TEAM + "/members/2"
        self.request(403, route, *member, {"role": "admin"})
        self.request(422, route, *owner, {"role": "owner"})
        self.request(409, TEAM + "/members/1", *owner, {"role": "remove"})
        self.request(200, route, *owner, {"role": "admin"})
        self.request(403, INVITES, *member, {"user_id": 3})
        self.request(201, INVOICES, *member, ITEM)
        self.request(200, route, *owner, {"role": "member"})
        self.request(403, INVOICES + "/1", *member, {"status": "paid"})
        self.request(200, route, *owner, {"role": "remove"})
        self.request(404, TEAM, member[0])

    def test_invitation_expiry_and_cancellation(self):
        owner, member = self.team()
        for value in (0, "0.5", "2e0", True, -2, "2 OR 1", "9223372036854775808"):
            self.request(422, INVITES, *owner, {"user_id": value})
        self.request(409, INVITES, *owner, {"user_id": 1})
        self.request(409, INVITES, *owner, {"user_id": 3})
        self.request(201, INVITES, *owner, {"user_id": 2})
        self.request(409, INVITES, *owner, {"user_id": 2})
        self.assertIn("Join team", self.visit(200, "/teams", member))
        self.request(200, INVITES + "/1/cancel", *owner, {})
        self.request(409, INVITES + "/1/accept", *member, {})
        self.request(201, INVITES, *owner, {"user_id": 2})
        with self.db:
            self.db.execute("UPDATE team_invites SET expires=0")
        self.request(409, INVITES + "/2/accept", *member, {})
        self.assertEqual(self.request(200, API, member[0])[1]["invites"], [])
        self.join(owner, member)

    def test_minor_units_and_transitions(self):
        owner, other = self.team()
        for value in (0, -1, "1.25", 1.25, 100000001, "1e2", None, True, "01"):
            self.request(422, INVOICES, *owner, dict(ITEM, cents=value))
        self.request(422, INVOICES, *owner, dict(ITEM, label="  "))
        self.request(201, INVOICES, *owner, ITEM)
        self.request(201, INVOICES, *owner, dict(ITEM, cents=1))
        self.request(201, INVOICES, *owner, dict(ITEM, cents=100000000))
        self.request(201, API, *other, {"name": "Another team"})
        self.request(409, API + "/2/invoices/1", *other, {"status": "paid"})
        self.request(422, INVOICES + "/1", *owner, {"status": "settled"})
        self.request(200, INVOICES + "/1", *owner, {"status": "paid"})
        self.request(409, INVOICES + "/1", *owner, {"status": "void"})
        self.request(200, INVOICES + "/3", *owner, {"status": "void"})
        _, data = self.request(200, TEAM, owner[0])
        self.assertEqual((data["team"]["open_cents"], data["team"]["paid_cents"]), (1, 1250))
        self.assertEqual([item["status"] for item in data["invoices"]], ["void", "open", "paid"])
        self.assertEqual(data["invoices"][1]["amount"], "0.01")

    def test_queue_atomicity_and_delivery(self):
        owner, member = self.team()
        self.join(owner, member)
        with self.db:
            self.db.execute("CREATE TRIGGER offline BEFORE INSERT ON _vx_jobs BEGIN "
                            "SELECT RAISE(ABORT,'offline'); END")
        self.request(503, INVOICES, *owner, ITEM)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM team_invoices").fetchone(), (0,))
        with self.db:
            self.db.execute("DROP TRIGGER offline")
        self.request(201, INVOICES, *owner, ITEM)
        self.assertEqual(self.request(200, API, member[0])[1]["inbox"], [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_jobs WHERE name='notify'").fetchone(), (4,))
        with patch.dict(os.environ, self.environment(), clear=True), redirect_stdout(io.StringIO()):
            for _ in range(4):
                self.assertEqual(local_attempt(self.db, self.app, self.database, self.program, False), (True, False))
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_jobs").fetchone(), (0,))
        inbox = self.request(200, API, member[0])[1]["inbox"]
        self.assertEqual([item["message"] for item in inbox], ["New invoice #1 for team #1", "Invitation to team #1"])
        self.assertIn("New invoice #1", self.visit(200, "/teams", owner))
        self.assertEqual(self.db.execute("SELECT count(*) FROM _vx_mail").fetchone(), (0,))

    def test_html_forms_escaping_and_personal_uploads(self):
        owner, member = self.team()
        self.assertIn('href="/teams"', self.visit(200, "/account", owner))
        self.assertIn("East &lt;Survey&gt;", self.visit(200, "/teams", owner))
        self.assertEqual(self.visit(303, INVITES, owner, form={"user_id": "2"}), "/teams/1")
        self.visit(303, INVITES + "/1/accept", member, form={})
        self.assertIn("Make admin", self.visit(200, "/teams/1", owner))
        self.assertNotIn("Issue an invoice", self.visit(200, "/teams/1", member))
        self.visit(303, INVOICES, owner, form=ITEM)
        html = self.visit(200, "/teams/1", owner)
        self.assertIn("Print &lt;proofs&gt;", html)
        self.assertIn("Open <b>€12.50</b> · Paid <b>€0.00</b>", html)
        self.assertIn("Mark paid", html)
        self.visit(303, INVOICES + "/1", owner, form={"status": "paid"})
        paid = self.visit(200, "/teams/1", owner)
        self.assertNotIn("Mark paid", paid)
        self.assertIn("Open <b>€0.00</b> · Paid <b>€12.50</b>", paid)
        item = {"filename": "private.txt", "text": "owner only"}
        file = json.loads(self.visit(201, "/api/files", owner, file=item))
        self.assertEqual(self.visit(200, "/api/files/" + file["key"], owner), "owner only")
        self.visit(404, "/api/files/" + file["key"], member)

    def test_typed_starter(self):
        with tempfile.TemporaryDirectory(dir=SCRATCH) as tmp:
            app = scaffold(Path(tmp), typed=True)
            steps = json.loads((app / "tests/browser/teams.json").read_text())
            self.assertEqual(steps[0]["visit"], "/account/register")
            compile_app(app, app / "server")
            routes = subprocess.check_output([app / "server", "--routes"], cwd=app, text=True, timeout=10)
            for route in ("GET\t/api/feed", "GET\t/teams", "POST\t/api/teams/{team}/invoices"):
                self.assertIn(route, routes)


if __name__ == "__main__":
    unittest.main()
