"""Small assertions for a single response and its isolated SQLite fixture."""

from contextlib import closing
from html.parser import HTMLParser
import re
import sqlite3

TYPES = {dict: "object", list: "array", str: "string", int: "integer", float: "number",
         bool: "boolean", type(None): "null"}


def json_types(expected, document, lookup):
    for path, kind in expected.items():
        value = lookup(document, path)
        if not isinstance(kind, str) or kind not in TYPES.values():
            raise ValueError(f"unknown JSON type at {path}")
        if TYPES.get(type(value)) != kind and not (kind == "number" and type(value) is int):
            raise ValueError(f"expected JSON {kind} at {path}")


class Head(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}
        self.inside = self.title = False

    def handle_starttag(self, tag, attrs):
        if tag == "head":
            self.inside = True
        if not self.inside:
            return
        if tag == "title":
            self.title = True
            self.fields["title"] = ""
        if tag == "meta":
            fields = dict(attrs)
            key = fields.get("name") or fields.get("property")
            if key and "content" in fields:
                self.fields["meta." + key] = fields["content"]

    def handle_endtag(self, tag):
        if tag == "head":
            self.inside = False
        if tag in ("title", "head"):
            self.title = False

    def handle_data(self, data):
        if self.title:
            self.fields["title"] += data


def response(case, reply, data, cookies):
    if "head" in case:
        if reply.headers.get_content_type() != "text/html":
            raise ValueError("expected an HTML document")
        parsed = Head()
        parsed.feed(data.decode())
        parsed.close()
        for key, value in case["head"].items():
            if not isinstance(value, str) or parsed.fields.get(key) != value:
                raise ValueError(f"unexpected head field {key}")
    if "containsInOrder" in case:
        words = case["containsInOrder"]
        if not isinstance(words, list) or not words:
            raise ValueError("containsInOrder needs a nonempty array")
        body = data.decode()
        start = 0
        for word in words:
            if not isinstance(word, str) or not word or body.find(word, start) < 0:
                raise ValueError("response content missing or out of order")
            start = body.index(word, start) + len(word)
    for name, value in case.get("expectCookies", {}).items():
        if isinstance(value, bool):
            valid = (name in cookies) == value
        else:
            valid = isinstance(value, str) and name in cookies and cookies[name].value == value
        if not valid:
            raise ValueError(f"unexpected cookie {name}")


def database(path, assertions):
    if path is None or not isinstance(assertions, list) or not assertions:
        raise ValueError("database needs an isolated database and a nonempty array")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("BEGIN")
        for rule in assertions:
            if not isinstance(rule, dict) or set(rule) - {"table", "where", "count", "exists"}:
                raise ValueError("expected table, optional where and either count or exists")
            table, where = rule.get("table"), rule.get("where", {})
            if not isinstance(table, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", table):
                raise ValueError("invalid assertion table")
            columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
            if not columns or not isinstance(where, dict) or len(where) > 64:
                raise ValueError(f"invalid table or conditions for {table}")
            tests = []
            for name, value in where.items():
                if name not in columns or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name):
                    raise ValueError(f"unknown assertion column in {table}")
                if type(value) not in (str, float, int, bool, type(None)) or (
                        type(value) is int and not -(2**63) <= value < 2**63):
                    raise ValueError("expected a SQLite scalar")
                tests.append(f'"{name}" IS ?')
            sql = f'FROM "{table}"' + (" WHERE " + " AND ".join(tests) if tests else "")
            if type(rule.get("exists")) is bool and "count" not in rule:
                query, expected = f"SELECT EXISTS(SELECT 1 {sql})", rule["exists"]
            elif type(rule.get("count")) is int and rule["count"] >= 0 and "exists" not in rule:
                query, expected = "SELECT COUNT(*) " + sql, rule["count"]
            else:
                raise ValueError("expected either a nonnegative count or a Boolean exists")
            actual = db.execute(query, tuple(where.values())).fetchone()[0]
            if actual != expected:
                raise ValueError(f"database assertion failed for {table}, expected {expected}, got {actual}")
