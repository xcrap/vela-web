# Application development

Start with `./vela web new APP`. Use `./vela web migrate APP` and `./vela web dev APP --port 8000` for a loopback server that watches sibling `.vel` files. A successful build replaces the old process and closes open connections. A failed build leaves the last good process running. Views and catalogs are read on demand. Restart manually after changing native adapters or applying migrations.

## Providers and configuration

`context.configValue("BRAND", "Field notes")` reads `VELA_CONFIG_BRAND` with a fallback. Only uppercase setting names are accepted. Keep credentials out of templates, logs and project files. Use the service-specific environment variables documented for each adapter.

The [context module](../starter/context.vel) provides request-scoped bindings. A provider registers a string value or JSON document under a stable name. Resolve it in handlers, or replace it with a test value before calling them. State is discarded at the end of each request.

```sh
app=notes
./vela web package:new .build/billing
./vela web package:add "$app" .build/billing
```

The installer generates [providers.vel](../starter/providers.vel) from `providers.json`. The entry point calls `providers.boot()` once before request middleware. A failure returns a generic 503. Route inspection and console commands do not execute request providers. Handlers can use `context.resolve("billing")`. The generated module reads `VELA_CONFIG_BILLING`.

Review every provider before installation. It contains executable Vela code and can include SQL. The manifest `vela-web.json` can specify `{"provider":"billing","version":"2.0.0","requires":{"money":"^1.2.0"}}`. A package includes a matching `billing.vel` file, optional sibling modules and optional `views/*.html`, `lang/*.json` or `migrations/*.sql`. Use `package:discover APP DIRECTORY` to resolve all provider manifests one directory below a reviewed local directory. Use `package:list APP` to inspect version choices and boot order.

Commit `providers.lock` alongside `providers.json`. Run `package:verify APP` to check installed content, `package:restore APP DIRECTORY` to restore missing files and `package:update APP DIRECTORY` to preview a local update. See [provider updates](providers.md) for the workflow and [framework upgrades](tooling.md#refresh-an-existing-application) for scaffold changes.

The resolver tries newer compatible local candidates first, pins installed versions and registers dependencies first. Requirements support `*`, exact three-part versions and caret ranges, which pin through the first nonzero part. Cycles, incompatible versions, file collisions, symlinks and edits to the generated registry are rejected. Keep the copied files and registry under version control. For a [remote catalog](registry.md), supply an explicit HTTPS URL and a trusted index digest. The installer never runs package scripts. Register an application's routes explicitly.

## Typed providers and middleware

For an application-wide registry, use [typed services](providers.md#typed-services). `package:new DIRECTORY --service TYPE` generates a checked record and factory. `package:discover` generates dependency calls, lazy resolvers and handler injection in `providers.vel`. Choose `--lifetime scoped` (the default), `singleton` or `transient`.

The optional [pipeline](../typed/pipeline.vel) and [feed controller](../typed/feed.vel) use checked callbacks in the current workspace compiler. To test a different compiler, set `VELA_WEB_COMPILER` to its absolute path. A prebuilt driver under `.build` uses its checkout’s matching adapter header.

```sh
./vela web new .build/typed-book --typed
./vela web test .build/typed-book
./vela web migrate .build/typed-book
VELA_CONFIG_FEED_SIZE=5 ./vela web serve .build/typed-book
```

`pipeline.serve(request, middleware.before, dispatch, middleware.after)` checks each callback at compile time. `GET /api/feed` calls `pipeline.inject(request, feed.resolve, feed.index)`. The provider returns `Result<Feed>` containing the selected data source, title and page size. Invalid configuration stops dispatch with 503. The handler receives a checked record. A test can substitute another named provider or handler. Configuration accepts `VELA_CONFIG_FEED_TITLE` and `VELA_CONFIG_FEED_SIZE` in the range 1–50. The pipeline uses named callbacks. A [scoped route callback](tooling.md#checked-route-handlers) can also capture explicit local values for the duration of a call.

## OpenAPI

Run `./vela web openapi APP -o api.json` to create a new [OpenAPI 3.1](https://spec.openapis.org/oas/v3.1.1.html) document. Omit `-o` for standard output. A standalone release supports `./web openapi`. The tool enumerates the compiled routes and the host's `/up` probe. Each operation gets a stable ID, required path parameters and a default response. The optional [config/openapi.json](../starter/config/openapi.json) adds explicit metadata, components and per-operation details keyed by method and path. Unknown routes, ambiguous shapes and duplicate operation IDs fail generation. Supply body schemas and authorization requirements yourself. Inspect the document before publishing it, since it includes private and internal routes.

Use [the API generators](tooling.md#generate-the-reference-and-clients) to turn this description into searchable offline HTML, a Vela module or a browser module. The portable and concurrent inventories omit the full framework’s `/up` probe.

## Requests and operations

* `router.path("/notes/{id}", "{\"id\":\"3\"}")` returns a percent-encoded path as `Result`. Each value must be one nonempty string segment. For expiring links, see [signed URLs](auth.md).
* `context.throttle("write:" + context.clientAddress(), 60, 60)` returns a response with status zero on success, 429 with Retry-After on exhaustion or 503 if storage is unavailable. The fixed window starts on the first attempt. Workers share the [local limit table](../starter/migrations/005_limits.sql) by default. [Shared authentication](auth.md#shared-authentication) can share rate limits across hosts. The starter checks production POST, PUT, PATCH and DELETE requests. Choose a stable per-account key for other operations. The trusted proxy must overwrite the client address header.
* `web.requestId()` identifies the current request. `context.recordEvent("notes.loaded")` adds an elapsed-time marker to the structured request log. Use constant labels of up to 64 lowercase letters, dots, underscores or hyphens. The supervisor receives at most 32 events with a completed response. A killed worker can lose its in-progress markers.
* `support.unixTime()` reads seconds since the Unix epoch. `support.iso(0)?` produces `1970-01-01T00:00:00Z`. `support.dateText(seconds, "Atlantic/Azores", "yyyy-MM-dd HH:mm")` accepts an IANA zone and a date format. `support.slug("São Miguel")` produces `sao-miguel`. `support.chance(1, 100)` samples a one-in-one-hundred chance. For stable per-account rollouts use [feature flags](services.md).

## Models and test data

`GET /api/notes?q=pico` performs a bound substring search. `orm.search(query, "title", value)` escapes SQL wildcard characters and uses the database's lowercase conversion. Unicode folding can differ across engines. Apply `orm.page` and `orm.orderBy` as usual.

Generate `./vela web make:factory "$app" articles` alongside the matching migration and model. In a disposable database, `articles_factory.make(1, "")` constructs a JSON row with a repeatable title, `create(database, 1, "Example")` inserts an override and `batch(database, 3)` inserts three rows in one statement. Edit the module for other schemas. Keep test IDs and account fixtures synthetic.

## Commands and concurrent tasks

Register named commands in [commands.vel](../starter/commands.vel). `./vela web call "$app" notes:list` runs the model query. `./vela web call "$app" inspect --input FILE` passes up to 16 KiB of UTF-8 through stdin. The command returns a `Result`. A failure exits nonzero.

Use [tasks.vel](../starter/tasks.vel) for independent, bounded work that must finish before the response. A task can be a handler from `jobs.vel` or a fixed program from `config/processes.json`. A minimal allowlist is `{"echo":["/bin/cat"]}`. Use trusted absolute executables and fixed arguments. Put variable input in the second argument to `tasks.process`. It travels via stdin. External programs receive only PATH and LC_ALL. Job processes inherit the application environment. Review the allowlist before release.

```vela
first = tasks.process("echo", "Ready")
second = tasks.job("welcome", "{\"recipient\":\"ana\",\"name\":\"Ana\"}")
results = tasks.join(first, second, 1500)?
```

`tasks.run(task, milliseconds)` returns a JSON result with `status`, `stdout`, `stderr` and `timeout`. Check the exit status even when the call succeeds. `join` preserves input order. `taskBatch` accepts a JSON array with one to four entries. Timeouts are capped at 30 seconds and by the handler's remaining budget. Combined UTF-8 output is bounded at 64 KiB per process. Production job stderr is suppressed. Job tasks require an active HTTP request. Keep durable work in [queues and workflows](services.md).

### Run a recurring command

Use `tick:work` to run a command periodically on one machine. Put the application logic in [commands.vel](../starter/commands.vel). Test it once with `call`. The following example prints the two notes in a seeded notebook on each run.

```sh
./vela web call "$app" notes:list
./vela web tick:work "$app" notes:list --interval-ms 1000 --immediate --max-runs 3
```

The supervisor launches a fresh process for each invocation, waits for it to finish, then starts the interval. Use `--immediate` to skip the initial delay. Set `--jitter-ms` to add a random delay of up to that many milliseconds to each interval. The interval accepts 10 milliseconds through one day. Jitter cannot exceed the interval.

The default deadline is 30 seconds. Set `--timeout-ms` from 1 to 3,600,000. A deadline stops the command's process group. A timeout, fatal exit or returned error is reported to stderr and later ticks continue. A finite run exits nonzero if any command failed. Without `--max-runs`, the supervisor runs until interrupted. SIGINT and SIGTERM allow an active command to finish within its deadline. Add `--on-shutdown` for one final invocation after either signal.

Pass `--input FILE` for a fixed input or `--storage DIRECTORY` for shared application state. The same command works from a detached release with `./web tick:work notes:list --interval-ms 60000 --storage "$storage"`. Separate supervisors run independently. Use the [shared scheduler](services.md#calendar-jobs) for jobs coordinated across machines.

### Release the handler while waiting

Import `tasks` and return a deferred response from an authenticated handler after validating the input. This example calls the starter's local `welcome` job. It returns a message without sending it.

```vela
return tasks.defer("welcome", "{\"recipient\":\"ana\",\"name\":\"Ana\"}", 1500)
```

The supervisor releases the HTTP worker, then starts an isolated copy of the application to execute the named [job](../starter/jobs.vel). A successful job returns one JSON document on the original connection. Use a constant job name and a JSON payload of at most 16 KiB. Pass only the data the job needs. The task receives no active browser session. Its deadline is the smaller of the remaining request budget and the chosen timeout of 1–30,000 milliseconds. The supervisor admits 16 deferred jobs at a time. Saturation returns 503, timeout returns 504 and a failed job or invalid JSON returns 500.

The supervisor never replays this work. A write may have committed even if the client lost the response. Use an idempotency key and the durable queue for work that must outlive a request. This mechanism only defers the final response. The portable concurrent starter has a separate [parallel HTTP helper](../PORTABLE.md#concurrent-upstream-calls).

## Asynchronous HTTP handlers

Use `tasks.respond` when a Vela function needs time to build its response and other clients should be able to use the HTTP worker. The listener keeps the connection open. After the route returns, a separate process runs the named handler and returns a [web.Response](../starter/web.vel). This is process-based concurrency. A blocking call in the child occupies one of 16 slots shared with deferred jobs.

Import `tasks` in `main.vel`. In an authorized route, validate the input and select a constant handler name. The starter includes a preview handler. This call leaves the cancellation ticket empty.

```vela
title = web.required(request.body, "title", 120)
if !title.ok { return web.error(422, "A title is required") }
payload = "{\"title\":" + json.quote(title.value) + "}"
return tasks.respond("preview", payload, "", 3000)
```

Register additional names inside `run` in [handlers.vel](../starter/handlers.vel). The function receives the database path, handler name and explicit JSON payload. For example, add this branch before the unknown-handler failure.

```vela
if name == "heading" {
    title = web.required(input, "title", 120)?
    return success(web.html(200, "<h2>" + escapeHtml(title) + "</h2>"))
}
```

The child inherits the application environment. It has no client socket, request headers, cookies, session or scoped services. Authenticate the caller and authorize each operation before dispatch. Include only the data the handler needs. Set response headers in the original worker. Middleware runs there before the child starts, so it cannot inspect the final body. Keep stdout free for the response. Return HTML, JSON, a local redirect or an empty response. Nested process batches, WebSockets and streaming are unavailable in the child.

### Await Vela providers

A report can run an independent query while the HTTP worker serves other requests. After checking access to the report, return `tasks.respond("report", "{}", "", 3000)` from the route. Add these imports and a top-level provider to [handlers.vel](../starter/handlers.vel).

```vela
import futures
import sqlite

fn total(db: string) -> Result {
    return sqlite.query(db, "SELECT COUNT(*) AS n FROM notes")
}
```

Inside `run`, add this branch before the unknown-handler error.

```vela
if name == "report" {
    rows = futures.await(total, database, 1500)?
    return success(web.data(200, rows))
}
```

[The futures module](../starter/futures.vel) uses Vela's reactor. Pass a named function with signature `fn(string) -> Result`. Open connections inside the provider. The input and result each have a 64 KiB limit. Keep the final HTTP response within the handler limit too.

| Call | Behavior |
| --- | --- |
| `futures.await(total, database, 1500)?` | Wait for one result in the isolated handler. |
| `futures.both(a, x, b, y, 1500)?` | Start two providers. Read `.left` and `.right` in argument order. Either error stops the pair. |
| `futures.race(a, x, b, y, 1500)?` | Take the first success and stop remaining work. Two failures return the last error. |
| `futures.map(a, inputs, mut output, 4, 1500)?` | Pass up to 64 strings with 1–16 concurrent jobs. Append the results in order only when the entire batch succeeds. |

The last argument gives the whole operation 1–30,000 milliseconds. The original handler deadline still applies. These calls require a `tasks.respond` handler. A provider cannot start another group. A timeout or a lost client can stop unfinished work, but any committed changes remain. See the [provider and crash tests](../test_futures.py).

### Wait for database results

A handler can start several independent reads with [database futures](database.md#database-futures). Use `db.next` to take the first result or `db.both` to collect two in order. A handler waiting for data still occupies its isolated process. Use `tasks.respond` to release the request worker while the handler runs. The [reactor adapter](database.md#use-the-vela-reactor) also supports one-shot socket readiness in compatible Vela 0.8 development builds.

### Cancel an active handler

For cancellable work, issue a ticket from a separate authenticated endpoint. Return the token over HTTPS to the authorized caller and send it back in a POST body when starting or cancelling the operation. Enforce the same authorization and browser CSRF checks on all three endpoints. A ticket is a bearer capability. Keep it out of URLs and logs.

```vela
token = tasks.ticket()
if !token.ok { return web.error(503, "Unable to issue a ticket") }
return web.data(201, json.quote(token.value))
```

Start the operation with `tasks.respond("preview", payload, token, 3000)`, where `token` is the ticket string read from the validated request. To cancel from a second request, use the same token.

```vela
cancelled = tasks.cancel(token)
if !cancelled.ok { return web.error(422, "Invalid ticket") }
return web.data(200, cancelled.value)
```

A successful cancellation returns the JSON boolean `true`. Cancelling before the handler starts invalidates the ticket. Cancelling an active handler stops its process group, reaps the child and returns 409 on the original connection. A completed, unknown, expired or previously cancelled ticket returns `false`. A ticket can start at most one operation. Route all requests for that ticket to the same supervisor. Each supervisor holds up to 256 tickets. Unclaimed tickets expire after 60 seconds. A restart discards them.

### Limits and failures

The input must be valid JSON of at most 16 KiB. Combined stdout and stderr, including the encoded response, must fit in 64 KiB. Choose a timeout of 1–30,000 milliseconds. The original request deadline still applies. An unavailable or reused ticket returns 409, saturation returns 503, timeout returns 504 and a failed process or malformed response returns 500. A connection reset stops the child when detected. Closing only the sending half of a socket still permits a response.

Cancellation cannot undo a committed write. The listener never retries a handler. Use idempotency keys for writes and the [durable queue](services.md) for work that must outlive the connection. The [integration tests](../test_async_handlers.py) demonstrate independent cancellations, rollback of uncommitted work, fatal errors and recovery with a single ordinary worker.
