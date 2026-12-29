# Get started

Run a notebook, add your own route and test it over HTTP. Vela Web keeps the router, controllers, models and views in editable `.vel` files.

## Choose a starter

All three starters run on **macOS on Apple Silicon** and **[GNU/Linux ARM64](../LINUX.md)**. The [portable notebook](../PORTABLE.md) and [concurrent starter](../PORTABLE.md#concurrent-starter) use fewer native libraries.

| Starter | Use it for | Server |
| --- | --- | --- |
| Framework | Accounts, files, views, jobs and releases | Native supervisor and isolated workers |
| Portable | Learning MVC with SQLite | Loopback Python server and compiled handlers, with an optional [native pool](../PORTABLE.md#native-process-pool) |
| Concurrent | Handling simultaneous requests | Vela `http.run` dispatches to isolated application processes |

## Install and run

On Apple Silicon, install Rust, the Xcode Command Line Tools and Python 3.9 or later. On Linux, clone the repository first and follow the [native installation guide](../LINUX.md) before running the Web commands. The first run builds the compiler. This walkthrough uses the full framework and the system SQLite library.

```sh
git clone --recurse-submodules https://github.com/xcrap/vela.git
cd vela
./vela web --framework new notes
./vela web test notes
./vela web migrate notes
./vela web serve notes --port 8000
```

Already working in a Vela checkout? Start at `./vela web --framework new notes` with a fresh directory name. Run the remaining commands from the repository root.

Open `http://127.0.0.1:8000/` in your browser. Add a note and open its title to see the permalink. Return to **All notes** and choose **View JSON**. On loopback, use synthetic accounts and files. Anyone with local access can read and add notes.

## Try the API

Keep the server running and open another terminal. Save a note and then search for its title.

```sh
curl -i http://127.0.0.1:8000/api/notes \
  -H 'Content-Type: application/json' \
  -d '{"title":"Sunset at Capelinhos"}'
curl 'http://127.0.0.1:8000/api/notes?q=Capelinhos'
```

A successful write returns `201`. An empty title returns `422`. The search returns a JSON array with the matching IDs and titles. The notebook keeps its SQLite data in `notes/storage/app.sqlite3`.

## Add a route

In `notes/main.vel`, find `dispatch`. Insert this route just before the final `return routes.finish(...)`.

```vela
r = router.get(r, "/hello/{name}")
if r.matched {
    name = router.param(r, "name")
    return web.html(200, "<h1>Hello " + escapeHtml(name) + "</h1>")
}
```

The router captures one path segment. `escapeHtml` keeps the supplied name as text. Stop the server with Ctrl-C and use development mode to rebuild on later Vela edits.

```sh
./vela web routes notes
./vela web dev notes --port 8000
```

Visit `http://127.0.0.1:8000/hello/Pico`. The heading reads **Hello Pico**. Open the [routing guide](http.md) for method handling, validation and response types.

## Test your change

Append this case to the array in `notes/tests.json`, separating it from the previous case with a comma.

```json
{
  "method": "GET",
  "path": "/hello/Pico%20%26%20Faial",
  "status": 200,
  "contains": "Hello Pico &amp; Faial"
}
```

Run `./vela web test notes` in a second terminal. The test runner uses its own temporary database and never adds records to your notebook. Learn about [JSON assertions, file uploads, browser tests and route coverage](testing.md).

## Where to go next

* Add [a resource and a client](tooling.md) to create a database table, six API routes and an offline reference for your app. Run `./vela web dev notes --inspect` and visit `/__vela` to see recent requests and ORM query counts.
* Start a separate project with `./vela web new field-team --teams --typed` for [invitations, team roles and invoices](teams.md). Its browser test creates a team and records a payment in a local ledger. It moves no money.
* Use [SQLite snapshots](snapshots.md) to rehearse recovery, then read the [guide to switching releases](deployment.md#switch-between-running-releases) before deploying behind HTTPS.

## Find the code

| File | Responsibility |
| --- | --- |
| [main.vel](../starter/main.vel) | Enter the application and dispatch a request |
| [middleware.vel](../starter/middleware.vel) | Check access before dispatch and add response headers |
| [controller.vel](../starter/controller.vel) | Validate input and choose a response |
| [model.vel](../starter/model.vel) | Read and write notes |
| [view.vel](../starter/view.vel) | Prepare data for [HTML templates](../starter/views/) |
| [tests.json](../starter/tests.json) | Exercise the app through its HTTP interface |

Try the [reading time package](registry.md) from the public catalog or use [the CLI reference](commands.md) to generate another resource. When you need a release, review the [deployment guide](deployment.md) and its worker limits first.
