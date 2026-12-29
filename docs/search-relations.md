# Refresh search after child writes

A book may be searchable only while it has a note. Moving the last note can change the visibility of two books without writing either book. Use [ormSearchRelations](../starter/ormSearchRelations.vel) for the child write so the [durable outbox](database.md#durable-search-outbox) records both parent IDs in the same transaction.

Install the outbox with `ormsearch.install(database)?` during setup. In this example, both tables use an immutable primary key named `id`. The child column `notes.book_id` references `books.id`. The caller must authorize the child and the destination book within the tenant before moving the note.

```vela
import orm
import ormSearchProfile
import ormSearchRelations

fn moveNote(database: string, tenant: string, id: string) -> Result {
    books = orm.whereHas(orm.table(database, "books"), orm.children("notes", "book_id"))
    profile = ormSearchProfile.Profile("books", "id, title", "title", "", "")
    owner = ormSearchRelations.keywords(books, "book_id", profile)?
    notes = orm.where(orm.table(database, "notes"), "tenant", tenant)
    return ormSearchRelations.update(owner, notes, id, "{\"book_id\":2}")
}
```

Build the parent query and foreign key from trusted application code. Use `keywords` for one search profile, `embeddings(parents, key, index)` for a semantic index or `both(parents, key, profile, index)` for both. Run the existing [delivery workers](search-profiles.md#deploy-settings-and-run-workers) with the same parent query and destinations. The worker rechecks parent visibility after commit. A parent document contains only its configured columns.

- `create(owner, "notes", fields)` uses the creating hook and timestamp policy. Include the foreign key in the prepared fields. The writer verifies it against the saved child.
- `update(owner, notes, id, fields)` locks a child within the supplied scope and records the old and new parent once each. An unchanged child or one outside the scope returns zero.
- `delete(owner, notes, id)` records the former parent after a successful scoped delete.

Use transactional tables in one database. Match the [model timestamp policy](model-lifecycle.md) and enforce foreign keys in the schema. A null foreign key contributes no parent. Each non-null key must match the canonical spelling of an existing parent ID. For example, a text value of `02` cannot stand for integer ID `2`. A failed hook, missing parent, failed outbox write or outer rollback discards the change and its observer event.

Use these helpers for individual child mutations. For cascades, pivot edits, raw SQL and other untracked changes, save the affected parent IDs and [repair the index](database.md#repair-and-backfill-the-search-index). The [relationship tests](../test_search_relations.py) cover reassignment, deletion, null owners and transaction failures.
