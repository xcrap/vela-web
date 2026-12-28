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
| Presence | `required`, `sometimes`, `nullable`, `present`, `missing`, `prohibited`, `required_if:mode,ship`, `required_unless`, `required_with`, `required_without`, `prohibited_if` |
| Types and size | `string`, `object`, `array`, `distinct`, `integer`, `numeric`, `boolean`, `accepted`, `digits:6`, `min`, `max`, `between`, `max_bytes` |
| Format | `line`, `email`, `url`, `uuid`, `ip`, `json`, `alpha`, `alpha_num`, `date`, `before`, `after`, `starts_with`, `ends_with` |
| Comparison | `in`, `not_in`, `same`, `different`, `confirmed`, `password` |
| Files and processing | `file`, `extensions:png,jpg`, `trim`, `upper`, `lower`, `bail` |

Use ISO calendar dates such as `2026-12-27`. Length checks count Unicode scalar values for strings, elements for lists and numeric values with `integer` or `numeric`. File extensions are only a client-supplied label. `forms.record(scopedQuery, true)` checks that a record exists. Pass `false` to require its absence. Keep the corresponding database constraint to prevent competing inserts.

Send `Precognition: true` to `POST /api/notes` or `POST /notes` for validation without saving. `Precognition-Validate-Only: title` selects fields. Successful preflight returns 204 with `Precognition-Success: true`. Middleware still checks authentication and CSRF. To add more endpoints, explicitly allow them in middleware and return the validation response before doing any work.

## Streaming responses

[stream.vel](../starter/stream.vel) exposes `open` and `finish`. Set headers, authenticate and validate before opening. Each piece waits for the supervisor to write it. The handler deadline covers the entire stream.

| Mode | Write a piece |
| --- | --- |
| `"text"` | `stream.chunk("hello")?` |
| `"json"` | `stream.item(document)?` appends one JSON value to a streamed array |
| `"events"` | `stream.event("update", data, "42")?` emits a server-sent event |
| `"bytes"` | `stream.streamBytes(buffer)?` sends a binary attachment piece |

A successful handler returns `stream.finish()`. The maximum encoded piece is 64 KiB. See [exportNotes](../starter/controller.vel) for an example that reads 50 rows at a time using increasing IDs. The export can include concurrent changes. An interrupted HTTP/1.1 response lacks its final chunk. Treat it as incomplete and discard partial output. Do not retry writes automatically.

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

Each socket has up to 16 channel subscriptions and 20 incoming application frames per second. At most 10 of those frames can publish client events in any one-second window. Event data is limited to 10 KiB. Use a WebSocket transport with TLS in production. Encrypted-channel payloads and polling fallback are unsupported.

### Separate applications

Give the primary app a `VELA_PUSHER_APP_ID` to enable the [signed HTTP API](https://pusher.com/docs/channels/library_auth_reference/rest-api/). Configure additional keys in `VELA_PUSHER_APPS` as a JSON object. Each key maps to an object with a string `id`, a random `secret` of at least 32 bytes and an optional `client_events` boolean. IDs and keys each use 1–64 letters, digits, hyphens or underscores. The listener rejects duplicate keys, IDs or secrets and accepts up to 16 apps including the primary one. Keep secrets in server configuration and restart the listener after changing them.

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

## Limits

The [HTTP adapter](../native/request.m) uses one request per connection. The development listener accepts a local Host. The private listener requires the configured HTTPS host and proxy protocol. Both check Origin when supplied and close the connection after each ordinary response. It bounds header and body reads to five seconds total. Request targets can use up to 2,048 bytes. Headers and ordinary JSON or URL-encoded bodies can each use up to 16 KiB. Multipart bodies can use up to 2 MiB including boundaries and up to 32 parts. The host rejects duplicate input keys, malformed UTF-8, chunked requests and compressed request bodies. There are up to 32 simultaneous connections, including at most 16 WebSocket subscribers. A worker handles one request at a time. The supervisor enforces a separate [handler deadline](deployment.md#worker-lifecycle).
