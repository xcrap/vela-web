"""Loopback HTTP framing for one compiled Vela application."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import subprocess
from urllib.parse import parse_qsl, unquote

MAX_BODY = 16 * 1024
BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


class RequestError(Exception):
    pass


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def decode_body(media, raw):
    try:
        text = raw.decode("utf-8")
        if media == "application/json":
            fields = json.loads(text, object_pairs_hook=unique)
        elif media == "application/x-www-form-urlencoded":
            if BAD_ESCAPE.search(text):
                raise ValueError("bad escape")
            fields = unique(parse_qsl(text, keep_blank_values=True, strict_parsing=True,
                                      errors="strict", max_num_fields=100))
        else:
            raise RequestError(415, "Expected JSON or form data")
        if not isinstance(fields, dict):
            raise ValueError("expected an object")
        result = json.dumps(fields, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        result.encode("utf-8")  # Reject unpaired surrogates before spawning a handler.
        return result
    except (ValueError, RecursionError):
        raise RequestError(400, "Invalid request body") from None


def decode_path(target):
    raw = target.split("?", 1)[0]
    if len(target) > 2048:
        raise RequestError(414, "Request target too long")
    if not raw.startswith("/") or not raw.isascii() or "#" in target or BAD_ESCAPE.search(raw):
        raise RequestError(400, "Invalid request path")
    try:
        path = unquote(raw, errors="strict")
    except UnicodeError:
        raise RequestError(400, "Invalid UTF-8 path") from None
    if (path.count("/") != raw.count("/") or "\\" in path or
            any(ord(c) < 32 or ord(c) == 127 for c in path) or
            any(part in (".", "..") for part in path.split("/"))):
        raise RequestError(400, "Invalid path segment")
    return path


def invoke(server, method, path, body):
    command = [server.program, method, path, body, server.database]
    result = subprocess.run(command, cwd=server.app, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, timeout=5, check=True)
    # Vela print adds one LF. Preserve any other newlines in the response.
    raw = result.stdout.decode("utf-8")
    if not raw.endswith("\n"):
        raise ValueError("incomplete response")
    code, kind, allow, payload = raw[:-1].split("\n", 3)
    status = int(code)
    if not 200 <= status <= 599 or not re.fullmatch(r"[A-Z]+(?:, [A-Z]+)*|", allow):
        raise ValueError("invalid response headers")
    headers = {"Allow": allow} if allow else {}
    if kind == "redirect" and status == 303 and re.fullmatch(r"/(?!/)[A-Za-z0-9_./-]*", payload):
        headers["Location"] = payload
        payload = ""
    elif kind == "json":
        json.loads(payload)
    elif kind != "html":
        raise ValueError("invalid response format")
    return status, kind, headers, payload


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def request_body(self):
        host = self.headers.get("Host", "").lower()
        hosts = {"localhost", "127.0.0.1"}
        hosts.update(f"{name}:{self.server.server_port}" for name in tuple(hosts))
        if len(self.headers.get_all("Host", [])) != 1 or host not in hosts:
            raise RequestError(400, "Expected a local Host")
        origins = self.headers.get_all("Origin", [])
        if origins and origins != ["http://" + host]:
            raise RequestError(403, "Invalid origin")
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            raise RequestError(400, "Unsupported message framing")
        if not lengths and self.command in ("POST", "PUT", "PATCH"):
            raise RequestError(411, "Content-Length required")
        length = lengths[0] if lengths else "0"
        if not re.fullmatch("[0-9]+", length):
            raise RequestError(400, "Invalid Content-Length")
        if len(length) > 8 or int(length) > MAX_BODY:
            raise RequestError(413, "Request body too large")
        size = int(length)
        if not size:
            return "{}"
        if self.command in ("GET", "HEAD"):
            raise RequestError(400, "Unexpected request body")
        if (len(self.headers.get_all("Content-Type", [])) != 1 or
                self.headers.get_content_charset("utf-8") != "utf-8" or "Content-Encoding" in self.headers):
            raise RequestError(415, "Expected one UTF-8 content type")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise RequestError(400, "Incomplete body")
        return decode_body(self.headers.get_content_type(), raw)

    def dispatch(self):
        try:
            path = decode_path(self.requestline.split()[1])
            body = self.request_body()
            method = "GET" if self.command == "HEAD" else self.command
            status, kind, headers, payload = invoke(self.server, method, path, body)
        except RequestError as error:
            status, message = error.args
            kind, headers, payload = "json", {}, json.dumps({"error": message})
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
            status, kind, headers, payload = 500, "json", {}, '{"error":"Handler failed"}'
        data = payload.encode("utf-8")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        mime = "text/html" if kind == "html" else "application/json"
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = dispatch

    def log_request(self, code="-", size="-"):
        if not self.server.quiet:
            self.log_message("%s %s", self.command, code)


def local_server(app, program, database, port=0, *, quiet=False):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.app, server.program, server.database = app, program, database
    server.quiet = quiet
    return server
