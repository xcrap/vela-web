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

If the object is missing from the cache, remove `--offline` to fetch it again. See [private catalogs and offline installs](providers.md#private-catalogs-and-offline-installs) for cache handling and [publishing an HTTPS catalog](providers.md#publish-an-https-catalog) for the upload order, trusted origins, private certificate authorities and version updates.
