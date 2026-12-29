# From a resource to a client

These commands start from the workspace root on Apple Silicon or [Linux ARM64](../LINUX.md). The API generators also work with [portable applications](../PORTABLE.md). The resource generator uses the full framework.

```sh
app=.build/catalog
./vela web new "$app" --typed
./vela web make:resource "$app" books
./vela web routes "$app"
./vela web migrate "$app"
./vela web test "$app"
./vela web dev "$app" --inspect
```

## Inspect a request

Open the notebook, visit `/api/notes` and open [the inspector](http://127.0.0.1:8000/__vela). Refresh to inspect the latest 50 completed requests. The page shows the registered route pattern, status, elapsed time, ORM query counts, possible repeated queries, last log label, worker failure status and local job counts. The [JSON view](http://127.0.0.1:8000/__vela?format=json) reads the same snapshot. A restart clears the in-memory history. Query counters measure ORM operations. Direct SQLite statements and native adapter internals are excluded. A killed worker can lose its final counters.

`serve --inspect` and `dev --inspect` set the log level to `info` unless configured. Use synthetic data and trusted local clients. Request bodies, query values, SQL bindings and account identifiers are omitted. Use static pattern names and log labels. Schema names and failure labels can reveal application internals. Production disables this route. For automated checks use [route coverage](testing.md).

## Edit a resource

`make:resource` adds a SQLite migration, `books_resource.vel`, a registration in `resources.vel` and operation descriptions in `config/openapi.json`. Keep `config/resources.json` and the registry together. Put controller changes in the resource module. The generator compiles the current app and checks the registered routes for conflicts before publishing new files. It also refuses a customized registry. Review the SQL before migrating. For external model storage create an equivalent table on that server too.

* `GET /api/books` lists up to 50 records. `POST /api/books` accepts a JSON string field named `title`. A valid title contains one nonempty line of up to 120 UTF-8 bytes.
* `GET /api/books/{id}` returns one record. `PUT` and `PATCH` accept a new title. `DELETE` removes that record. Successful changes to an existing item return 204.
* Every endpoint requires `books.manage`. Grant the permission to a synthetic user as described in [Protect routes](auth.md#protect-routes), then sign in again. Include a CSRF token for session writes. A bearer token also needs the permission in its scope. Add record ownership constraints to [the generated behavior](../starter/records.vel) before storing private data.

### Checked route handlers

For an extra route, replace the last return in `dispatch` in [main.vel](../starter/main.vel) with this block. It uses a [scoped callback](https://github.com/xcrap/vela/blob/main/docs/callbacks.md#scoped-captures).

```vela
group = routes.start(request, r)
prefix = "Welcome, "
group = routes.get(group, "/welcome/{name}", fn[prefix](action) {
    name = routes.param(action, "name")
    return web.html(200, "<h1>" + escapeHtml(prefix + name) + "</h1>")
})
return routes.finish(resources.register(group))
```

Use `routes.get`, `post`, `put`, `patch`, `delete` or `options`. For an explicit method use `routes.bind(group, "PATCH", path, handler)`. A named handler takes a [routes.Action](../starter/routes.vel) and returns `web.Response`. The action contains the method, decoded path, body, parameter object and configured ORM connection. It is constructed on a match. Inspection lists routes without running handlers. Explicit captures last through the synchronous call only.

Use `routes.group(group, "/teams/{team}", visitors)` to add a common prefix. Define `visitors` as a named function taking and returning `routes.Group`. It can register `routes.get(group, "/visitors/{id}", show)` or more groups. The final path is `/teams/{team}/visitors/{id}` and the handler receives both parameters. The parent prefix is restored after the registration call. Keep GET and DELETE authorization checks in separate handlers when permissions differ.

## Generate the reference and clients

In a second terminal, set `app=.build/catalog`. Choose fresh output filenames.

```sh
./vela web openapi "$app" -o .build/contract.json
./vela web api:docs "$app" -o .build/reference.html
./vela web api:client "$app" -o .build/api.vel
./vela web api:client "$app" -o .build/api.mjs
```

Open the HTML file locally, select a method or search by name, and expand a row to inspect the operation. The page is self-contained and sends no application requests. The exported inventory includes private endpoints. Review it before sharing.

Both generated modules use `call_` followed by the operation ID. Use identifier-like names. Vela functions return `Result<http.Request>` so callers can add headers before sending. Path parameters are a JSON object of strings. Write operations accept a JSON document. A client of the public notebook can put this in `.build/reader.vel` next to `api.vel` and run `./vela run .build/reader.vel`.

```vela
import api
import http

fn main() {
    request = api.call_notesIndex("http://127.0.0.1:8000", "{}")?
    response = http.response(http.send(request)?)
    print(response.status)
    print(response.body)
}
```

The browser module returns the same-origin Fetch response. For example, `await api.call_books_show({params: {id: 7}})` requests a record. Supply `headers`, `query`, `body` and an abort `signal` as needed. Clients check path segments. The caller still handles credentials, CSRF, HTTP errors and decoding. Generated functions do not infer domain record types from unannotated handlers.

## Refresh an existing application

A fresh scaffold records the base file hashes and typed mode in `.vela-web.lock`. Keep it under version control. Teams, frontend files, generated modules and your local edits belong to the app. Preview a newer toolchain's base template with `./vela web upgrade "$app"`. Apply a reviewed change with `./vela web upgrade "$app" --apply`.

The updater only changes files whose upstream version changed and whose local copy still matches its baseline. It can add new files and retains obsolete files for manual review. Concurrent application and upstream edits stop the plan. Review the clean scaffold against your own code, integrate changes explicitly and keep existing numbered migrations intact. A project predating the lock requires a manual comparison. Rerun tests and inspect migrations after an update. Local provider versions and file hashes have a [separate lock](providers.md).
