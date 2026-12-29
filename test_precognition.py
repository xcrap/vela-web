"""Precognition live validation: partial selection, statuses, labels, bags and typed callbacks."""

from http.cookies import SimpleCookie
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from build import HERE, SCRATCH, compile_app
from checks import request
from migrations import migrate
from transport import local_server


ROUTES = r'''
    if request.path == "/live/guests" || request.path == "/live/bagged" { return liveGuests(request) }
'''
HELPERS = r'''
fn guestForm(body: string, bagged: bool) -> forms.Form {
    f = forms.start(body)
    f = forms.field(f, "name", "bail|required|string|max:40")
    f = forms.field(f, "email", "required|email")
    f = forms.field(f, "guests.*.email", "required|email")
    f = forms.label(f, "name", "full name")
    f = forms.label(f, "guests.*.email", "guest email")
    f = forms.message(f, "required", "Please fill in :attribute.")
    if bagged { f = forms.bag(f, "rsvp") }
    return f
}

fn reserved(valid: precognition.Valid) -> precognition.Check {
    name = precognition.value(valid, "name")
    if name.ok && name.value == "Admin" { return precognition.reject("name", "That name is reserved.") }
    return precognition.pass()
}

fn liveGuests(request: web.Request) -> web.Response {
    status = "saved"
    form = guestForm(request.body, request.path == "/live/bagged")
    return precognition.handle(form, reserved, fn[status](valid) {
        name = precognition.value(valid, "name")
        if !name.ok || valid.preflight { return web.error(500, "Lost validated input") }
        web.setHeader("X-Saved", "1")
        return web.data(201, "{\"name\":" + json.quote(name.value) + ",\"status\":" + json.quote(status) + "}")
    })
}
'''
LIVE = {"Precognition": "true"}
GOOD = {"name": "Ana", "email": "ana@example.test", "guests": [{"email": "rui@example.test"}]}


class Precognition(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="precog-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name) / "notes"
        shutil.copytree(HERE / "starter", cls.app, ignore=shutil.ignore_patterns("storage"))
        main = cls.app / "main.vel"
        source = main.read_text()
        assert "    r = router.start(request)" in source
        main.write_text("import forms\nimport precognition\n" + source.replace(
            "    r = router.start(request)", ROUTES + "\n    r = router.start(request)", 1) + HELPERS)
        # Each app opts its routes in explicitly. The fixture allows only /live.
        middleware = cls.app / "middleware.vel"
        rules = middleware.read_text()
        gate = 'request.path == "/api/notes")'
        assert gate in rules
        middleware.write_text(rules.replace(gate, 'request.path == "/api/notes" || router.group(request.path, "/live"))', 1))
        assets = cls.app / "public/assets"
        assets.mkdir(parents=True)
        (assets / "app.js").write_text("console.log('example')")
        db = cls.app / "app.sqlite3"
        migrate(cls.app, db)
        program = cls.app / "server"
        compile_app(cls.app, program)
        host = local_server(cls.app, program, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def post(self, path, status, body, headers=None):
        reply, text = request(self.address, SimpleCookie(), "POST", path, body=body, headers=headers)
        self.assertEqual(reply.status, status, text[:300])
        return reply.headers, json.loads(text) if text else None

    def preflight(self, status, body, only=None, path="/live/guests"):
        headers = dict(LIVE)
        if only is not None:
            headers["Precognition-Validate-Only"] = only
        reply, data = self.post(path, status, body, headers)
        self.assertEqual(reply["Precognition"], "true")
        self.assertIn("Precognition", ", ".join(reply.get_all("Vary") or []))
        self.assertIsNone(reply["X-Saved"])
        return reply, data

    def test_success_preflight_never_runs_the_action(self):
        reply, data = self.preflight(204, GOOD)
        self.assertEqual(reply["Precognition-Success"], "true")
        self.assertIsNone(data)
        reply, data = self.post("/live/guests", 201, GOOD)
        self.assertEqual(data, {"name": "Ana", "status": "saved"})
        self.assertEqual(reply["X-Saved"], "1")
        self.assertIsNone(reply["Precognition"])
        self.assertIn("Precognition", ", ".join(reply.get_all("Vary") or []))

    def test_validate_only_limits_rules_and_after_checks(self):
        partial = {"email": "ana@example.test", "guests": [{"email": "rui@example.test"}, {}]}
        reply, _ = self.preflight(204, partial, "email")
        self.assertEqual(reply["Precognition-Success"], "true")
        reply, data = self.preflight(422, partial, "name, email")
        self.assertIsNone(reply["Precognition-Success"])
        self.assertEqual(data["errors"], {"name": ["Please fill in full name."]})
        _, data = self.preflight(422, partial, "guests.1.email")
        self.assertEqual(data["errors"], {"guests.1.email": ["Please fill in guest email."]})
        _, data = self.preflight(422, dict(partial, guests=[{"email": "bad"}]), "guests.*.email")
        self.assertEqual(data["errors"], {"guests.0.email": ["guest email failed email"]})
        admin = dict(GOOD, name="Admin")
        _, data = self.preflight(422, admin, "name")
        self.assertEqual(data["errors"], {"name": ["That name is reserved."]})
        self.preflight(204, admin, "email")
        _, data = self.post("/live/guests", 422, admin)
        self.assertEqual(data["errors"], {"name": ["That name is reserved."]})

    def test_error_bag_applies_to_submissions_only(self):
        _, data = self.post("/live/bagged", 422, dict(GOOD, email="bad"))
        self.assertEqual(data["errors"], {"rsvp": {"email": ["email failed email"]}})
        self.assertEqual(data["message"], "The given data was invalid.")
        _, data = self.preflight(422, dict(GOOD, email="bad"), path="/live/bagged")
        self.assertEqual(data["errors"], {"email": ["email failed email"]})
        self.post("/live/bagged", 201, GOOD)

    def test_malformed_headers_are_rejected(self):
        self.post("/live/guests", 400, GOOD, {"Precognition": "yes"})
        self.post("/live/guests", 400, GOOD, dict(LIVE, **{"Precognition-Validate-Only": "name;email"}))
        self.post("/live/guests", 400, GOOD, dict(LIVE, **{"Precognition-Validate-Only": ",".join(["a"] * 70)}))
        # Without Precognition the selection header is ignored and every rule runs.
        _, data = self.post("/live/guests", 422, {"email": "x"}, {"Precognition-Validate-Only": "email"})
        self.assertEqual(set(data["errors"]), {"name", "email"})


if __name__ == "__main__":
    unittest.main()
