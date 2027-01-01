# Ordered HTTP tests

On Apple Silicon macOS or [Linux ARM64](../LINUX.md), use a fresh directory in the Vela checkout to create a framework app and run its [starter cases](../starter/tests.json).

```sh
./vela web new .build/check-book
./vela web test .build/check-book
```

The CLI compiles the app, migrates a temporary SQLite database and starts its native server on a private loopback port. The test process removes inherited `VELA_*` settings from the server environment and sets `VELA_ENV=testing`. The app's normal database and uploads stay separate. Each invocation starts a new cookie jar and an empty collection of saved values.

Put a nonempty array of cases in `tests.json` beside `main.vel`. Cases run in order and stop at the first failure. The error reports the one-based case number. Use synthetic data for every case.

## Requests and inline assertions

Each case requires a `method`, a local `path` beginning with a single slash and a numeric expected `status`. Here a validation preview succeeds, then the next request verifies the dataset still matches its initial snapshot.

```json
[
  {
    "method": "POST", "path": "/api/notes", "status": 204,
    "headers": {"Precognition": "true", "Precognition-Validate-Only": "title"},
    "body": {"title": "Preview only"},
    "expectHeaders": {"Precognition-Success": "true"},
    "text": ""
  },
  {
    "method": "GET", "path": "/api/notes", "status": 200,
    "json": [
      {"id": 2, "title": "Sketch the Pico skyline"},
      {"id": 1, "title": "Check the tide at Porto Pim"}
    ],
    "notContains": "Preview only"
  }
]
```

| Field | Behavior |
| --- | --- |
| `headers`, `body` | Send request headers and a JSON payload. |
| `session` | Select a named cookie jar. Unnamed cases use `default`. Saved values remain shared between cases. |
| `form` | Send string fields as a URL-encoded POST body. Choose one of `form`, `body` and `multipart`. |
| `expectCookies` | Match a value in the selected jar, or use true for presence and false for absence. |
| `csrf` | With `true`, fetch a fresh token from `/auth/csrf` and send it as `X-CSRF-Token` with the current cookies. |
| `expectHeaders` | Match response headers by case-insensitive name. A string expects an exact value. Boolean true requires presence and false requires absence. |
| `json` | Compare the complete JSON value. Object key order is irrelevant. Array order matters. |
| `jsonPath` | Match selected values, for example `{"errors.title.0":"title failed required"}`. |
| `jsonTypes` | Check paths against `object`, `array`, `string`, `number`, `integer`, `boolean` or `null`. Integers count as numbers. Booleans do not. |
| `jsonCount` | Check array lengths or object field counts, for example `{"$":2}`. |
| `jsonMissing` | Require an array of paths to be absent. A field with a null value is still present. |
| `text`, `base64` | Compare the complete response as UTF-8 text or as bytes decoded from a Base64 fixture. |
| `contains`, `notContains` | Require or forbid a literal substring. An array checks every entry. |
| `containsInOrder` | Require an ordered list of literal substrings. |
| `head` | Match an HTML `title` or metadata by name or property, such as `meta.description` or `meta.og:title`. |
| `database` | Check row counts or existence in the isolated SQLite database after this request. |
| `location` | Match the first response's Location header exactly. |
| `follow` | With `true`, follow up to five local redirects. Status, body and response headers then refer to the final response. |

JSON paths use periods between keys and zero-based array positions. Use `$` for the whole document. For example, `0.title` names the first note in the array above. Use the complete `json` assertion to check a key containing a literal period. JSON assertions require an `application/json` response.

Redirects stay on the original loopback connection address. Absolute URLs and network-path references are rejected. A 303 switches to GET except for HEAD. A 301 or 302 after POST also switches to GET. A 307 or 308 preserves the method and request body. Cookies set on each hop are available on the next request.

## Check two sessions and a write

Submit a note through the starter's form. A reader with a separate cookie jar should see the note in the shared feed. The database assertion catches duplicate writes even if the HTTP status is correct.

```json
[
  {
    "session": "writer", "method": "POST", "path": "/notes", "status": 303,
    "form": {"title": "June at Porto Pim"}, "csrf": true,
    "database": [{"table": "notes", "where": {"title": "June at Porto Pim"}, "count": 1}]
  },
  {
    "session": "reader", "method": "GET", "path": "/api/notes", "status": 200,
    "jsonTypes": {"$": "array", "0.id": "integer"},
    "jsonPath": {"0.title": "June at Porto Pim"}
  }
]
```

Each database rule needs a table and either an exact `count` or a boolean `exists`. Use `where` to match all supplied column values, including null. The runner opens a read-only connection to the test database and binds the values. It accepts no SQL fragments or external connection strings.

## Save values and test files

After registering the synthetic account in the starter, submit a real multipart upload. The server chooses a new key. The next case uses it to download and compare the original bytes.

```json
[
  {
    "method": "POST", "path": "/api/files", "status": 201, "csrf": true,
    "multipart": {
      "caption": "Tide sample",
      "file": {"filename": "sample.bin", "base64": "AP9WZWxveA0KgA=="}
    },
    "save": {"file": "key"}
  },
  {
    "method": "GET", "path": "/api/files/{{file}}", "status": 200,
    "expectHeaders": {"Content-Disposition": "attachment", "X-Request-ID": true},
    "base64": "AP9WZWxveA0KgA=="
  }
]
```

`save` maps each variable name to a JSON dot path. Names start with a letter or underscore and may also contain digits. Values must be integers or nonempty strings other than `.` and `..`. Captures become available only when all assertions pass. In a later `path`, each `{{name}}` is URL-encoded as one value. A missing variable fails the case before sending it.

Choose one of `body`, `form` and `multipart`. Set `"body": null` to send JSON null. Omit the field for an empty body. Multipart string values become text fields. A file object requires `filename` and exactly one of `text` or `base64`. Its optional `type` defaults to `application/octet-stream`. The filename is metadata. All fixture data is inline, so the runner never opens the supplied filename.

Run `python3 packages/vela-web/test_checks.py -v` for the runner's positive and negative checks.

## Parallel files and route coverage

Use `web test` to run only `tests.json`. Use `web suite` to include any `tests/*.json` alongside it. Each file has the same array format. Start with the notebook above and create a second file.

```sh
app=.build/check-book
mkdir -p "$app/tests"
cat > "$app/tests/list.json" <<'JSON'
[
  {"method":"GET","path":"/api/notes","status":200,"jsonCount":{"$":2}},
  {"method":"GET","path":"/notes/1","status":200,"contains":"Porto Pim"}
]
JSON
./vela web suite "$app" --jobs 2 --coverage .build/coverage.json --min-coverage 10
```

The [suite runner](../suite.py) compiles the app once. It starts a separate loopback server and a fresh migrated SQLite database per file. Cookies, uploaded files and saved variables are private to that file. Keep writes in the supplied storage directory because the app's source and views are shared. Use 1–8 concurrent files with `--jobs`. The default is one. A failed assertion stops its own file. Other files finish and results print in filename order after `tests.json`.

Coverage measures the fraction of declared method and path pairs matched by the [Vela router](../starter/router.vel). The denominator comes from the compiled `--routes` listing. For example, two different IDs count toward one `GET /notes/{id}` operation. A handler that returns 404 still counts. An unmatched path, a middleware rejection before dispatch, and the supervisor's `/up` endpoint contribute no hits. HEAD reaches the GET handler. Token requests and followed redirects contribute their own matches.

In testing mode the router reports the final matched pattern in `X-Vela-Test-Route`. Custom handlers can call `router.routeMatched(method, pattern)` after a match. Pass the effective method after any form override. The older `router.inspectRoute(pattern)` uses the incoming HTTP method. Earlier scaffolds need the current router hook. The report includes per-file status and match counts, total and covered operations, percentage, and each declared method and path with its hit count. It omits concrete request paths, inputs and cookies. Supply a new output file. The report is written even when the floor fails. `--min-coverage` accepts a percentage from 0 to 100 and checks the unrounded fraction. Route coverage does not measure source lines or branches.

## Source coverage

Use the full framework suite to measure Vela code across HTTP workers and isolated handlers. Select one or more imported modules by app-relative filename. Without a filter, the report includes all reachable app modules, including generated providers and installed packages. The standard library and native host are outside this report.

```sh
./vela web suite "$app" --jobs 2 --source-file main.vel --source-file controller.vel \
  --all-branches --source-coverage .build/source.json --lcov .build/web.info
```

Use a new file for each output. To enforce a floor in CI, add `--min-lines 70` or `--min-branches 60`. The runner writes the reports even if a floor fails. Thresholds use the exact fractions. A positive branch threshold fails if the selected files contain no measured decisions. Use `--coverage` and `--min-coverage` independently for the route inventory.

* A line counts when a statement starting on it executes. Blank lines, comments, declarations and continuation lines have no probes. If several statements share a line, the report gives the largest statement count on that line.
* Each `if`, `else if` and `while` condition has a true and a false outcome. The report includes the column so two decisions on the same line remain distinct. A failed `?` in a condition reaches its line without completing either outcome. Omit `--all-branches` for just these conditions.
* With `--all-branches`, `for` counts each iteration and each normal exit. For `&&` and `||` the runner counts the left operand’s true and false outcomes, preserving short-circuit evaluation. A `?` counts success and propagated failure separately. The JSON `kind` identifies each decision. Use the same mode for every run you compare because the branch denominator changes.
* A `match` adds no branches. Statements inside its arms count as lines, so an arm that never runs shows zero hits. An empty arm has nothing to count.
* The JSON report groups line counts and branch hits by filename. The LCOV report uses paths relative to the app directory. The inventory command never contributes hits.

The suite reads the checked module graph, uses the matching Vela parser to locate statements and builds a temporary instrumented copy. Test processes update shared counters as they run. The counters include work completed before an unexpected exit. Source coverage requires Rust and the matching compiler sources in the checkout. The normal build and release commands leave probes out of the executable. See the [regression tests](../test_source_coverage.py) and [package walkthrough](registry.md).

## Browser checks

Use Node with Playwright and its Chromium executable already installed. Make the `playwright` package available in your application or through `NODE_PATH`. Set `VELA_TEST_CHROMIUM` to use a compatible local executable. Browser checks are opt-in. The [browser runner](../suite_browser.cjs) uses a fresh browser context with a 375 × 720 viewport, blocks cross-origin requests, disables service workers and closes WebSockets. Continue to use trusted application code and synthetic data.

```sh
mkdir -p "$app/tests/browser"
cat > "$app/tests/browser/note.json" <<'JSON'
[
  {"visit":"/","visible":"#title"},
  {"fill":"#title","value":"Watch the tide"},
  {"click":"form button","contains":"Watch the tide"},
  {"click":"a[href='/notes/3']","path":"/notes/3","visible":"h1","contains":"Watch the tide"}
]
JSON
./vela web suite "$app" --browser --jobs 2
```

Each file in `tests/browser/*.json` has its own server, database and browser. Each step may visit a local path, fill one selector with a value, or click one selector. Use `status` with `visit` to change the expected final status from 200. Assert an exact local `path`, a `visible` selector or visible text using `contains`. A step can contain assertions alone. Uncaught page errors fail the test. Without browser fixtures `--browser` checks that `/` returns 200. The [frontend integration tests](frontend.md#reproduce-the-browser-checks) separately cover Inertia, SSR and Pusher.

## Framework CI

The [Web ARM64 workflow](../.github/workflows/arm64.yml) runs on pushes to `dev/0.8` or by manual dispatch. Each job tests one pinned Vela checkout with the Web revision under review. It builds the Linux adapters and runs the strict suite against disposable services. On Linux the Web host selects the reference compiler for native adapters. An explicit `VELA_DRIVER=self-hosted` still limits the launcher to its standalone subset.

From the checkout root run `python3 -B packages/vela-web/ci.py -v`. This is the package test command. Use `--list` to inspect the suites without running them. Both Apple Silicon macOS and GNU/Linux ARM64 run portable CLI, native parser, process pool, concurrent HTTP, handler isolation and deployment plan checks. Both also run `framework_tests.py` with the application and adapter suites when the full host is available. Linux checks for Clang and a modern `gnustep-config` on PATH. Use `--framework` to require the host or `--portable-only` to select the smaller subset. A strict integration run requires the full host unless the portable scope was selected explicitly. See [Linux prerequisites](https://github.com/xcrap/vela/blob/main/docs/linux.md) and [the transport build](https://github.com/xcrap/vela-http/blob/main/CONCURRENT.md#build-and-test). The multiplexed HTTP/2 isolation test uses two streams on one loopback socket. It runs on both platforms with the Python standard library. The portable native tests require llhttp. The compiler embeds the pinned Vela HTTP sources.

The [CI entry point](../ci.py) groups skipped checks by prerequisite. Any failed test exits nonzero. Add `--require NAME` repeatedly to fail on selected skips, or `--require-integrations` to fail on any skip in the platform's selected suites.

| Name | Runner setup |
| --- | --- |
| `deploy` | Native Linux ARM64, or the [Linux cross-build](https://github.com/xcrap/vela/blob/main/docs/linux.md) toolchain with a GNU ARM64 sysroot on a Mac |
| `databases` | [PostgreSQL and MariaDB fixtures](database.md#driver-checks). Requiring this sets `VELA_WEB_TEST_SERVERS=1`. |
| `mysql` | `VELA_TEST_MYSQL_HOME` for a private Oracle MySQL instance |
| `redis` | `VELA_TEST_REDIS_SERVER` for a TLS-enabled Redis executable |
| `clients` | [Frontend fixtures](frontend.md#reproduce-the-browser-checks) with `VELA_TEST_CLIENTS` |
| `browser` | Node and Playwright on `NODE_PATH`. Requiring this sets `VELA_TEST_BROWSER=1`. |
| `caddy` | `VELA_TEST_CADDY` for a local TLS proxy |
| `libsodium` | Homebrew libsodium or Debian `libsodium-dev` for encryption checks |

On Apple Silicon install Zig and prepare a GNU/Linux ARM64 sysroot with SQLite and llhttp. Install it at `~/.local/share/vela-sysroots/aarch64-linux-gnu` or set `VELA_LINUX_SYSROOT` to the directory containing `usr/`. An absolute `XDG_DATA_HOME` replaces `~/.local/share`. Setting `VELA_LINUX_SYSROOT` to an empty string disables automatic discovery. Use `--require deploy` to fail the run if the cross-build is skipped.

```sh
python3 -B packages/vela-web/ci.py --portable-only --require deploy
```

A manually triggered GitHub Actions job can run both platforms on preconfigured, trusted ARM64 runners. The example uses cached dependencies. It runs no benchmark or deployment.

```yaml
name: Vela Web checks
on: workflow_dispatch
permissions:
  contents: read
jobs:
  web:
    strategy:
      fail-fast: false
      matrix:
        system: [macOS, Linux]
    runs-on: [self-hosted, ARM64, "${{ matrix.system }}"]
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
          submodules: recursive
      - run: python3 -B packages/vela-web/ci.py --framework --require-integrations -v
```
