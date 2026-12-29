# Structured application logs

Import [`logger`](../starter/logger.vel) from a Vela Web handler or compiled console command. Application logs are off by default. Set `VELA_LOG_LEVEL=info` on the process to emit JSON lines to stderr. Configure the minimum severity from this list, in increasing order.

`debug` · `info` · `notice` · `warning` · `error` · `critical` · `alert` · `emergency`

Use `off` to disable output. Application logs are independent of HTTP access logs. The adapter sends no data to an external service.

## In a handler

```vela
import logger
import json

fn saved(tenant: string) -> Result {
    logger.context("{\"tenant\":" + json.quote(tenant) + "}")?
    return logger.info("note.saved", "{\"rows\":1,\"created\":true}")
}
```

A log entry contains an event label, level, Unix time in milliseconds and typed fields. During a request it also includes the server's request ID and the trace ID from the normalized `traceparent` header. The supervisor writes one line per entry. A formatted example follows.

```json
{
  "event": "note.saved",
  "level": "info",
  "time_ms": 1800000000000,
  "request_id": "4c3b9c84-f7b5-48a5-b363-31561b147b92",
  "trace_id": "ded8dcd48922407eb3606f1c53e14f94",
  "context": {"tenant": "demo"},
  "fields": {"rows": 1, "created": true}
}
```

`logger.context(fields)` merges values into the current request. New values replace earlier ones with the same key. `logger.clearContext()` removes this context. Each request starts fresh, including when a worker serves several requests. A command writes directly to stderr and omits the HTTP identifiers. Request context operations in commands return failure.

Call any severity by name, such as `logger.warning("storage.retry", "{\"attempt\":2}")`, or use `logger.emit(level, event, fields)`. All calls return a Vela `Result`. Filtered entries succeed silently. Inspect the result if a logging failure should leave the business operation unaffected. Invalid active settings, malformed fields, oversized entries and failed writes return failure.

## Limits and redaction

* Use constant event labels of 1–80 ASCII characters. Start with a letter and use letters, digits, dot, underscore or hyphen.
* Pass a JSON object of at most 4,096 bytes and 16 named scalar fields. Use strings up to 512 UTF-8 bytes, finite numbers, booleans or null. Field names allow the event characters and may start with an underscore. Their limit is 48 characters.
* The combined request context fits in 1,536 encoded bytes and 16 fields. Each complete record fits in 4,095 bytes before the newline. Line breaks are escaped.
* The adapter replaces recognized credential fields with `[REDACTED]`, including authorization, cookies, passwords, session identifiers, API keys and tokens. It also checks for common credential patterns in strings. The filter cannot recognize arbitrary secrets. Select safe fields explicitly. Keep request bodies, raw URLs, personal data and credentials out of event labels, keys and values.

## Durable trace outbox

Request spans are off unless you opt in. `VELA_TRACES_ENDPOINT` posts each sampled span directly and drops it if delivery fails. To keep spans across collector outages and restarts, set `VELA_TRACES_OUTBOX` to an absolute directory whose parent exists. Use at most 900 characters and omit `..` path components. A nonempty outbox replaces direct export. An empty value leaves direct export available.

Each listener queues up to 64 spans in memory. A full queue drops new spans and emits `trace.queue_full` on stderr. A crash can lose spans still in memory. The server writes OTLP/HTTP JSON batches to `tmp/`, syncs each file, then renames it into `pending/`. It creates files with mode `0600` and directories with mode `0700`. Spans contain the method, status, IDs, timing and fixed event labels. Request headers, paths, query strings and bodies are never included. At `VELA_TRACES_OUTBOX_LIMIT` pending batches (default 10,000), the writer drops new spans and emits `trace.outbox_full`. This is a per-writer estimate. Replays, retries and multiple writers can exceed the threshold.

Run the forwarder from cron, a timer or a service supervisor. Each run handles a bounded number of batches and then exits. A detached release includes these commands in its `./web` launcher.

```sh
./vela web traces:forward /srv/app/traces --endpoint https://collector.example/v1/traces
./vela web traces:status /srv/app/traces
./vela web traces:replay /srv/app/traces
```

* `traces:forward` reclaims expired leases, then delivers up to `--limit` due batches (default 100), oldest first. A rename into `leased/` claims each batch, so concurrent forwarders do not send the same lease twice. The lease lasts `2 × --timeout-ms + 1s`. Delivery is at least once. A forwarder that exits while sending leaves the batch to the next run after the lease expires.
* A `2xx` reply deletes the batch if its body is empty or a JSON object reporting no rejected spans. A collector can return HTTP 200 with [OTLP partial success](https://opentelemetry.io/docs/specs/otlp/#partial-success-1). A positive `partialSuccess.rejectedSpans` count moves the entire batch to `failed/` for review. A warning with zero rejections counts as delivered. Invalid JSON replies and replies over 64 KiB also move the batch to `failed/`.
* Timeouts, connection errors and [retryable HTTP statuses](https://opentelemetry.io/docs/specs/otlp/#retryable-response-codes) (`408`, `429`, `502`, `503`, `504`) are retried after `--backoff-ms` × 2^(attempt − 1), capped at `--max-backoff-ms`. Exhausted attempts (default 8), redirects, other errors and invalid or oversized files (more than 1 MiB) go to `failed/`. Inspect failed batches before replay. Replaying a partially accepted batch can duplicate accepted spans.
* `traces:replay` moves failed batches back to `pending/` with a fresh attempt count. `traces:status` prints pending, due, leased and failed counts.
* Use HTTPS or `http://127.0.0.1:PORT/v1/traces` with ports 1–65535. Proxies and redirects are disabled. `--timeout-ms` (default 5,000) applies to each network operation. Put collector credentials in `VELA_TRACES_HEADERS` as printable ASCII `name=value` pairs separated by commas. The forwarder controls Host, Content-Length, Transfer-Encoding, Content-Type and Accept-Encoding. Every command prints one JSON summary line that contains no endpoint, headers or payload. Credentials stay out of the outbox.

Each batch is named `ID.ATTEMPTS.STAMP.json`. `STAMP` is the due time in `pending/` and the lease expiry in `leased/`, both in Unix milliseconds. Run `python3 packages/vela-web/test_trace_outbox.py -v` to verify leases, backoff, timeouts, replay and the compiled writer.

See [Laravel Rust logging](https://laravel.com/rust/docs/logging) for severity and request context concepts and [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) for handling sensitive fields. Run `python3 packages/vela-web/test_logging.py -v` from the repository root to verify command output, filtering, redaction and request isolation.
