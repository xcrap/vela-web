# Model writes

Use [ormModel](../starter/ormModel.vel) for single-record writes with timestamps and application hooks. The example assumes a `books` table with a generated integer `id`, a `title`, a `tenant`, an integer `price` and the [schema builder's timestamp columns](database.md#reversible-schema-definitions).

```vela
import orm
import ormModel

fn publish(database: string, tenant: string, title: string) -> Result {
    fields = ormModel.withText("{}", "tenant", tenant)?
    fields = ormModel.withText(fields, "title", title)?
    fields = ormModel.withInteger(fields, "price", i64(7))?
    return ormModel.create(database, "books", fields)
}

fn rename(database: string, tenant: string, id: string, title: string) -> Result {
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    return ormModel.update(visible, id, ormModel.withText("{}", "title", title)?)
}

fn remove(database: string, tenant: string, id: string) -> Result {
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    return ormModel.delete(visible, id)
}
```

Supply table and column names in trusted code. Authorize the tenant and the operation first. Build the draft from approved fields. `withText`, `withInteger`, `withBoolean` and `withNull` return a new JSON object, replacing the named field if present. A draft can also be a JSON object of scalar values. Use at most 64 distinct lowercase column names including generated fields.

A successful write returns `"1"`. Updates and deletes lock the matching row and retain the original filters on the write. A missing or hidden row returns `"0"`. An update also returns `"0"` when every supplied value matches the locked row. The comparison decodes strings and compares other JSON tokens exactly, so `1`, `1.0`, `"1"` and `true` are distinct. An unchanged update skips the hook, timestamp change and event.

## Set a policy once

Edit [modelHooks.vel](../starter/modelHooks.vel) in the app. Each `ormModel` write selects its hook by operation. Check the trusted `model` argument to apply a rule to a specific table.

* `creating` and `updating` return the complete set of fields to write. An update cannot change the primary key.
* `updating` and `deleting` receive the locked row. Return `failure(...)` to veto a write.
* `timestamps` defaults to true. Return false for a table without timestamps. The framework fills in missing `created_at` and `updated_at` on create and missing `updated_at` on update. It samples the application clock once per write, in UTC with whole-second precision. Explicit values returned by the hook take precedence, including null for a nullable column.

The hook and write share one transaction or nested savepoint. Keep external effects outside the hook. A rollback undoes database changes and discards pending [model events](database.md#model-events). Lower-level `orm` queries, bulk operations and asynchronous writes retain their existing semantics. Use [ormHooks](database.md#model-hooks-and-deleting-by-id) for a callback on an individual write.

## Replicate a projection

Read only the fields safe to copy. `replicate` returns a new draft and leaves the original unchanged. It omits the source ID, row ID aliases and both timestamps. Overrides win, including explicit timestamps for imports. An override cannot supply an ID. The following example assigns the current tenant separately and lets the database generate the new primary key.

```vela
import json
import orm
import ormModel

fn duplicate(database: string, tenant: string, id: string, title: string) -> Result {
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    rows = orm.select(orm.where(visible, "id", id), "id,title,price,created_at,updated_at")?
    original = json.at(rows, 0)?
    changes = ormModel.withText("{}", "title", title)?
    changes = ormModel.withText(changes, "tenant", tenant)?
    fields = ormModel.replicate(original, changes)?
    return ormModel.create(database, "books", fields)
}
```

The example copies a snapshot. Wrap the read and insert in a transaction and use a locking read when a concurrent edit must wait. Exclude relationships, private fields and any other generated columns from the source projection. See the [SQLite tests](../test_model_lifecycle.py) for hook vetoes, frozen time, explicit overrides and rollback.
