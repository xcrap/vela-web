# Soft deletes and restoration

Use [ormSoftDeletes](../starter/ormSoftDeletes.vel) to keep a deleted record until an authorized caller restores it or removes it permanently. Add a nullable `deleted_at` timestamp to the table with a [migration](database.md#reversible-schema-definitions). Use a unique primary key named `id`. Set the database session to UTC. The [model timestamp policy](model-lifecycle.md) also requires `updated_at` unless the application disables timestamps for that table.

Build an authorized scope first. Pass the original scope to each write so it can add its own state check. Apply `active` to everyday reads and `trashed` to a recovery screen.

```vela
import orm
import ormSoftDeletes

fn books(database: string, tenant: string) -> orm.Query {
    return orm.where(orm.table(database, "books"), "tenant", tenant)
}

fn listBooks(database: string, tenant: string) -> Result {
    return orm.select(ormSoftDeletes.active(books(database, tenant)), "id, title")
}

fn archiveBook(database: string, tenant: string, id: string) -> Result {
    return ormSoftDeletes.delete(books(database, tenant), id)
}

fn restoreBook(database: string, tenant: string, id: string) -> Result {
    return ormSoftDeletes.restore(books(database, tenant), id)
}
```

| Call | Required state | Effect and application hooks |
| --- | --- | --- |
| `delete(scope, id)` | Active | Calls `deleting`, then `updating`. Sets `deleted_at` to the current UTC time. Observers receive `updated`. |
| `restore(scope, id)` | Trashed | Calls `updating` and clears `deleted_at` to SQL NULL. Observers receive `updated`. |
| `forceDelete(scope, id)` | Trashed | Calls `deleting` and physically removes the row. Observers receive `deleted`. Authorize this irreversible operation separately. |

Each write locks a scoped row by its canonical ID. Supply an unordered, unpaged query. A successful transition returns `"1"`. A missing, hidden or already transitioned record returns `"0"` without calling hooks or recording an event. A hook can veto the change or add scalar fields. It must preserve the proposed deletion time or NULL and cannot replace the model ID. Hook writes, events and search updates share the transaction. An outer rollback discards all of them.

The scopes are explicit. An ordinary query can see both states, and `ormModel.delete` still deletes permanently. For a [search profile](search-profiles.md), register and drain with the same `active` query. The worker then removes hidden records and publishes restored records after commit. See the [SQLite tests](../test_soft_deletes.py) for policy vetoes, frozen timestamps and rollback after an outbox failure.
