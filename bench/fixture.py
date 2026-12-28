"""Local synthetic notes only. Expected bytes are independent of SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Barrier
import json
import socket
import sqlite3

from build import APP, worker
import migrations

TITLE = ('Café "São Miguel" 🌊', 'Pico \\ Faial', 'e\u0301 / 東京', 'A & B <notes>', 'Tide at Porto Pim')
ROWS = [(i, f"{i:04} {TITLE[i % len(TITLE)]}") for i in range(1, 1010)]
BOUNDARY = [
    (-(1 << 63), 'Escapes: "\\\t\n\r\b\f\x01\x1f'),
    (-1, '🙂' * 30), (0, "0"), (1, '\\' * 120), ((1 << 63) - 1, 'Å' * 60),
]


def replace(db, rows):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM notes")
        conn.executemany("INSERT INTO notes(id,title) VALUES(?,?)", rows)


def expected(rows):
    # The Vela runtime emits lowercase \u00xx even for newline and tab.
    def quote(s):
        return '"' + "".join(f"\\u{ord(c):04x}" if ord(c) < 32 else
                             "\\" + c if c in '"\\' else c for c in s) + '"'

    top = sorted(rows, reverse=True)[:20]
    body = "[" + ",".join(f'{{"id":{i},"title":{quote(title)}}}' for i, title in top) + "]"
    if json.loads(body) != [{"id": i, "title": title} for i, title in top]:
        raise ValueError("Invalid fixture oracle")
    return body.encode("utf-8")


def request(server, body, path="/api/notes", status=200):
    # The native worker closes the connection after each response. Reading
    # to EOF includes the complete reply and catches any trailing bytes.
    host, port = server.server_address
    query = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n").encode()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(server.server_address)
        client.sendall(query)
        chunks = bytearray()
        while True:
            chunk = client.recv(16384)
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > 32768:
                raise ValueError("HTTP reply exceeded fixture limit")
    block, delimiter, data = bytes(chunks).partition(b"\r\n\r\n")
    lines = block.split(b"\r\n")
    headers = [header.lower() for header in lines[1:]]
    required = (b"content-type: application/json; charset=utf-8", b"connection: close",
                b"cache-control: no-store", f"content-length: {len(body)}".encode())
    if (not lines[0].startswith(f"HTTP/1.1 {status} ".encode()) or not delimiter or
            not all(headers.count(h) == 1 for h in required) or data != body):
        raise ValueError(f"Unexpected {path} response: {lines[0]!r}, {data[:160]!r}")


@contextmanager
def clients(server, output):
    """Reuse the same drivers for warm-up and the timed batch."""
    count = len(server.processes)

    def send(n):
        for _ in range(n):
            request(server, output)

    if count == 1:
        yield send
        return

    with ThreadPoolExecutor(max_workers=count) as executor:
        def batch(total):
            if total < count or total % count:
                raise ValueError("Expected an equal positive request count per client")
            ready = Barrier(count, timeout=10)

            def run():
                ready.wait()
                send(total // count)

            tasks = [executor.submit(run) for _ in range(count)]
            for task in tasks:
                task.result()

        yield batch


def preflight(db, binaries, workers=1):
    migrations.migrate(APP, db)
    counts = {}
    for lang, exe in binaries.items():
        count = 0
        with worker.running(APP, exe, db, workers=workers) as server:
            for rows in ([], BOUNDARY, ROWS[:20], ROWS[:21], ROWS, list(reversed(ROWS))):
                replace(db, rows)
                request(server, expected(rows))
                count += 1
            request(server, expected(ROWS), "/api/%6eotes?cursor=19")
            request(server, b'{"error":"Not found"}', "/api/absent", 404)
            count += 2
            # A committed edit must appear without restarting the server.
            updated = [*ROWS, (5000, 'New "title"')]
            replace(db, updated)
            request(server, expected(updated))
            count += 1
            # Response conversion must reject bytes that cannot form Vela
            # text, then recover on the next request in the same process.
            for bad in ("X'FF'", "X'610062'"):
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute(f"UPDATE notes SET title=CAST({bad} AS TEXT) WHERE id=5000")
                request(server, b'{"error":"Could not load notes"}', status=500)
                count += 1
            replace(db, ROWS)
            request(server, expected(ROWS))
            count += 1
            if workers > 1:
                with clients(server, expected(ROWS)) as send:
                    send(2 * workers)
                    count += 2 * workers
        counts[lang] = count
    if len(set(counts.values())) != 1:
        raise ValueError("Incomplete web worker preflight")
    return next(iter(counts.values()))
