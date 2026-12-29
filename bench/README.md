# Persistent notebook benchmark

From the repository root on Apple Silicon, use the [native worker](../native/README.md) dependencies, optimized Blood and Rust toolchains and Python 3.9 or later.

```sh
python3 packages/vela-web/bench/run.py --check
python3 packages/vela-web/bench/run.py --strict --json .build/web-worker.json
```

Use a new report path each time and run timing suites one at a time. The first command builds three separate executables and checks their HTTP replies without collecting measurements. The second runs those same checks, then measures each server. A build or correctness failure aborts. Strict mode exits 2 on any loss or inconclusive result and writes the full report.

## Matched work

Each request opens a fresh TCP connection to an ephemeral port on 127.0.0.1. The server process persists across requests. All three executables use the same [C transport](../native/), llhttp, Vela string and JSON validation runtime, and system SQLite. Each handles `GET /api/notes`, opens a read-only database, runs the query below, escapes titles, returns a compact UTF-8 JSON array and closes the statement and connection.

```sql
SELECT id, title FROM notes ORDER BY id DESC LIMIT 20
```

- [Vela](../example/main.vel) runs the full notebook router, controller, model and generic SQLite row encoder, built with [worker.build](../worker.py). Its [SQLite adapter](https://github.com/xcrap/vela-sqlite/blob/main/README.md) uses a private, synchronous `SQLITE_OPEN_NOMUTEX` connection per request and builds the returned Vela string directly. The shared transport validates each JSON response in all three implementations.
- [Blood](blood/main.blood) and [Rust](notes.rs) are optimized callbacks dedicated to this endpoint. Each checks the method and path, drives SQLite and serializes the known two-column schema. A [C bridge](callback.c) holds the request references, copies each title to a 120-byte stack slot and converts the finished JSON once to the transport's owned string format. The Vela runtime [library entry](runtime.vel) supplies the shared transport helpers.

The Vela worker offers SQLite [16 reusable memory slots](https://github.com/xcrap/vela-sqlite/blob/main/src/worker.c) at startup for a total of 72 KiB per process. Blood and Rust use SQLite's default page allocator. Each language still opens and closes one connection per request and prepares and executes the same SQL every time. The page storage keeps no live statements or query results between requests.

The comparison measures this route on a common server. It includes the cost of Vela's general-purpose MVC and query APIs. It does not evaluate rival web frameworks, TLS or HTTP keep-alive.

## Concurrent comparison

```sh
python3 packages/vela-web/bench/run.py --check --workers 4
python3 packages/vela-web/bench/run.py --workers 4 --strict --json .build/web-pool.json
```

Use a separate report for each count. The default uses one worker with one sequential client. For 2, 4, 8 or 16 workers the runner launches the same [pool](../pool.py) for each language and starts an equal number of client threads. The preflight adds two concurrent requests per client to the common twelve checks. Each client warms up with four requests, then joins a barrier before taking its equal share of 64 timed requests. Every response is checked. An unexpected worker exit aborts the comparison.

`web_notes_4` records four workers and four clients. The CPU metric sums every server process's delta, recorded individually under `worker_cpu_ns`, and divides by 64 requests. Startup CPU sums the same processes at readiness. Client wall time measures batch duration per completed request, including the driver and its thread scheduling. It is an inverse throughput metric. Individual request latency can differ. The driver also supervises the processes and stays outside the server CPU totals.

## Checks and measurements

The [fixture](fixture.py) migrates a temporary database and replaces its contents with synthetic notes. Twelve preflight checks per language cover empty data, signed 64-bit IDs, 120-byte strings, escaping, Unicode, the row limit, insertion order, percent decoding, unknown paths, committed changes, malformed UTF-8, NUL and recovery. The timed database has 1,009 notes. An independent Python oracle sorts the original rows and constructs the exact expected bytes. Every response is checked through EOF, including status, header values, length and body. Each round verifies the database hash.

The [runner](run.py) shuffles all six permutations of the three languages in each of four blocks. Each of the 24 rounds launches one server at a time for four checked warm-ups per client and 64 checked requests. Startup wall time runs from launch to the listening message. CPU at readiness is reported separately. Both are excluded from request results. A single build observation per language includes assembly and linking with a prebuilt Vela compiler.

The primary metric is server process user plus system CPU per request. A [Darwin helper](usage.c) reads the live worker counters at batch boundaries. The runner checks the clock scale against the driver's own `getrusage` totals. Client wall time includes loopback I/O, Python and response checks. Raw batch totals are nanoseconds. Summary quartiles use per-request batch averages. Startup summaries are per launch.

The [shared comparison](https://github.com/xcrap/vela/blob/main/bench/run.py) requires a median CPU reduction of at least 3% and a directionally aligned two-sided paired sign test at p ≤ 0.025 for each rival. The reverse rule indicates a loss. Other outcomes are inconclusive. The JSON report preserves the toolchains, build settings, source and fixture hashes, orders and measurements.
