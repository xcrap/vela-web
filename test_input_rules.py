"""Laravel-style conditional presence, exclusion, comparisons, dates, passwords, distinct and messages."""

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


EXTRA = r'''
    if request.path == "/rules" {
        f = forms.start(request.body)
        f = forms.field(f, "kind", "required|in:person,company")
        f = forms.field(f, "company", "required_if:kind,company|prohibited_unless:kind,company|string")
        f = forms.field(f, "phone", "required_without_all:email,fax")
        f = forms.field(f, "email", "nullable|email")
        f = forms.field(f, "fax", "sometimes|digits_between:6,12")
        f = forms.field(f, "newsletter", "sometimes|boolean")
        f = forms.field(f, "topic", "exclude_unless:newsletter,true|required_if_accepted:newsletter|string")
        f = forms.field(f, "coupon", "exclude_if:kind,person|required|size:8")
        f = forms.field(f, "terms", "accepted")
        f = forms.field(f, "guests", "required|array|max:4")
        f = forms.field(f, "guests.*.email", "bail|required|email|distinct:ignore_case")
        f = forms.field(f, "guests.*.seat", "required_with:guests.*.email|integer|gte:1|lte:seats")
        f = forms.field(f, "seats", "required|integer|gt:0")
        f = forms.field(f, "price", "required|decimal:0,2|multiple_of:0.25")
        f = forms.field(f, "check_in", "required|date|after_or_equal:2026-01-01")
        f = forms.field(f, "check_out", "required|date|after:check_in|before_or_equal:2026-12-31")
        f = forms.field(f, "arrival", "sometimes|date_format:Y-m-d H:i")
        f = forms.field(f, "born", "sometimes|date|before:today")
        f = forms.field(f, "password", "required|password:12,mixed,numbers,symbols|confirmed")
        f = forms.field(f, "nickname", "filled|prohibits:alias")
        report = forms.report(f)
        if !report.ok { return web.error(500, report.error) }
        return web.data(200, report.value)
    }
    if request.path == "/messages" {
        f = forms.start(request.body)
        f = forms.field(f, "name", "required|string|max:5")
        f = forms.field(f, "items.*.code", "required|starts_with:AB,CD")
        f = forms.message(f, "required", "Please fill in :attribute.")
        f = forms.message(f, "name.max", "Keep :attribute under :max characters.")
        f = forms.message(f, "items.*.code.starts_with", "Use one of :values.")
        checked = forms.validate(f)
        if checked.status != 0 { return checked }
        return web.noContent()
    }
    if request.path == "/broken" {
        rules = web.query("rules")
        checked = forms.validate(forms.field(forms.start(request.body), "value", rules))
        if checked.status != 0 { return checked }
        return web.noContent()
    }
'''

VALID = {
    "kind": "person", "phone": "555-0100", "newsletter": True, "topic": "releases",
    "coupon": "ignored", "terms": "yes", "seats": 3, "price": 12.5,
    "guests": [{"email": "A@one.test", "seat": 1}, {"email": "b@one.test", "seat": 3}],
    "check_in": "2026-01-01", "check_out": "2026-01-04", "arrival": "2026-01-01 14:30",
    "born": "2000-02-29", "password": "Correct-Horse9", "password_confirmation": "Correct-Horse9",
    "nickname": "Ana",
}


class InputRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="rules-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        cls.app = Path(tmp.name) / "notes"
        shutil.copytree(HERE / "starter", cls.app, ignore=shutil.ignore_patterns("storage"))
        main = cls.app / "main.vel"
        main.write_text("import forms\n" + main.read_text().replace(
            "    r = router.start(request)", EXTRA + "\n    r = router.start(request)"))
        db = cls.app / "app.sqlite3"
        migrate(cls.app, db)
        program = cls.app / "server"
        compile_app(cls.app, program)
        host = local_server(cls.app, program, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def visit(self, path, status, body):
        reply, text = request(self.address, SimpleCookie(), "POST", path, body=body)
        self.assertEqual(reply.status, status, text[:300])
        return json.loads(text or "{}")

    def rules(self, **changes):
        data = {**VALID, **changes}
        for key in [k for k, v in changes.items() if v is None]: data.pop(key)
        return self.visit("/rules", 200, data)

    def test_valid_form_excludes_fields(self):
        reply = self.rules()
        self.assertEqual(reply["errors"], {})
        values = reply["values"]
        self.assertEqual(values["topic"], "releases")
        self.assertEqual(values["guests.1.seat"], 3)
        self.assertNotIn("coupon", values)
        self.assertNotIn("topic", self.rules(newsletter=False)["values"])
        self.assertEqual(self.rules(phone=None, fax="1234567")["errors"], {})

    def test_conditional_presence(self):
        errors = self.rules(kind="company", phone=None, terms=None, topic=None, coupon="short")["errors"]
        self.assertEqual(errors["company"], ["company failed required_if"])
        self.assertEqual(errors["phone"], ["phone failed required_without_all"])
        self.assertEqual(errors["topic"], ["topic failed required_if_accepted"])
        self.assertEqual(errors["terms"], ["terms failed accepted"])
        self.assertEqual(errors["coupon"], ["coupon failed size"])
        errors = self.rules(company="Acme", terms="no", nickname="", alias="x")["errors"]
        self.assertEqual(set(errors), {"company", "terms", "nickname"})
        self.assertEqual(errors["nickname"], ["nickname failed filled"])
        self.assertEqual(self.rules(alias="x")["errors"], {"nickname": ["nickname failed prohibits"]})
        self.assertEqual(self.rules(kind="company", company="Acme", coupon="ABCD1234")["errors"], {})

    def test_lists_comparisons_and_bail(self):
        guests = [{"email": "A@one.test", "seat": 1}, {"email": "a@ONE.test", "seat": 9}, {"email": ""}]
        errors = self.rules(guests=guests, price=12.345)["errors"]
        self.assertEqual(errors["guests.0.email"], ["guests.0.email failed distinct"])
        self.assertEqual(errors["guests.1.email"], ["guests.1.email failed distinct"])
        self.assertEqual(errors["guests.2.email"], ["guests.2.email failed required"])
        self.assertEqual(errors["guests.1.seat"], ["guests.1.seat failed lte"])
        self.assertNotIn("guests.2.seat", errors)
        self.assertEqual(errors["price"], ["price failed decimal", "price failed multiple_of"])
        errors = self.rules(seats=0, guests=[{"email": "c@one.test", "seat": 0}] * 5)["errors"]
        self.assertEqual(errors["seats"], ["seats failed gt"])
        self.assertIn("guests.0.seat", errors)
        self.assertEqual(errors["guests"], ["guests failed max"])

    def test_dates_and_passwords(self):
        errors = self.rules(check_in="2025-12-31", check_out="2025-12-30", arrival="2026-01-01 25:00",
                            born="2999-01-01")["errors"]
        self.assertEqual(errors["check_in"], ["check_in failed after_or_equal"])
        self.assertEqual(errors["check_out"], ["check_out failed after"])
        self.assertEqual(errors["arrival"], ["arrival failed date_format"])
        self.assertEqual(errors["born"], ["born failed before"])
        self.assertEqual(self.rules(check_out="2027-01-01")["errors"],
                         {"check_out": ["check_out failed before_or_equal"]})
        for weak in ["correct-horse9", "Correct-Horse", "CorrectHorse9", "Short-9a"]:
            errors = self.rules(password=weak, password_confirmation=weak)["errors"]
            self.assertEqual(errors, {"password": ["password failed password"]}, weak)
        errors = self.rules(password_confirmation="Correct-Horse8")["errors"]
        self.assertEqual(errors, {"password": ["password failed confirmed"]})

    def test_custom_messages(self):
        self.visit("/messages", 204, {"name": "Ana", "items": [{"code": "AB1"}, {"code": "CD2"}]})
        reply = self.visit("/messages", 422, {"name": "Too long", "items": [{"code": "ZZ1"}, {}]})
        self.assertEqual(reply["errors"], {
            "name": ["Keep name under 5 characters."], "items.0.code": ["Use one of AB, CD."],
            "items.1.code": ["Please fill in items.1.code."]})
        reply = self.visit("/messages", 422, {"items": []})
        self.assertEqual(reply["errors"], {"name": ["Please fill in name."]})

    def test_invalid_rule_arguments(self):
        for rules in ["password:4", "password:strong", "distinct:loose", "date_format:Y-m-dX", "decimal:x",
                      "required_if:kind", "size", "gt"]:
            reply, _ = request(self.address, SimpleCookie(), "POST",
                               "/broken?rules=" + rules, body={})
            self.assertEqual(reply.status, 500, rules)
        self.visit("/broken?rules=distinct:strict,ignore_case", 204, {"value": ["a", "b"]})
        self.visit("/broken?rules=distinct:strict", 422, {"value": ["a", "a"]})
        self.visit("/broken?rules=distinct", 422, {"value": [1, "1"]})
        self.visit("/broken?rules=distinct:strict", 204, {"value": [1, "1"]})


if __name__ == "__main__":
    unittest.main()
