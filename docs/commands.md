# Web CLI

Run `./vela web --help` from the repository root. Add `--help` after a command to see its arguments. The full command set is available on Apple Silicon and [Linux ARM64](../LINUX.md). Use `./vela web --framework new APP` to select it explicitly or `./vela web --portable --help` for the [portable commands](../PORTABLE.md).

## Create and inspect

```sh
app=.build/catalog
./vela web new "$app"
./vela web routes "$app"
./vela web openapi "$app" -o .build/catalog-api.json
./vela web test "$app"
```

`new` and `scaffold` are aliases. Choose a directory that does not exist. Add `--teams` for [team management and an invoice ledger](teams.md). Use `--typed` to include [checked provider and middleware callbacks](development.md#typed-providers-and-middleware). Use `--frontend vue`, `--frontend react` or `--frontend svelte` to include an [Inertia board](frontend.md). The API description includes all compiled routes. Review it before publishing.

## List routes

In the full framework, `route:list` and `routes` run the compiled application's route listing. Both print the HTTP method and declared path separated by a tab, in declaration order. No migration or running server is required.

```sh
./vela web route:list "$app" --method get --path /api/notes
./vela web routes "$app" --method POST --method PUT --json
```

Method names are case-insensitive. Repeat `--method` to select several methods. The `--path` filter matches a literal, case-sensitive substring, including placeholders such as `{id}`. Both filters must match when combined. The list includes declared routes only. Implicit HEAD handling and the host's health check are omitted.

`--json` returns an array of objects such as `[{"method":"POST","path":"/api/notes"}]`. A search with no matches succeeds with an empty array or empty text. After building a release, use its own launcher, for example `.build/catalog-release/web route:list --path /api --json`.

## Generate an API

The [resource walkthrough](tooling.md) creates an editable Vela controller, a SQLite migration, six registered operations and an OpenAPI contract. The generator checks the current app for route conflicts. Review the migration and grant `books.manage` only to authorized users. Browser writes also require a CSRF token.

```sh
./vela web make:resource "$app" books
./vela web api:docs "$app" -o .build/books.html
./vela web api:client "$app" -o .build/client.vel
./vela web api:client "$app" -o .build/client.mjs
```

Open the HTML file locally to search operations and expand request and response schemas. Generated clients use caller-supplied credentials. Keep internal endpoint descriptions private.

## Check service integrations

Run [`./vela web providers:verify`](services.md#verify-local-providers) from the source checkout after provisioning the local tools. Pass `ai`, `search`, `storage`, `mail` or `sqs` to select one or more services. The command prints a JSON report and exits unsuccessfully if a requested check fails or lacks a prerequisite.

## Distribute a provider

Use `package:index CATALOG -o DIRECTORY` to [publish a static HTTPS catalog](providers.md#publish-an-https-catalog). Search with `package:search URL --sha256 DIGEST`. Use [`--token-env NAME` for private catalogs and `--cache DIR --offline`](providers.md#private-catalogs-and-offline-installs) to reuse verified downloads. The [install walkthrough](registry.md) covers selecting a provider, verifying its lock offline, testing imported Vela code and restoring a missing module. Use `package:update APP URL --sha256 DIGEST` to preview a new snapshot before applying it.

To extend an existing catalog, run `./vela web package:publish CATALOG --registry DIRECTORY`. The [registry publisher](registry.md#publish-a-registry) preserves published versions and writes a new pinned index for a static HTTPS server.

## Generate a typed service

```sh
./vela web package:new .build/catalog-providers/rates --service Rates --lifetime singleton
./vela web package:discover "$app" .build/catalog-providers
```

Review the local package before discovery. The [service container](providers.md#typed-services) generates Vela resolvers from declared dependencies. Choose `scoped` for one request (the default), `transient` for every resolution or `singleton` for one worker process.

## Generate a feature

These commands create new files in the catalog app. Names use lowercase snake case. A generator refuses to replace an existing file.

```sh
./vela web make:migration "$app" articles
./vela web make:model "$app" articles
./vela web make:controller "$app" articles
./vela web make:view "$app" articles
./vela web make:factory "$app" articles
./vela web make:job "$app" digest
```

Review the generated SQL, register the route in `main.vel` and register the job in `jobs.vel`. The CLI prints the next step for each generated file. Read about [bound queries and factories](database.md).

## Run locally

```sh
./vela web migrate "$app"
./vela web dev "$app" --port 8000 --inspect
```

Visit `/__vela` for [request inspection](tooling.md#inspect-a-request). The inspector is opt-in and disabled in production. `dev` watches sibling Vela files. A failed build leaves the last successful version running. Use `serve` to compile once. Pass `--port 0` to pick an available loopback port. To stop the server, press Ctrl-C.

## Test and update

The [suite runner](testing.md#source-coverage) accepts `--source-coverage OUT`, `--lcov OUT`, `--all-branches`, repeated `--source-file FILE` filters, `--min-lines PERCENT` and `--min-branches PERCENT`.

```sh
./vela web suite "$app" --jobs 2 --coverage .build/catalog-coverage.json
./vela web upgrade "$app"
```

[Run independent suites](testing.md) with separate databases. Add `--browser` for Playwright checks. [Review a scaffold update](tooling.md#refresh-an-existing-application) before adding `--apply`. For applications with local providers, use `package:verify` to check installed files and `package:update` to preview compatible versions from a reviewed directory.

## Build and release

```sh
./vela web build "$app" -o .build/catalog-server
./vela web release "$app" -o .build/catalog-release
```

`build` links the server executable. Run it from the app directory so it can find its templates. `release` bundles the server, private management commands, compiled assets, templates and migrations in a new directory. Read [Running a release](deployment.md) before starting a service.

## More commands

| Task | Commands and guides |
| --- | --- |
| Application | [`package:new`, `package:add`, `package:discover`, `package:list` and `call`](development.md), [`tick:work`](development.md#run-a-recurring-command) |
| Data | [`db:make`, `db:plan`, `db:migrate`, `db:status`, `db:rollback` and `db:seed`](database.md#migrations-and-seeds), [typed drafts](model-lifecycle.md#generate-typed-writes) with `db:model APP TABLE --writes` and schema verification with `db:check` |
| Workers | [`queue:push`, `queue:work`, `queue:cancel` and `queue:retry`](services.md#start-a-worker) |
| Batches | [`batch:start`, `batch:add`, `batch:after`, `batch:status`, `batch:retry` and `batch:cancel`](services.md#job-batches-and-chains) |
| Schedules | [`schedule:add`, `schedule:at`, `schedule:list`, `schedule:run` and `schedule:work`](services.md#calendar-jobs) |
| Workflows | [`workflow:start`, `workflow:resume` and `workflow:status`](services.md#durable-workflows) |
| Packages | [`package:verify`, `package:restore` and `package:update`](providers.md) |
| SQS | [Bulk submission](services.md#sending-several-sqs-jobs) with `queue:push-many`, [local scheduling](services.md#schedule-long-sqs-delays) with `queue:scheduled`, `queue:unschedule` and `queue:resolve`, and [dead-letter recovery](services.md#recovering-failed-sqs-jobs) with `queue:redrive`, `queue:redrive-status` and `queue:redrive-cancel` |
| Traces | [`traces:status`, `traces:forward` and `traces:replay`](logging.md#durable-trace-outbox) |
| SQLite recovery | [`db:snapshot`, `db:verify` and `db:restore`](snapshots.md) |
| Release selection | [`deploy:switch` and `deploy:rollback`](deployment.md#switch-between-running-releases) |
| Linux ARM64 | [`deploy:plan` for portable and concurrent apps](../PORTABLE.md#gnulinux-arm64-deployment-plan) |
| Account keys | [`auth:rewrap` for confirmed and pending authenticator secrets](auth.md#rotate-the-application-key) |
| Operations | [`key:generate`, `service:plan` for systemd or launchd, and `start`](deployment.md) |
