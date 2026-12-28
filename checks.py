"""Ordered HTTP examples against a fresh database and the compiled host."""

from base64 import b64decode
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
import json
import re
import sqlite3
from urllib.parse import quote, urlencode

import fixture_assertions as assertions

from migrations import migrate
from services import prepare
from transport import local_server

JSON_FIELDS = {"json", "jsonPath", "jsonMissing", "jsonCount", "jsonTypes", "save"}
FIELDS = JSON_FIELDS | {"method", "path", "body", "multipart", "status", "text", "base64", "contains",
                        "notContains", "location", "csrf", "headers", "expectHeaders", "follow", "session", "form",
                        "database", "head", "expectCookies", "containsInOrder"}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MISSING = object()


def exchange(address, cookies, method, path, body, headers):
    headers = dict(headers)
    if cookies:
        headers["Cookie"] = "; ".join(f"{key}={item.coded_value}" for key, item in cookies.items())
    with closing(HTTPConnection(*address, timeout=10)) as client:
        client.request(method, path, body, headers)
        response = client.getresponse()
        data = response.read()
        for line in response.headers.get_all("Set-Cookie", []):
            for key, item in SimpleCookie(line).items():
                if item["max-age"] == "0":
                    cookies.pop(key, None)
                else:
                    cookies[key] = item
        return response, data


def request(address, cookies, method, path, body=None, headers=None):
    """JSON request and UTF-8 response helper used by the Python test suite."""
    headers = dict(headers or {})
    if body is not None:
        body = json.dumps(body)
        headers["Content-Type"] = "application/json"
    response, data = exchange(address, cookies, method, path, body, headers)
    return response, data.decode("utf-8")


def multipart(fields):
    """Only inline fixture bytes. No filename is ever opened on disk."""
    if not isinstance(fields, dict) or not fields:
        raise ValueError("multipart needs a nonempty field map")
    parts = []
    for key, value in fields.items():
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", key):
            raise ValueError("invalid multipart field name")
        disposition = f'Content-Disposition: form-data; name="{key}"'
        if isinstance(value, str):
            data = value.encode()
        else:
            if (not isinstance(value, dict) or value.keys() - {"filename", "type", "text", "base64"} or
                    ("text" in value) == ("base64" in value)):
                raise ValueError("multipart files need a filename and either text or base64")
            name = value.get("filename", "")
            mime = value.get("type", "application/octet-stream")
            if not re.fullmatch(r'[^"\x00-\x1f\x7f]+', name) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime):
                raise ValueError("invalid multipart filename or media type")
            disposition += f'; filename="{name}"\r\nContent-Type: {mime}'
            if "text" in value and not isinstance(value["text"], str):
                raise ValueError("multipart text must be a string")
            data = value["text"].encode() if "text" in value else b64decode(value["base64"], validate=True)
        parts.append(disposition.encode() + b"\r\n\r\n" + data + b"\r\n")
    boundary = "vela-fixture"
    while any(boundary.encode() in part for part in parts):
        boundary += "x"
        if len(boundary) > 70:
            raise ValueError("multipart fixture contains too many boundary collisions")
    marker = b"--" + boundary.encode()
    body = b"".join(marker + b"\r\n" + part for part in parts) + marker + b"--\r\n"
    return body, f"multipart/form-data; boundary={boundary}"


def local_path(path):
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or
            "\\" in path or "#" in path or not re.fullmatch(r"[!-~]+", path)):
        raise ValueError("expected an origin-relative local path")
    return path


def expand(path, saved):
    def replace(match):
        key = match[1]
        if key not in saved:
            raise ValueError(f"unknown saved variable {key}")
        return quote(str(saved[key]), safe="")
    result = re.sub(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}", replace, path)
    if "{{" in result or "}}" in result:
        raise ValueError("invalid saved variable")
    return local_path(result)


def send_case(address, cookies, case, path, *, observe=None):
    method = case["method"]
    headers = dict(case.get("headers", {}))
    if len(case.keys() & {"multipart", "body", "form"}) > 1:
        raise ValueError("choose body or multipart or form")
    body = None
    if "multipart" in case:
        body, headers["Content-Type"] = multipart(case["multipart"])
    elif "form" in case:
        if not all(isinstance(value, str) for value in case["form"].values()):
            raise ValueError("form needs string fields")
        body = urlencode(case["form"])
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif "body" in case:
        body = json.dumps(case["body"], allow_nan=False)
        headers["Content-Type"] = "application/json"
    if case.get("csrf"):
        reply, token = request(address, cookies, "GET", "/auth/csrf")
        if observe:
            observe(reply.getheader("X-Vela-Test-Route"))
        if reply.status != 200:
            raise ValueError("could not get a CSRF token")
        headers["X-CSRF-Token"] = json.loads(token)["csrf"]
    for hop in range(6):
        reply, data = exchange(address, cookies, method, path, body, headers)
        if observe:
            observe(reply.getheader("X-Vela-Test-Route"))
        location = reply.getheader("Location")
        if not hop and "location" in case and case["location"] != location:
            raise ValueError(f"expected redirect to {case['location']}")
        if not case.get("follow") or reply.status not in (301, 302, 303, 307, 308):
            return reply, data
        path = local_path(location)
        if (reply.status == 303 and method != "HEAD") or (reply.status in (301, 302) and method == "POST"):
            method, body = "GET", None
            headers = {k: v for k, v in headers.items() if k.lower() not in
                       ("content-type", "content-length", "transfer-encoding", "x-csrf-token")}
    raise ValueError("more than five redirects")


def lookup(value, path):
    if path == "$":
        return value
    if not isinstance(path, str) or not path or "" in path.split("."):
        raise ValueError("expected a nonempty JSON dot path")
    for key in path.split("."):
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]{0,9}", key) and int(key) < len(value):
            value = value[int(key)]
        else:
            return MISSING
    return value


def check_json(case, document, saved):
    expected = dict(case.get("jsonPath", {}))
    if "json" in case:
        if "$" in expected:
            raise ValueError("duplicate root JSON assertion")
        expected["$"] = case["json"]
    for path, target in expected.items():
        value = lookup(document, path)
        if value is MISSING:
            raise ValueError(f"missing JSON path {path}")
        if json.dumps(value, sort_keys=True) != json.dumps(target, sort_keys=True):
            raise ValueError(f"unexpected JSON at {path}")
    missing = case.get("jsonMissing", [])
    if not isinstance(missing, list):
        raise ValueError("jsonMissing needs an array of paths")
    for path in missing:
        if lookup(document, path) is not MISSING:
            raise ValueError(f"unexpected JSON path {path}")
    for path, count in case.get("jsonCount", {}).items():
        value = lookup(document, path)
        if type(count) is not int or not isinstance(value, (list, dict)) or len(value) != count:
            raise ValueError(f"expected {count} JSON entries at {path}")
    assertions.json_types(case.get("jsonTypes", {}), document, lookup)
    captures = {}
    for key, path in case.get("save", {}).items():
        value = lookup(document, path)
        if not NAME.fullmatch(key) or type(value) not in (str, int) or value in ("", ".", ".."):
            raise ValueError(f"cannot save {key} from JSON path {path}")
        captures[key] = value
    saved.update(captures)


def check(address, cookies, case, saved=None, *, observe=None, database=None):
    if not isinstance(case, dict):
        raise ValueError("expected an object")
    unknown = case.keys() - FIELDS
    if unknown:
        raise ValueError(f"Unknown test fields: {sorted(unknown)}")
    for key in ("headers", "expectHeaders", "jsonPath", "jsonCount", "save", "jsonTypes", "form", "expectCookies", "head"):
        if key in case and not isinstance(case[key], dict):
            raise ValueError(f"{key} needs an object")
    for key in ("csrf", "follow"):
        if key in case and type(case[key]) is not bool:
            raise ValueError(f"{key} must be a Boolean")
    if type(case["status"]) is not int:
        raise ValueError("expected a numeric HTTP status")
    saved = {} if saved is None else saved
    path = expand(case["path"], saved)
    reply, data = send_case(address, cookies, case, path, observe=observe)
    if reply.status != case["status"]:
        raise ValueError(f"expected {case['status']}, got {reply.status}")
    for name, target in case.get("expectHeaders", {}).items():
        actual = reply.getheader(name)
        if isinstance(target, bool):
            actual = actual is not None
        if actual != target:
            raise ValueError(f"unexpected response header {name}")
    if "base64" in case and data != b64decode(case["base64"], validate=True):
        raise ValueError("unexpected binary response")
    if "text" in case and data.decode() != case["text"]:
        raise ValueError("unexpected response text")
    for field in ("contains", "notContains"):
        needles = case.get(field, [])
        for needle in needles if isinstance(needles, list) else [needles]:
            if (needle in data.decode()) != (field == "contains"):
                raise ValueError(f"{field} failed for {needle!r}")
    assertions.response(case, reply, data, cookies)
    if "database" in case:
        assertions.database(database, case["database"])
    if JSON_FIELDS & case.keys():
        if reply.headers.get_content_type() != "application/json":
            raise ValueError("expected an application/json response")
        check_json(case, json.loads(data.decode()), saved)


def read_cases(path):
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{path.name} must contain a nonempty array")
    return cases


def run_cases(address, cases, *, observe=None, verbose=False, database=None):
    jars, saved = {}, {}
    for i, case in enumerate(cases, 1):
        try:
            name = case.get("session", "default") if isinstance(case, dict) else "default"
            if not isinstance(name, str) or not NAME.fullmatch(name):
                raise ValueError("session needs an identifier")
            cookies = jars.setdefault(name, SimpleCookie())
            check(address, cookies, case, saved, observe=observe, database=database)
        except (KeyError, TypeError, ValueError, OSError, HTTPException, sqlite3.Error) as error:
            raise ValueError(f"case {i}: {error}") from error
        if verbose:
            print(f"PASS  {case['method']} {case['path']}  {case['status']}")


def run(app, program, database):
    cases = read_cases(app / "tests.json")
    migrate(app, database)
    prepare(database)
    with local_server(app, program, database, isolated=True) as address:
        try:
            run_cases(address, cases, verbose=True, database=database)
        except ValueError as error:
            raise ValueError(f"tests.json {error}") from error
    print(f"{len(cases)} HTTP tests passed")
