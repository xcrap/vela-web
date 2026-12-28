# Inertia starters

From the repository root, choose one of `react`, `vue` or `svelte`. The default HTML notebook needs no Node installation. The optional starters use Vite 8 and Inertia 3. Use a current Node version supported by Vite.

```sh
app=.build/client-notes
./vela web new "$app" --frontend vue
(cd "$app" && npm install && npm run build)
./vela web migrate "$app"
./vela web serve "$app"
```

Open [the board](http://127.0.0.1:8000/board). Switch between English and Portuguese. Add a note in another tab, then choose **Refresh notes**. The client requests only the notes field. Note links open the server-rendered detail view. Generated components live in `resources/`. Keep the generated lockfile and use `npm ci` for repeatable builds.

The [board controller](../starter/controller.vel) selects a locale and reads `lang/en.json` or `lang/pt.json`. `i18n.translate(locale, key)` rejects path syntax, checks the regional catalog, then the base language, then English. For example, `pt-PT` reads `pt-PT.json`, `pt.json` and `en.json` in order until the key is found. Both hyphen and underscore separate the language from its region. Catalog filenames are case-sensitive. Use exact top-level keys. Escape translated values in their output context. To render a trusted HTML catalog message with named fields, `i18n.message("pt-PT", "greeting", data)?` escapes values such as `{{user.name}}` before interpolation.

[Inertia pages](../starter/inertia.vel) receive a component name, JSON props object, locale, title and description. The initial document uses escaped head metadata and an inert page-data element. The adapter escapes less-than signs inside that element so a note containing closing script markup stays text. Subsequent visits use JSON and `Vary: X-Inertia`. Component-matched partial reloads filter top-level properties using `X-Inertia-Partial-Data` or `X-Inertia-Partial-Except`. The adapter includes the errors object and preserves the original URL and query. A stale asset version returns 409 and `X-Inertia-Location`.

The starter serves simple JavaScript and CSS names under `public/assets/` up to 4 MiB each. Symbolic links are rejected. `app.js` supplies the build version. Run `npm run build` after client edits and before `web release`. Without a compiled `app.js`, `/board` returns 404. The standard notebook remains available at `/`.

## Server rendering

Use `npm run build:ssr` for a matched client and server bundle. Serve with `VELA_SSR_NODE` set to the absolute path of a trusted Node executable. A production release includes `ssr/render.mjs` outside the public asset directory. Rebuild both bundles before packaging. The rendering process gets only the public page data on stdin. The native supervisor applies a three-second deadline and input and output limits of 16 KiB and 64 KiB. Server rendering starts a separate Node process per eligible initial visit. The default HTML app and subsequent Inertia JSON visits need no renderer.

The `X-Vela-SSR` response header reports `rendered` or `fallback` when rendering is configured. A missing executable, timeout, invalid response or size limit falls back to the client-side app. Both modes use the same head metadata. Use [head.vel](../starter/head.vel) for Open Graph, Twitter, canonical links and structured data.

## Props and translation

The [Inertia module](../starter/inertia.vel) exposes these [protocol](https://laravel.com/inertia/docs/the-protocol) features before `inertia.page` builds its response.

* `share(key, json)?` sets a shared prop. The page's explicit props take precedence. `flash(key, json)?` adds a flash value to this response.
* `deferred("total", "reports")?` declares a deferred prop. Only perform the expensive query when `requested("Dashboard", "total")` is true and add the result to the props document for that visit. The initial page tells the client which groups to request.
* `scroll("feed", pagination)?` adds pagination metadata and signals merge or prepend for `feed.data`. Pass JSON with `pageName`, `currentPage`, `nextPage` and `previousPage`. The adapter honors the client's reset header.
* `encryptHistory()?` and `clearHistory()?` set the corresponding page flags. The client library implements browser-history behavior.

`i18n.plural("pt", "notes", 2)?` uses the selected catalog's `notes.2` override if present, then `notes.other`. A missing translation falls back to the English catalog and its count rule. Use `{{count}}` for the integer. The starter includes English and European Portuguese examples. Integer rules also cover selected categories in `pt_BR`, `pt-BR`, `fr`, `pl`, `ru`, `uk`, `ar`, `cs`, `sk`, `ja`, `ko` and `zh`. Arabic supports `zero`, `one`, `two`, `few`, `many` and `other`. A regional request keeps its own plural rule when reading a base-language catalog. This is a limited set of integer choices. For more locales and fractional counts, extend the rules and test the relevant catalog.

## Reproduce the browser checks

[Adapter tests](../test_adapters.py) cover document escaping, partial reloads, stale versions and restricted assets. [Form and prop tests](../test_forms.py) cover deferred groups, resets and flash metadata. To include [browser checks](../test_browser.py), prepare three disposable Vite projects and local test dependencies. From the repository root, for a new scratch directory, run

```sh
export VELA_TEST_CLIENTS="$PWD/.build/web-clients"
for client in vue react svelte
do
  ./vela web new "$VELA_TEST_CLIENTS/new-$client" --frontend "$client"
  (cd "$VELA_TEST_CLIENTS/new-$client" && npm install)
done
(cd "$VELA_TEST_CLIENTS" && npm install --no-save playwright pusher-js && npx playwright install chromium)
export NODE_PATH="$VELA_TEST_CLIENTS/node_modules"
python3 -B -m unittest discover -s packages/vela-web -p test_browser.py
```

An existing Chromium executable can be selected with `VELA_TEST_CHROMIUM`. Each check rebuilds the client and renderer, opens an isolated loopback app, verifies server output without JavaScript, switches languages, refreshes a note with special characters, checks mobile overflow and receives a broadcast with the Pusher JS client. The browser test uses preinstalled packages and performs no installs.
