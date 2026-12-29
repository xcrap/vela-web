# Synchronize bulk model writes

Use `ormSearchProfile.watchBulk(database, model)` to capture a bulk insert, upsert, [joined update](search-joined.md), filtered update, increment or delete affecting up to **100 rows per statement**. Register the [search profile](search-profiles.md) first, outside any transaction. Supply the same trusted database string and table name to both calls. The opt-in lasts until `forget` or the end of the request or command. Registering the same profile again preserves the opt-in.

The following example assumes a transactional `books` table with a unique primary key named `id`, a `tenant`, a `title` and an integer `visible` flag. Run `ormsearch.install(database)?` once during setup. Authorize the tenant separately.

```vela
import orm
import ormSearchProfile

fn unpublish(database: string, tenant: string) -> Result {
    books = orm.table(database, "books")
    visible = orm.where(books, "visible", "1")
    profile = ormSearchProfile.Profile("public_books", "id, title", "title", "", "")
    ormSearchProfile.watch(visible, profile)?
    ormSearchProfile.watchBulk(database, "books")?
    selected = orm.where(visible, "tenant", tenant)
    return orm.update(selected, "{\"visible\":0}")
}
```

The visibility query decides what the delivery worker may publish. Authorize the rows separately and supply filters for updates and deletes. The worker rechecks the registered visibility query after commit, so this example removes the newly hidden books from search. The same opt-in works with `watchEmbeddings` and `watchBoth`. Unfiltered profiles refresh only destinations whose input fields were written. A write to the embedding column alone cannot queue another refresh.

## Insert and upsert documents

Call `watchBulk` after registering the profile. For example, with a unique index on `(tenant, code)`, import a JSON array with those fields and `title` using `orm.upsert(database, "books", rows, "tenant, code", "title")`. When a row already exists, the worker receives its stored ID even if the input specified another ID. The same registration covers `insertMany` and multi-row `createRelated` calls.

Supply up to 100 rows with identical columns, with at most 128 bound values in total. Keep primary keys immutable, including in triggers. Upserts require a unique, non-null conflict tuple and cannot update the ID. Each row must resolve to a distinct document. The writer verifies the saved keys before committing. A missing key, duplicate key or outbox failure rolls back the entire operation.

- SQLite and PostgreSQL use `RETURNING id`. Use SQLite 3.35 or later for this feature.
- MySQL and MariaDB use a single insert for explicit keys. For generated keys use an `AUTO_INCREMENT` primary key. The writer inserts each row in the same transaction and reads each generated ID on that connection. Upserts use a single mutation followed by a locking lookup per conflict tuple.

All destinations receive the saved IDs, including on conflict. Each successful import generates one observer event for an observed model. Use the same delivery workers as for individual writes.

## How filtered writes work

1. The ORM opens a transaction or nested savepoint on the writer. It reads only the matching IDs in primary key order. PostgreSQL and MySQL use `FOR UPDATE`. SQLite uses the surrounding immediate transaction.
2. The ORM reads one extra ID to detect overflow. If more than 100 rows match, the whole statement fails before changing data. It also rejects invalid or duplicate document IDs. An explicit `id` equality must use the canonical stored spelling.
3. The write keeps the original filters and adds a bound list of the locked IDs. This prevents a concurrent insert from expanding the target set. The ORM checks the matched count and the remaining IDs. A skipped row, changed identity or outbox failure rolls back the statement and its pending observer event.
4. The ORM stores the keys for each affected destination in the [durable outbox](database.md#durable-search-outbox). Repeated writes to the same destination and key replace the pending revision. An outer rollback discards those revisions together with the model changes. Run the normal delivery workers after commit.

## Limits

For updates, increments and deletes, use an unordered, unpaged query with at least one filter. The extra ID filter counts toward the 64-predicate limit, and each target ID consumes one of the 128 statement bindings alongside the original filters and updated values. A query can exhaust that budget before reaching 100 rows. Split larger operations into smaller, disjoint ranges using `orm.whereBetween`.

Use nonnegative integer primary keys of at most 16 digits or text keys of 1–128 ASCII letters, digits, underscores or hyphens. Model observers receive one event with the affected count per successful bulk statement. Individual model hooks run only on the corresponding single-record APIs. For raw SQL or changes made by a trigger to other rows, use [explicit repair](database.md#repair-and-backfill-the-search-index). Save affected IDs before deletion.

The [SQLite regression tests](../test_search_bulk.py) cover savepoints, binding limits, a partial outbox failure, invalid IDs and the 100-row boundary. The [driver tests](../test_orm.py) exercise generated IDs and composite conflict keys.
