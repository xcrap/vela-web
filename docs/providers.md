# Providers and the service container

A provider can contain executable Vela code and SQL. Review the code and migrations before you use them. A local directory keeps installation offline. A pinned HTTPS index lets a team distribute the same reviewed packages. Neither workflow runs install scripts.

For [provider registration and configuration](development.md#providers-and-configuration), start with `package:new`, `package:add` or `package:discover`. Keep the installed files, generated `providers.vel`, `providers.json` and `providers.lock` together in version control.

## Typed services

The [Laravel Rust service container](https://laravel.com/rust/docs/container) and [context](https://laravel.com/rust/docs/context) describe lazy services and request-local state. Vela generates ordinary, statically checked calls during package installation. The compiler checks the factory arguments, results and handler types. Discovery reads manifests without loading provider code.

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

### Discover a service from its factory

For a local package, set `"service": "auto"` in `vela-web.json`. Keep the dependency version constraints in `requires`. Discovery reads one ordinary `fn resolve(... ) -> Result<Quote>` signature from the provider module. It infers the service record and the injection order from qualified parameters such as `table: rates.Rates`. The resolver checks each dependency's record type when choosing versions. Unused requirements stay available without being injected.

A leading `web.Request` argument makes the service scoped when it defines both `encodeService` and `decodeService`, or transient when it defines neither. A factory without a request must define both codecs and produces a singleton. Declare a service explicitly for other conventions. Discovery accepts regular files up to 1 MiB, never executes the module and writes ordinary explicit metadata into locks and published catalogs. The compiler checks the generated calls. The [discovery tests](../test_provider_discovery.py) cover incompatible versions, incomplete codecs and catalog round trips.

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

## Publish an HTTPS catalog

The [index builder](../provider_catalog.py) creates ordinary JSON files that can be served by a static HTTPS host. Start with one package directory or a parent containing one directory per package version.

```sh
./vela web package:new .build/team-catalog/rates --service Rates
./vela web package:index .build/team-catalog -o .build/registry
```

Choose a new output directory. Review the files, then upload the digest-named objects first and `index.json` last. Keep existing objects available for applications pinned to older versions. The index command prints its SHA-256 digest. Give consumers that digest through a trusted channel, such as a reviewed deployment manifest. A digest from the same untrusted download provides no independent evidence of who approved the package.

A bundle contains the normalized provider manifest and the supported UTF-8 module, view, language and migration files. Each object lives beside the index at `<sha256>.json`. Nothing in a manifest can redirect a download. The limits are 128 versions, a 1 MiB index, 256 files and 4 MiB per object, and 32 MiB of objects per catalog. Preserve the exact bytes when publishing.

## Install from HTTPS

Use the full URL to the index. Set `INDEX_SHA256` to the approved 64-character lowercase digest. Replace the example hostname and `APP` with the registry and application you use.

```sh
index=https://packages.example.org/web/index.json
./vela web package:search "$index" --sha256 "$INDEX_SHA256"
./vela web package:add APP "$index" --provider rates --version '^1.0.0' --sha256 "$INDEX_SHA256"
./vela web package:list APP
./vela web package:verify APP
```

`package:search` lists provider names, versions and object digests without downloading packages. `package:add` selects the named provider and its transitive dependencies, trying newer compatible versions first. Omit `--version` to consider every version. This option filters the initial selection only. It does not constrain a later explicit update. Existing dependencies stay pinned during installation. To register every new provider from a curated catalog, use `./vela web package:discover APP "$index" --sha256 "$INDEX_SHA256"`.

The [download client](../provider_remote.py) uses verified HTTPS. For a private CA, add `--ca-file PATH` to each network command. The URL must have a plain path with no credentials, query, fragment or percent escapes. Redirects and compressed responses are rejected. The client checks the index digest before selecting versions and each object digest before reading its files. The app changes only after every selected package passes validation. A provider can execute code when the application runs. Review your app diff before compiling or running migrations.

### Private catalogs and offline installs

For an authenticated catalog, set a read-only token in the CLI environment through your secret manager. Pass the environment variable name with `--token-env`. Use an HTTPS URL you trust. The client sends the bearer token to that host for the requested index and its sibling objects. It refuses redirects. The token stays out of command arguments, provider locks and cache filenames. Keep it out of the web server environment.

```sh
cache=.build/team-packages
./vela web package:add APP "$index" --provider rates --sha256 "$INDEX_SHA256" \
  --cache "$cache" --token-env TEAM_PACKAGES_TOKEN
./vela web package:search "$index" --sha256 "$INDEX_SHA256" --cache "$cache" --offline
./vela web package:restore APP "$index" --cache "$cache" --offline
```

`--cache DIR` stores verified index and package JSON in a [local directory](../provider_cache.py) outside the app. Each file is named by its SHA-256 digest and checked on every read. A cache holds **source code**. Use a private directory per trust boundary. Anyone with read access can use the cached bytes, including after a token expires. Clear the directory when withdrawing access.

With `--offline`, commands make no network requests and require `--cache`. Omit `--token-env` and `--ca-file`. Search caches just the index. Add, discover and update also cache the bundles they fetch. To prepare another machine, copy the populated directory through a trusted channel. A missing object fails offline. A corrupt file fails even online. Inspect it, remove that cache entry and repeat the pinned online command. The [registry walkthrough](registry.md) exercises offline recovery.

## Update and restore HTTPS packages

Keep the exact URL recorded in `providers.json` and supply the reviewed digest of the new index in `NEXT_SHA256`.

```sh
./vela web package:update APP "$index" --sha256 "$NEXT_SHA256"
./vela web package:update APP "$index" --sha256 "$NEXT_SHA256" --apply
./vela web package:restore APP "$index"
./vela web package:verify APP
```

The first command previews changed paths and hashes. The second applies the same pinned catalog after checking local files and migration history. An update from one URL cannot replace a local provider or one from a different URL. Install any new dependencies separately before upgrading.

Restore reads the locked index URL and object digests in `providers.json`, whose checksum is in `providers.lock`. It only fetches objects needed to repair missing files at the URL you explicitly supply. This works even after the index changes or disappears. For mixed sources, restore from each relevant URL or local directory and finish with the offline `package:verify` command. Recover a damaged or missing registry and lock from version control first. The [HTTPS tests](../test_provider_remote.py) exercise this workflow with a private test CA and loopback server.

An app can accumulate locked objects across multiple releases of the same catalog. If a repair would exceed the download limit, run `./vela web package:restore APP "$index" --provider rates` to fetch only the missing files for that locked provider. Repeat for other names from `package:list` and finish with `package:verify`. The filtered repair does not download dependencies or select new versions.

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
