# Models and databases

[orm.vel](../starter/orm.vel) exposes a value-type `orm.Query`. The builder returns a copy at each step. [model.vel](../starter/model.vel) uses it to read and create notes. Run the web CLI to link the native database adapters. Ordinary `vela check` and `vela map` still work for inspection.

## Choose a connection

The starter uses the SQLite file supplied by the host. Its model calls `orm.connection(database)`, which reads `VELA_DATABASE_URL` when set and otherwise returns that file path. Pass a path or URL directly to `orm.table` to choose a different connection. Keep credentials in the process environment and application configuration. Never derive connection strings from request fields.

Use the [full framework starter](../README.md) on Apple Silicon macOS or Debian ARM64 with the GNUstep host. The portable and concurrent notebooks use their own SQLite helpers.

| Backend | Connection | macOS client | Debian build package |
| --- | --- | --- | --- |
| SQLite | Absolute file path | System SQLite | `libsqlite3-dev` |
| PostgreSQL | `postgresql://dev@127.0.0.1:5432/notebook` | Homebrew `libpq` | `libpq-dev` |
| MySQL or MariaDB | `mysql://dev@127.0.0.1:3306/notebook` | Homebrew `mariadb` Connector/C | `libmariadb-dev` |

Install optional client headers **before building** and rebuild after adding a driver. The macOS adapters look under `/opt/homebrew/opt`. The Debian adapters use the system headers under `/usr/include/postgresql` and `/usr/include/mariadb`. At runtime the dynamic loader needs `libpq.so.5` for PostgreSQL and `libmariadb.so.3` for MySQL or MariaDB. Neither server client is loaded for a SQLite-only app. The aliases `postgres://` and `mariadb://` work too. Use `mysql://dev@localhost/notebook?socket=/path/to/db.sock` for a local Unix socket.

To try the starter with a server, create an empty development database and a user with table creation and data access privileges. Beginning in the Vela repository root, choose the URL for that database and run

```sh
./vela web new .build/model-book
./vela web migrate .build/model-book
export VELA_DATABASE_URL='postgresql://dev@127.0.0.1:5432/notebook'
./vela web db:setup .build/model-book
./vela web serve .build/model-book
```

[db:setup](../starter/schema.vel) requires an explicit server URL. It creates an empty `notes` table with a generated ID if absent. Repeating the command preserves rows and leaves existing schema unchanged. This command handles only the example's initial table. Use `db:migrate` for subsequent application schema changes. The separate `web migrate` command manages local SQLite migrations, including framework services such as sessions and jobs. [Shared authentication](auth.md#shared-authentication) uses its own `VELA_AUTH_DATABASE_URL` and schema. Stop the server and run `unset VELA_DATABASE_URL` before restarting to return to the local notebook.

For a remote PostgreSQL deployment, supply `sslmode=verify-full` and the trusted CA in the libpq configuration. With `VELA_ENV=production`, the adapter forces that mode for PostgreSQL TCP connections. The MySQL adapter requires verified TLS for remote hosts. Use a separate account with schema privileges when running migrations. Keep the web account limited to the data its handlers need.

### Session pools and read replicas

Each synchronous worker normally keeps one database session. Configure [ormConnections](../starter/ormConnections.vel) before the first query. A small pool lets a worker keep idle sessions for named databases during this request. A route selects one of up to 16 replicas for reads. Supply only trusted connection strings with the same driver as the writer. For a network database, give the replica account read-only privileges and require verified TLS.

```vela
import orm
import ormConnections

fn published(writer: string, reader: string) -> Result {
    ormConnections.pool(4)?
    ormConnections.replica(writer, reader)?
    return orm.all(orm.where(orm.table(writer, "books"), "published", "1"))
}
```

Choose 1–16 synchronous sessions per worker, including the active writer. A replica requires at least two. Registering a route without calling `pool` selects two. Switching databases evicts the least recently used idle session when necessary. In-memory SQLite sessions are never pooled. A worker clears routes and closes idle sessions after a request. Database futures continue to own independent connections outside this limit.

Transactions always use the writer. After a write attempt or batch submission, subsequent reads on the same route use the writer even if the operation failed or was cancelled. This applies to model reads and raw database futures. Finish a write before depending on its result. For a JSON array of replica URLs use `ormConnections.replicas(writer, readers, true)`. Passing false permits stale reads after writes. For a fresh visibility check, call `ormConnections.useWriter(writer)?` on a registered route first. Keep search workers, authorization decisions and read-modify-write operations on the writer. Replication itself is an operator responsibility.

### Pull rows from a future

[ormStream](../starter/ormStream.vel) starts a bounded keyset scan. Use an unordered, unpaged query with signed integer IDs and a page size from 1 to 1,000. Each page uses a separate database future. The boundary and all pages use the writer, pinning reads for that route for the rest of the request. The initial maximum ID excludes later appends. Pass true to scan downward from the other end. This is a bounded range, not a transaction snapshot.

```vela
import orm
import ormStream

fn titles(database: string) -> Result {
    stream = ormStream.start(orm.table(database, "books"), 32, false, 5000)?
    while !stream.done {
        stream = ormStream.next(stream)?
        if stream.row != "" { print(stream.row) }
    }
    return success("")
}
```

`next` waits for one row or completion. Use `poll` to take one nonblocking step. An empty row with `done` false means the stream needs another poll. Yield to other work between polls. One deadline of 1–30,000 milliseconds covers the whole scan. Only the latest state owns the ticket. For early exit, assign `stream = ormStream.close(stream)?` to cancel any outstanding page and discard buffered rows. A failed operation consumes its ticket. The [stream tests](../test_orm_stream.py) exercise cancellation, errors, empty results and progress alongside another ready future.

## Database futures

Use [db.vel](../starter/db.vel) when two queries can run independently. This controller helper starts a page and a count together. Either may finish first. The pair always returns the page on the left and the count on the right.

```vela
import db

fn summary(database: string) -> Result {
    page = db.query(database, "SELECT id, title FROM notes ORDER BY id LIMIT 5", "[]", 1500)?
    total = db.query(database, "SELECT count(*) AS n FROM notes", "[]", 1500)?
    result = db.both(page, total)?
    return success("{\"notes\":" + result.left + ",\"totals\":" + result.right + "}")
}
```

Pass a SQLite file path, a PostgreSQL URL or a MySQL or MariaDB URL. Use a constant SQL statement and a JSON array with up to 128 text or null bindings. Bind PostgreSQL values as `$1`, `$2` and so on. SQLite and MySQL use `?`. Take the connection string from trusted configuration. Never use a request field as the connection string or statement.

```vela
import db
import json

fn renameNote(database: string, id: string, title: string) -> Result {
    args = "[" + json.quote(title) + "," + json.quote(id) + "]"
    write = db.execute(database, "UPDATE notes SET title=? WHERE id=?", args, 1500)?
    return db.await(write)
}
```

| Call | Behavior |
| --- | --- |
| `db.query` and `db.execute` | Start a statement. Await a JSON row array for a query or a decimal affected-row count for a write. |
| `db.next()?` | Wait for any task. The result is a ticket. |
| `db.step(0)?` | Poll once. A ticket with ID zero means nothing is ready. Pass a positive number of milliseconds for a bounded wait. |
| `db.await(task)?` | Advance outstanding connections until this task completes, then consume its result or error. |
| `db.both(a, b)?` | Wait for exactly two live tickets. A failed operation cancels the other one. |
| `db.map(database, sql, bindings, mut rows, parallel, milliseconds)?` | Run a read for each set of bindings. Append complete results in input order. |
| `db.pending()` and `db.live(task)` | Count outstanding tickets, including completed results, or check a single ticket. |
| `db.cancel(task)?` | Discard the result, stop local work and close the connection. A committed write may already have taken effect. |

Each operation owns a separate session. Two reads can see different snapshots. Use an [atomic model batch](#atomic-model-batches) or a regular ORM transaction for changes that must commit together. Settle all futures before opening a transaction. The framework rejects futures inside a transaction.

Use trusted read statements with `db.query` and `db.map`. SQLite checks the prepared statement. PostgreSQL, MySQL and MariaDB start read sessions with read-only transactions by default. Keep normal database permissions in place. Use `db.execute` for changes.

Each request can hold eight tickets. Each statement accepts a deadline of 1–30,000 milliseconds. The request deadline still applies. Results are limited to 10,000 rows and 4 MiB. Consume or cancel every ticket. Outstanding work is discarded on exit, including when a worker handles another request. A timeout never triggers an automatic retry.

PostgreSQL uses [libpq asynchronous commands](https://www.postgresql.org/docs/17/libpq-async.html). MySQL and MariaDB use Connector/C prepared statements with start and continue calls. Use a local socket or configure name resolution separately if DNS latency matters. SQLite runs a single statement in an isolated process and reports through a nonblocking socket. It requires a file database. The regular ORM continues to use its existing synchronous connections. [Driver tests](../test_database_futures.py) exercise cancellation, deadlines, nulls, concurrent requests and recovery.

### Asynchronous model queries

Build a query with [orm](../starter/orm.vel). Call a terminal operation on [ormAsync](../starter/ormAsync.vel) with the same arguments and a deadline in milliseconds. It returns a `db.Future`. Check submission with `?` and check completion with `db.await`, `db.both` or the [reactor](#use-the-vela-reactor). A submission can fail before a ticket exists. If a second submission fails, cancel the first.

```vela
import db
import orm
import ormAsync

fn summary(path: string) -> Result {
    notes = orm.table(path, "notes")
    top = orm.page(notes, 1, 5)
    page = ormAsync.all(top, 1500)?
    total = ormAsync.count(notes, 1500)
    if !total.ok {
        db.cancel(page)?
        return failure(total.error)
    }
    rows = db.both(page, total.value)?
    return success(
        "[" + rows.left + "," +
        rows.right + "]"
    )
}
```

The response is a pair such as `[[{"id":1,"title":"Pico"}],1]`. The two reads can see different snapshots. Use `ormAsync.paginate` for the usual pagination envelope. It runs the page and count as successive reads under a single deadline. Use `simplePaginate` to omit the count.

| Operation | How it runs |
| --- | --- |
| `all`, `select`, `firstOrFail`, `pluck`, `find`, `exists`, aggregates and grouped queries | The ordinary query builder validates the model and binds its filters. A missing required row fails at completion. |
| Joins, unions, cursor pages, `eager`, `eagerOne`, `eagerCursor`, `eagerPaginate`, `eagerSimplePaginate` and `load` | The ticket advances through the required statements. Each completed query supplies rows to the next step. |
| `insert`, `insertMany`, `upsert`, `update`, `updateFrom`, `increment`, `delete` and related inserts | One operation per ticket. [Search capture](search-futures.md) can add statements in the same transaction. Observe a model before submission and drain its events after completion. |
| `firstOrCreate`, `updateOrCreate`, pivot operations and transaction batches | One isolated worker keeps the connection and any locks for the life of the transaction. |

For a relationship, pass the same descriptor you would pass to `orm.eager`.

```vela
import db
import orm
import ormAsync

fn bookshelf(path: string) -> Result {
    authors = orm.table(path, "authors")
    books = orm.children("books", "author_id")
    page = ormAsync.eagerCursor(authors, books, "", 20, 2000)?
    return db.await(page)
}
```

For writes with a [registered profile](search-profiles.md), see [search from model futures](search-futures.md). The eight-ticket limit includes SQL and model futures together. `db.both` expects exactly two live, unwatched tickets. A model ticket allows up to 64 statements and 4 MiB of combined statement results. Relationship limits still apply. The framework uses the same [driver tests](../test_database_futures.py) and [model tests](../test_orm_async.py) on SQLite, PostgreSQL, MariaDB and MySQL. SQLite needs a file.

For a numbered page, replace the cursor call with `ormAsync.eagerPaginate(authors, books, 1, 20, 2000)?`. Its ticket reads the page, counts matching authors and loads books for the returned authors. `ormAsync.eagerSimplePaginate` skips the count. Both preserve the [pagination metadata](#numbered-pagination), accept 1–128 parents per page and fail the whole ticket on a relationship error. Cancel through `db.cancel` or the reactor that owns the watch.

### Atomic model batches

Use [ormBatch](../starter/ormBatch.vel) when several changes must succeed together. Each call returns an updated batch. Submit it once with `ormAsync.transaction`. This example checks that the counter exists, increments it and returns the final row. A missing counter rolls back the batch.

```vela
import db
import orm
import ormAsync
import ormBatch

fn recordVisit(path: string, id: string) -> Result {
    counter = orm.where(orm.table(path, "counters"), "id", id)
    steps = ormBatch.start(path)
    steps = ormBatch.firstOrFail(steps, counter)?
    steps = ormBatch.increment(steps, counter, "visits", 1)?
    steps = ormBatch.firstOrFail(steps, counter)?
    task = ormAsync.transaction(steps, 2000)?
    return db.await(task)
}
```

The result is a JSON array in step order. Use `ormBatch.forUpdate` for row locks on a server database. Other steps include `all`, `count`, `first`, `insert`, `insertMany`, `upsert`, `update`, `delete`, lookup writes and pivot changes. For logic that branches on an intermediate result, use the regular `orm.transaction` callback. Settle independent tickets first.

One batch accepts 1–64 steps on a single database, up to 256 KiB of encoded commands and 4 MiB of response including events and statistics. The parent communicates with a fresh process over a private socket. The child checks the deadline before starting, between steps and before requesting commit. It uses the parent’s production setting and explicit `PGSSLROOTCERT` path. Supply the connection URL through trusted configuration. Batch workers do not inherit arbitrary application variables.

Failed steps roll back together. Observers receive events only from successful batches. An expired or cancelled ticket cannot undo a write already committed by the server. Check the stored state before retrying an operation with external effects. [Transaction tests](../test_orm_batch.py) cover conflicts, an expired lock wait, observer capacity and pivot changes.

### Run a bounded set of reads

Use one statement for up to 64 sets of bindings. Each item in the input vector holds a JSON array. This SQLite example processes at most two queries at once under one 1.5 second deadline. It returns an array of three result sets in the order requested.

```vela
import db

fn notesById(database: string) -> Result {
    keys = stringVector()
    push(mut keys, "[\"7\"]")
    push(mut keys, "[\"1\"]")
    push(mut keys, "[\"4\"]")
    rows = stringVector()
    db.map(database, "SELECT title FROM notes WHERE id=?", keys, mut rows, 2, 1500)?
    return success("[" + rows[0] + "," + rows[1] + "," + rows[2] + "]")
}
```

Settle pending tickets first. Choose a concurrency limit from 1 to 8. A failed submission, query error, timeout or combined result over 4 MiB cancels the remaining work and leaves the output vector unchanged. Use a single query with an `IN` clause when you only need one combined result.

### Use the Vela reactor

This optional integration needs a compiler and runtime with `VX_NET_WATCH_FD` and `net.id`, tested at Vela 0.8 development revision `46e886e`. Copy [dbReactor.vel](../reactor/dbReactor.vel) alongside `db.vel` in the app. The Vela 0.7 starter uses the database API above without this module.

```vela
import db
import dbReactor
import net

fn loadNotes(database: string) -> Result {
    q = net.reactor()
    task = db.query(database, "SELECT id, title FROM notes LIMIT 20", "[]", 1500)?
    while !dbReactor.ready(task) {
        dbReactor.watch(mut q, task)?
        net.step(mut q, net.now() + 2000)?
    }
    return db.await(task)
}
```

A watch registers a readiness-only duplicate of the driver socket for one event. The driver owns all I/O. It uses the ticket ID as the reactor key. Reserve keys at or above 2⁴⁸ for the database across all reactors in the request. After each event for that key, check readiness and register again if necessary. The connector may have changed sockets. The same reactor can also process timers or independent tasks.

Use `dbReactor.cancel(mut q, task)?` with the **original reactor** before dropping an active watch. The adapter checks `net.id(q)` before cancellation. A second reactor with a matching key keeps its own timer or socket registration. With no other work to schedule, `dbReactor.await(task)?` runs the watch loop for you. In the [model example](#asynchronous-model-queries), import `dbReactor` and use `dbReactor.both(page, total.value)?`. It advances two tickets on one private reactor, rearming each driver independently. A failed operation cancels its sibling. Both APIs use ordinary Vela functions.

## Migrations and seeds

These commands use `VELA_DATABASE_URL` when configured and otherwise target the app's `storage/app.sqlite3`. The `--storage DIRECTORY` option changes the location of that local file. Run them against a development database to try the scaffold's tags table and two sample rows.

```sh
./vela web db:status .build/model-book
./vela web db:migrate .build/model-book
./vela web db:seed .build/model-book
./vela web db:model .build/model-book tags
./vela web db:check .build/model-book
```

### Reversible schema definitions

Create and review a migration in the source app. You can preview SQL for any supported dialect without opening a connection.

```sh
./vela web db:make .build/model-book books
./vela web db:make .build/model-book books --add subtitle:string --add isbn:string
./vela web db:plan .build/model-book --dialect postgres
```

The first command creates a numbered migration for a table with generated IDs, titles and timestamps. The second generates a later migration that adds nullable columns. Edit the new migration files before applying them. The schema builder generates the reverse statements in dependency order. For example, a fresh migration can create a table and an indexed child table together.

```json
{
  "schema": [
    {
      "create": "writers",
      "columns": {
        "id": "id",
        "name": {"type": "string", "length": 100}
      }
    },
    {
      "create": "essays",
      "columns": {
        "id": "id",
        "writer_id": {"type": "bigint", "references": "writers.id", "on_delete": "cascade"},
        "title": "text",
        "rating": {"type": "integer", "min": 0, "max": 10, "default": 1},
        "state": {"type": "enum", "values": ["draft", "ready"], "default": "draft"}
      },
      "timestamps": true,
      "indexes": [{"name": "essays_by_writer", "columns": ["writer_id", "state"]}],
      "fulltext": ["title"]
    }
  ]
}
```

| Operation | Supported options |
| --- | --- |
| `create` | `columns`, `primary` for composite keys, `indexes`, `fulltext`, `timestamps` |
| `alter` | `rename` map of old to new column names, `add` map of columns, `indexes`, `fulltext` |
| `rename` | Original table name and `to` for its new name |
| Column types | `id`, `bigint`, `integer`, `smallint`, `float`, `decimal`, `boolean`, `string`, `text`, `enum`, `date`, `time`, `timestamp`, `json`, `uuid`, `binary` |
| Modifiers | `nullable`, `unique`, scalar `default`, string `length`, decimal `precision` and `scale`, integer bounds `min` and `max`, enum `values` |
| Foreign keys | `references` during creation, with `on_delete` and `on_update` actions of `cascade`, `restrict`, `set null` or `no action` |

Use lowercase identifiers of at most 63 characters. Match a generated `id` with `bigint` foreign keys. A composite primary key is useful on pivot tables. The ordinary model API expects an `id` column. A named index may set `unique` to true. For populated tables, choose a nullable column or a compatible default when adding a field. Both timestamps default to creation time. The [model layer](model-lifecycle.md) manages later changes to `updated_at`. Supply them explicitly for lower-level queries. Schema support extends beyond the field types accepted by the JSON query builder and record generator.

The compiled release includes the schema interpreter and the application's migration files. Run `./web db:migrate --storage /path/to/data`, `db:status`, `db:seed` or `db:rollback` with its bundled launcher. Generate code, edit migrations and preview SQL from the source app. Use `--dialect mysql` for MariaDB previews.

### Handwritten SQL

For changes outside the schema builder, place a new lowercase numbered JSON file after [001_tags.json](../starter/database/migrations/001_tags.json). Each string is one trusted statement. Use CREATE TABLE, CREATE INDEX, ALTER TABLE, DROP TABLE, DROP INDEX, INSERT, UPDATE or DELETE. An optional `sqlite`, `postgres` or `mysql` object can replace both arrays for that dialect.

```json
{
  "up": ["ALTER TABLE tags ADD COLUMN category VARCHAR(60)"],
  "down": ["ALTER TABLE tags DROP COLUMN category"]
}
```

The runner records filenames, content digests and progress in `_vx_versions`. Never reorder or edit applied files. Add another migration to change the schema. Back up the database before reversing changes. `./vela web db:rollback .build/model-book --steps 1` runs the latest applied file's down statements, which can discard data. Higher step counts reverse files in descending order.

SQLite and PostgreSQL wrap a batch in one transaction. MySQL and MariaDB commit schema statements implicitly. Data-only files use a transaction per file on transactional tables. A failed schema change leaves an `applying` or `reverting` marker. Subsequent writes stop until an operator checks the schema and reconciles the migration ledger with the actual state. Server commands acquire an advisory lock. SQLite uses an immediate write transaction.

Each [seed file](../starter/database/seeds/tags.json) names a table and an array of rows with explicit stable IDs. Values are bound separately. The seed command requires a current schema, skips existing IDs and wraps its inserts in a transaction. Choose IDs that do not collide with future generated keys. On PostgreSQL, inserting an explicit ID leaves the identity sequence unchanged. Use separate ID ranges or synchronize the sequence during a maintenance window before accepting new rows.

## Read and write

```vela
import orm
import json

fn byAuthor(database: string, authorId: string, number: u64) -> Result {
    articles = orm.table(database, "articles")
    owned = orm.where(articles, "author_id", authorId)
    published = orm.filter(owned, orm.compare("points", ">=", "1"))
    newest = orm.orderBy(published, "id", true)
    return orm.select(orm.page(newest, number, 20), "id, title")
}

fn rename(database: string, id: string, title: string) -> Result {
    target = orm.where(orm.table(database, "articles"), "id", id)
    return orm.update(target, "{\"title\":" + json.quote(title) + "}")
}
```

Model tables use an `id` primary key. Identifiers accept ASCII letters, digits and underscores, up to 63 characters, and cannot start with a digit. Use application-defined column lists and field names, validate user values and choose which fields each caller may write. The drivers bind values separately from the SQL.

| Operation | Behavior |
| --- | --- |
| `where(q, key, value)`, `whereNull(q, key)`, `whereNotNull(q, key)` | Add an equality or SQL NULL condition. Successive conditions use AND. |
| `whereCompare(q, key, op, value)` | Compare against a bound value with `=`, `<>`, `<`, `>`, `<=`, `>=`, `LIKE` or `NOT LIKE`. |
| `whereColumn(q, key, op, other)` | Compare two columns of the same table with one of the six non-pattern operators. |
| `whereBetween(q, key, low, high)`, `whereNotBetween(q, key, low, high)` | Include both endpoints in the range. Each range is one condition in an OR group. |
| `when(q, enabled, scope)` | Apply a checked query callback when enabled. Otherwise keep the input query. |
| `scope(q, callback)`, `whereAny(q, callback)`, `whereNot(q, callback)` | Append a group using AND, OR or the negation of the whole AND group. |
| `whereIn(q, key, "[1,2]")` | Bind each item in a JSON array of non-null scalars. An empty array matches no rows. |
| `whereNotIn(q, key, "[1,2]")` | Exclude a nonempty array. An empty exclusion list fails to avoid an accidental unfiltered write. |
| `whereInQuery(q, key, inner, column)` | Match against a single column of an unordered, unpaged query on the same connection. |
| `whereExists(q, inner, on)`, `whereNotExists(q, inner, on)` | Keep each outer row once when [the join condition](#match-on-several-columns) finds at least one match or no matches. |
| `search(q, key, text)` | Literal substring search with escaped LIKE wildcards. |
| `fullText(q, key, words)` | Database-native token search on a column with a `fulltext` migration. |
| `orderBy(q, key, descending)`, `page(q, number, size)` | Default order is ascending ID. Pages start at 1 and default to 100 rows, maximum 1,000. |
| `all(q)`, `select(q, "id, title")` | JSON array of records, with all columns or a chosen subset. |
| `distinct(q, "city, country")` | One row per distinct tuple. Order by a selected field. Selected fields break ties. |
| `first(q)`, `find(db, table, id)` | One JSON record or the literal `null` on a miss. |
| `firstOrFail(q)`, `findOrFail(db, table, id)` | Return a failed result on a miss. |
| `value(q, column)`, `pluck(q, column)` | One JSON scalar from the first match, or an ordered JSON array for the selected page. A missing scalar returns `null`. |
| `count(q)`, `exists(q)` | Matching row count or JSON Boolean, ignoring pagination. |
| `min(q, key)`, `max(q, key)`, `sum(q, key)`, `avg(q, key)` | JSON scalar over all matching rows. Empty groups return `null`. Exact decimals may be strings. |
| `insert(db, table, fields)`, `update(q, fields)`, `delete(q)` | Affected row count. Updates and deletes require filters and reject ordering or pagination. |
| `insertMany(db, table, rows)` | Insert a JSON array of records with identical field names. [Search capture](search-bulk.md) can require additional statements. Statements accept up to 128 bindings. |
| `increment(q, key, delta)` | Add a signed integer to a column in one UPDATE statement. Requires a filter. |
| `forUpdate(q)` | Read a page inside a transaction with FOR UPDATE on PostgreSQL, MySQL and MariaDB. SQLite locks writes at BEGIN IMMEDIATE. |
| `schema(db, ddl)` | One trusted `CREATE TABLE` statement. |

All terminal operations return a text `Result`. Propagate failures with `?` or inspect `.ok`, `.error` and `.value`. Supply writes as JSON objects with up to 64 scalar fields. Use JSON numbers, strings and null for portable data. SQL comparisons, numeric conversion and text collation follow the selected engine. The builder checks identifiers and values at runtime.

### Reuse filters without losing the outer scope

This query selects a team's entries that exceeded their goal and either scored 10–20 or match a requested category. The category alone cannot select another team's entries.

```vela
import orm

fn winning(q: orm.Query) -> orm.Query {
    return orm.whereColumn(q, "score", ">", "goal")
}

fn shortlist(db: string, teamId: string, kind: string) -> Result {
    team = orm.where(orm.table(db, "entries"), "team_id", teamId)
    choices = orm.whereAny(orm.scope(team, winning), fn[kind](q) {
        return orm.where(orm.whereBetween(q, "score", "10", "20"), "kind", kind)
    })
    return orm.pluck(choices, "id")
}
```

Each group callback starts with a fresh query for the same model. Return at least one predicate. Switching model or database, ordering and pagination inside a group fail at execution. The caller's filters, order and page remain intact. Use `whereNot(q, winning)` to exclude winners. SQL comparisons against null remain unknown, including under negation. Include a separate `whereNull` branch to match them.

To select teams that have a winning entry, pass `orm.scope(orm.table(db, "entries"), winning)` as the inner query to `orm.whereInQuery(teams, "id", inner, "team_id")`. This compiles to a single SQL statement with bound values. Groups and subqueries share a budget of eight levels, 64 conditions including group nodes and 128 bound values per statement. Apply authorization filters to each query in your application.

### Filter JSON and dates

Find profiles whose preferred languages include Portuguese and whose renewal falls in February.

```vela
import json
import orm

fn februaryRenewals(db: string) -> Result {
    profiles = orm.table(db, "profiles")
    local = orm.whereJsonContains(profiles, "prefs", "config.languages", json.quote("pt"))
    due = orm.whereDatePart(local, "renewal_at", "month", "=", 2)
    return orm.pluck(due, "id")
}
```

Store valid JSON in a text or JSON column. Paths use simple identifier keys and zero-based array positions such as `config.languages[0]`. The empty path selects the document root. Each path accepts up to 16 components. Supply a JSON scalar for comparisons. For example, `"3"` compares a number and `json.quote("3")` compares a string.

| Condition | How it matches |
| --- | --- |
| `whereJson(q, key, path, scalar)` | Compare a scalar at the selected path. Use `"null"` for JSON null. |
| `whereJsonHasKey(q, key, path)` | The path exists, including a key set to JSON null. |
| `whereJsonContains(q, key, path, scalar)` | Look for a scalar in a JSON array. |
| `whereJsonLength(q, key, path, op, size)` | Compare the length of an array. A scalar does not qualify as an array. |
| `whereDate(q, key, op, "2024-02-29")` | Compare the calendar day. |
| `whereTime(q, key, op, "12:00:00")` | Compare the clock time. |
| `whereDatePart(q, key, part, op, value)` | Compare a numeric `year`, `month`, `day`, `hour`, `minute` or `second`. |

Use `=`, `<>`, `<`, `<=`, `>` or `>=` for comparisons. Use valid whole-second timestamps in a consistent time zone across sessions. The database handles timestamp conversion and JSON numeric precision. A missing path and an SQL NULL column both fail a positive equality test.

### Group and filter totals

Use `groupBy` for one or more comma-separated columns. Each result contains those keys and an `aggregate` field. The following returns up to 25 teams with at least three scored entries, highest count first.

```vela
import orm

fn busiestTeams(db: string) -> Result {
    entries = orm.whereNotNull(orm.table(db, "entries"), "score")
    ranked = orm.page(orm.orderBy(entries, "aggregate", true), 1, 25)
    teams = orm.having(orm.groupBy("team_id"), ">=", "3")
    return orm.groupCount(ranked, teams)
}
```

`groupCount(q, group)` counts rows. `groupSum(q, group, column)`, `groupAvg`, `groupMin` and `groupMax` operate on a single column. For example, `orm.groupSum(entries, orm.groupBy("team_id, kind"), "score")?` sums scores for each team and category. Exact decimals may arrive as strings.

Query predicates run before grouping. `having(group, op, threshold)` compares a numeric aggregate with a bound decimal using `=`, `<>`, `<`, `>`, `<=` or `>=`. Use a signed decimal string with at most 19 integer and eight fractional digits. Up to eight calls combine with AND. The default order follows the group keys, which also break ties after explicit ordering. Reserve the output name `aggregate`.

### Join or combine two filtered queries

Apply the required filters separately to each input. A left join keeps teams without a matching blue entry and returns null for their entry columns.

```vela
import orm

fn teamsWithBlueEntries(db: string) -> Result {
    teams = orm.table(db, "teams")
    blue = orm.where(orm.table(db, "entries"), "kind", "blue")
    return orm.leftJoin(teams, blue, "id", "team_id", "id", "id AS entry_id, score")
}
```

`join` has the same signature and returns matching pairs only. Both forms use an equality join on the specified keys. List columns for each input separately. Use `column AS name` to avoid duplicate output fields. The two tables' IDs determine the default ordering and break ties.

`orm.union(first, second, "id, kind")?` selects the named columns from each query and removes duplicate rows. Use `unionAll` to preserve duplicates. Use `intersect` to keep only tuples present in both inputs or `except` to keep only those absent from the second input. Both remove duplicates and treat two nulls in the same position as equal. Supply the same column names with compatible types on both tables. Selected columns determine the default ordering.

Apply `orderBy` and `page` to the first query to order and page the combined result. Choose a selected output name for ordering. Both inputs must use the same database. All these grouped and combined queries accept up to 64 distinct output names and 128 bindings. Pages default to 100 rows and allow at most 1,000.

### Match on several columns

Keep the tenant boundary inside the match. The following anti-join returns stock items with no live price in the caller's tenant.

```vela
import orm

fn missingPrices(db: string, tenant: string) -> Result {
    cards = orm.where(orm.table(db, "stock_cards"), "tenant", tenant)
    live = orm.where(orm.table(db, "price_events"), "state", "live")
    account = orm.on("tenant", "=", "tenant")
    product = orm.on("sku", "=", "sku")
    keys = orm.andOn(account, product)
    return orm.pluck(orm.whereNotExists(cards, live, keys), "id")
}
```

`on(left, op, right)` compares a column from each input with a `whereCompare` operator. `onNullSafe(left, right)` also treats a pair of nulls as equal. `andOn(a, b)` and `orOn(a, b)` group conditions in the order you combine them. An expression accepts up to 32 comparisons and 16 nested groups. The driver validates every arm.

To return pairs, call `orm.joinOn(cards, live, keys, "id", "id AS event_id, price")?`. Use `leftJoinOn`, `rightJoinOn` or `fullJoinOn` with the same arguments to keep unmatched rows from the left, right or both sides. A full join preserves duplicate projections. `crossJoin(cards, live, "id", "id AS event_id")` returns every pair. Use `whereExists` or `whereNotExists` instead of returning pairs when you only need one row per matching or missing card. Both return a query you can further filter, page or count.

### Update from another table

Use `updateFrom` to copy the lowest-ID match or `updateFromLatest` for the highest. All mapped columns come from the same matching source row. Unmatched targets stay unchanged.

```vela
import orm

fn applyPrices(db: string, tenant: string) -> Result {
    cards = orm.where(orm.table(db, "stock_cards"), "tenant", tenant)
    live = orm.where(orm.table(db, "price_events"), "state", "live")
    keys = orm.andOn(orm.on("tenant", "=", "tenant"), orm.on("sku", "=", "sku"))
    return orm.updateFromLatest(cards, live, keys, "price AS cost, title AS label")
}
```

For a per-target total, call `orm.updateFromSum(products, returns, link, "stock", "+", "quantity")?`. Use `+` to add the sum, `-` to subtract it or `=` to replace the target value. A target with no non-null source amounts is left alone. Applying a delta twice changes the value twice. Track which batch you applied in the same transaction.

These updates require distinct tables in one database, an explicit target filter, and no ordering or pagination on either query. Use model tables with a non-null primary key named `id`. The mapping cannot overwrite that ID. Each operation uses one mutation statement, returns the affected count and emits one event for an observed table if any rows matched. [Joined search capture](search-joined.md) adds locking reads and outbox writes. SQLite and the MySQL drivers bind source filters twice within the 128-value statement limit. See the [cross-driver cases](../test_orm_joins.py) for nulls, rollback, event counts and rejected inputs.

### Find or write one record

Use a database **unique constraint** on the lookup column. Pass an object containing the other fields. Both helpers return the stored row with its generated ID and defaults.

```vela
import orm

fn register(db: string, code: string) -> Result {
    return orm.firstOrCreate(db, "aliases", "code", code, "{\"label\":\"new\"}")
}

fn revise(db: string, code: string) -> Result {
    return orm.updateOrCreate(db, "aliases", "code", code, "{\"label\":\"revised\"}")
}
```

`firstOrCreate` leaves an existing match unchanged. `updateOrCreate` updates it and reloads the record. Both lock existing matches in a transaction and reject ambiguous matches. A failed insert, changed identity or missing lookup after an update rolls back that scope. A concurrent insert can still win the race for a missing key. The losing call returns a failure without retrying. Handle conflicts explicitly, especially when writing inside a larger transaction.

### Model hooks and deleting by ID

For a reusable policy with automatic timestamps, typed drafts and replication, see [model writes](model-lifecycle.md).

Use [ormHooks.vel](../starter/ormHooks.vel) when a write should first pass through application code. A creating hook receives the proposed insert. An updating hook receives the locked row and the proposed changes. Each returns a JSON object containing the fields to write, or a failure to veto the write. A deleting hook receives the locked row. Return success to allow deletion.

This example assumes an `articles` table with a unique primary key `id`, a `tenant` column, text columns `title` and `slug`, and an integer `locked` flag defaulting to zero.

```vela
import json
import orm
import ormHooks
import strings

fn publish(database: string, tenant: string, title: string) -> Result {
    draft = "{\"title\":" + json.quote(title) + "}"
    return ormHooks.create(database, "articles", draft, fn[tenant](fields) {
        name = json.getString(fields, "title")?
        return success("{\"tenant\":" + json.quote(tenant) + ",\"title\":" + json.quote(name) +
            ",\"slug\":" + json.quote(strings.slug(name)?) + "}")
    })
}

fn editable(row: string) -> Result {
    if json.get(row, "locked")? != "0" { return failure("Article is locked") }
    return success("")
}

fn rename(database: string, tenant: string, id: string, title: string) -> Result {
    articles = orm.where(orm.table(database, "articles"), "tenant", tenant)
    changes = "{\"title\":" + json.quote(title) + "}"
    return ormHooks.update(articles, id, changes, fn[](row, fields) {
        editable(row)?
        name = json.getString(fields, "title")?
        return success("{\"title\":" + json.quote(name) + ",\"slug\":" + json.quote(strings.slug(name)?) + "}")
    })
}

fn remove(database: string, tenant: string, ids: string) -> Result {
    articles = orm.where(orm.table(database, "articles"), "tenant", tenant)
    return ormHooks.destroyWith(articles, ids, editable)
}

fn prune(database: string, tenant: string) -> Result {
    articles = orm.where(orm.table(database, "articles"), "tenant", tenant)
    return ormHooks.deleteFirst(orm.orderBy(articles, "id", false), 10, editable)
}
```

Derive `tenant` from the authorized caller. For writes by explicit ID pass an unordered, unpaged query. For a single key use `ormHooks.delete(articles, "42", editable)`. For several pass a JSON array such as `"[42,57]"` to `destroyWith`. Use `ormHooks.destroy(articles, ids)` to delete individually without a veto callback. A list accepts 1–100 distinct, nonempty text or signed integer keys and up to 64 KiB. The values `1` and `"1"` identify the same key. The query's filters and keys share the 128-binding limit.

For a bounded selection, use `ormHooks.deleteFirst(ordered, limit, deleting)` or `ormHooks.updateFirst(ordered, limit, changes, updating)`. These calls require a filtered, explicitly ordered query with no pagination and a limit of 1–100. A locking read selects the batch before updates can change its order. Ties on a non-ID column use ascending ID. The example's `prune` attempts to delete at most ten articles and vetoes the whole batch if one is locked.

The helpers return the affected count as text. Missing and out-of-scope records skip the hook and contribute zero. Updates cannot change the primary key. Deletion by ID list loads scoped matches in ID order with one locking read. Each update or delete reapplies the scope. A veto or failed write rolls back the whole call, including hook writes on the same connection. Inside an ORM transaction the helper uses a savepoint. Leave transaction control to the helper and defer external effects until commit.

Hooks apply only to calls through this module. Direct ORM calls and asynchronous batches keep their existing behavior. Each successful model write participates in [observation](#model-events) and [active search transactions](#synchronize-models-after-commit). To stage removals atomically, call `remove` inside [`ormsearch.durable`](#durable-search-outbox) on the same database and model. Keep the search transaction's ID and write limits in mind. The [hook tests](../test_orm_destroy.py) cover vetoes, scoped deletion, rollback and outbox capture.

### Atomic upserts

Use `orm.upsert(db, table, rows, identity, changes)` for a single bound statement that inserts missing rows and updates only the listed columns on a matching identity. The example requires a composite unique index on `(area, code)`. Enable [bulk capture](search-bulk.md) to queue the stored IDs for search.

```vela
import orm

fn setRates(db: string) -> Result {
    rows = "[{\"area\":7,\"code\":\"A\",\"price\":9},{\"area\":8,\"code\":\"A\",\"price\":1}]"
    return orm.upsert(db, "stock_rates", rows, "area, code", "price")
}
```

Supply a nonempty JSON array with identical field names in every row and at most 128 bindings in total. Both comma-separated lists must be nonempty, use distinct supplied columns and have no overlap. Identity values must be non-null and unique within the batch under the database’s type and collation rules. The builder rejects repeated literal identities. Normalize values first when the server treats different spellings as equal.

Use a primary key or complete, nonpartial unique index on exactly the identity columns. SQLite and PostgreSQL use a named conflict target. MySQL and MariaDB use `ON DUPLICATE KEY UPDATE` and check that the conflicting row matches the supplied identity before updating. A mismatch fails the statement. Those engines do not verify that you created the required unique index. Use transactional tables such as InnoDB. Avoid batches that conflict with different existing rows on multiple unique indexes.

Success returns the number of submitted rows, including unchanged matches. An observer receives one `upserted` event with that count. A failed statement or a rolled-back transaction produces no event. See the [cross-driver checks](../test_orm_query.py).

### Indexed search

`orm.all(orm.fullText(orm.table(db, "essays"), "title", "islands"))?` uses a trigger-maintained FTS5 index on SQLite, a GIN index with the simple dictionary on PostgreSQL, or a FULLTEXT index with natural language matching on MySQL and MariaDB. Index creation includes existing records. Treat the full-text column and table names as stable because the index name depends on both. Use a migration with explicit SQL to rebuild indexes if renaming an indexed table or column. SQLite requires an integer `id`. Terms, stop words, minimum token length and matching rules depend on the database. The result order follows `orderBy`. Use `search` for literal substrings.

### Meilisearch-compatible indexes

[ormsearch.vel](../starter/ormsearch.vel) talks to an optional external search service. Leave `VELA_SEARCH_PROVIDER` unset for Meilisearch or select `meilisearch`, [`algolia` or `typesense`](#algolia-and-typesense-indexes) or [`turbopuffer`](#turbopuffer-full-text-search) explicitly. An empty or unknown value fails before a request. Configure the worker process with an existing index whose primary key is `id`. Supply [scoped API keys](https://www.meilisearch.com/docs/reference/api/authorization) from the environment. Keep the master key out of the web process.

| Variable | Purpose |
| --- | --- |
| `VELA_MEILI_ENDPOINT` | HTTPS origin with no path or trailing slash, for example `https://search.example.com` |
| `VELA_MEILI_API_KEY` | Bearer key for document updates, deletion and task checks |
| `VELA_MEILI_SEARCH_KEY` | Optional read key. Searches use this when present, otherwise the API key. A search-only process can set only this key and the endpoint. |
| `VELA_MEILI_CA` | Optional absolute path to a PEM file of trusted CA certificates for a private HTTPS endpoint. Hostname checks stay enabled. |

Use an application-owned index name, apply access controls in the source query and select only public data. A dedicated index per visibility scope can keep unrelated records out of search results. The example uses an existing `public_essays` index.

```vela
import json
import orm
import ormsearch

fn publishPage(db: string, page: u64) -> Result {
    public = orm.where(orm.table(db, "essays"), "state", "ready")
    receipt = ormsearch.indexPage(orm.page(public, page, 50), "public_essays", "id, title")?
    return json.get(receipt, "taskUid")
}

fn taskStatus(uid: string) -> Result {
    progress = ormsearch.task("public_essays", uid)?
    return json.getString(progress, "status")
}

fn findEssays(words: string) -> Result {
    response = ormsearch.search("public_essays", words, 20)?
    return json.raw(response, "hits")
}
```

| Operation | Behavior |
| --- | --- |
| `update(index, docs)` | [Add or merge fields](https://www.meilisearch.com/docs/reference/api/documents/add-or-update-documents) in one document or an array of 1–100 documents. |
| `replace(index, docs)` | [Add or replace](https://www.meilisearch.com/docs/reference/api/documents/add-or-replace-documents) whole documents. Omitted fields are removed from the submitted records. |
| `indexPage(query, index, "id, title")` | Replace one nonempty SQL projection. Select `id` and keep the page at or below 100 rows. |
| `delete(index, id)` | [Remove one document](https://www.meilisearch.com/docs/reference/api/documents/delete-document) after deletion or a visibility change. |
| `task(index, uid)` | [Read a task](https://www.meilisearch.com/docs/reference/api/async-task-management/get-task) using the decimal task ID from the receipt. The adapter checks both the returned index and task ID. |
| `search(index, words, limit)`, `page(index, words, offset, limit)` | [Search with POST](https://www.meilisearch.com/docs/reference/api/search/search-with-post). Returns JSON with a `hits` array. Use a limit of 1–100 and an offset up to 1,000,000. Server limits also apply. |

Write calls return an asynchronous receipt with `taskUid`, `indexUid` and `status`. A successful task lookup can report `failed` or `canceled`. Check for `succeeded` before assuming the change is searchable. The adapter omits upstream error messages and task details. To opt in to automatic updates, use a [search transaction](#synchronize-models-after-commit).

Index names and document IDs accept 1–128 ASCII letters, digits, hyphens or underscores. Documents require distinct IDs within each request. Text queries accept up to 4,096 UTF-8 bytes. The client caps outgoing bodies at 512 KiB and replies at 1 MiB. It verifies HTTPS, disables redirects and proxies, and allows 1.5 seconds to connect and 4 seconds total. Only `VELA_ENV=testing` permits plain HTTP to `127.0.0.1` with an explicit port.

### Return current models in search order

A search index can still contain an old title or a row that has just become private. For user-facing results, give `ormsearch.models` the caller's authorized database scope and an explicit projection including `id`.

```vela
import orm
import ormsearch

fn findCurrent(database: string, author: string, words: string) -> Result {
    essays = orm.where(orm.table(database, "essays"), "state", "ready")
    visible = orm.where(essays, "author_id", author)
    return ormsearch.models(visible, "public_essays", "id, title", words, 0, 20)
}
```

Derive the scope from the authorized request. Keep it unordered and unpaged. Call outside a transaction. The last two arguments are the provider offset and limit. For a nonempty page, one bound SQL query checks the IDs and loads the requested columns. Deleted and out-of-scope rows disappear. The result is a ranked JSON array with current SQL values. It can be shorter than the provider page or empty. No hit metadata or provider total is returned.

Use `ormsearch.keys(visible, "public_essays", words, 0, 20)?` for current IDs alone, or `ormsearch.first(visible, "public_essays", "id, title", words, 20)?` for the first visible model among the first 20 hits. A window with no visible match returns JSON `null` from `first`. Duplicate or malformed hit IDs and failed reads return errors. The lower-level `search` and `page` calls still return provider data directly. Keep separate indexes where even ranking or gaps between results could reveal sensitive information.

### Filter, sort and load related search results

Use [ormSearchQuery.vel](../starter/ormSearchQuery.vel) for filters and sorting before pagination on Meilisearch, [Algolia](algolia-queries.md), Typesense and Turbopuffer. For literal prefix matching or full-text ranking, use [local search](local-search.md). See [hosted index setup](search-setup.md) for Algolia and Typesense. Review [engine limits](search-profiles.md#filter-and-order-across-engines) before selecting fields. Configure the index's filterable and sortable attributes first. Pass the corresponding comma-separated public field lists to `options` in application code. The primary key `id` is always allowed as a filter by the helper. Meilisearch still needs that attribute configured for filtering when you use it.

```vela
import orm
import ormSearchQuery

fn findEssays(database: string, author: string, words: string, offset: u64) -> Result {
    essays = orm.where(orm.table(database, "essays"), "state", "ready")
    visible = orm.where(essays, "author_id", author)
    options = ormSearchQuery.options("topic, year", "year, id")
    options = ormSearchQuery.whereIn(options, "topic", "[\"design\",\"science\"]")
    options = ormSearchQuery.whereInteger(options, "year", ">=", i64(2020))
    options = ormSearchQuery.orderBy(options, "year", true)
    options = ormSearchQuery.orderBy(options, "id", false)
    notes = orm.matching(orm.children("notes", "essay_id"), "approved", "1")
    return ormSearchQuery.eager(visible, "public_essays", "id, title", words, options,
        offset, 20, orm.columns(notes, "body"))
}
```

For just the parent records call `ormSearchQuery.models(visible, "public_essays", "id, title", words, options, offset, 20)`. Both calls request only IDs from the search engine, then load current SQL values in rank order using the caller's visibility scope. Keep every authorization condition in that scope. The helper applies relation conditions separately. Here the approved notes for all visible essays take one additional query. Include any local foreign key required by an owner relation in the parent projection.

Combine up to 16 filters with AND and up to eight distinct sort fields in priority order. Typesense limits sorting to three fields and excludes `id`. Algolia requires a configured replica for the requested order. Pass `true` to `orderBy` for descending order. Use `whereText` and `whereBoolean` with `=` or `!=`. Signed `whereInteger` also accepts `<`, `<=`, `>` and `>=`. Use `whereIn` or `whereNotIn` with a JSON array of 1–100 strings or signed integers. Text literals accept 1–512 bytes and exclude quotes, backslashes and control characters. Keep the encoded clauses within 64 KiB. Invalid options and other providers fail before a request. See the [loopback tests](../test_orm_search_query.py) for the request body and query counts.

### Synchronize models after commit

To capture ordinary writes without wrapping each operation, [register a search profile](search-profiles.md). The same registration covers [model futures and batches](search-futures.md). Enable [bulk capture](search-bulk.md) for imports, upserts, joined updates and filtered mutations. Use [child writes](search-relations.md) to refresh a parent or [soft deletes](soft-deletes.md) to restore a hidden row.

Use `ormsearch.transaction` around a write to one searchable model. Give it an unordered, unpaged query describing which rows may be public, an application-owned index and a list of public columns including `id`. Authorize the write separately. The visibility query controls what reaches search.

```vela
import orm
import ormsearch

fn publish(database: string, id: string) -> Result<ormsearch.Sync> {
    public = orm.where(orm.table(database, "essays"), "state", "ready")
    return ormsearch.transaction(public, "public_essays", "id, title", fn[id](db) {
        row = orm.where(orm.table(db, "essays"), "id", id)
        return orm.update(row, "{\"state\":\"ready\"}")
    })
}
```

Let the helper manage the outer transaction. Use ordinary nested `orm.transaction` calls for savepoints. A rollback discards the keys recorded in that scope. Only after a successful outer commit does the worker reread each distinct key through the visibility query. It replaces the projected document or removes it if the row is hidden or gone. A read error leaves the existing document alone. The helper leaves [model events](#model-events) available to the caller.

The returned `Sync` holds the callback's `value`, a JSON array of accepted `receipts` and a JSON array of `failed` string IDs. Check both arrays. A search failure leaves the database change committed. Retry just the key with `ormsearch.sync(public, "public_essays", "id, title", id)?` outside a transaction. This returns the provider receipt or reports the error directly. Never replay a committed write to repair search.

Use stable, canonical IDs and a unique primary key named `id`. The helper tracks up to 100 successful single inserts, including single related inserts, and single-row changes with an explicit top-level `id` equality filter. For generated IDs use SQLite integer primary keys, PostgreSQL defaults or MySQL/MariaDB auto-increment keys. Keep bulk operations, raw SQL, asynchronous writes and changes to other models separate. Use explicit sync for their affected IDs, saving keys before a bulk delete. A provider call can block the worker. Use small transactions or the [durable search outbox](#durable-search-outbox). The [loopback tests](../test_orm_search.py) cover projection, commit visibility, rollback, removal and repair.

### Durable search outbox

Use `ormsearch.durable` to commit a model change and a record of the pending search update together. Install the table once with `ormsearch.install(database)?` outside a transaction. Use a persistent database with transactional tables. The writer needs the selected provider name but no provider credentials. Only the worker makes network calls.

```vela
import orm
import ormsearch

fn visible(database: string) -> orm.Query {
    return orm.where(orm.table(database, "essays"), "state", "ready")
}

fn publish(database: string, id: string) -> Result {
    return ormsearch.durable(visible(database), "public_essays", "id, title", fn[id](db) {
        row = orm.where(orm.table(db, "essays"), "id", id)
        return orm.update(row, "{\"state\":\"ready\"}")
    })
}

fn run(database: string, name: string, input: string) -> Result {
    db = orm.connection(database)
    if name == "search:install" { return ormsearch.install(db) }
    if name == "search:drain" {
        result = ormsearch.drain(visible(db), "public_essays", "id, title", 4)?
        return success(text(result.succeeded) + " succeeded, " + text(result.pending) +
            " pending, " + text(result.failed) + " failed")
    }
    return failure("Unknown application command")
}
```

Authorize the edit before calling `publish`. Use the same database as the worker. Add the two command branches to [commands.vel](../starter/commands.vel), preserving your existing commands. Run the installer before enabling writers. Start a [recurring command](development.md#run-a-recurring-command) with the worker's search credentials.

```sh
./vela web call "$app" search:install
./vela web tick:work "$app" search:drain --interval-ms 1000 --immediate
```

The same [single-row tracking rules](#synchronize-models-after-commit) apply. The callback's result is returned after commit. A failed outbox write rolls back the model changes. Savepoint rollback discards the corresponding IDs. For bulk edits, call `ormsearch.enqueue(visible(db), "public_essays", "id, title", id)?` for each affected ID inside the same ORM transaction. Save the IDs before deleting rows.

Repeated edits to one key share one pending row. For a busy record, replace `durable` with `debounced` to wait for five quiet seconds, capped at one minute from the first edit. This sets the earliest delivery time. A worker must still run. The outbox holds the document ID, a fingerprint of the provider, index, model, filters and column list, and delivery state. It omits record contents, credentials and filter text. Keep the exact scope, endpoint and index prefix stable across processes. Drain outstanding work before changing them.

Each `drain` call examines 1–100 eligible rows outside a transaction. Workers claim individual keys with 30-second leases. Keep host clocks synchronized. The worker rereads the public projection and replaces or removes the document. An interrupted worker leaves a recoverable lease. A superseded response cannot clear a newer revision. Delivery is at least once. After a lost reply or an expired lease the provider may receive the same operation again.

- `succeeded` counts completed writes. Meilisearch and Algolia require a successful task lookup. Typesense and Turbopuffer report completion inline.
- `pending` counts accepted tasks, work still processing and superseded attempts in this pass. The worker polls accepted tasks after one second. A failed poll retains the task ID.
- `failed` counts failed reads, transfers and terminal task failures in this pass. Retries wait one second, then five seconds, then 30 seconds. A failed or canceled task triggers a fresh read on retry. Inspect IDs after ten failures with `ormsearch.parked(visible(db), "public_essays", "id, title", 100)?`. Fix the cause and call `enqueue` for the ID. A new tracked edit also resets the retry count.

The [outbox tests](../test_orm_search_outbox.py) use separate writer and worker processes, SQLite, a test clock and a loopback search service.

### Repair and backfill the search index

After [installing the outbox](#durable-search-outbox), call `ormsearch.enqueueAll(visible(db), "public_essays", "id, title", 50)?` outside a transaction to import existing visible rows. It returns the number of pages staged as text. The backfill reads only IDs. Each page of 1–100 rows commits independently. The scan stops at the initial maximum ID. Use nonnegative integer IDs of at most 16 digits. Rerun after interruption to refresh earlier entries and pick up later rows. A backfill cannot discover rows already deleted or hidden.

For a bulk write without automatic capture, save the affected IDs before the change. Inside the same ORM transaction, use `ormsearch.enqueueMany(visible(db), "public_essays", "id, title", ids)?`. The whole list stages in one savepoint and returns the number of keys as text. Pass a JSON array of 1–100 distinct document IDs. Strings follow the index naming rules. Unsigned decimal numbers can have up to 16 digits. The values `1` and `"1"` identify the same document. Include keys that should be removed.

For an [atomic model batch](#atomic-model-batches) without a registered profile, append the same repairs before submitting the ticket. This example assumes the caller has authorized every ID for withdrawal.

```vela
import db
import orm
import ormAsync
import ormBatch
import ormSearchBatch

fn withdraw(database: string, ids: string) -> Result {
    essays = orm.table(database, "essays")
    visible = orm.where(essays, "state", "ready")
    selected = orm.whereIn(essays, "id", ids)
    edits = ormBatch.update(ormBatch.start(database), selected, "{\"state\":\"draft\"}")?
    batch = ormSearchBatch.enqueue(edits, visible, "public_essays", "id, title", ids)?
    return db.await(ormAsync.transaction(batch, 5000)?)
}
```

Each group of up to 16 keys adds one upsert step and one result to the batch. The usual 64-step and 256 KiB limits apply. Use known IDs on the same database. The batch cannot infer generated keys. Failed steps roll back the edits and repairs together. After a timeout, check whether the transaction committed before resubmitting. All three helpers schedule immediate work for the same `drain` worker and preserve any active delivery lease.

The [model search tests](../test_orm_search_models.py) cover scoped reads, stale hits, savepoints and bounded imports. The [batch tests](../test_orm_search_batch.py) cover cancellation, rollback and delivery after commit.

### Algolia and Typesense indexes

With `VELA_SEARCH_PROVIDER=algolia` or `VELA_SEARCH_PROVIDER=typesense`, the same `ormsearch` calls reach [Algolia](https://www.algolia.com/doc/rest-api/search/) or [Typesense](https://typesense.org/docs/latest/api/). Each provider reads only its own variables, so Meilisearch credentials are never sent elsewhere. `<P>` stands for `ALGOLIA` or `TYPESENSE`.

| Variable | Purpose |
| --- | --- |
| `VELA_ALGOLIA_APP_ID` | Application ID of 1–32 ASCII letters or digits. Required for Algolia. |
| `VELA_ALGOLIA_ENDPOINT` | Optional HTTPS origin for every Algolia request. By default, writes use `https://<app>.algolia.net` and searches use `https://<app>-dsn.algolia.net`. |
| `VELA_TYPESENSE_ENDPOINT` | HTTPS origin of the Typesense cluster with no path, for example `https://xyz.a1.typesense.net`. Required for Typesense. |
| `VELA_<P>_WRITE_KEY` | Key for document writes, deletion and Algolia task checks. Every write requires it. |
| `VELA_<P>_SEARCH_KEY` | Search-only key. Searches never fall back to the write key. When a process sets both keys, they must differ. |
| `VELA_<P>_INDEX_PREFIX` | Optional prefix of 1–64 ASCII letters, digits, hyphens or underscores. It is added to every index name, so `books` becomes `staging_books`. The prefix and name together accept up to 128 bytes. |
| `VELA_<P>_CA` | Optional absolute path to a PEM file of trusted CA certificates for a private HTTPS endpoint. Hostname checks stay enabled. |
| `VELA_TYPESENSE_QUERY_BY` | Comma-separated fields that Typesense searches, for example `title,summary`. Required for searches. Accepts 1–16 names of letters, digits, `_`, `.` or `-`. Every searched collection needs these fields. |

```sh
export VELA_SEARCH_PROVIDER=typesense VELA_TYPESENSE_INDEX_PREFIX=production_
export VELA_TYPESENSE_ENDPOINT=https://search.example.com VELA_TYPESENSE_QUERY_BY=title
# Inject VELA_TYPESENSE_WRITE_KEY into the worker and VELA_TYPESENSE_SEARCH_KEY into the web process.
```

These providers always require verified HTTPS, including under `VELA_ENV=testing`. A missing, malformed or shared key, an invalid prefix or a relative CA path fails before any connection. The error names the variable but never its value. At the provider, limit each key to the prefixed index names and the operations it needs, such as Algolia's `addObject`, `deleteObject` and `search` ACLs or Typesense's `documents:import`, `documents:delete` and `documents:search` actions.

| Operation | Algolia | Typesense |
| --- | --- | --- |
| `update(index, docs)` | A `partialUpdateObject` batch that merges fields and creates missing records | An `import` with `action=emplace` |
| `replace(index, docs)`, `indexPage` | An `updateObject` batch that replaces whole records | An `import` with `action=upsert` |
| `delete(index, id)` | Deletes one record and returns a task receipt | Deletes one document. A missing document fails with HTTP 404. |
| `task(index, uid)` | Reads the task. `published` becomes `succeeded` and `notPublished` becomes `processing`. | Fails because imports finish before the reply |
| `search`, `page` | Queries with `offset` and `length` and no highlighting | Sends one `multi_search` POST, which keeps query text out of URLs |

Write documents as for Meilisearch. Integer IDs must be non-negative and have at most 16 digits. For Algolia, the adapter copies each ID into a text `objectID` beside the original `id`, and it rejects records that already contain `objectID`. Typesense requires text IDs, so an integer ID such as `7` is stored as `"7"`. The adapter sends no other action. Index clears, index deletion and batches for other indexes are refused before the key is attached.

Algolia write receipts contain `taskUid`, `indexUid` and `status: "enqueued"`. Typesense receipts contain `indexUid` and `status: "succeeded"`, with no `taskUid`. In both cases, `indexUid` is the application's name without the prefix. A Typesense import can store some documents and reject others. The call then fails with the rejected count and omits the provider's messages. Fix the data and send the whole page again. Both import actions are idempotent.

Searches return `{"hits":[...],"offset":n,"limit":n,"total":n}`. `total` comes from Algolia's `nbHits` or Typesense's `found`. Each hit is a stored record. Algolia records include `objectID`. Typesense hits are unwrapped from `document`, so highlights, scores and request parameters are dropped. Algolia stops at its `paginationLimitedTo` index setting, which defaults to 1,000 hits. The body, reply, timeout, redirect and proxy limits match the Meilisearch adapter.

### Turbopuffer full-text search

Set `VELA_SEARCH_PROVIDER=turbopuffer` for [BM25 full-text queries](https://turbopuffer.com/docs/fts). The worker maps each index to a namespace. Use a separate namespace for each visibility scope and project only public fields.

```sh
export VELA_SEARCH_PROVIDER=turbopuffer
export VELA_TURBOPUFFER_REGION=aws-us-west-2
export VELA_TURBOPUFFER_QUERY_BY=title
export VELA_TURBOPUFFER_INDEX_PREFIX=public_
```

Supply `VELA_TURBOPUFFER_WRITE_KEY` for writes and `VELA_TURBOPUFFER_SEARCH_KEY` for queries. Only the key for the requested operation is required. If both are present they must differ. An explicit `VELA_TURBOPUFFER_ENDPOINT` HTTPS origin overrides the region. Use `VELA_TURBOPUFFER_CA` for an absolute path to a private CA bundle.

```vela
import orm
import ormsearch

fn publishBooks(database: string) -> Result {
    books = orm.where(orm.table(database, "books"), "state", "public")
    return ormsearch.indexPage(orm.page(books, 1, 50), "books", "id, title")
}

fn findBooks(words: string) -> Result {
    return ormsearch.page("books", words, 0, 20)
}
```

Call `indexPage` on a nonempty page after the SQL transaction commits. The adapter sends a [namespace write](https://turbopuffer.com/docs/write) with a schema for one string field. `replace` and `indexPage` use `upsert_rows`, convert IDs to strings and require that field. `update` uses `patch_rows` for existing rows. If fewer rows change than requested the call fails. Some rows may already have changed. `delete` accepts an already absent ID. Successful writes report `succeeded` immediately.

A [query](https://turbopuffer.com/docs/query) requests the top `offset + limit` matches and returns `hits`, `offset` and `limit`. The adapter removes score metadata. It has no total count. Use 1–100 results per page and keep the sum at or below 1,000. The [local HTTPS tests](../test_orm_search_hosted.py) check payloads, key selection and response handling.

### Numbered pagination

`orm.paginate(query, number, size)` reads a page and counts all matches with a second query. The response includes `data`, `current_page`, `per_page`, `from`, `to`, `prev_page`, `next_page`, `has_more_pages`, `total` and `last_page`. Empty results have one page and null row positions. A missing neighbor has a null page number.

`orm.simplePaginate(query, number, size)` reads one extra record to decide whether another page exists. It uses one query and omits `total` and `last_page`. Both variants accept pages starting at 1 and sizes from 1 to 1,000. Concurrent changes may shift offset pages or affect the separate count. Use a cursor to traverse a changing feed.

### Cursor pagination

```vela
import orm

fn feed(db: string, token: string) -> Result {
    published = orm.where(orm.table(db, "essays"), "state", "ready")
    return orm.cursor(orm.orderBy(published, "rating", true), token, 25)
}
```

Pass an empty token for the first page. The JSON object contains `data`, `per_page`, `next_cursor` and `previous_cursor`. A missing neighbor has a null cursor. Each query fetches at most one extra record. Ordering defaults to ascending ID, and other orders use ascending ID as the tie-breaker. Use non-null sortable columns and index the sort keys. Cursors carry the public order values and ID. Always rebuild the same authorized filters on each request. The opaque token supplies a position and carries no access rights. Avoid combining a cursor with numbered pagination.

### Process matching rows in batches

`orm.chunkById(query, size, visit)` gives the visitor the database and a JSON array containing up to 1,000 records. Pass an unordered, unpaged query over signed integer IDs. The return value is the number of nonempty batches as text. An empty result invokes no visitor. A visitor failure stops the scan immediately.

```vela
import orm
import json

fn archive(db: string, restricted: bool, ceiling: string) -> Result {
    pending = orm.where(orm.table(db, "work_items"), "state", "pending")
    selected = orm.when(pending, restricted, fn[ceiling](q) {
        return orm.whereBetween(q, "id", "1", ceiling)
    })
    return orm.chunkById(selected, 50, fn[](connection, rows) {
        i = 0
        row = json.at(rows, i)
        while row.ok {
            item = orm.where(orm.table(connection, "work_items"), "id", json.get(row.value, "id")?)
            orm.update(orm.where(item, "state", "pending"), "{\"state\":\"done\"}")?
            i = i + 1
            row = json.at(rows, i)
        }
        return success("")
    })
}
```

The scan reads the highest matching ID once, then pages by ascending ID. Records can leave the filter during the scan without shifting later batches. New IDs above the initial maximum stay out of this run. Keep IDs stable. Other changes within the original range can affect later pages. Each batch performs its own read. Use a transaction around the scan if its database changes must commit together.

For [model futures](#asynchronous-model-queries), use `ormAsync.chunkById(query, size, visit, 5000)?` for ascending IDs or `ormAsync.chunkByIdDesc(query, size, visit, 5000)?` for descending IDs. Each awaits a ticket for the initial maximum or minimum, then one per cursor page. Other unwatched tickets can progress during the waits. Each visitor finishes before the next page starts.

To load relationships on each page, use `ormAsync.eagerChunkById(authors, books, 50, visit, 5000)?` or `ormAsync.eagerChunkByIdDesc` with the same arguments. Choose at most 128 parents per page. A failed relationship query stops the scan before the visitor receives that page.

One deadline of 1–30,000 milliseconds covers the scan. The synchronous visitor counts against the deadline and runs to completion. A timeout cannot undo its writes. Use the same ID and size constraints as the synchronous scan. To cancel individual tickets directly, use `ormAsync.cursor` or `ormAsync.eagerCursor`.

### Visit one model at a time

Use `ormAsync.lazyById` to visit matching rows in ascending ID order. This example stops at the first unread item. The result is the number of visited rows as text, including the row that stopped the scan.

```vela
import json
import orm
import ormAsync

fn untilUnread(database: string, reader: string) -> Result {
    items = orm.where(orm.table(database, "items"), "reader_id", reader)
    return ormAsync.lazyById(items, 50, fn[](path, row) {
        return success(json.raw(row, "read_at")? != "null")
    }, 5000)
}
```

The visitor receives the database and one JSON object. Return `success(true)` to continue, `success(false)` to stop or `failure(message)` to propagate an error. Empty scans return `"0"`. Use `lazyByIdDesc` to start at the highest ID.

Each scan buffers a page of 1–1,000 records and waits for its model ticket before calling the visitor. For relationships, use `ormAsync.eagerLazyById(authors, books, 50, visit, 5000)?` or `eagerLazyByIdDesc` with up to 128 parents per page. A failed relationship load stops the scan before any row from that page reaches the visitor.

The same ID bounds and deadline apply as for [batch scans](#process-matching-rows-in-batches). Stopping skips the rest of the page and prevents another request. A synchronous visitor can run past the deadline. The scan checks time before and after each call and cannot undo completed writes. The caller still owns any independent tickets it created.

### Route model binding

```vela
import orm
import web

fn essay(db: string, writerId: string, id: string) -> web.Response {
    scope = orm.where(orm.table(db, "essays"), "writer_id", writerId)
    article = orm.bind(scope, "id", id)
    if article.status == 404 { return web.error(404, "Essay not found") }
    if article.status != 200 { return web.error(500, "Could not load essay") }
    return web.data(200, article.row)
}
```

Pass the route value from `router.param` and choose the lookup column in application code. The `id` binding accepts positive signed 64-bit decimal IDs without leading zeros. Other columns accept nonempty strings such as a unique slug. The helper keeps the query's scopes. Missing or invalid values yield status 404 and query failures yield 500. The controller returns the response through middleware.

### Bind a parent and child before a route handler

[routeModels.vel](../starter/routeModels.vel) resolves a route parameter inside an application-supplied ORM query. A checked callback receives the matching row only after the lookup succeeds. Use `routeModels.bind(action, query, routeModels.Key("writer", "id"), handler)` for a single model. The handler takes a `routes.Action` and the row as JSON, and returns a `web.Response`.

For a nested route, pass both authorized scopes and the foreign key on the child. In this example the route is `/writers/{writer}/essays/{essay}`. The parameter `writer` contains a public handle. The helper uses the matched writer's stored `id` to constrain `essays.writer_id`. Different writers may have the same essay slug.

```vela
import json
import orm
import routeModels
import routes
import web

fn show(action: routes.Action, writer: string, essay: string) -> web.Response {
    title = json.raw(essay, "title")
    if !title.ok { return web.error(500, "Missing title") }
    return web.data(200, "{\"title\":" + title.value + "}")
}

fn article(action: routes.Action) -> web.Response {
    writers = orm.where(orm.table(action.database, "writers"), "public", "1")
    essays = orm.where(orm.table(action.database, "essays"), "published", "1")
    return routeModels.nested(action, writers, routeModels.Key("writer", "handle"),
        essays, routeModels.Key("essay", "slug"), "writer_id", show)
}

fn register(group: routes.Group) -> routes.Group {
    return routes.get(group, "/writers/{writer}/essays/{essay}", article)
}
```

Choose the parameter and column names in application code. Use unordered, unpaged queries on the action's database. Require each lookup key to be unique within its scope. The helper loads complete rows for the callback. Return only permitted fields. Authorize the request before binding and repeat ownership checks on any subsequent write.

A missing or malformed parameter on a matched action returns 400. A noncanonical numeric `id`, a missing model or a record outside the scope returns 404. Ambiguous custom keys, query failures and incompatible scopes return 500. No handler runs on a binding failure. A rejected parent stops before the child query. The [loopback tests](../test_route_models.py) check these cases and continued service after an error.

## Transactions and workers

By default each worker reuses one ORM connection. Switching databases closes the previous session unless [pooling](#session-pools-and-read-replicas) is enabled. Switching is disallowed during a transaction or while committed model events are waiting. The first call of the next request checks a reused server connection. Writes are never automatically replayed. A failed commit may leave the result unknown, so reconcile the data before retrying.

```vela
import orm

fn writePair(db: string) -> Result {
    orm.insert(db, "tags", "{\"id\":3,\"label\":\"Science\"}")?
    return orm.insert(db, "tags", "{\"id\":4,\"label\":\"Geology\"}")
}

fn createPair(db: string) -> Result {
    return orm.transaction(db, writePair)
}
```

`orm.transaction(db, work)` begins a transaction, invokes the [checked callback](https://github.com/xcrap/vela/blob/main/docs/callbacks.md#scoped-captures) once with the database and returns the callback's result after commit. Returning failure or propagating an error with `?` rolls back that scope. A nested transaction uses a savepoint. Keep the transaction boundaries in the helper. External effects such as sending a message cannot be rolled back.

For manual control, call `orm.begin(db)?` and then `return orm.finish(db, writePair(db))`. Pass the entire result to `finish` so both paths reach it. Direct `commit(db)` and `rollback(db)` calls are also available. Nested calls to `begin` create savepoints, up to 32 levels including the outer transaction. A SQL failure blocks further statements at that level until rollback. The host discards connections with unfinished transactions after the handler returns. Keep schema operations outside data transactions on MySQL and MariaDB.

## Typed records

`db:model APP tags` reads column metadata and writes `tags_record.vel` beside your controllers. Import the generated module to use typed filters and field access. Add `--writes` for [typed drafts and scoped changes](model-lifecycle.md#generate-typed-writes) on a table with a single primary key named `id`.

```vela
import orm
import tags_record

fn readTag(db: string, id: i64) -> Result {
    q = tags_record.where_id(tags_record.query(db), id)
    row = tags_record.decode(orm.first(q)?)
    if !row.valid { return failure("Missing or invalid tag") }
    return success(row.label)
}
```

The generator supports integer, text and Boolean fields. Date, time, UUID and JSON columns decode as strings. MySQL `TINYINT(1)` is treated as Boolean. A nullable column adds a `name_is_null` flag. The current record limit allows seven fields including nullable flags, plus `valid`. Larger models and other types can use explicit projections and JSON. Run `db:check APP` in CI against the migrated database to catch schema or generated code drift. After reviewing a change, `db:model APP tags --refresh` replaces an unedited generated file. Keep custom methods in a sibling module.

## Relationships

Given an `authors` table and `articles.author_id`, resolve related rows from records already loaded by the application.

```vela
author = orm.find(db, "authors", "1")?
if author != "null" {
    children = orm.hasMany(db, "articles", "author_id", author)?
    article = orm.hasOne(db, "articles", "author_id", author)?
    if article != "null" {
        owner = orm.belongsTo(db, "authors", "author_id", article)?
        print(owner)
    }
    print(children)
}
```

`hasOne` returns the first matching child by ID. Use a unique constraint for a one-to-one relationship. `hasMany` returns the first 100 matches. Use a filtered query with `page` for additional records. A NULL foreign key produces `null` from `belongsTo`.

### Write related rows

`createRelated` accepts a single JSON object or a batch and sets the foreign key from an explicit integer or text parent ID. It rejects a supplied foreign key, including a spelling that differs only in case. All rows go into one bound insert. Use a database foreign key to require an existing parent.

```vela
import orm

fn publish(db: string, authorId: string) -> Result {
    author = orm.findOrFail(db, "authors", authorId)?
    return orm.createRelated(db, "articles", "author_id", author, "{\"title\":\"Ocean islands\"}")
}

fn reassign(db: string, articleId: string, authorId: string) -> Result {
    article = orm.where(orm.table(db, "articles"), "id", articleId)
    if authorId == "" { return orm.dissociate(article, "author_id") }
    return orm.associate(article, "author_id", orm.findOrFail(db, "authors", authorId)?)
}
```

`associate` and `dissociate` update all matching rows and require a filter. Dissociation writes SQL NULL, so the column must be nullable. All three helpers return the affected row count. Scope both sides to authorized records before writing.

### Filter by related rows

```vela
import orm

fn activeWriters(db: string, page: u64) -> Result {
    essays = orm.children("essays", "writer_id")
    ready = orm.matching(essays, "state", "ready")
    writers = orm.whereCount(orm.table(db, "writers"), ready, ">=", 2)
    return orm.simplePaginate(writers, page, 25)
}
```

Use `whereHas(query, relation)` or `whereMissing(query, relation)` to check existence. `whereCount` compares a collection size against a nonnegative signed 64-bit threshold with `=`, `<>`, `<`, `<=`, `>` or `>=`. The database evaluates the correlated condition before pagination. Direct, through and many-to-many relations support `matching` filters. Keep nested loads, projections, aggregates and dynamic `morphTo` descriptors out of these predicates.

### Eager loading

Use `eager` for a collection to avoid one query per record. The example uses the writers and essays tables above.

```vela
import orm

fn contributors(db: string) -> Result {
    writers = orm.page(orm.table(db, "writers"), 1, 25)
    return orm.eager(writers, orm.children("essays", "writer_id"))
}

fn submissions(db: string) -> Result {
    byline = orm.named(orm.owner("writers", "writer_id"), "author")
    return orm.eager(orm.table(db, "essays"), byline)
}
```

`children` adds an array. `oneChild` adds the first child by ID, and `owner` follows a foreign key back to its parent. A missing single record yields `null`. The output field defaults to the related table name. Use `named` to avoid overwriting an existing field. To add another relationship to already fetched rows, call `orm.load(db, rows, relation)?`.

An unfiltered direct relationship needs one parent query and at most one related query. A many-to-many read uses a join for that second query. Use `orm.eagerOne(query, relation)` for a single record or `null` on a miss. `orm.eagerCursor(query, relation, token, size)` preserves cursor metadata and loads the page's `data` records.

### Nested eager loading

For example, suppose each essay has many reviews and the application also needs a count of approved reviews. Both child branches below share one collection of essays.

```vela
import orm

fn reviewed(db: string) -> Result {
    writers = orm.page(orm.table(db, "writers"), 1, 25)
    essays = orm.columns(orm.children("essays", "writer_id"), "id, title")
    reviews = orm.children("reviews", "essay_id")
    approved = orm.matching(reviews, "state", "approved")
    branch = orm.nested(essays, orm.named(orm.counted(approved), "approved_count"))
    branch = orm.nested(branch, orm.columns(orm.latestChild("reviews", "essay_id"), "id, state"))
    return orm.eager(writers, branch)
}
```

For up to 127 essays this takes at most four queries. The approval filter occupies one of 128 binding slots. Every level gathers distinct keys from the preceding level. Empty branches issue no SQL. A shared parent can appear under several children without repeating its lookup. A deeper chain uses `orm.nested(essays, orm.nested(reviews, reviewer))`.

| Helper | Result |
| --- | --- |
| `matching(relation, column, value)`, `matchingCompare(relation, column, op, value)` | Add an equality test or another `whereCompare` operator on the related table. Up to eight related and pivot filters combine with AND. |
| `columns(relation, names)` | Read only the chosen fields. Supply 1–64 comma-separated identifiers and include the keys needed for nested lookups. |
| `latestChild(table, foreignKey)` | One matching child with the largest ID, or `null`. |
| `orderRelated(relation, column, descending)` | Sort a collection by a related column. Nulls come last and ascending ID breaks ties. |
| `takeRelated(relation, size)` | Keep 1–1,000 matches per parent. A parent with no matches gets an empty array. |
| `ofMany(relation, column, descending)` | Choose one record per parent by the same sort rules. A parent with no matches gets `null`. |
| `through("reviews", "essays", "writer_id", "essay_id")` | All reviews for a writer via `essays.writer_id` and `reviews.essay_id`. Intermediate rows stay out of the result. |
| `oneThrough(...)` | The lowest-ID match on the same joined path. |
| `counted(relation)` | Group a collection by parent and return an integer, including zero for missing matches. The default field ends in `_count`. Counts cannot have nested children or a projection. |
| `withExists(relation)` | Boolean existence flag ending in `_exists`, including for single-valued relations. |
| `withSum(relation, column)`, `withAvg(relation, column)`, `withMin(relation, column)`, `withMax(relation, column)` | One grouped aggregate per parent key. The default name includes operation and column, such as `essays_sum_rating`. |

For example, `orm.eager(writers, orm.withSum(essays, "rating"))?` loads totals without fetching every essay. Use `orm.load` for additional aggregates or `orm.named` for a custom result key. Empty groups and all-null measures yield zero for sums and null for averages and extremes. Exact decimals may be strings. Aggregates accept related filters and reject projections and nested children.

For each writer's two highest-rated essays, use `orm.takeRelated(orm.orderRelated(essays, "rating", true), 2)`. For one best essay, use `orm.ofMany(essays, "rating", true)`. The database ranks each writer's matching rows before the graph budget is applied. These operations and single-child selection require SQL window functions. Apply one ordering and one limit to a collection. Omit ordering and limits when computing aggregates or filtering parents with `whereHas` or `whereCount`.

Use explicit projections before returning data to clients. An unrestricted load reads every column. Use `orm.select` followed by `orm.load` to project the root records. Choose all table and column names in application code. The loader reserves the `__vw_` prefix for hidden join, rank and pivot columns. A relationship may not overwrite a parent field or a sibling branch. Link writes accept plain pivot descriptors only.

Each call accepts at most 128 root records, five relationship levels, 16 branches, 1,000 fetched or expanded rows in each branch and 4,096 expanded rows across the graph. Batches hold up to 128 bound parameters including filters. Larger levels split into batches. A limit violation returns a failure so the application can request a narrower page.

### Polymorphic relationships

Suppose `marks` contains `subject_type` and `subject_id`. Load the inverse relation with a fixed map of stored aliases to permitted tables.

```vela
import orm

fn marked(db: string) -> Result {
    target = orm.morphTo("subject", "{\"essay\":\"essays\",\"writer\":\"writers\"}")
    return orm.eager(orm.table(db, "marks"), target)
}
```

The loader groups IDs by target table and issues one query per batch for each table represented. Two null fields produce a null target. An unknown alias or a missing key fails the load. Allow up to 16 aliases and supply the map in trusted code. Use `orm.morphMany("marks", "subject", "essay")` from an essay to get all its marks, or `orm.morphOne` for the first mark by ID.

### Query diagnostics

`orm.queryCount()` returns the number of ORM statements attempted in this request, across all connections. `orm.statements(db)?` is the counter for the current connection. Read a snapshot at any time using `orm.stats()?` or just the warnings with `orm.nPlusOne()?`. Reading either adds no SQL.

```vela
import orm

fn checkBudget(db: string) -> Result {
    before = orm.queryCount()
    rows = orm.eager(orm.table(db, "writers"), orm.children("essays", "writer_id"))?
    if orm.queryCount() - before > 2 { return failure("Expected at most two queries") }
    return success(rows)
}
```

The snapshot contains `count`, `reads`, `writes`, `failed`, `elapsed_us`, `n_plus_one`, `warnings` and `truncated`. The worker resets these at the end of the request, even on a rollback. A command gets one snapshot for the lifetime of its process. Totals include failed driver calls, schema creation and rolled-back operations. They exclude transaction control, connection probes, rejected builder inputs and SQL outside the ORM.

The third successful occurrence of the same parameterized lookup on one connection raises a possible N+1 warning. Use `./vela web serve APP --inspect` on loopback and open `/__vela` for the local request history. Each group reports `driver`, `table`, `shape`, `count` and `elapsed_us`. Values remain bound separately. The snapshot omits paths, credentials, query arguments and returned records. Bulk IN filters, cursor scans, lock reads and ordinary writes count toward totals without creating warnings. Intentionally repeated reads can also qualify. Inspect the calling loop and consider eager loading before changing code. The detector stores up to 64 patterns of at most 1,024 characters. `truncated` records whether any candidate was omitted. Keep schema names and query diagnostics private.

### Many-to-many links

Use a pivot table with two foreign keys and a composite primary key. For example, after creating `writers` and `topics` with integer IDs, add this migration.

```json
{
  "schema": [{
    "create": "writer_topic",
    "columns": {
      "writer_id": {"type": "bigint", "references": "writers.id", "on_delete": "cascade"},
      "topic_id": {"type": "bigint", "references": "topics.id", "on_delete": "cascade"}
    },
    "primary": ["writer_id", "topic_id"]
  }]
}
```

```vela
import orm

fn setTopics(db: string, writerId: string, topicIds: string) -> Result {
    topics = orm.manyToMany("topics", "writer_topic", "writer_id", "topic_id")
    writer = orm.link(db, "writers", writerId, topics)
    return orm.sync(writer, topicIds)
}
```

Authorize the owner and target keys before making changes. Pass a JSON array of distinct positive integer keys, for example `[1,3]`. `attach` adds missing links, `detach` removes listed links, `toggle` flips membership and `sync` replaces the set. Syncing an empty array removes all the owner's links. Each returns a JSON object with `attached` and `detached` arrays. The operation locks the owner inside a transaction, preserves unchanged pivot rows and supports up to 128 links per owner. Use `related(writer)` to read one owner's topics or `eager(writers, topics)` for a page.

### Pivot attributes and polymorphic links

Suppose `writer_topic` also has a `state` column and an integer `priority`. Select the public attributes explicitly. Each topic includes a `pivot` object with those fields.

```vela
import orm

fn featured(db: string, writerId: string) -> Result {
    topics = orm.manyToMany("topics", "writer_topic", "writer_id", "topic_id")
    active = orm.wherePivot(topics, "state", "active")
    sorted = orm.orderByPivot(active, "priority", true)
    details = orm.withPivot(orm.columns(sorted, "id, title"), "priority, state")
    return orm.related(orm.link(db, "writers", writerId, details))
}
```

`wherePivot` also applies to relationship counts and parent filters. Use the plain `topics` descriptor to build the link for writes. Supply a nonempty JSON object of scalar attributes and allow only application-approved columns. The link's two keys and any type discriminator are reserved.

| Operation | Effect |
| --- | --- |
| `attachWithPivot(link, keys, fields)` | Set the attributes only on newly attached links. |
| `syncWithPivot(link, keys, fields)` | Replace membership and apply the attributes to new and retained links. |
| `updatePivot(link, key, fields)` | Update one existing link by its related ID and return the driver's affected-row count. A missing link fails. |

The first two operations return the same membership changes as `attach` and `sync`. Membership and attribute changes commit together. For example, `orm.updatePivot(writer, "3", "{\"priority\":5}")?` updates the writer's link to topic 3.

To share topics across essays and videos, give `topic_links` a composite primary key of `subject_type`, `subject_id` and `topic_id`. Use `orm.morphToMany("topics", "topic_links", "subject", "topic_id", "essay")` from essays and `orm.morphedByMany("essays", "topic_links", "subject", "topic_id", "essay")` from topics. Both directions constrain reads and writes by the declared type, including sync and detach. Choose stable application-defined aliases that are distinct under the column's database collation.

## Model events

```vela
import orm

fn announceRename(db: string, writerId: string) -> Result {
    orm.observe(db, "writers")?
    writer = orm.where(orm.table(db, "writers"), "id", writerId)
    orm.begin(db)?
    orm.finish(db, orm.update(writer, "{\"name\":\"Ana\"}"))?
    return orm.events(db)
}
```

An observer queues `created`, `updated` and `deleted` events for successful ORM writes affecting rows. Each event includes `model`, `operation`, `event`, `affected` and `id`. An ID is available on an explicit single insert or equality filter. Otherwise the field is null. A bulk write produces a single event. Observe the pivot table to receive link changes. `mute(db, table)` stops observation of future writes to that table.

Read after the outer transaction commits. `events(db)` drains the queue as a JSON array, or call `nextEvent(db)` repeatedly until it returns `null`. Rollback discards events created since that savepoint. Each worker clears its observers and queue at the end of the request. The queue holds up to 1,024 events. These local events are intended for explicit dispatch in the handler. For durable delivery, insert an outbox record in the same transaction. Direct SQL and database triggers bypass the observer.

## Deterministic factories

The [factory module](../starter/ormfactory.vel) builds synthetic records for disposable databases.

```vela
import ormfactory

fn sampleTags(db: string) -> Result {
    tags = ormfactory.define("tags", "{\"id\":\"{index}\",\"label\":\"Tag {index}\"}")
    later = ormfactory.startingAt(tags, 10)
    alternate = ormfactory.sequence(later, "[{\"label\":\"A {index}\"},{\"label\":\"B {index}\"}]")
    return ormfactory.create(db, alternate, 30)
}
```

`make(factory)` previews one row. `batch(factory, count)` returns a JSON array without writing. `create(db, factory, count)` writes the whole batch in one transaction, dividing inserts to respect the binding limit. Every row must share the same 1–64 columns. A batch accepts 1–1,000 rows, 64 KiB of input and up to 4 MiB of output. The index starts at 1. A standalone `"{index}"` becomes a number. Inside a longer string it expands to digits. The sequence repeats, then `state(factory, fields)` overrides the supplied fields. Later state overrides take precedence.

### Seeded states and related rows

Use [faker.vel](../starter/faker.vel) to generate the same fixture from a seed and an index. `faker.person` returns a JSON object with a name and a synthetic `@example.test` email. The email uniquely identifies the pair. Names may repeat. `faker.name`, `faker.email`, `faker.pick(seed, index, choices)` and `faker.number(seed, index, low, high)` are also available individually. Pass a nonempty JSON array of strings for choices. Both unsigned number bounds are inclusive. `faker.sample` produces an indexed SplitMix64 value. Use these helpers only for test data.

The following fixture expects tables `writers(id, name, email)` and `books(id, title, writer_id)`. It inserts three writers with two books each. The same seed and index give the same person even if you split the batch.

```vela
import ormfactory
import faker

fn addBooks(db: string, writer: string, index: u64) -> Result {
    books = ormfactory.define("books", "{\"id\":\"{index}\",\"title\":\"Book {index}\"}")
    related = ormfactory.forParent(books, "writer_id", writer)?
    return ormfactory.create(db, ormfactory.startingAt(related, index * 2), 2)
}

fn library(db: string, seed: u64) -> Result {
    writers = ormfactory.define("writers", "{\"id\":\"{index}\"}")
    people = ormfactory.sequenceWith(writers, 3, fn[seed](index) {
        return faker.person(seed, index)
    })?
    return ormfactory.createEach(db, people, 3, addBooks)
}
```

`sequenceWith(factory, count, build)` calls the generator once per position, beginning at the factory’s current start. Each result must contain one JSON object. The resulting sequence replaces any earlier sequence and cycles if you request more rows. Set `startingAt` before generating to align the seed with the template index. Apply `state` to override generated values.

`createEach` inserts the batch, then calls the visitor for each generated row in order. It passes the database, the generated JSON object and its absolute index. The return value counts the parent rows. Visitors can call `createEach` again to add grandchildren. Propagate child errors with `?` so a failure rolls back the entire graph and its pending model events. Keep external effects outside the transaction.

`forParent` copies an explicit integer or nonempty text `id` to the child factory as a state override. It accepts a generated parent or an existing model row. Generated rows omit database defaults and automatically assigned IDs, so include the parent ID in the template. Text IDs containing the factory marker `{index}` are rejected. See the [three-level fixture test](../test_orm_factory.py) for nested saves and rollback.

## Driver checks

`python3 packages/vela-web/test_orm_blueprint.py -v` checks invalid schema definitions and a detached release with its own storage directory. `python3 packages/vela-web/test_orm_search.py -v` exercises the external search adapter against an isolated loopback fixture with synthetic keys and a temporary HTTPS certificate. `python3 packages/vela-web/test_orm_search_hosted.py -v` checks the Algolia and Typesense adapters against a local TLS fixture, including untrusted certificates, hostname mismatches and key separation. Neither requires a live search provider.

Run `python3 packages/vela-web/test_orm.py` for SQLite, including [query and relationship checks](../test_orm_query.py), [scopes, per-parent limits and pivot writes](../test_orm_scopes.py), [transaction and batch callbacks](../test_orm_callbacks.py), and the checks for missing or local URLs during server setup. Set `VELA_WEB_TEST_SERVERS=1` to include disposable PostgreSQL and MariaDB clusters. Run as an unprivileged user. The tests use new private data directories under `.build` and Unix sockets with TCP disabled. They ignore your application database URL.

On Debian ARM64, provide the server tools from `postgresql`, `mariadb-server` and `mariadb-client` in the test environment. The runner selects the highest installed PostgreSQL version under `/usr/lib/postgresql`. Set `VELA_TEST_PGBIN` to choose another directory containing `initdb`, `postgres` and `pg_isready`. The MariaDB fixture expects `/usr/bin/mariadb-install-db`, `/usr/bin/mariadb` and `/usr/sbin/mariadbd`.

```sh
VELA_WEB_TEST_SERVERS=1 python3 packages/vela-web/test_orm.py -v
```

On macOS, provide Homebrew MariaDB and a PostgreSQL server installation.

```sh
VELA_WEB_TEST_SERVERS=1 VELA_TEST_PGBIN=/opt/homebrew/opt/postgresql@16/bin \
  python3 packages/vela-web/test_orm.py -v
```

To exercise Oracle MySQL separately on either platform, set `VELA_TEST_MYSQL_HOME` to a MySQL Community Server directory for the host containing `bin/mysqld` and `bin/mysql`. The client adapter still uses MariaDB Connector/C. The test creates a private data directory, disables MySQL TCP and X Protocol, then runs the model and notebook HTTP tests over a private Unix socket.

```sh
VELA_TEST_MYSQL_HOME=/path/to/mysql \
  python3 packages/vela-web/test_orm.py -v Models.test_oracle_mysql
```

## Rank stored embeddings

Store each embedding as a JSON array in a text column. Use the same model for documents and queries. Apply tenant and visibility filters before calling [`ormVector.nearest`](../starter/ormVector.vel). If you already have the target vector, pass it directly and skip the provider call.

```vela
import ai
import orm
import ormVector

fn similar(db: string, tenant: string, model: string, terms: string) -> Result {
    passages = orm.where(orm.table(db, "passages"), "tenant", tenant)
    scope = orm.where(passages, "embedding_model", model)
    target = ai.embedWith("openai", model, terms)?
    return ormVector.nearest(scope, "embedding", target, "id,title", ormVector.Options(5, 200, 0.65))
}
```

`Options` sets the result limit (1–100), candidate budget (limit through 999), and inclusive minimum cosine similarity (−1 to 1). One SQL query skips null embeddings and requests one extra row to detect overflow. Vela ranks the full filtered set by exact cosine similarity, breaking ties by ascending `id`. Each hit contains `score` and a `row` with only the requested fields. Exceeding the budget, preordering or paging the query, or encountering malformed, zero or mismatched vectors returns an error. Use nonzero finite vectors of 1–4096 numbers. See the [four-driver tests](../test_orm_vector.py).

### Refresh embeddings after commit

Use [ormSemantic](../starter/ormSemantic.vel) to maintain a nullable text column containing a JSON vector. Install the [search outbox](#durable-search-outbox) once on the same persistent database. A profile identifies the model version, the approved text fields in order, the vector column and the required dimensions.

```vela
import orm
import ormSemantic
import ormVector

fn published(database: string) -> orm.Query {
    return orm.where(orm.table(database, "passages"), "state", "ready")
}

fn profile() -> ormSemantic.Index {
    return ormSemantic.Index("passages_v1", "title, body", "embedding", 384)
}

fn rename(database: string, id: string, fields: string) -> Result {
    return ormSemantic.durable(published(database), profile(), fn[id, fields](db) {
        return orm.update(orm.where(published(db), "id", id), fields)
    })
}

fn refresh(database: string, embed: scoped fn(string) -> Result) -> Result {
    result = ormSemantic.drain(published(database), profile(), 10, embed)?
    if result.failed != 0 { return failure("Embedding delivery failed") }
    return success(text(result.succeeded))
}

fn find(database: string, words: string, embed: scoped fn(string) -> Result) -> Result {
    return ormSemantic.nearest(published(database), profile(), words, "id, title",
        ormVector.Options(10, 200, 0.4), embed)
}
```

Authorize edits and construct the allowed fields in application code. The writer commits the change and key together, with the same single-model limits as `ormsearch.durable`. Rollback discards both. Embeddings stay in SQL. The queue contains no document text or vectors.

For a [hybrid index](#combine-keyword-and-vector-rankings), replace the writer's `ormSemantic.durable(published(database), profile(), work)` with `ormSemantic.withKeywords(published(database), profile(), "public_passages", "id, title", work)`. Both destinations capture the same keys, including generated IDs. A veto, failed enqueue or rollback discards the change and both deliveries together. Exclude the vector column from the keyword fields. Run the [keyword worker](#durable-search-outbox) and the embedding worker separately. They retry independently and may finish at different times.

Run `refresh` from a recurring worker after settling pending database futures. The callback must leave no open transactions or pending futures. Supply an application callback that returns a JSON array from a local model or a configured embedding service. Use compatible document and query encoders. The worker trims each listed text field, skips nulls and blanks, then joins the rest with blank lines. Empty input clears the vector without calling the encoder. Hidden or deleted rows are skipped. A failed or invalid response keeps the previous vector. The worker checks the input, visibility, revision and lease again under a lock before saving. Keep each callback within the 30-second lease. The caller bears any provider costs, including retries.

Backfill existing visible rows with `ormSemantic.enqueueAll(scope, profile(), 50)?`. For bulk changes use `ormSemantic.enqueueMany(scope, profile(), ids)?` with the same key and page limits as [keyword repairs](#repair-and-backfill-the-search-index). The keyword and vector queues are independent. Inspect IDs after ten failed attempts with `ormSemantic.parked(scope, profile(), 100)?` and requeue them after fixing the cause.

Keep one embedding model per column. A new profile name separates queued work. For a live migration, use a fresh name **and** column, backfill, switch readers and retire the old worker. Never mix models in one column, even when their dimensions agree. The [worker tests](../test_orm_semantic.py) exercise rollback, concurrent edits, retries, missing storage and blank text with synthetic encoders.

### Combine keyword and vector rankings

[Hybrid search](https://laravel.com/rust/docs/search/sections/5-semantic-search.md#hybrid-search) combines exact matches with matches by meaning. Pass a nonblank phrase and its vector from the same model used for the stored embeddings. The following example makes no network requests.

```vela
import orm
import ormHybrid

fn related(database: string, tenant: string, words: string, vector: string, offset: u64) -> Result {
    scope = orm.where(orm.table(database, "passages"), "tenant", tenant)
    settings = ormHybrid.options(50, 200)
    settings.semanticWeight = 2.0
    return ormHybrid.local(scope, "title", words, "embedding", vector, "id, title", settings, offset, 10)
}
```

Use a trusted tenant and an unordered, unpaged visibility scope. `local` uses literal substring matches in ascending ID order. For an external text index use `ormHybrid.page(scope, "public_passages", words, "embedding", vector, "id, title", settings, offset, 10)?`. It rechecks the provider's hits in SQL. Both paths apply the scope again when loading the final projection. Include `id` and omit the embedding column.

`options(50, 200)` takes the top 50 from each ranking and scans at most 200 stored vectors. Use a fixed window of 1–100 per source and a candidate budget from the window size through 999. The default `minimum` of 0.4 filters the vector side only. Both weights default to 1.0 and accept positive values up to 1,000,000.

Each ranking adds its weight divided by 60 plus the one-based rank, using `weight / (60 + rank)`. A matching ID appears once. Ties keep keyword order followed by vector order. Pagination happens after the merge. Use a zero-based offset below 200 and a limit of 1–100. The result is a JSON array of current SQL rows. A failed query, invalid vector or over-budget scan fails the search. The [hybrid tests](../test_orm_hybrid.py) use a loopback index and synthetic vectors.
