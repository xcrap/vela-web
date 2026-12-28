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

See [Laravel Rust logging](https://laravel.com/rust/docs/logging) for severity and request context concepts and [OWASP logging guidance](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) for handling sensitive fields. Run `python3 packages/vela-web/test_logging.py -v` from the repository root to verify command output, filtering, redaction and request isolation.
