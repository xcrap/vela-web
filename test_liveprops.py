"""Inertia live props: server opt-in, bounded publish helpers and the browser client."""

import base64
import contextlib
import io
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from urllib.parse import urlencode

from build import HERE, SCRATCH, compile_app
from checks import request
from frontend import CLIENTS, install
from migrations import migrate
from transport import local_server

ROUTE = '''    if request.path == "/live" { return livePage() }
    if request.path == "/live/send" { return liveSend() }
    if request.path == "/live/option" { return liveOptionPage() }
    if request.path == "/ws/live" { return web.socket("live") }
    r = router.get(r, "/ready")'''

PAGE = '''
fn liveSetup() -> Result {
    inertia.live("stats", "/ws/live")?
    inertia.liveThrottle("stats", 500)?
    return inertia.live("feed", "/ws/live")
}

fn livePage() -> web.Response {
    setup = liveSetup()
    if !setup.ok { return web.error(500, setup.error) }
    props = "{\\"stats\\":{\\"n\\":1},\\"feed\\":[1],\\"title\\":\\"Board\\"}"
    return inertia.page("Live", props, "en", "", "")
}

fn liveSent() -> Result {
    kind = web.query("kind")
    if kind == "update" { return inertia.liveUpdate("live", web.query("prop"), web.query("value")) }
    if kind == "large" {
        big = "0123456789"
        while big.len < 70000 { big = big + big }
        return inertia.liveUpdate("live", "stats", "\\"" + big + "\\"")
    }
    return inertia.liveReload("live", web.query("props"))
}

fn liveSend() -> web.Response {
    sent = liveSent()
    if !sent.ok { return web.error(422, sent.error) }
    return web.data(200, "{\\"delivered\\":" + sent.value + "}")
}

fn liveOption() -> Result {
    kind = web.query("kind")
    if kind == "throttle" { return inertia.liveThrottle(web.query("prop"), 100) }
    if kind == "slow" {
        inertia.live("stats", "/ws/live")?
        return inertia.liveThrottle("stats", 60001)
    }
    return inertia.live(web.query("prop"), web.query("url"))
}

fn liveOptionPage() -> web.Response {
    chosen = liveOption()
    if !chosen.ok { return web.error(422, chosen.error) }
    return web.data(200, "{}")
}
'''

NODE = r'''
import assert from "node:assert/strict"
const { startLiveProps } = await import(process.argv[2])
let clock = 0
const queue = []
const timers = {
  setTimeout(fn, ms) { const t = { at: clock + ms, fn }; queue.push(t); return t },
  clearTimeout(t) { const i = queue.indexOf(t); if (i >= 0) queue.splice(i, 1) },
}
function advance(ms) {
  clock += ms
  for (;;) {
    queue.sort((a, b) => a.at - b.at)
    if (!queue.length || queue[0].at > clock) return
    queue.shift().fn()
  }
}
const sockets = []
class FakeSocket { constructor(url) { this.url = url; this.closed = null; sockets.push(this) } close(code) { this.closed = code } }
function makeRouter(kind) {
  const r = { reloads: [], replaced: [], listeners: [], props: { stats: { n: 1 }, feed: [1] },
    reload(o) { this.reloads.push(o) },
    on(name, fn) { assert.equal(name, "navigate"); this.listeners.push(fn); return () => { this.listeners = this.listeners.filter(f => f !== fn) } } }
  if (kind === "v2") { r.push = () => {}; r.replace = o => { r.props = o.props(r.props); r.replaced.push(o) } }
  if (kind === "prop") r.replaceProp = (name, value) => { r.props[name] = value; r.replaced.push(name) }
  return r
}
const page = { component: "Live", liveProps: { stats: { url: "/ws/live", throttle: 500 }, feed: { url: "/ws/live" }, bad: { url: "//evil.test/ws" } } }
const location = { protocol: "https:", host: "app.example.test" }
const send = (s, body) => s.onmessage({ data: typeof body === "string" ? body : JSON.stringify(body) })
const options = router => ({ router, page, WebSocket: FakeSocket, location, timers, now: () => clock, throttle: 100 })

const router = makeRouter("v2")
const live = startLiveProps(options(router))
assert.equal(sockets.length, 1)
assert.equal(sockets[0].url, "wss://app.example.test/ws/live")
const first = sockets[0]
first.onopen()
send(first, { event: "inertia.live", reload: ["feed", "unknown", "bad"] })
advance(0)
assert.deepEqual(router.reloads.map(o => o.only), [["feed"]])
assert.equal(router.reloads[0].async, true)
send(first, { event: "inertia.live", reload: ["stats"] })
send(first, { event: "inertia.live", reload: ["feed"] })
advance(1000)
assert.equal(router.reloads.length, 1, "no overlapping reloads")
router.reloads[0].onFinish()
advance(0)
assert.deepEqual([...router.reloads[1].only].sort(), ["feed", "stats"])
router.reloads[1].onFinish()
send(first, { event: "inertia.live", reload: ["stats"] })
advance(499)
assert.equal(router.reloads.length, 2, "throttled by the prop window")
advance(1)
assert.equal(router.reloads.length, 3)
router.reloads[2].onFinish()

send(first, { event: "inertia.live", prop: "stats", value: { n: 2 } })
send(first, { event: "inertia.live", prop: "stats", value: { n: 3 } })
advance(500)
assert.equal(router.replaced.length, 1, "updates coalesce")
assert.deepEqual(router.props.stats, { n: 3 })
assert.equal(router.reloads.length, 3)

send(first, { event: "created" })
send(first, "{")
send(first, { event: "inertia.live", prop: "title", value: 1 })
send(first, { event: "inertia.live", reload: "stats" })
advance(5000)
assert.equal(router.reloads.length, 3)
assert.equal(router.replaced.length, 1)

first.onclose()
advance(499)
assert.equal(sockets.length, 1)
advance(1)
assert.equal(sockets.length, 2, "reconnects with backoff")
sockets[1].onopen()
advance(1000)
assert.deepEqual([...router.reloads[3].only].sort(), ["feed", "stats"], "resyncs after reconnect")
router.reloads[3].onFinish()

router.listeners[0]({ detail: { page: { component: "Other" } } })
assert.equal(sockets[1].closed, 1000)
assert.equal(sockets[1].onmessage, null)
router.listeners[0]({ detail: { page } })
assert.equal(sockets.length, 3)
live.dispose()
assert.equal(sockets[2].closed, 1000)
assert.equal(router.listeners.length, 0)
assert.equal(queue.length, 0)

const old = makeRouter("v1")
startLiveProps(options(old))
sockets.at(-1).onopen()
send(sockets.at(-1), { event: "inertia.live", prop: "stats", value: { n: 9 } })
advance(1000)
assert.deepEqual(old.reloads.map(o => o.only), [["stats"]], "v1 falls back to a reload")

const helper = makeRouter("prop")
startLiveProps(options(helper))
send(sockets.at(-1), { event: "inertia.live", prop: "feed", value: [2] })
advance(1000)
assert.deepEqual(helper.props.feed, [2])

const ssr = startLiveProps({ router: makeRouter("v2"), location: null })
ssr.dispose()
assert.throws(() => startLiveProps({}), TypeError)
console.log("live props ok")
'''


def frames(stream):
    def read():
        op, length = stream.read(2)
        if length == 126:
            length = int.from_bytes(stream.read(2), "big")
        elif length == 127:
            length = int.from_bytes(stream.read(8), "big")
        return op, stream.read(length)
    return read


class LiveProps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(prefix="inertia-live-", dir=SCRATCH)
        cls.addClassCleanup(tmp.cleanup)
        base = cls.base = Path(tmp.name)
        app = base / "notes"
        shutil.copytree(HERE / "starter", app, ignore=shutil.ignore_patterns("storage"))
        assets = app / "public" / "assets"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "app.js").write_text("console.log('live')")
        main = app / "main.vel"
        source = main.read_text()
        assert source.count('    r = router.get(r, "/ready")') == 1
        main.write_text(source.replace('    r = router.get(r, "/ready")', ROUTE) + PAGE, encoding="utf-8")
        exe = base / "server"
        compile_app(app, exe)
        db = base / "app.sqlite3"
        migrate(app, db)
        host = local_server(app, exe, db, isolated=True)
        cls.address = host.__enter__()
        cls.addClassCleanup(host.__exit__, None, None, None)

    def get(self, path, **headers):
        return request(self.address, SimpleCookie(), "GET", path, headers=headers)

    def page(self):
        reply, text = self.get("/live")
        self.assertEqual(reply.status, 200, text[:200])
        return json.loads(re.search("type='application/json'>(.*?)</script>", text)[1])

    def test_page_lists_live_props_on_full_and_partial_visits(self):
        data = self.page()
        expected = {"stats": {"url": "/ws/live", "throttle": 500}, "feed": {"url": "/ws/live"}}
        self.assertEqual(data["liveProps"], expected)
        reply, raw = self.get("/live", **{"X-Inertia": "true", "X-Inertia-Version": data["version"],
                                          "X-Inertia-Partial-Component": "Live",
                                          "X-Inertia-Partial-Data": "stats"})
        self.assertEqual(reply.status, 200)
        partial = json.loads(raw)
        self.assertEqual(partial["props"], {"stats": {"n": 1}, "errors": {}})
        self.assertEqual(partial["liveProps"], expected)

    def test_invalid_options_are_rejected(self):
        cases = [{"prop": "a.b", "url": "/ws/live"}, {"prop": "stats", "url": "//evil.test/ws"},
                 {"prop": "stats", "url": "wss://evil.test/ws"}, {"prop": "stats", "url": "/ws/live?x=1"},
                 {"prop": "", "url": "/ws/live"}, {"kind": "throttle", "prop": "stats"}, {"kind": "slow"}]
        for case in cases:
            reply, _ = self.get("/live/option?" + urlencode(case))
            self.assertEqual(reply.status, 422, case)
        reply, _ = self.get("/live/option?" + urlencode({"prop": "stats", "url": "/"}))
        self.assertEqual(reply.status, 200)

    def test_invalid_messages_are_rejected(self):
        cases = [{"props": ""}, {"props": "stats,"}, {"props": "a b"}, {"props": "a.b"},
                 {"props": ",".join(["x"] * 33)}, {"kind": "large"},
                 {"kind": "update", "prop": "stats", "value": "{"},
                 {"kind": "update", "prop": "bad name", "value": "1"}]
        for case in cases:
            reply, _ = self.get("/live/send?" + urlencode(case))
            self.assertEqual(reply.status, 422, case)

    def test_socket_receives_reload_and_update(self):
        with socket.create_connection(self.address, timeout=5) as conn, conn.makefile("rb") as stream:
            key = base64.b64encode(b"the sample nonce").decode()
            conn.sendall((f"GET /ws/live HTTP/1.1\r\nHost: 127.0.0.1:{self.address[1]}\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                          f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
            self.assertIn(b"101 Switching Protocols", stream.readline())
            for _ in iter(stream.readline, b"\r\n"):
                pass
            read = frames(stream)
            reply, body = self.get("/live/send?" + urlencode({"props": "stats,feed"}))
            self.assertEqual(reply.status, 200, body)
            self.assertGreaterEqual(json.loads(body)["delivered"], 1)
            op, data = read()
            self.assertEqual(op, 0x81)
            self.assertEqual(json.loads(data), {"event": "inertia.live", "reload": ["stats", "feed"]})
            value = json.dumps({"n": 2, "note": "<b>é</b>"})
            reply, body = self.get("/live/send?" + urlencode({"kind": "update", "prop": "stats", "value": value}))
            self.assertEqual(reply.status, 200, body)
            op, data = read()
            self.assertEqual(json.loads(data), {"event": "inertia.live", "prop": "stats",
                                                "value": {"n": 2, "note": "<b>é</b>"}})

    def test_client_with_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        script = self.base / "live-test.mjs"
        script.write_text(NODE, encoding="utf-8")
        for client in CLIENTS:
            with self.subTest(client=client), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                with contextlib.redirect_stdout(io.StringIO()):
                    install(Path(tmp), client)
                module = (Path(tmp) / "resources/live-props.mjs").resolve().as_uri()
                done = subprocess.run([node, str(script), module], capture_output=True, text=True, timeout=30)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("live props ok", done.stdout)


if __name__ == "__main__":
    unittest.main()
