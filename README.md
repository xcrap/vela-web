# Vela Web

## Workspace checkout

This repository is pinned at `packages/vela-web` in the [Vela workspace](https://github.com/xcrap/vela). Build and test from the workspace root so the compiler and shared fixtures match.

```sh
git clone --recurse-submodules https://github.com/xcrap/vela.git
cd vela
git -C packages/vela-web switch -c my-change
```

For an existing workspace, run `git submodule update --init --recursive` before starting work. Commit changes inside this repository first, then update the workspace pin when the integration tests pass.

Vela Web runs full MVC applications on Apple Silicon and [GNU/Linux ARM64](LINUX.md). Routes, middleware, models, validation, templates and jobs live in `.vel` files. The [starter notebook](starter/) has a shared notes feed, a JSON API, account registration and private binary uploads. The native HTTP listener dispatches each handler to a supervised worker. The supervisor replaces a failed worker and returns a generic error if headers have not been sent. A failing stream closes early.

See the [Vela Web homepage](https://xcrap.github.io/vela/web/) and [searchable guides](https://xcrap.github.io/vela/docs/web/). For a deployment, read [Running a release](docs/deployment.md) and [Laravel Rust feature coverage](docs/coverage.md). The reference deployment runs behind a trusted HTTPS proxy on one host. The full framework, portable and concurrent starters have integration tests on both platforms. The framework is still under development.

## Upgrading an existing project

Run `./vela web migrate APP` before restarting web and queue workers. Applications that use Redis queues also need `./vela web queue:install APP` to update the shared functions. Existing projects keep their own Vela modules. Review the [upgrade plan](docs/tooling.md) and bring in any modules you want to use, including new imports. The [support table](docs/coverage.md) links to the regression tests and lists service limits.

## Work with the framework

- [Set model policies and timestamps](docs/model-lifecycle.md), [register searchable models](docs/search-profiles.md), [route replica reads](docs/database.md#session-pools-and-read-replicas) and [pull rows asynchronously](docs/database.md#pull-rows-from-a-future).
- [Install a Slack bot in customer workspaces](docs/slack-apps.md), [run scoped Redis operations](docs/redis-data.md), [register AI tools](docs/ai-tools.md) and [transfer large S3 objects](docs/storage-streams.md).

- [Veto a model change](docs/database.md#model-hooks-and-deleting-by-id), [bind a nested route](docs/database.md#bind-a-parent-and-child-before-a-route-handler) or [filter and sort search results](docs/database.md#filter-sort-and-load-related-search-results).
- [Refresh embeddings after commit](docs/database.md#refresh-embeddings-after-commit), [combine keyword and vector rankings](docs/database.md#combine-keyword-and-vector-rankings), [group Slack controls](docs/services.md#slack-layouts-and-threads) or [reply from a queued job](docs/services.md#reply-from-a-queued-slack-job).
- [Read current models in search order](docs/database.md#return-current-models-in-search-order), [backfill an index](docs/database.md#repair-and-backfill-the-search-index), [reply to Slack actions](docs/services.md#reply-to-a-slack-action) or [stop an async scan early](docs/database.md#visit-one-model-at-a-time).
- [Refresh parents after child writes](docs/search-relations.md), [restore deleted records](docs/soft-deletes.md) and [synchronize joined updates](docs/search-joined.md).
- [Configure hosted indexes](docs/search-setup.md) or [connect an embedding provider](docs/embedding-providers.md).
- [Rank full-text results](docs/local-search.md), [filter Algolia results](docs/algolia-queries.md) and [capture bulk writes](docs/search-bulk.md) or [model futures](docs/search-futures.md).
- [Bind Slack controls to records and route signed selections to jobs](docs/slack-controls.md).
- [Queue search updates durably](docs/database.md#durable-search-outbox), [handle Slack actions on SQLite or Redis](docs/services.md#slack-interactions) or [scan model pages in either direction](docs/database.md#process-matching-rows-in-batches).
- [Query models concurrently](docs/database.md#asynchronous-model-queries), [commit a batch atomically](docs/database.md#atomic-model-batches) or [verify five local providers](docs/services.md#verify-local-providers).
- [Read two independent queries concurrently](docs/database.md#database-futures) or [update a target from a filtered source](docs/database.md#update-from-another-table).
- [Validate a form before submission](docs/http.md#nested-forms-and-live-validation), [stream a JSON array](docs/http.md#stream-a-json-array) and [refresh a live prop](docs/frontend.md#live-props).
- [Schedule a calendar job](docs/services.md#calendar-jobs), [recover a dead-letter queue](docs/services.md#recovering-failed-sqs-jobs) and [forward stored spans](docs/logging.md#durable-trace-outbox).
- [Send Slack blocks](docs/services.md#slack-notifications), [queue a Resend template](docs/services.md#published-resend-templates), [configure S3 encryption](docs/cloud.md#server-side-encryption) or [use Gemini images](docs/services.md#generate-an-image-with-gemini).
- [Rank vector search results](docs/database.md#rank-stored-embeddings), [group Redis commands](docs/services.md#redis-data-structures) or [repeat an isolated command](docs/development.md#run-a-recurring-command).
- [Publish an immutable provider version](docs/registry.md#publish-a-registry) or [delegate a bounded AI task](docs/services.md#agent-steps-and-delegation).

## Choose the application

| Project | Command | Supported host |
| --- | --- | --- |
| [Framework starter](starter/) with accounts, providers, jobs, files and templates | `./vela web --framework new APP` | Apple Silicon macOS and [Linux ARM64](LINUX.md) |
| [Concurrent notebook](PORTABLE.md#concurrent-starter) with `http.run`, isolated handlers and SQLite routes | `./vela web new APP --concurrent` | Apple Silicon macOS and Linux ARM64 |
| [Portable notebook](PORTABLE.md) with Python transport and compiled SQLite handlers, or the native pool with `--native` | `./vela web --portable new APP` | Apple Silicon macOS and Linux ARM64 |

On Linux, install the [native framework libraries](LINUX.md) first. A plain `web new` falls back to the portable starter if Clang or a compatible `gnustep-config` is missing. Portable projects have a `.vela-portable` marker. Keep it when moving an app. Run `./vela web --portable --help` to see the portable commands. The [server benchmarks](bench/README.md) continue to use [example/](example/) and the portable [llhttp worker](native/README.md) for all three languages. The [Linux guide](https://github.com/xcrap/vela/blob/main/docs/linux.md) covers cross-building that worker.

## Run the notebook

Install the [native adapter toolchain](https://github.com/xcrap/vela/blob/main/docs/bootstrap.md#legacy-compiler), including Rust. Vela Web uses the legacy compiler for framework, portable and concurrent apps in a 0.9 workspace. It selects the driver only for its compiler processes and respects an explicit `VELA_DRIVER` choice.

Use the [Vela toolchain](https://github.com/xcrap/vela/blob/main/README.md) with Python 3.9 or newer. The default app uses the system SQLite library and needs no Python package installation. Run these commands from the workspace root with a new directory.

```sh
app=.build/field-book
./vela web --framework new "$app"
./vela web routes "$app"
./vela web test "$app"
./vela web migrate "$app"
./vela web serve "$app" --port 8000
```

Open [the notebook](http://127.0.0.1:8000/). Add a note, open it and inspect **View JSON**. Follow **Private files** to register a synthetic account, upload a small file, download it and sign out. On loopback, anyone can read and add notes. In production, the shared feed is public and writes require sign-in. Files belong to individual accounts.

```sh
curl -i http://127.0.0.1:8000/api/notes \
  -H 'Content-Type: application/json' -d '{"title":"Sunset at Capelinhos"}'
curl http://127.0.0.1:8000/api/notes
```

`new` and `scaffold` are aliases. Choose a directory outside `.build` for projects you intend to keep. Other commands default to the current directory. Use `--port 0` for a free port. Use `./vela web dev "$app"` to watch Vela files. The last successful build keeps running while you fix a compile error. Templates reload on the next request. Stop with Ctrl-C.

Choose `./vela web new APP --teams --typed` for [team invitations, permissions and an invoice ledger](docs/teams.md) with [checked dependency injection and middleware callbacks](docs/development.md#typed-providers-and-middleware). Use `./vela web dev APP --inspect` with synthetic data to inspect requests at `/__vela`. The [resource walkthrough](docs/tooling.md) adds six API routes, local documentation and Vela and JavaScript clients.

The checked-in [framework starter](starter/) runs in place too. From `packages/vela-web` run `../../vela web test starter` or `python3 framework_tests.py`.

## Build a feature

| Guide | What it covers |
| --- | --- |
| [Get started](docs/start.md) | Create a notebook, add a route and test its response |
| [Web CLI](docs/commands.md) | Common source, testing and deployment commands |
| [Running a release](docs/deployment.md) | Build, migration, TLS proxy, supervision, health, error isolation and recovery |
| [Resources and tools](docs/tooling.md) | Checked route handlers, generated controllers, local inspector, API reference and clients, framework upgrades |
| [Providers and services](docs/providers.md) | Typed service injection, service lifetimes, private HTTPS catalogs, pinned digests, offline installs and update plans |
| [Install a remote package](docs/registry.md) | Add the reading time module from the public catalog, test a route and restore the module offline |
| [Teams](docs/teams.md) | Owner, admin and member roles, invitations, invoices, jobs and private uploads |
| [SQLite recovery](docs/snapshots.md) | Consistent snapshots, integrity checks and restoration to a fresh path |
| [Application development](docs/development.md) | Package discovery, typed callbacks, OpenAPI, request scope, commands, cancellable HTTP handlers and parallel Vela providers |
| [Frontend starters](docs/frontend.md) | Inertia with React, Vue or Svelte, server rendering, deferred props and translation catalogs |
| [Testing](docs/testing.md) | Parallel HTTP fixtures, named sessions, database checks, uploads, browser actions, route, line and branch coverage, LCOV and CI |
| [Dates and strings](docs/utilities.md) | Formatting, time zones, test clocks, deterministic lottery draws, Unicode, identifiers and synthetic fixtures |
| [Logging](docs/logging.md) | Application events, levels, request context and redaction |
| [HTTP and views](docs/http.md) | Wildcards, nested resources, middleware, query parameters, cookies, validation rules, escaped templates, uploads, streamed responses and WebSockets |
| [Accounts](docs/auth.md) | Browser sessions, CSRF, permissions, API tokens, throttling, authenticator apps, linked social accounts, recovery, signed URLs and encryption |
| [Models and databases](docs/database.md) | Filtered joins and unions, group totals, relationship filters, atomic upserts, pagination and choosing SQLite, PostgreSQL, MySQL or MariaDB |
| [Cloud files](docs/cloud.md) | Named local disks, S3-compatible multipart uploads, signed URLs and streaming downloads |
| [Background services](docs/services.md) | Job batches, chains, workflows, calendar jobs, cache refresh, Redis Cluster, SQS, multi-channel notifications, model conversations, vectors and media |

A new project contains editable sibling modules. For example, put the following inside `dispatch` in [main.vel](starter/main.vel) before the final `routes.finish` call.

```vela
r = router.get(r, "/hello/{name}")
if r.matched {
    name = router.param(r, "name")
    return web.html(200, "<h1>Hello " + escapeHtml(name) + "</h1>")
}
```

Use `./vela web --help` for every command. These generators create one file each, refuse overwrites and print the registration steps. Names use lowercase snake case.

```sh
./vela web make:migration "$app" articles
./vela web make:model "$app" articles
./vela web make:controller "$app" articles
./vela web make:view "$app" articles
./vela web make:job "$app" digest
./vela web make:factory "$app" articles
```

Register routes in `main.vel` and jobs in [jobs.vel](starter/jobs.vel). Review generated SQL before applying it. Web libraries are copied into a new app, so package updates leave existing applications unchanged. For projects from the earlier Python bridge, scaffold a fresh app and port the application's routes, controllers, models and custom migrations. Keep the original data backed up.

## Database and tests

Add numbered UTF-8 SQL files under [migrations/](starter/migrations/). `web migrate` applies pending files in filename order, in one transaction. It records file names and checksums in `_migrations`. The runner owns transaction control. Editing, removing or reordering applied files stops migration. The local database lives in `storage/app.sqlite3`. Serving requires an up-to-date database. The optional `db:setup` command initializes the notebook table on the selected external server. Sessions default to SQLite. [Shared authentication](docs/auth.md#shared-authentication) moves identity and session state to PostgreSQL. Outboxes and private uploads remain local. The [Redis driver](docs/services.md) can coordinate queues, schedules, workflows and feature flags across hosts.

`web test` builds the app once, migrates a fresh temporary database and runs [tests.json](starter/tests.json) in order over loopback HTTP. Each case needs `method`, `path` and expected `status`. Use `body` for a JSON object and `headers` for request headers. Check response content with `json`, `contains` or `location`. Cookies persist between cases. Setting `"csrf":true` requests a fresh token before dispatch. The test server drops inherited `VELA_*` settings, including database credentials.

Run `python3 -B -W error packages/vela-web/ci.py -v` from the workspace root. Use `--require-integrations` on a fully provisioned runner to fail on any skipped test. See [Testing](docs/testing.md) for the setup and platform split. The [database](docs/database.md) and [services](docs/services.md) guides describe optional disposable server tests. The default suite also exercises a local Redis protocol fixture and a TLS mail fixture. No external email is required.

## Native build and limits

```sh
./vela web build "$app" -o .build/field-book-server
(cd "$app" && ../field-book-server --serve 8000 "$PWD/storage/app.sqlite3")
```

[build.py](build.py) invokes `vela asm` and Clang. It links Apple frameworks on macOS or the [GNUstep host](LINUX.md) on Linux. The linked [host](native/server.m) accepts concurrent connections and calls the compiled Vela entry point once per request. `web.request()` and `web.send()` access the active worker's request and response. HTTP data never passes through process arguments. Run the binary from the application directory so it can find `views/`. Use `web build` for linking native adapters. For a direct source check in Vela 0.9, run `VELA_DRIVER=legacy ./vela check "$app/main.vel"` from the workspace. Use the same prefix for `./vela map "$app/main.vel" --json`.

Python handles project generation, building, migration management, the test client and service commands. `web serve` replaces the launcher process with the native executable. Background workers run their own job process per attempt.

`serve` and `dev` bind to loopback. Portable and concurrent projects have a separate [Linux deployment plan](PORTABLE.md#gnulinux-arm64-deployment-plan) with systemd and Docker files. Keep development accounts synthetic. For a relocatable bundle use `./vela web release "$app" -o .build/field-book-release`. Its `web` launcher manages migrations, background workers and a private production listener. Review [the deployment guide](docs/deployment.md) before exposing any application.

## License

Vela Web is available under the [MIT License](LICENSE).
