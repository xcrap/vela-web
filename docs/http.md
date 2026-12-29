# HTTP and views

Follow a request from route matching through validation to a response. These examples use the full framework on Apple Silicon or [Linux ARM64](../LINUX.md).

## Dispatch

The [entry point](../starter/main.vel) passes a [web.Request](../starter/web.vel) to [middleware](../starter/middleware.vel). `before` can return a response immediately. A zero status continues to the router. `after` can add headers before `web.send`.

[router.vel](../starter/router.vel) matches routes in declaration order. Use `router.get`, `post`, `put`, `patch`, `delete` or `router.route(r, "OPTIONS", pattern)`. A placeholder such as `{id}` captures exactly one nonempty segment. Use a distinct name for each placeholder. Read it with `router.param(r, "id")` after checking `r.matched`. The adapter decodes percent escapes once and rejects encoded path separators. Paths are case sensitive, including trailing slashes. HEAD follows GET without sending the body. An unmatched method on a known route returns 405 with an Allow header.

[Checked route handlers](tooling.md#checked-route-handlers) can also receive typed route data. The [resource generator](tooling.md#edit-a-resource) registers six operations at once.

Use `router.group(request.path, "/account")` to delegate a prefix to another module. Pass the `--routes` inspection request through all subrouters for the CLI listing. Guard side effects behind a successful route match.

| API | Behavior |
| --- | --- |
| `request.method`, `request.path` | Method and decoded path without the query string |
| `request.body` | JSON object text. Form fields become strings. No body gives `{}`. |
| `request.database` | Absolute path to this application's local SQLite database |
| `web.query("q")`, `web.header("Accept")` | One query value or header, empty when absent |
| `web.setHeader(name, value)` | Write a response header. The host owns transport and safety headers. |
| `web.cookie("locale")` | A decoded value as `Result`. Missing or duplicate names fail. |
| `web.setCookie("locale", "pt", 3600)` | Returns `Result`. Age in seconds, up to a year. Zero expires the cookie. Preferences use HttpOnly and SameSite=Lax. |
| `web.data(status, document)`, `web.html(status, markup)` | JSON and HTML responses |
| `web.redirect("/account")`, `web.noContent()` | Local 303 redirect or empty 204 |

Production preference cookies use authenticated encryption and require libsodium. Loopback preference cookies are plain by default. See [account cookies](auth.md) for explicit signed and encrypted APIs. The separate session cookie is an opaque random ID.

Use [OpenAPI](development.md#openapi) to enumerate the running application's HTTP routes. For scoped model binding, pass a query to `orm.bind` as in [controller.show](../starter/controller.vel). The handler decides which ID formats and scopes are appropriate.

## Choose a response format

Use `web.negotiate` when one URL can serve an HTML page or a JSON representation. Escape dynamic HTML and quote JSON values independently.

```vela
fn show(title: string) -> web.Response {
    markup = "<h1>" + escapeHtml(title) + "</h1>"
    document = "{\"title\":" + json.quote(title) + "}"
    return web.negotiate(200, markup, document)
}
```

With no `Accept` header this serves HTML. A client asking for `application/json` receives JSON. If neither format is acceptable, the response is 406. The helper adds `Accept` to `Vary` while preserving existing fields.

For expensive renders, call `web.prefers("text/html, application/json")` first and render just the chosen type. It returns the lowercase type or an empty string. Pass up to 16 concrete media types. The [parser](../starter/accept.vel) respects quality weights, wildcards, UTF-8 charset parameters and repeated Accept lines. The most specific matching range supplies each type's weight. Client order breaks ties, followed by offer order. A zero weight excludes that type.

`web.accepts("text/csv")` checks a single offer. `web.wantsJson()` checks whether the client's highest-weight type is JSON, including a vendor type ending in `+json`. Use `web.prefetch()` to skip page-view counters for a browser preload signaled by `Purpose` or `Sec-Purpose`.

## Read submitted fields

`web.input(request)` and `web.queryFields()` return separate JSON objects as `Result` values. A query parameter cannot supply a missing body field. `web.rawBody()?` returns the exact UTF-8 bytes of a JSON or URL-encoded body as a string, including whitespace and original escape sequences. It returns an empty string for an absent body. Use the upload API for multipart bodies, which may contain binary data.

In forms and query strings, `author[city]` becomes a nested object and `items[0][sku]` introduces a list. Repeating `tags[]=a&tags[]=b` produces `{"tags":["a","b"]}` in wire order. The listener assigns explicit indices before building the flat `request.body` or serving `web.query("tags[0]")`. This also works for multipart fields. Read repeated uploads named `docs[]` with `storage.save(owner, "docs[0]")`, then `"docs[1]"` and so on.

Use terminal `[]` for repeated values or explicit, consecutive indices starting at zero for records. Mixing the two styles, repeating an ordinary scalar name, or mixing text and files within one repeated field returns 400. The [decoder](../starter/input.vel) rejects mixed object and list keys, collisions such as `author` alongside `author[city]`, gaps and more than 16 bracket segments. The listener allows 100 URL-encoded fields, 100 query fields and 32 multipart parts.

To normalize before validation, call `middleware.normalize(request)` once and use the returned request's body. This opt-in step expands form fields, trims string values recursively and turns empty strings into JSON null. It preserves whitespace in `password`, `password_confirmation` and `current_password`. Keys, numbers and booleans keep their values. To normalize query fields separately, call `input.normalize(web.queryFields()?)?` in a function returning `Result`.

```vela
cleaned = middleware.normalize(request)
if !cleaned.ok { return web.error(422, cleaned.error) }
submitted = cleaned.value
form = forms.start(submitted.body)
form = forms.field(form, "items.*.sku", "required|string")
```

See the [request tests](../test_route_input.py) for real HTTP examples.

## Send stored attachments

From a request handler, send a private upload to the [configured HTTPS client](services.md#outgoing-https-and-ai). Derive `owner` from the authorized account and choose the destination and file metadata in application code. The key comes from `storage.save`.

```vela
response = httpClient.attach("/documents", owner, key, "document",
    "report.pdf", "application/pdf", "{\"caption\":\"Monthly report\"}")?
return httpClient.requireSuccess(response)
```

For several files, create their descriptors with `httpClient.attachment`, then pass a JSON array to `httpClient.multipart`. The client sends each file in array order. All files come from the same owner's upload directory.

```vela
report = httpClient.attachment(reportKey, "report", "report.pdf", "application/pdf")
chart = httpClient.attachment(chartKey, "chart", "chart.png", "image/png")
return httpClient.multipart("/reports", owner, "{}", "[" + report + "," + chart + "]")
```

The client sends a POST with a ten-second timeout. Supply up to 32 text fields as a JSON object and one to eight files. The encoded body including multipart framing must fit in 1 MiB. Field names accept letters, digits, dot, underscore and hyphen. Choose an ASCII filename beginning with a letter or digit and a bare media type. Filesystem paths, symlinks, overlapping text and file names and nested multipart types are rejected. [HTTP fakes](../test_services_http.py) record file field names and byte counts only.

## Short routes

Use [routes.vel](../starter/routes.vel) to group methods that share the same action, redirect local paths or render a page directly.

```vela
g = routes.on(g, "GET|POST", "/search", search)
g = routes.redirect(g, "/today", "/photos")
g = routes.permanentRedirect(g, "/old/{id}", "/photos/{id}")
g = routes.view(g, "/show/{id}", "photo")
g = routes.page(g, "/preview/{id}", "Photo", "en", "Snapshot")
```

[Route inspection](commands.md#list-routes) lists one entry per registered method. Use `routes.any(g, "/events", handle)` for GET, POST, PUT, PATCH, DELETE and OPTIONS together. HEAD follows GET. Apply access checks for every accepted verb.

The redirect helpers register GET routes. Temporary redirects use 302 and permanent ones use 301. Path parameters are percent-encoded into the local destination. A form handler can still use `web.redirect` for a 303 after a successful write.

The view helper renders `views/photo.html` with escaped path parameters, so `<p>{{id}}</p>` displays the captured identifier. The page helper passes the parameters to the named [Inertia component](frontend.md) as props. It needs a built frontend. Use a controller for additional data or access checks.

## Route options and named links

The [route helpers](../starter/routes.vel) use the same inspection path as the CLI. An optional trailing segment registers two operations. Read its value with `routes.value(action, "id", "album")` to supply a default when it is absent.

```vela
g = routes.start(request, router.start(request))
g = routes.optional(g, "GET", "/photos", "id", photo)
g = routes.where(g, "GET", "/orders/{id}", "id", routes.digits, order)
g = routes.protect(g, "DELETE", "/photos/{id}", guard, remove)
return routes.fallback(g, fn[](path) {
    return web.html(404, "Missing " + escapeHtml(path))
})
```

The predicate receives one decoded segment. If it rejects the input, that route contributes nothing to the Allow header. The guard runs only for a matching method and path. Return status zero to continue or an error response to stop dispatch. A custom fallback handles an unknown path and preserves the 405 response for a known path with the wrong method.

Use [url.vel](../starter/url.vel) inside a function that returns `Result`. Look up an explicit, unique `operationId` in [config/openapi.json](../starter/config/openapi.json). Supply path parameters as a JSON object of strings.

```vela
path = url.named("notesIndex", "{}")?
return url.query(path, "q", "Pico & Faial")
```

This returns `/api/notes?q=Pico%20%26%20Faial`. For an expiring GET link, use `url.signed("notesIndex", "{}", 300)` with a configured application key and [signature verification](auth.md) on the receiving route.

For HTML forms that need PUT, PATCH or DELETE, call `web.formRequest(web.request())` before applying middleware. The result contains a request with the effective method or an error for an invalid override. Only POST forms encoded as URL-encoded fields or multipart data can opt in via `_method`. Keep authorization and CSRF checks on every write. JSON requests keep the original method.

For a separate frontend domain, configure [cross-origin API requests](cors.md) on selected operations. Browser sessions stay same-origin.

## Domain routes

[domains.vel](../starter/domains.vel) can match a host and path in the same route. Declare specific hosts before parameterized ones. A capture occupies one DNS label. A port, when present, must match exactly.

```vela
import domains
import router
import web

const sites = "notes=https://{account:label}.notes.test"

fn byAccount(request: web.Request) -> web.Response {
    site = domains.site(sites, "notes")
    host = domains.requestHost()
    r = domains.get(router.start(request), site, host, "/notes/{id}")
    if r.matched { return web.data(200, r.params) }
    return router.unmatched(r)
}
```

With a host of `pico.notes.test` and a path of `/notes/7`, the result contains `account` and `id`. Authorize the current user for the matched account before loading its data. Generate an absolute URL from the same registry with `domains.named(sites, "notes", "/notes/{id}", parameters)?`.

The production listener admits only configured HTTPS origins. Add explicit additional hosts with `VELA_WEB_ORIGINS=https://pico.notes.test,https://flores.notes.test`. Keep the main origin in `--origin`. The list accepts up to 32 additional lowercase HTTPS origins, with no spaces, wildcard hosts, duplicates or trailing slashes. Configure TLS and preserve the original Host header at your reverse proxy. Every host uses the same application and storage. The development listener continues to accept only loopback hosts.

## Wildcard and resource routes

Match one decoded segment with `{year}` and the rest of the path with a final `{*file}`. In a [route group](../starter/routes.vel), pass a handler that accepts `routes.Action` and returns `web.Response`.

```vela
g = routes.get(g, "/archives/{year}/{*file}", inspect)
g = records.only(g, "/teams/{team}/posts", "post", "index|show", inspect)
g = records.singleton(g, "/profile", "show|update", inspect)
```

For `/archives/2026/June/Day%201`, the action parameters contain `{"year":"2026","file":"June/Day 1"}`. Read the matched pattern with `router.current()` or check `router.is("/archives/{year}/{*file}")` in a guard or handler. Give every parameter a unique name across the group prefix and child path. Each placeholder occupies a whole segment. A wildcard requires one or more nonempty segments. Dot segments, backslashes and encoded path separators are invalid. Keep filesystem authorization separate from path matching.

Use the original pattern, including the star, for the operation in `config/openapi.json`. Pass the unescaped tail to `url.named` or to a generated client. Each part is encoded separately. OpenAPI exposes `/archives/{year}/{file}` with `x-vela-wildcard` set to `file`. See the [link and client tests](../test_route_paths.py).

[records.only](../starter/records.vel) accepts a pipe-separated list of `index`, `store`, `show`, `update` and `destroy`. The example registers GET for the collection and GET for a post with its own `{post}` key. Scope the lookup to the parent team and check the caller's permissions. A singleton has no child key or index. The profile above accepts GET, PUT and PATCH. Route coverage records the effective method after a valid form override.

## Validate input

Use `web.required(request.body, "title", 120)` for a required single-line string up to 120 UTF-8 bytes. For several checks, accumulate [rules](../starter/validate.vel) in order.

```vela
rules = validate.check(request.body)
rules = validate.field(rules, "name", 1, 100)
rules = validate.integer(rules, "count", 1, 20)
rules = validate.choice(rules, "color", "[\"red\",\"blue\"]")
rules = validate.boolean(rules, "visible")
rules = validate.confirmed(rules, "email", "email_confirmation")
if rules.first != "" { return web.data(422, validate.errors(rules)) }
```

Boolean expects a JSON boolean. Integer accepts an unsigned decimal string or integer with no leading zeroes, and rejects overflow. `validate.errors` returns an object with an `errors` array of field names and messages. Select explicitly which fields to send to a model.

### Nested forms and live validation

For an object containing a list of contacts, use [forms.vel](../starter/forms.vel) to validate the list and each field.

```vela
form = forms.start(request.body)
form = forms.field(form, "contacts", "required|array|between:1,20")
form = forms.field(form, "contacts.*.email", "trim|lower|bail|required|email")
checked = forms.validate(form)
if checked.status != 0 { return checked }
```

`forms.validate` returns status zero after ordinary success, 422 with an error map on invalid input, or 500 for an invalid schema. `forms.report(form)?` returns a JSON object with `errors` and `values`. Values contain only checked scalar fields keyed by path, such as `contacts.0.email`. An error empties the values map. An array or object rule alone does not whitelist its children. The validator accepts up to 128 definitions, 32 rules per field, 512 paths in a wildcard expansion and 2,048 checks across all expanded fields.

| Check | Rules |
| --- | --- |
| Presence | `required`, `filled`, `sometimes`, `nullable`, `present`, `missing`, `prohibited`, `prohibits:a,b`, `accepted`, `declined` |
| Conditional presence | `required_if:mode,ship,mail`, `required_unless`, `required_with:a,b`, `required_with_all`, `required_without`, `required_without_all`, `required_if_accepted:terms`, `required_if_declined`, `present_if`, `present_unless`, `missing_if`, `missing_unless`, `prohibited_if`, `prohibited_unless`, `prohibited_if_accepted`, `accepted_if`, `declined_if` |
| Exclusion | `exclude`, `exclude_if:mode,pickup`, `exclude_unless`, `exclude_with`, `exclude_without` |
| Types and size | `string`, `object`, `array`, `distinct`, `integer`, `numeric`, `decimal:0,2`, `boolean`, `digits:6`, `digits_between:4,8`, `min_digits`, `max_digits`, `min`, `max`, `between`, `size`, `multiple_of:0.25`, `max_bytes` |
| Comparison | `gt:field`, `gte:1`, `lt`, `lte`, `in`, `not_in`, `same`, `different`, `confirmed` |
| Format | `line`, `email`, `url`, `uuid`, `ip`, `json`, `alpha`, `alpha_num`, `starts_with:a,b`, `ends_with` |
| Dates | `date`, `date_format:Y-m-d H:i`, `before`, `after`, `before_or_equal`, `after_or_equal`, `date_equals` |
| Passwords | `password`, `password:12,letters,mixed,numbers,symbols` |
| Files and processing | `file`, `extensions:png,jpg`, `trim`, `upper`, `lower`, `bail` |

Use ISO calendar dates such as `2026-12-27`. A date rule takes a literal date, `today`, `tomorrow`, `yesterday` (UTC) or another field. `date_format` accepts `Y`, `m`, `d`, `H`, `i` and `s` with `-`, `/`, `:`, `.`, space and `T` separators. Length checks count Unicode scalar values for strings, elements for lists and numeric values with `integer`, `numeric` or `decimal`. `gt`, `gte`, `lt` and `lte` compare a number with a literal or another field of the same type. Conditional values match text, numbers, `null` and booleans as `true`/`false` or `1`/`0`. Inside a wildcard, `*` in a referenced field means the same index, as in `required_with:guests.*.email`.

Missing fields skip every rule except presence rules, including `accepted` and `declined`. `bail` stops at the first failure of its field. An excluded field is neither checked nor copied into values. On a wildcard field, `distinct` rejects values repeated across siblings. On an array it rejects repeated elements. Add `strict` to compare types or `ignore_case` for strings. `password` requires 15 Unicode characters and at most 1,024 bytes. A number of 8 to 1,024 sets another minimum. `mixed` needs upper and lowercase letters and `symbols` needs punctuation, a symbol or a space. A schema with an unknown rule, missing argument or unsupported option returns 500.

Each failure defaults to `field failed rule`. Use `forms.message(form, "required", "Please fill in :attribute.")` to replace it for one rule, or a key such as `contacts.*.email.email` or `contacts.0.email.email` for one field. `:attribute` is the path. `:other`, `:value`, `:date`, `:size`, `:digits` and `:min` are the first argument, `:max` is the last and `:values` lists them all. Messages never include the submitted value. There is no `regex` rule, because its pattern conflicts with the `|` and `,` separators. File extensions are only a client-supplied label. `forms.record(scopedQuery, true)` checks that a record exists. Pass `false` to require its absence. Keep the corresponding database constraint to prevent competing inserts.

`forms.label(form, "guests.*.email", "guest email")` names a field in its messages. The label replaces `:attribute`, and `:other` when a rule refers to that field. Without a custom message the default becomes `guest email failed email`. Error keys stay the submitted paths. `forms.bag(form, "rsvp")` nests the errors of a failed submission under `errors.rsvp`, so a page with several forms can tell them apart.

Send `Precognition: true` to `POST /api/notes` or `POST /notes` for validation without saving. `Precognition-Validate-Only: title` selects fields. Successful preflight returns 204 with `Precognition-Success: true`. Middleware still checks authentication and CSRF. To add more endpoints, explicitly allow them in middleware and return the validation response before doing any work.

[precognition.vel](../starter/precognition.vel) runs a whole live-validated route. `handle` runs the rules, then a typed after check, then the action, which receives only the validated input.

```vela
fn reserved(valid: precognition.Valid) -> precognition.Check {
    name = precognition.value(valid, "name")
    if name.ok && name.value == "Admin" { return precognition.reject("name", "That name is reserved.") }
    return precognition.pass()
}

fn store(request: web.Request) -> web.Response {
    form = forms.label(forms.field(forms.start(request.body), "name", "required|string|max:40"), "name", "full name")
    return precognition.handle(form, reserved, fn[](valid) {
        name = precognition.value(valid, "name")
        if !name.ok { return web.error(500, "Lost validated name") }
        // Save here, capturing what you need as in fn[db](valid). A preflight never gets this far.
        return web.data(201, "{\"name\":" + json.quote(name.value) + "}")
    })
}
```

| Request | Reply |
| --- | --- |
| Valid preflight | 204 with `Precognition: true`, `Precognition-Success: true` and `Vary: Precognition`. The action does not run. |
| Invalid preflight | 422 `{"message","errors"}` with `Precognition: true`. Errors are always flat, even with a bag. |
| Valid submission | The action's reply, with `Vary: Precognition`. |
| Invalid submission | 422 with flat errors, or errors nested under the bag. |
| `Precognition` other than `true`, or a malformed `Precognition-Validate-Only` | 400 |
| Invalid rule, message or label | 500 |

`Precognition-Validate-Only` takes up to 64 comma-separated paths or rule patterns, such as `name, guests.*.email`, in at most 4,096 bytes of letters, digits, `_`, `-`, `.`, `*` and spaces. It applies only to a preflight. A submission always checks every rule. The after check runs once the selected rules pass, and sees only validated fields, so return `precognition.pass()` when `precognition.has(valid, key)` is false. A rejection for a field the preflight did not select is dropped. Its message is literal. `precognition.value` reads a validated string, `precognition.raw` any JSON value, and `valid.preflight` and `precognition.selected(valid, key)` describe the request. Use `precognition.validated(form, action)` when there is no after check.

## Streaming responses

[stream.vel](../starter/stream.vel) exposes `open` and `finish`. Set headers, authenticate and validate before opening. Each piece waits for the supervisor to write it. The handler deadline covers the entire stream.

| Mode | Write a piece |
| --- | --- |
| `"text"` | `stream.chunk("hello")?` |
| `"json"` | `stream.item(document)?` appends one JSON value to a streamed array |
| `"events"` | `stream.event("update", data, "42")?` emits a server-sent event |
| `"bytes"` | `stream.streamBytes(buffer)?` sends a binary attachment piece |

A successful handler returns `stream.finish()`. The maximum encoded piece is 64 KiB. See [exportNotes](../starter/controller.vel) for an example that reads 50 rows at a time using increasing IDs. The export can include concurrent changes. An interrupted HTTP/1.1 response lacks its final chunk. Treat it as incomplete and discard partial output. Do not retry writes automatically.

### Stream a JSON array

[jsonStream.vel](../starter/jsonStream.vel) checks each element before writing a chunk and handles the array delimiters. Keep the writer returned by each call.

```vela
import jsonStream
import web

fn main() {
    writer = jsonStream.start(3)
    for i in 0..3 {
        writer = jsonStream.item(writer, "{\"index\":" + text(i) + "}")?
    }
    web.send(jsonStream.finish(writer))
}
```

Use a limit of zero to stream until your producer finishes. Check `jsonStream.cancelled(writer)` before fetching another page. Once the first item commits the response, a fatal error closes the stream. Clients must treat an incomplete array as a failed transfer.

## Templates

[template.view](../starter/template.vel) reads `views/NAME.html`, with a simple view name and a JSON object. `template.render` takes a template string directly. Both return `Result`. The notebook uses the same helpers for [notes](../starter/views/index.html) and [private files](../starter/views/files.html).

```html
<h1>{{title}}</h1>
{{?active}}<p>Active</p>{{/active}}
{{#items}}<a href="/items/{{id}}">{{label}}</a>{{/items}}
{{^items}}<p>No entries.</p>{{/items}}
```

A field expands to HTML-escaped text. An array section runs once per object in its own scope. `?` renders when a field is truthy and `^` when it is empty, false, zero or null. Use exact field names without spaces. A referenced missing field is an error. Nest up to 16 sections. Use interpolation in HTML text and quoted attributes. URL schemes, scripts and CSS need their own context-specific validation. There is no raw interpolation directive.

Include a trusted partial with `{{>note-row}}`. It receives the current scope. Includes count toward the same nesting limit as sections. `template.layout("frame", "body", data)` renders `views/body.html` at the top-level `{{@content}}` slot of `views/frame.html`. The layout and child share data. The renderer never reparses text inserted by a field.

Dotted fields such as `{{user.name}}` traverse nested objects. An equality section compares a field with a literal. `{{?user.role=owner}}` renders for the owner and `{{^user.role=owner}}` for everyone else. Both close with `{{/user.role}}`. These checks control presentation only. Check permissions in the handler before returning private data.

A component wraps inline markup. Put `<aside>{{@content}}</aside>` in `views/card.html` and use the following in a parent view.

```html
{{+card}}
  <h2>{{user.name}}</h2>
  {{?user.role=owner}}<p>Owner</p>{{/user.role}}
{{/card}}
```

The [head module](../starter/head.vel) supports `head.social(title, description)?`, `head.meta("robots", "noindex")?`, `head.link("canonical", "/notes")?` and `head.structured("post", document)?`. Named defaults set in middleware can be replaced by the route or page. The starter renders the tags for initial Inertia documents and ordinary HTML. JSON-LD input must be an array or object. Link targets must use HTTPS or a root-relative path.

## Files

Visit `/account` to use the browser flow. The [file API](../starter/uploads.vel) accepts a browser session with CSRF on writes or an authenticated bearer token. See [account setup](auth.md). Send `multipart/form-data` with a binary field named `file` to `POST /api/files`. The 201 response includes a random `key`. Use `GET /api/files/{key}` to download or `DELETE /api/files/{key}` to delete it. The caller must own the key.

Use `storage.save(owner, field)`, `storage.storedFiles(owner)`, `storage.download(owner, key)` and `storage.delete(owner, key)` in your own controller. Derive the owner from the authenticated identity. The starter stores files under the database directory in `uploads/OWNER/`. Only the generated key becomes a disk name. The display label is optional filesystem metadata. Downloads use attachment disposition and a binary content type. Use the separate [S3 adapter](cloud.md) for private cloud objects. The starter has no malware scanning or per-user storage quota. Use separate storage directories for independent apps.

## Live updates

When a client upgrades `GET /ws/notes`, `web.socket("notes")` subscribes it to a process-local channel. The starter publishes `{"event":"created"}` after a successful insert. `web.broadcast(channel, message)` returns the number of subscribers reached. Protect private channels before returning the socket response.

The [WebSocket adapter](../native/socket.m) implements the [RFC 6455 handshake and text framing](https://www.rfc-editor.org/rfc/rfc6455.html). It supports masked text fragments, ping, pong and close. On a plain socket, text echoes only to its sender and only server handlers publish to the channel. Text input is limited to 16 KiB, with a 60-second socket receive timeout. All workers publish through their supervisor. Subscribers survive an application worker crash. The optional broker forwards events to other supervisors.

`GET /ws/team` requires sign-in. `web.presence("team", memberId)` joins the account to a room. Membership changes emit `{"event":"presence","members":["1","2"]}`. Duplicate tabs count once. `web.publish(channel, text)` returns a `Result` with the local delivery count or a delivery error. `web.broadcast` returns zero on failure.

Set `VELA_BROADCAST_DRIVER=redis` and a shared `VELA_REDIS_NAMESPACE` with the [Redis connection settings](services.md). The listener reads a bounded Redis Stream from the current tail. Live messages are best effort. A disconnected subscriber can miss them. Redis presence entries expire after ten seconds without refresh. Each supervisor coalesces membership changes, limits in-flight deliveries and stops waiting at the handler deadline. A started broadcast may still be delivered after a timeout.

### Pusher clients

The starter accepts [Channels protocol 7](https://pusher.com/docs/channels/library_auth_reference/pusher-websockets-protocol/) on `/app/{key}?protocol=7` when `VELA_PUSHER_KEY` and `VELA_PUSHER_SECRET` are set. Use a public application key of 1–64 letters, digits, hyphens or underscores and a separate random secret of at least 32 bytes. Keep the secret on the server. Point the client at the same origin and enable the WebSocket transport. Production needs a proxy that supports upgrades.

The public `notes` channel receives `note.created` after an insert. See [channels.vel](../starter/channels.vel) for `channels.send(room, event, json)`. Signed-in users can subscribe to `private-team` or `presence-team` via `POST /broadcasting/auth`. Pass the session's `X-CSRF-Token` or a bearer credential with the subscription request. Signatures cover the socket, channel and any presence identity. Authorization happens at subscription time. Closing a login session does not close existing sockets automatically.

Use `channels.toOthers("notes", "note.updated", data)` to exclude the tab that made an HTTP request. Echo sends its socket ID in `X-Socket-ID`. Without that header all subscribers receive the event. An invalid ID returns a failure. Only use this header to select recipients, never to prove identity.

### Client events

Client events are off by default. To let a subscribed client send a typing indicator, set `VELA_PUSHER_CLIENT_EVENTS=1` on the server. An Echo client can then call `channel.whisper("typing", {active: true})` on a private or presence channel. The server verifies the subscription and forwards the `client-typing` event to other sockets on that channel. For presence events it supplies the signed member ID. Treat the payload as untrusted. A public subscription cannot send a whisper.

Each socket has up to 16 channel subscriptions and 20 incoming application frames per second. At most 10 of those frames can publish client events in any one-second window. Event data is limited to 10 KiB. Use a WebSocket transport with TLS in production. Polling fallback is unsupported.

### Encrypted channels

The [Pusher encrypted-channel protocol](https://pusher.com/docs/channels/using_channels/encrypted-channels/) is opt-in. Set `VELA_PUSHER_ENCRYPTED_CHANNELS=1` for the primary app or `"encrypted_channels":true` for an entry in `VELA_PUSHER_APPS`. Restart each listener with the same configuration. An encrypted channel has a nonempty name after `private-encrypted-`. Client events are always disabled on these channels.

Your application authorizes each subscription over HTTPS. Check the user and channel, then use `channels.channelsSignFor(appKey, socketId, room, memberId)?` for the private signature. Your application or Pusher SDK supplies the per-channel `shared_secret` to the authorized client in that HTTPS response. The [encrypted Pusher client](https://github.com/pusher/pusher-js/blob/master/src/core/channels/encrypted_channel.ts) consumes that secret locally and sends only the channel and signature to the WebSocket server. The starter's `/broadcasting/auth` route retains its original allowlist. Keep encryption keys separate from signing credentials and out of events, logs and Redis.

Use an encryption-capable Pusher SDK to publish a sealed event. You can also forward an already sealed JSON string with `channels.send("private-encrypted-vault", "updated", envelope)?`. The string must contain exactly two standard base64 fields, `nonce` for the 24-byte nonce and `ciphertext` for at least 16 bytes of SecretBox output. The entire envelope must fit in 10 KiB. Each encrypted event targets one channel. A batch can include separate, independently sealed events.

The relay checks the frame structure and preserves the payload. Clients verify authenticity and decrypt. Channel names, event names and delivery metadata remain visible to the relay. The [integration tests](../test_pusher.py) exercise signed subscriptions, tenant separation and delivery across two Redis-backed listeners.

### Separate applications

Give the primary app a `VELA_PUSHER_APP_ID` to enable the [signed HTTP API](https://pusher.com/docs/channels/library_auth_reference/rest-api/). Configure additional keys in `VELA_PUSHER_APPS` as a JSON object. Each key maps to an object with a string `id`, a random `secret` of at least 32 bytes and optional `client_events` and `encrypted_channels` booleans. IDs and keys each use 1–64 letters, digits, hyphens or underscores. The listener rejects duplicate keys, IDs or secrets and accepts up to 16 apps including the primary one. Keep secrets in server configuration and restart the listener after changing them.

Subscriptions, presence, user identities and publishing are scoped to one app. Select the key using server-side authorization policy. For example, inside a route that has already checked access to the support app, use `channels.authorizeFor(request, "support")`. Publish with `channels.sendTo("support", "private-team", "ticket.closed", data, "")`. The final argument can hold a socket ID to exclude. An empty first argument selects the primary app.

### Signed-in sockets

Channel authorization grants access to a room. To grant a separate user identity, add this route and point the client's user authentication endpoint at it. Supply the same session and CSRF token or bearer credential as for channel authorization.

```vela
r = router.post(r, "/broadcasting/user-auth")
if r.matched { return channels.identify(request, "") }
```

When a client calls `pusher.signin()`, the server signs the account ID and socket ID. Use `channels.sendUser("", "42", "inbox.updated", data)` to notify all connected tabs signed in as user 42. A presence subscription alone does not grant this access.

### Signed HTTP requests

Use a Channels server SDK configured with the app ID, key, secret and the listener's external HTTPS origin. The [integration tests](../test_pusher.py) also show how to sign a request directly. The listener checks the HMAC-SHA256 signature, timestamp within 600 seconds and the protocol's `body_md5` digest of the exact JSON request bytes. A signed request can be replayed within that window. Keep query strings out of proxy logs.

| Method and path under `/apps/{id}` | Behavior |
| --- | --- |
| `POST /events` | Send a named event with a string `data` field to one `channel` or up to 100 `channels`. An optional `socket_id` excludes one connection. |
| `POST /batch_events` | Validate a `batch` of up to ten single-channel events before publishing any of them. |
| `GET /channels` | List occupied rooms, optionally restricted by `filter_by_prefix`. |
| `GET /channels/{room}` | Return occupancy. Set `info=subscription_count` to count sockets. Presence queries can also request `user_count` for distinct members. |
| `GET /channels/{room}/users` | List distinct IDs subscribed to a presence room. |
| `POST /users/{id}/terminate_connections` | Close signed-in sockets for this user. Revoke their credentials separately to prevent reconnection. |

The HTTP body limit of 16 KiB also applies to batches. A transport failure can leave a partially delivered batch. The listener reports uncertain delivery and never retries a publish. With Redis, remote inventory snapshots refresh about once per second and expire after ten seconds. Configure identical application keys on all listeners and upgrade them together because the broker now scopes topics by app key.

## Long polling

Use [polling.vel](../starter/polling.vel) as an explicit fallback for clients without WebSockets. The application stores these events in SQLite. They are separate from the live broker. Call `polling.install(database)?` once during setup.

Pick the tenant and user IDs from authenticated server state. Grant each member access to one channel, then publish to everyone in that channel or specify a recipient. After a membership change, call `polling.revoke`. A new grant starts at the current stream head.

```vela
polling.grant(database, tenant, "board", user)?
polling.publish(database, tenant, user, "board", "", "changed", payload)?
cursor = polling.parseCursor(web.query("cursor"))?
page = polling.read(database, tenant, user, "board", cursor, 50, 4000)?
```

The response contains `events`, `cursor` and `stale`. Save the new cursor even when no events were returned. A stale cursor requires a fresh snapshot. Each read returns up to 100 events and waits at most half the request budget, capped at 25 seconds. A waiting client occupies a worker. Prefer WebSockets for many concurrent readers.

Each stream retains up to 1,000 events for one hour. Call `polling.prune(database)?` periodically to clean idle streams. See the [polling tests](../test_polling.py) for private messages, revoked memberships, retention and stale cursor handling.

## Limits

The [HTTP adapter](../native/request.m) uses one request per connection. The development listener accepts a local Host. The private listener requires the configured HTTPS host and proxy protocol. Both check Origin when supplied and close the connection after each ordinary response. It bounds header and body reads to five seconds total. Request targets can use up to 2,048 bytes. Headers and ordinary JSON or URL-encoded bodies can each use up to 16 KiB. Multipart bodies can use up to 2 MiB including boundaries and up to 32 parts. The host rejects duplicate JSON keys, repeated scalar fields, malformed UTF-8, chunked requests and compressed request bodies. There are up to 32 simultaneous connections, including at most 16 WebSocket subscribers. A worker handles one request at a time. The supervisor enforces a separate [handler deadline](deployment.md#worker-lifecycle).
