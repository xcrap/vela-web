# Local providers and the service container

A provider can contain executable Vela code and SQL. Read the source and migration files in a local directory you trust. The commands below inspect local manifests and copy files. They never fetch packages or run installation scripts.

For [provider registration and configuration](development.md#providers-and-configuration), start with `package:new`, `package:add` or `package:discover`. Keep the installed files, generated `providers.vel`, `providers.json` and `providers.lock` together in version control.

## Typed services

The [Laravel Rust service container](https://laravel.com/rust/docs/container) and [context](https://laravel.com/rust/docs/context) describe lazy services and request-local state. Vela generates ordinary, statically checked calls during local package installation. The compiler checks the factory arguments, results and handler types. Discovery reads manifests without loading provider code.

Start with a worker-wide rate table and a request-specific price quote.

```sh
./vela web package:new .build/catalog/rates --service Rates --lifetime singleton
./vela web package:new .build/catalog/quote --service Quote
```

In `.build/catalog/quote/vela-web.json`, declare that the quote depends on rates.

```json
{
  "provider": "quote",
  "version": "1.0.0",
  "requires": {"rates": "^1.0.0"},
  "service": {"type": "Quote", "lifetime": "scoped"}
}
```

Add `import rates` at the top of `quote.vel` and replace its generated `resolve` function. Leave the other functions in place.

```vela
fn resolve(request: web.Request, table: rates.Rates) -> Result<Quote> {
    return success(Quote(table.label + " " + request.path))
}
```

Run `./vela web package:discover APP .build/catalog`. Add this route inside the app's `dispatch`, after `r = router.start(request)`.

```vela
r = router.get(r, "/quote")
if r.matched {
    return providers.inject_quote(request, fn[](price) {
        return web.html(200, escapeHtml(price.label))
    })
}
```

Run `./vela web migrate APP`, then `VELA_CONFIG_RATES=EUR ./vela web serve APP`. Visiting `/quote` returns `EUR /quote`. To inspect errors in application code, call `providers.resolve_quote(request)` directly and handle its `Result<quote.Quote>`. The injection wrapper returns a generic 503 on failure and skips the handler.

### Factory and lifetime rules

| Lifetime | Factory parameters | Reuse |
|---|---|---|
| `scoped` (default) | Request, then dependencies | Until the active HTTP request ends |
| `singleton` | Singleton dependencies only | Until this worker process exits |
| `transient` | Request, then dependencies | A fresh result on every resolution |

Each package exports one optional typed service. The generator injects all `requires` entries by provider name in alphabetical order. Set `"inject": ["rates", "tax"]` inside `service` to choose a subset and argument order. Use `"inject": []` for dependencies needed only during registration. Injected providers must have a typed service. The resolver rejects cycles and incompatible lifetimes. To call a singleton directly, use `providers.resolve_rates()` or `providers.inject_rates(handler)`.

The first successful resolution of a cached service stores up to 16 KiB of text. Later lookups reconstruct a Vela value. When changing a record, update its generated `encodeService` and `decodeService` functions to round-trip every field. Keep connection handles and mutable resources outside these immutable snapshots. A transient provider needs no codec. Singleton factories and codecs must use only application-wide data. Never read credentials, identity, headers or tenant state from the active request in these functions. Workers and hosts have independent caches.

For tests, `providers.replace_rates(rates.Rates("fixture"))?` overrides a cached service in the active request. Replacements invalidate local dependent snapshots and isolate all subsequent singleton resolutions from the worker cache until the request ends. A failed factory does not populate the cache.

The starter calls every provider's `register() -> Result` before request middleware, dependencies first. Set the top-level manifest property `"boot": true` to call that provider's `boot() -> Result` after **all** registrations succeed. Both phases run per HTTP request. Keep expensive work in lazy factories. Console commands, jobs and route inspection skip request registration. See [the compiled example tests](../test_container.py) for the full lifecycle.

## Preview and apply

For an app with `billing` installed, point the updater at a directory containing the replacement's `vela-web.json` and `billing.vel`.

```sh
./vela web package:verify APP
./vela web package:list APP
./vela web package:update APP ./reviewed/billing
./vela web package:update APP ./reviewed/billing --apply
./vela web package:verify APP
./vela web test APP
```

The first update command prints the old and new versions, paths and SHA-256 digests of changed files, boot order and proposed lock digest. It leaves the app untouched. Review the files in the local directory and keep it unchanged until applying. The second command recalculates the plan from disk, stages the provider files, registry and lock together, then verifies installed checksums. The publisher restores replaced files if a write fails. Perform updates in a development checkout before deploying the rebuilt app.

A new migration must sort after the app's existing SQL migrations, both on installation and during updates. The update command never runs migrations. Test the changes on a separate database, then use `./vela web migrate APP` when ready.

## Update related providers together

An update directory can instead contain up to 128 direct subdirectories with manifests. For example, a catalog might contain these two files and their matching modules.

```text
reviewed/money-2/vela-web.json     {"provider":"money","version":"2.0.0"}
reviewed/billing-3/vela-web.json   {"provider":"billing","version":"3.0.0","requires":{"money":"^2.0.0"}}
```

Run `./vela web package:update APP ./reviewed` to preview both. Every installed provider with a newer version in this catalog participates in the update. The resolver tries newer candidates first, checks requirements in both directions and registers dependencies before dependents. Other installed versions stay pinned. Catalog entries for uninstalled providers are ignored. Review and add any new dependency separately.

If the current billing provider requires `money` version `^1.0.0`, updating only `money` to 2.0.0 fails. Supply a compatible billing replacement in the same catalog or choose a supported 1.x money version. An unsatisfied requirement or dependency cycle stops the entire update.

## Files and recovery

* The updater checks every file against `providers.lock`. Resolve local edits or missing files before updating. For missing files, `./vela web package:restore APP ./reviewed` requires the locked versions under that catalog and refuses to replace modified files.
* A replacement must keep every installed path, including sibling modules, templates, translations and unchanged SQL migrations. It can add files in the supported locations. Conflicts with application files, other providers, symlinks or earlier migrations stop the plan.
* Changing the contents of the same version or requesting a downgrade directly is rejected. Publish a new version for revised content.
* New installations record file ownership in the generated registry. If a legacy lock cannot identify the owner of each file, supply the original locked packages alongside their replacements in a reviewed catalog. Their bytes must match the lock before the updater can establish ownership.

Run `python3 packages/vela-web/test_provider_update.py` for the integrated CLI, resolver, rollback, migration, ownership and integrity checks.
