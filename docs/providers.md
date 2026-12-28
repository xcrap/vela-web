# Local provider updates

A provider can contain executable Vela code and SQL. Read the source and migration files in a local directory you trust. The commands below inspect local manifests and copy files. They never fetch packages or run installation scripts.

For [provider registration and configuration](development.md#providers-and-configuration), start with `package:new`, `package:add` or `package:discover`. Keep the installed files, generated `providers.vel`, `providers.json` and `providers.lock` together in version control.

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
