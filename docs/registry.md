# Install a remote package

Add a reading time estimate to a new notebook. This example uses a small [Vela module](../registry/reading/reading.vel) published with these guides. The CLI downloads the version you select and verifies its contents before changing the project.

## Check the catalog

Run these commands in the repository root with the [framework installed](start.md). The public catalog needs no account or access token.

```sh
app=.build/reader
index=https://xcrap.github.io/vela/web/packages/index.json
pin=a6e0e5e8cc0ac3db2e344df22e077aa0f3c818670771c1174b3273c3e8000637
./vela web --framework new "$app"
./vela web package:search "$index" --sha256 "$pin"
```

Look for `reading 1.0.0`. The pin is a SHA-256 digest of the published index. For a real dependency, review the source and obtain this digest through a channel you trust. A digest identifies specific bytes. It cannot tell you whether code is safe to run.

## Install and verify

```sh
./vela web package:add "$app" "$index" --sha256 "$pin" --provider reading --version 1.0.0 --cache "$app-packages"
./vela web package:verify "$app"
```

Check the changes in `reading.vel`, `providers.vel`, `providers.json` and `providers.lock`. The installer creates a sibling cache for this app. The verification step runs offline. Keep the files together in version control.

## Use the module

In `main.vel`, add `import reading` alongside the imports. Inside `dispatch`, insert this route immediately after `r = router.start(request)`.

```vela
r = router.get(r, "/reading/{title}")
if r.matched {
    title = router.param(r, "title")
    minutes = reading.minutes(title)
    return web.data(200, "{\"minutes\":" + text(minutes) + "}")
}
```

The function counts words separated by ASCII whitespace and rounds up at 200 words per minute. It accepts plain UTF-8 text. An empty string takes zero minutes. Use the same function on a stored article body to estimate a longer read.

## Exercise the new route

```sh
mkdir -p "$app/tests"
cat > "$app/tests/reading.json" <<'JSON'
[
  {"method":"GET","path":"/reading/June%20at%20Porto%20Pim","status":200,"json":{"minutes":1}}
]
JSON
./vela web suite "$app" --jobs 2 --source-file reading.vel --source-coverage .build/reading.json
```

The [source report](testing.md#source-coverage) shows which statements and conditions ran inside the package. Choose a fresh output path on each run.

## Restore a missing file

If the installed module goes missing, recover the original bundle from the local cache using its locked digest. This command leaves modified files alone and refuses a different source URL.

```sh
./vela web package:restore "$app" "$index" --provider reading --cache "$app-packages" --offline
./vela web package:verify "$app"
```

If the object is missing from the cache, remove `--offline` to fetch it again.

## Publish a registry

`package:publish` creates or extends a local registry directory. Afterwards, copy the directory to any static HTTPS host.

```sh
./vela web package:publish packages --registry .build/registry
```

The source is a single provider folder or a folder of provider folders, as with `package:index`. On each run the command adds only the versions that are new and prints the SHA-256 of the new `index.json`. The registry holds these files:

- `<sha256>.json` holds one package archive, containing its manifest and text files.
- `index-<sha256>.json` holds one release catalog. Pin its URL to keep an install on that exact release.
- `index.json` is the newest catalog. `index.sha256` holds its digest in `shasum -c` format.
- `releases.json` lists each release and the versions it added.

Archives and release catalogs are written once and never replaced. If you publish a version again with the same content, nothing changes. If the content differs, the command stops without writing anything. Give the change a new version. Before writing, the command checks that each referenced archive still matches its digest. It also refuses to continue if `index.json` was changed by hand or is a link. The newest files move into place only after the archives they reference are complete. A lock prevents two publishes from running at once on the same directory. To add version history to a directory built by `package:index`, run `package:publish` on it.

The [catalog limits](providers.md#publish-an-https-catalog) apply across releases. Existing and new archives together may total up to 32 MiB. Publishing an unchanged version counts its archive once.

If publication stops after replacing `index.json`, run `package:publish` again. The publisher checks the immutable catalogs and their recorded additions, then completes the interrupted release before appending any new versions. The initial `package:index` catalog also gets its own history entry when adopted. If an older catalog is missing or its bytes changed, restore it from a trusted copy before continuing.

Upload new archives and release catalogs first, then `index.json`, `index.sha256` and `releases.json`. Never delete published files, because existing locks still refer to them.

See [private catalogs and offline installs](providers.md#private-catalogs-and-offline-installs) for cache handling and [publishing an HTTPS catalog](providers.md#publish-an-https-catalog) for the upload order, trusted origins, private certificate authorities and version updates.
