# Synchronize search from model futures

A write submitted with [ormAsync](../starter/ormAsync.vel) captures any [search profile](search-profiles.md) registered for that database and model at submission time. The worker commits the model and its pending search updates in one database transaction. It contacts no search or embedding service. A successful ticket confirms the database commit. A separate [outbox worker](database.md#durable-search-outbox) delivers the latest visible row.

Run `ormsearch.install(database)?` once during setup. In this example the caller may edit only their own books. The search worker sees only published books.

```vela
import db
import orm
import ormAsync
import ormSearchProfile

fn retitle(database: string, owner: string, id: string) -> Result {
    books = orm.table(database, "books")
    published = orm.where(books, "published", "1")
    profile = ormSearchProfile.Profile("public_books", "id, title", "title", "", "")
    ormSearchProfile.watch(published, profile)?
    mine = orm.where(books, "owner_id", owner)
    target = orm.where(mine, "id", id)
    ticket = ormAsync.update(target, "{\"title\":\"Islands\"}", 5000)?
    return db.await(ticket)
}
```

The worker receives the destination fingerprints, field names and capture rules. Calling `forget` after submission affects subsequent tickets. Registration in a different request or process has no effect on a running ticket. Use the same profile and visibility query when delivering updates.

Single inserts, related inserts, updates, increments and deletes use the same capture rules as synchronous writes. For `firstOrCreate` and `updateOrCreate`, only writes queue work. Use an explicit `id` equality on updates and deletes, or enable [bulk capture](search-bulk.md) before submitting the ticket. Bulk capture covers up to 100 rows per statement, including [joined updates](search-joined.md), `insertMany`, related inserts and upserts. Pivot edits and raw SQL still need [explicit repairs](database.md#repair-and-backfill-the-search-index).

## Submit several changes together

Build an [atomic model batch](database.md#atomic-model-batches) when the writes depend on one another. Each supported step uses the registration in effect when you call `ormAsync.transaction`. A failed step or a failed outbox write rolls back the batch. Observers receive events only after a successful response.

Each ticket has an independent session. A transaction open in the caller cannot roll back a worker's commit. Cancellation or an expired deadline can race with a commit. Check the stored row and pending work before retrying. Unregistered single writes retain the usual driver path.

The [worker tests](../test_search_futures.py) cover registration lifetime, scope changes, rollback, cancellation during a lock wait and observer delivery. The [driver fixture](../test_orm.py) checks rollback and bulk writes with an unchanged row.
