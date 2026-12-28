# Models and databases

[orm.vel](../starter/orm.vel) exposes a value-type `orm.Query`. The builder returns a copy at each step. [model.vel](../starter/model.vel) uses it to read and create notes. Run the web CLI to link the native database adapters. Ordinary `vela check` and `vela map` still work for inspection.

## Choose a connection

The starter uses the SQLite file supplied by the host. Its model calls `orm.connection(database)`, which reads `VELA_DATABASE_URL` when set and otherwise returns that file path. Pass a path or URL directly to `orm.table` to choose a different connection. Keep credentials in the process environment and application configuration. Never derive connection strings from request fields.

| Backend | Connection | Client on Apple Silicon |
| --- | --- | --- |
| SQLite | Absolute file path | System SQLite |
| PostgreSQL | `postgresql://dev@127.0.0.1:5432/notebook` | Homebrew `libpq` |
| MySQL or MariaDB | `mysql://dev@127.0.0.1:3306/notebook` | Homebrew `mariadb` Connector/C |

The optional adapters use headers from `/opt/homebrew/opt` when building and load the matching client library on first use. Rebuild the app after installing a driver. The aliases `postgres://` and `mariadb://` work too. Use `mysql://dev@localhost/notebook?socket=/path/to/db.sock` for a local Unix socket.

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

Use lowercase identifiers of at most 63 characters. Match a generated `id` with `bigint` foreign keys. A composite primary key is useful on pivot tables. The ordinary model API expects an `id` column. A named index may set `unique` to true. For populated tables, choose a nullable column or a compatible default when adding a field. Both timestamps default to creation time. The application supplies later changes to `updated_at`. Schema support extends beyond the field types accepted by the JSON query builder and record generator.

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
| `whereIn(q, key, "[1,2]")` | Bind each item in a JSON array of non-null scalars. An empty array matches no rows. |
| `search(q, key, text)` | Literal substring search with escaped LIKE wildcards. |
| `fullText(q, key, words)` | Database-native token search on a column with a `fulltext` migration. |
| `filter(q, compare(key, op, value))` | Accepts `=`, `<>`, `<`, `>`, `<=`, `>=` and `LIKE`. |
| `orderBy(q, key, descending)`, `page(q, number, size)` | Default order is ascending ID. Pages start at 1 and default to 100 rows, maximum 1,000. |
| `all(q)`, `select(q, "id, title")` | JSON array of records, with all columns or a chosen subset. |
| `first(q)`, `find(db, table, id)` | One JSON record or the literal `null` on a miss. |
| `count(q)`, `exists(q)` | Matching row count or JSON Boolean, ignoring pagination. |
| `min(q, key)`, `max(q, key)`, `sum(q, key)`, `avg(q, key)` | JSON scalar over all matching rows. Empty groups return `null`. Exact decimals may be strings. |
| `insert(db, table, fields)`, `update(q, fields)`, `delete(q)` | Affected row count. Updates and deletes require filters and reject ordering or pagination. |
| `insertMany(db, table, rows)` | One statement for a JSON array of records with identical field names. Statements accept up to 128 bindings. |
| `increment(q, key, delta)` | Add a signed integer to a column in one UPDATE statement. Requires a filter. |
| `forUpdate(q)` | Read a page inside a transaction with FOR UPDATE on PostgreSQL, MySQL and MariaDB. SQLite locks writes at BEGIN IMMEDIATE. |
| `schema(db, ddl)` | One trusted `CREATE TABLE` statement. |

All terminal operations return a text `Result`. Propagate failures with `?` or inspect `.ok`, `.error` and `.value`. Supply writes as JSON objects with up to 64 scalar fields. Use JSON numbers, strings and null for portable data. SQL comparisons, numeric conversion and text collation follow the selected engine. The builder checks identifiers and values at runtime.

### Indexed search

`orm.all(orm.fullText(orm.table(db, "essays"), "title", "islands"))?` uses a trigger-maintained FTS5 index on SQLite, a GIN index with the simple dictionary on PostgreSQL, or a FULLTEXT index with natural language matching on MySQL and MariaDB. Index creation includes existing records. Treat the full-text column and table names as stable because the index name depends on both. Use a migration with explicit SQL to rebuild indexes if renaming an indexed table or column. SQLite requires an integer `id`. Terms, stop words, minimum token length and matching rules depend on the database. The result order follows `orderBy`. Use `search` for literal substrings.

### Meilisearch-compatible indexes

[ormsearch.vel](../starter/ormsearch.vel) talks to an optional external search service. Configure the worker process with an existing index whose primary key is `id`. Supply [scoped API keys](https://www.meilisearch.com/docs/reference/api/authorization) from the environment. Keep the master key out of the web process.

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

Write calls return an asynchronous receipt with `taskUid`, `indexUid` and `status`. A successful task lookup can report `failed` or `canceled`. Check for `succeeded` before assuming the change is searchable. The adapter omits upstream error messages and task details. Schedule index updates after database commit. Use a transactional outbox if changes must survive a process restart. SQL writes, rollbacks and model events do not automatically change the external index.

Index names and document IDs accept 1–128 ASCII letters, digits, hyphens or underscores. Documents require distinct IDs within each request. Text queries accept up to 4,096 UTF-8 bytes. The client caps outgoing bodies at 512 KiB and replies at 1 MiB. It verifies HTTPS, disables redirects and proxies, and allows 1.5 seconds to connect and 4 seconds total. Only `VELA_ENV=testing` permits plain HTTP to `127.0.0.1` with an explicit port.

### Cursor pagination

```vela
import orm

fn feed(db: string, token: string) -> Result {
    published = orm.where(orm.table(db, "essays"), "state", "ready")
    return orm.cursor(orm.orderBy(published, "rating", true), token, 25)
}
```

Pass an empty token for the first page. The JSON object contains `data`, `per_page`, `next_cursor` and `previous_cursor`. A missing neighbor has a null cursor. Each query fetches at most one extra record. Ordering defaults to ascending ID, and other orders use ascending ID as the tie-breaker. Use non-null sortable columns and index the sort keys. Cursors carry the public order values and ID. Always rebuild the same authorized filters on each request. The opaque token supplies a position and carries no access rights. Avoid combining a cursor with numbered pagination.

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

## Transactions and workers

Each worker reuses one ORM connection. Switching databases closes the previous session and is disallowed during a transaction or while committed model events are waiting. The first call of the next request checks a reused server connection. Writes are never automatically replayed. A failed commit may leave the result unknown, so reconcile the data before retrying.

```vela
import orm

fn writePair(db: string) -> Result {
    orm.insert(db, "tags", "{\"id\":3,\"label\":\"Science\"}")?
    return orm.insert(db, "tags", "{\"id\":4,\"label\":\"Geology\"}")
}

fn createPair(db: string) -> Result {
    orm.begin(db)?
    return orm.finish(db, writePair(db))
}
```

`finish` commits a successful result or rolls back a failure. Pass the whole result to `finish` so both paths reach it. Direct `commit(db)` and `rollback(db)` calls are also available. Nested calls to `begin` create savepoints, up to 32 levels including the outer transaction. A SQL failure blocks further statements at that level until rollback. The host discards connections with unfinished transactions after the handler returns. Keep schema operations outside data transactions on MySQL and MariaDB.

## Typed records

`db:model APP tags` reads column metadata and writes `tags_record.vel` beside your controllers. Import the generated module to use typed filters and field access.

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
| `matching(relation, column, value)` | Add a bound equality condition on the related table. Up to eight filters combine with AND. |
| `columns(relation, names)` | Read only the chosen fields. Supply 1–64 comma-separated identifiers and include the keys needed for nested lookups. |
| `latestChild(table, foreignKey)` | One matching child with the largest ID, or `null`. |
| `through("reviews", "essays", "writer_id", "essay_id")` | All reviews for a writer via `essays.writer_id` and `reviews.essay_id`. Intermediate rows stay out of the result. |
| `oneThrough(...)` | The lowest-ID match on the same joined path. |
| `counted(relation)` | Group a collection by parent and return an integer, including zero for missing matches. The default field ends in `_count`. Counts cannot have nested children or a projection. |

Use explicit projections before returning data to clients. An unrestricted load reads every column. Use `orm.select` followed by `orm.load` to project the root records. Choose all table and column names in application code. The loader reserves `__vw_owner` internally on joins and projections. A relationship may not overwrite a parent field or a sibling branch. Link writes accept plain pivot descriptors only.

Each call accepts at most 128 root records, five relationship levels, 16 branches, 1,000 fetched or expanded rows in each branch and 4,096 expanded rows across the graph. Single-record branches still enforce the fetched-row limit. Batches hold up to 128 bound parameters including filters. Larger levels split into batches. A limit violation returns a failure so the application can request a narrower page.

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

## Driver checks

`python3 packages/vela-web/test_orm_blueprint.py -v` checks invalid schema definitions and a detached release with its own storage directory. `python3 packages/vela-web/test_orm_search.py -v` exercises the external search adapter against an isolated loopback fixture with synthetic keys and a temporary HTTPS certificate. It does not require a live search provider.

`python3 packages/vela-web/test_orm.py` runs the SQLite cases and verifies that setup rejects a missing URL or SQLite path. To also run the server tests, point `VELA_TEST_PGBIN` at a PostgreSQL installation containing `initdb`, `postgres` and `pg_isready`. The tests also need Homebrew MariaDB server tools. Both servers use new private data directories under `.build` and Unix sockets with TCP disabled. They ignore your application database URL.

```sh
VELA_WEB_TEST_SERVERS=1 VELA_TEST_PGBIN=/opt/homebrew/opt/postgresql@16/bin \
  python3 packages/vela-web/test_orm.py -v
```

To exercise Oracle MySQL separately, set `VELA_TEST_MYSQL_HOME` to an extracted macOS ARM64 MySQL Community Server directory containing `bin/mysqld` and `bin/mysql`. The client adapter still uses MariaDB Connector/C. The test creates a private data directory, disables MySQL TCP and X Protocol, then runs the model and notebook HTTP tests over a private Unix socket.

```sh
VELA_TEST_MYSQL_HOME=/path/to/mysql \
  python3 packages/vela-web/test_orm.py -v Models.test_oracle_mysql
```
