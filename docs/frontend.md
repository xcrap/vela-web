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

The [board controller](../starter/controller.vel) selects a locale and reads `lang/en.json` or `lang/pt.json`. Use the [catalog helpers](#translation-catalogs) to choose a language, handle missing entries and format counts.

[Inertia pages](../starter/inertia.vel) receive a component name, JSON props object, locale, title and description. The initial document uses escaped head metadata and an inert page-data element. The adapter escapes less-than signs inside that element so a note containing closing script markup stays text. Subsequent visits use JSON and `Vary: X-Inertia`. Component-matched partial reloads filter top-level properties using `X-Inertia-Partial-Data` or `X-Inertia-Partial-Except`. The adapter includes the errors object and preserves the original URL and query. A stale asset version returns 409 and `X-Inertia-Location`.

The starter serves simple JavaScript and CSS names under `public/assets/` up to 4 MiB each. Symbolic links are rejected. `app.js` supplies the build version. Run `npm run build` after client edits and before `web release`. Without a compiled `app.js`, `/board` returns 404. The standard notebook remains available at `/`.

## Server rendering

Use `npm run build:ssr` for a matched client and server bundle. Serve with `VELA_SSR_NODE` set to the absolute path of a trusted Node executable. A production release includes `ssr/render.mjs` outside the public asset directory. Rebuild both bundles before packaging. The rendering process gets only the public page data on stdin. The native supervisor applies a three-second deadline and input and output limits of 16 KiB and 64 KiB. Server rendering starts a separate Node process per eligible initial visit. The default HTML app and subsequent Inertia JSON visits need no renderer.

The `X-Vela-SSR` response header reports `rendered` or `fallback` when rendering is configured. A missing executable, timeout, invalid response or size limit falls back to the client-side app. Both modes use the same head metadata. Use [head.vel](../starter/head.vel) for Open Graph, Twitter, canonical links and structured data.

## HTML templates

The [Vela renderer](../starter/template.vel) works without a JavaScript client. Pass a JSON object to `template.view("groups", data)?` to render `views/groups.html`. Use trusted view files and interpolate data as HTML text or quoted attributes. Fields are escaped once. A value containing `{{title}}` stays literal. Validate URL schemes separately. Keep interpolated values out of CSS, and use only the [`json` filter](#filters) inside scripts.

```html
{{?unread>=10}}Many unread messages{{:else}}Inbox{{/unread}}
{{#groups}}
  <h2>{{@iteration}}. {{name}}</h2>
  {{#tags}}
    <span title="{{@root.title}} / {{@parent.name}}">{{.}}</span>{{^@last}}, {{/@last}}
  {{:else}}No tags for {{name}}.{{/tags}}
{{:else}}No groups yet.{{/groups}}
```

* `{{?active}}` selects the first branch when the field is truthy. `{{^active}}` reverses the check. The optional `{{:else}}` branch handles the opposite case. Only the selected branch reads fields and partials.
* Use `=` and `!=` for exact text and `<`, `<=`, `>` or `>=` for unsigned decimal integers through 18,446,744,073,709,551,615. Write expressions without spaces around the operator and close with the field name. For example, `{{?user.role!=guest}}Welcome{{/user.role}}`. Missing fields, invalid numbers and mismatched closing tags return a failure. Enforce permissions in the controller.
* `{{#items}}` iterates an array. Inside a row, `{{.}}` prints the current value and `{{name}}` reads a row field. The empty branch uses the enclosing scope. Loop fields include zero-based `@index`, one-based `@iteration`, and the booleans `@first` and `@last`. Use `@parent.name` for the enclosing object and `@root.title` for the original document.
* [Partials, components and layouts](http.md#templates) preserve the current scope. Sections and includes share a nesting limit of 16.
* `{{! note }}` is a comment that renders nothing and ends at the first `}}`. `{{%raw}}…{{%endraw}}` prints trusted template text literally, so `{{title}}` inside it stays as written. Sections skip raw blocks when they match closing tags. There is no unescaped output for data.

### Filters

Output fields accept a chain of fixed filters, such as `{{name|trim|title}}` or `{{user.nick|default:Guest}}`. Write no spaces around the bars. An unknown filter, an empty step, a missing or unexpected argument and text filters applied to an array or object return a failure. Conditions and section names do not accept filters.

| Filter | Result |
| --- | --- |
| `upper`, `lower` | ASCII case. Other UTF-8 bytes stay unchanged. |
| `capitalize`, `title` | `capitalize` uppercases the first letter. `title` uppercases the first letter of each word, after a space or hyphen, and lowercases the rest. ASCII only. |
| `trim` | Remove spaces, tabs and line breaks from both ends. |
| `length` | Count array items, object members or UTF-8 characters. `{{@root.items\|length}}` works inside a loop. |
| `default:TEXT` | Replace a missing field, `null` or `""`. `0` and `false` are kept. A missing field is accepted only when `default` is the first filter, and the field must be a plain dotted name. |
| `url` | Percent-encode every byte except `A-Z a-z 0-9 - _ . ~`, for one query or path component. Validate the URL scheme separately. |
| `nl2br` | Escape the text for HTML, then add `<br>` before each line break. Must be the last filter. |
| `json` | Print the value as JSON for a `<script>` element. `<`, `>`, `&`, `'`, U+2028 and U+2029 become `\u` escapes. Must be the last filter. Use it only inside `<script>` content, never in an attribute. |

Every other result is escaped for HTML once. For example, `<script>const board = {{board|json}};</script>` keeps a title containing `</script>` inside the string.

## Inertia props

The [Inertia module](../starter/inertia.vel) exposes these [protocol](https://laravel.com/inertia/docs/the-protocol) features before `inertia.page` builds its response.

* `share(key, json)?` sets a shared prop. The page's explicit props take precedence. `flash(key, json)?` adds a flash value to this response.
* `deferred("total", "reports")?` declares a deferred prop. Only perform the expensive query when `requested("Dashboard", "total")` is true and add the result to the props document for that visit. The initial page tells the client which groups to request.
* `scroll("feed", pagination)?` adds pagination metadata and signals merge or prepend for `feed.data`. Pass JSON with `pageName`, `currentPage`, `nextPage` and `previousPage`. The adapter honors the client's reset header.
* `encryptHistory()?` and `clearHistory()?` set the corresponding page flags. The client library implements browser-history behavior.
* `optional("audit")?` leaves a prop out of every full visit. Build it only when `requested(component, "audit")` is true. `always("user")?` keeps a prop on every partial reload, even one that excludes it.
* `merge(key)?`, `prepend(key)?` and `deepMerge(key)?` tell the client to combine the new value with the current one. `matchOn("feed", "id")?` lists `feed.id` in `matchPropsOn`, so items with the same id are replaced, not duplicated. A key named in `X-Inertia-Reset` is sent without these hints.

A partial reload only applies when `X-Inertia-Partial-Component` matches the page. The adapter applies `X-Inertia-Partial-Data` first and then `X-Inertia-Partial-Except`. If neither header is present, the reload includes every prop. `errors` is always included.

## Head metadata

[head.vel](../starter/head.vel) stores per-request entries. Set defaults in middleware and override them in the controller. A later value with the same name replaces the earlier one, and `forget(kind, key)?` or an empty value removes it.

* `defaults("Notes", "Field notes")?` supplies the title and description when `inertia.page` receives empty values. `titleTemplate("%s · Notes")?` wraps every rendered title and must contain exactly one `%s`. Templates only affect the server-rendered `<title>`, so configure the client's `title` callback to match.
* `meta`, `social` and `structured` work as before. `meta` escapes its content and rejects `viewport`, `description` and `charset`.
* `link(relation, url)?` accepts `canonical`, `icon`, `apple-touch-icon`, `manifest` and `alternate`, which have one entry each. It also accepts the hints `preconnect`, `dns-prefetch`, `prefetch` and `modulepreload`, which have one entry per URL.
* `preload(kind, url)?` takes `script`, `style`, `font`, `image` or `fetch` and adds one hint per URL. Fonts and fetches get `crossorigin`. `alternate("pt", url)?` adds one `hreflang` link per locale, including `x-default`.

URLs must be same-origin paths or `https` URLs without credentials. Each request has a limit of 32 tags.

## Translation catalogs

[`i18n.translate(locale, key)`](../starter/i18n.vel) looks up an exact top-level key. It drops one locale segment at a time, then tries English. For `pt-BR` it checks `lang/pt-BR.json`, `lang/pt.json` and `lang/en.json`. For `zh-Hant-HK` it checks `zh-Hant-HK`, `zh-Hant`, `zh` and `en`. Locale names accept up to 64 ASCII letters, digits, hyphens and underscores. Each segment must be nonempty. Use case-sensitive filenames and keep the same separators as the request. To choose another default language call `i18n.translateWithFallback(locale, "board.title", "pt-PT")?`. The default also tries its own parents. An empty string is a valid translation.

If a catalog is missing or unreadable, the search continues. A readable catalog must contain one JSON object and fit in 1 MiB. Otherwise the error names the file.

### Choosing a locale

Map client input to a catalog name before translating. `i18n.select(locale, supported, fallback)?` takes a JSON array of supported names and walks the same parents. With `["en","pt"]`, a request for `pt-BR` selects `pt` and `fr-CA` selects the fallback. Matching ignores ASCII case and treats `-` and `_` alike. The result uses the spelling in the list. An invalid request name also selects the fallback. A parent never matches a more specific entry, so `pt` does not select `pt-BR`.

```vel
locale = i18n.negotiate(web.header("Accept-Language"), "[\"en\",\"pt\",\"pt-BR\"]", "en")?
```

`negotiate` performs the same lookup for each language range. The range with the highest weight and a supported match wins. Ties keep header order. Ranges with `q=0`, a malformed weight or `*` are skipped. Only the first 32 ranges are read, and a header longer than 4 KiB selects the fallback. The supported list must hold valid locale strings and stay within 4 KiB.

### Named substitutions

`i18n.format(locale, key, data)?` replaces `{{name}}` or `{{user.name}}` with a string, number or boolean from a JSON object and returns plain text. Use it for JSON props, headers, mail subjects and other outputs that apply their own escaping. `i18n.formatHtml(locale, key, data)?` escapes each value once for HTML text or quoted attributes. Catalog text is trusted and copied unchanged in both modes, so keep markup out of entries meant for plain text. Values are never parsed again. A name containing `{{title}}` stays literal. `i18n.formatWithFallback(locale, key, data, "pt", html)?` also chooses the default language. `i18n.substitute(source, data, html)?` formats a string that is already loaded.

Write `\{` or `\}` for a literal brace and `\\` for a backslash. Other backslashes stay as written. JSON doubles each backslash, so `"Type \\{{name}} to insert {{name}}"` renders `Type {{name}} to insert Ana`. A missing field, `null`, an object, an array, a name with spaces or an unclosed field returns an error. Named substitution accepts fields only. It rejects sections, partials, loop fields and `{{{raw}}}` output.

`i18n.message(locale, "greeting", data)?`, `plural`, `pluralMessage` and `pluralWithFallback` keep the full [template language](#html-templates) for trusted HTML catalog entries and escape interpolated fields. Escape a plain `translate` result in its output context.

### Plurals

A catalog can supply separate messages for each count.

```json
{
  "mail.0": "No messages for {{user.name}}",
  "mail.one": "One message for {{user.name}}",
  "mail.other": "{{count}} messages for {{user.name}}"
}
```

Use `i18n.pluralMessage(locale, "mail", count, data)?` with a JSON object containing `user.name`. The renderer supplies `count` and rejects a conflicting field. Choose a fallback language with `i18n.pluralWithFallback(locale, "mail", count, data, "pt")?`. For a message that needs only the number, use `i18n.plural("pt", "notes", 2)?`. `i18n.pluralText(locale, "mail", count, data)?` returns plain text using named substitution.

Each catalog tries an exact count, the locale's category, then `other` before moving to its parent. Regional requests keep their count rule when reading a parent. The fallback language uses its own rule. A missing category falls back to `other`, so a catalog only needs the forms that differ. The starter includes English and European Portuguese examples.

### Ranges

```json
{
  "notes.range.one": "{{from}}–{{to}} note",
  "notes.range.other": "{{from}}–{{to}} notes"
}
```

`i18n.pluralRange(locale, "notes", 2, 5)?` renders `2–5 notes`. Use `pluralRangeMessage(locale, key, low, high, data)?` for HTML, `pluralRangeText` for plain text and `pluralRangeWithFallback(locale, key, low, high, data, "pt", html)?` to choose the default language. Range entries use named substitution. Each catalog tries `key.range.<category>`, then `key.range.other`, before its parent. The renderer supplies `from` and `to` and rejects conflicting fields. Equal bounds are allowed. A range whose start exceeds its end returns an error.

`i18n.rangeCategory(locale, low, high)` follows the [CLDR range rules](https://www.unicode.org/cldr/charts/latest/supplemental/language_plural_rules.html). Matching categories keep their form. For different categories, a range uses the upper bound’s category with the following exceptions.

* In `bg`, `ca`, `en`, `es`, `et`, `eu`, `fi`, `nb`, `no`, `sv` and `ur`, a range ending in `one` uses `other`, as in `0–1 notes`.
* In Arabic, a range ending in `one` or `two` uses `zero` after a zero start and `other` otherwise.
* In Hebrew, a range ending in `one` or `two` uses `other`.

### Plural rules

`i18n.category(locale, count)` follows the CLDR rules for whole numbers. Language and region compare without ASCII case, and a script may sit between them, so `PT-br` and `pt-Latn-BR` both follow Brazilian Portuguese. Fractional counts require separate rules.

`i18n.pluralForms(locale)` returns the categories whole numbers reach as a JSON array in CLDR order, such as `["one","few","many"]` for `ru`. `i18n.missingForms(locale, key)?` lists the reached categories without a `key.<form>` entry in the locale's catalog or its parents, which would fall back to `other`. Run it for each supported locale to check a catalog. It never reads the fallback language.

| Languages | Categories |
| --- | --- |
| `id`, `ja`, `km`, `ko`, `lo`, `ms`, `my`, `th`, `vi`, `yue`, `zh` | `other` |
| `am`, `bn`, `fa`, `fr`, `gu`, `hi`, `hy`, `kn`, `zu`, `pt-BR`, `pt_BR` | `one` for 0 and 1 |
| `ca`, `es`, `fr`, `it`, `pt` | `many` for nonzero multiples of 1,000,000 |
| `be`, `ru`, `uk`, `pl` | `one`, `few`, `many`. 21 is `one` except in Polish |
| `bs`, `hr`, `sh`, `sr` | `one`, `few`, `other` |
| `cs`, `sk` | `one`, `few` for 2–4, `other` |
| `is`, `mk` | `one` for 1, 21 and 31 but not 11, `other` |
| `lt` | `one`, `few`, `other` |
| `lv` | `zero`, `one`, `other` |
| `ro` | `one`, `few` for 0 and endings 1–19, `other` |
| `sl` | `one`, `two`, `few`, `other` |
| `he` | `one`, `two`, `other` |
| `ga` | `one`, `two`, `few`, `many`, `other` |
| `ar`, `cy` | `zero`, `one`, `two`, `few`, `many`, `other` |

Other languages use `one` for 1 and `other` for every other count. Plain `pt` follows European Portuguese, where 0 is `other`.

### Contexts

The same word can need different translations. Write `key@context` beside the plain key.

```json
{
  "save": "Save",
  "save@menu": "Save…",
  "files@inbox.other": "{{count}} messages"
}
```

`i18n.translateIn(locale, "menu", "save")?` and `translateInWithFallback(locale, context, key, "pt")?` read `save@menu`, then `save`, in each catalog before its parent, so a regional or language catalog with only the plain key still wins over a contextual entry in the fallback language. `formatIn` and `formatHtmlIn` add named substitution, `pluralIn` and `pluralTextIn` plurals, and `pluralRangeIn(locale, context, key, low, high, data, html)?` ranges as `key@context.range.<category>`. A plural tries the contextual exact count and category, then the plain ones, and only then the contextual and plain `other`. A context holds up to 64 letters, digits, `-` and `_`. An empty context means none. Plain lookups never read contextual entries.

### Numbers

`i18n.formatNumber(locale, value)` groups a whole number with the CLDR separator: `1,234,567` in `en`, `1.234.567` in `de`, `pt` and `pt-BR`, `1’234’567` in `de-CH`, a narrow no-break space in `fr` and a no-break space in `ru`, `sv`, `pl` or `pt-PT`. `hi` and `en-IN` group as `12,34,567`. `es`, `pl` and `pt-PT` group only from five digits, and `es-MX`, `es-US` and `es-419` use the English marks. `i18n.formatDecimal(locale, value, places)?` treats `value` as fixed point, so `123456` with 2 places is `1.234,56` in `de`. It never rounds and accepts up to 19 places. Only Latin digits are written, and unlisted languages use the English marks. The counts given to plural messages stay unformatted, so pass a formatted copy under another field name to display one.

Run `python3 -B -m unittest test_template test_view_filters test_views test_locales test_locale_rules` in `packages/vela-web` to check the compiled renderer and catalogs. [Locale tests](../test_locales.py) compare each category with CLDR's published integer samples. [Locale rule tests](../test_locale_rules.py) cover plural forms, contexts and number formatting.

## Live props

Subscribe a top-level prop to a same-origin WebSocket path in the page handler. The route at that path must authorize the user before joining a channel.

```vela
inertia.live("stats", "/ws/board")?
inertia.liveThrottle("stats", 500)?
```

Run `inertia.liveReload("board", "stats")?` after a change to request a partial reload. For a small value that every authorized subscriber can see, use `inertia.liveUpdate("board", "stats", document)?`. The document must be JSON.

New React, Vue and Svelte starters include [live-props.mjs](../frontend/live-props.mjs) in `resources`. Initialize it once in the browser entry point with the router from the matching Inertia adapter.

```js
import { router } from "@inertiajs/vue3"
import { startLiveProps } from "./live-props.mjs"

const live = startLiveProps({ router })
if (import.meta.hot) import.meta.hot.dispose(() => live.dispose())
```

The client opens one socket per declared path. It follows page navigation, ignores updates for undeclared props and merges updates during the throttle window. Call `live.dispose()` when unmounting the application.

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
