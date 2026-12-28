"""Run an app's HTTP examples in order, against a fresh database."""

from contextlib import contextmanager
from http.client import HTTPConnection
import worker
import json
from threading import Thread

from migrations import migrate
from portable_transport import local_server


def check(server, case):
    unknown = case.keys() - {"method", "path", "body", "status", "json", "contains", "location"}
    if unknown:
        raise ValueError(f"Unknown test fields: {sorted(unknown)}")
    connection = HTTPConnection(*server.server_address, timeout=10)
    body = json.dumps(case["body"]) if "body" in case else None
    headers = {"Content-Type": "application/json"} if body else {}
    try:
        connection.request(case["method"], case["path"], body, headers)
        response = connection.getresponse()
        text = response.read().decode("utf-8")
    finally:
        connection.close()
    if response.status != case["status"]:
        raise ValueError(f"expected {case['status']}, got {response.status} {text[:160]}")
    if "json" in case and (response.headers.get_content_type() != "application/json"
                           or json.loads(text) != case["json"]):
        raise ValueError(f"unexpected JSON {text[:160]}")
    if "contains" in case and case["contains"] not in text:
        raise ValueError(f"missing {case['contains']!r} in response")
    if "location" in case and case["location"] != response.getheader("Location"):
        raise ValueError(f"expected redirect to {case['location']}")


@contextmanager
def development_server(app, program, database):
    with local_server(app, program, database, quiet=True) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run(app, program, database, *, native=False, workers=1, concurrent=False):
    cases = json.loads((app / "tests.json").read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("tests.json must contain a nonempty array")
    migrate(app, database)
    serve = (worker.running(app, program, database, workers=workers, concurrent=concurrent) if native else
             development_server(app, program, database))
    with serve as server:
        for i, case in enumerate(cases, 1):
            try:
                if not isinstance(case, dict):
                    raise ValueError("expected an object")
                check(server, case)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"tests.json case {i}: {error}") from error
            print(f"PASS  {case['method']} {case['path']}  {case['status']}")
    print(f"{len(cases)} HTTP tests passed")
