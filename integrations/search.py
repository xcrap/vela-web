"""Verify the compiled ORM search adapter against a disposable HTTPS Meilisearch."""

from contextlib import closing
from http.client import HTTPSConnection
import json
import os
import secrets
import ssl

if __package__:
    from . import _live as live
else:
    import _live as live

MODULES = ("orm", "ormsearch", "searchOutbox", "strings", "support")


def exercise(home, process):
    def call(action, value=""):
        return json.loads(live.vela(home, action, value))

    def write(action):
        receipt = call(action)
        uid = receipt["taskUid"]
        live.require(type(uid) is int and receipt == {"taskUid": uid, "indexUid": "books", "status": "enqueued"},
                     f"Unexpected {action} receipt")

        def finished():
            task = call("task", str(uid))
            live.require(task["status"] in ("enqueued", "processing", "succeeded"), f"{action} task failed")
            return task == {"uid": uid, "indexUid": "books", "status": "succeeded"}

        live.wait(finished, f"Timed out waiting for {action}", process)

    write("publish")
    live.vela(home, "delete", rejected=True, VELA_MEILI_API_KEY=os.environ["VELA_MEILI_SEARCH_KEY"])
    books = [{"id": 1, "title": "São Miguel"}, {"id": 2, "title": "São Jorge"}]
    hits = call("search")["hits"]
    live.require(sorted(hits, key=lambda row: row["id"]) == books, "Incorrect public projection")
    matches = call("search", "São")["hits"]
    page = call("page", "São")
    live.require(len(matches) == 2 and page["offset"] == 1 and page["limit"] == 1
                 and page["hits"] == matches[1:], "Incorrect Unicode search page")
    write("update")
    live.require(call("search", "atlas")["hits"] == [{**books[0], "genre": "atlas"}], "Lost fields on update")
    write("replace")
    live.require(call("search", "Pico")["hits"] == [{"id": 1, "title": "Pico"}], "Stale fields on replace")
    write("delete")
    live.require(call("search")["hits"] == books[1:], "Incorrect documents after deletion")


def run():
    binary = live.tool("VELA_TEST_MEILISEARCH")
    with live.workspace("search", *MODULES) as (home, _):
        port = live.port()
        address = f"127.0.0.1:{port}"
        master = secrets.token_urlsafe(32)
        trust = ssl.create_default_context(cafile=home / "ca.pem")

        def request(path, body=None):
            with closing(HTTPSConnection("127.0.0.1", port, context=trust, timeout=3)) as conn:
                if body is None:
                    conn.request("GET", path)
                else:
                    conn.request("POST", path, json.dumps(body), {
                        "Authorization": "Bearer " + master, "Content-Type": "application/json"})
                response = conn.getresponse()
                live.require(response.status in (200, 201), f"Meilisearch {path} returned {response.status}")
                return json.load(response)

        def key(*actions):
            return request("/keys", {"actions": actions, "indexes": ["books"], "expiresAt": None})["key"]

        with live.server(home, [binary], MEILI_HTTP_ADDR=address, MEILI_ENV="production",
                         MEILI_NO_ANALYTICS="true", MEILI_MASTER_KEY=master, MEILI_MAX_INDEXING_THREADS="1",
                         MEILI_DB_PATH=str(home / "data.ms"), MEILI_SSL_CERT_PATH=str(home / "server.pem"),
                         MEILI_SSL_KEY_PATH=str(home / "server.key")) as process:
            live.wait(lambda: request("/health")["status"] == "available", "Meilisearch unavailable", process)
            os.environ.update(VELA_SEARCH_PROVIDER="meilisearch", VELA_MEILI_ENDPOINT="https://" + address,
                              VELA_MEILI_CA=str(home / "ca.pem"), VELA_MEILI_SEARCH_KEY=key("search"),
                              VELA_MEILI_API_KEY=key("indexes.create", "documents.add", "documents.delete", "tasks.get"))
            exercise(home, process)
    live.report("search", "Meilisearch", ["HTTPS", "read-only key rejects delete", "indexPage", "tasks", "pagination",
                                          "update", "replace", "delete"])


if __name__ == "__main__":
    live.main("search", "Meilisearch", run)
