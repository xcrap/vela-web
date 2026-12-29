# Searchable models

Register a [search profile](../starter/ormSearchProfile.vel) once per request or command. An ordinary ORM write then records the affected ID in the [durable outbox](database.md#durable-search-outbox). The write waits for the database alone. A separate worker reads the latest visible row after commit.

## Register a model

Run `ormsearch.install(database)?` during setup for each writer database. Use transactional tables and a unique primary key named `id`. The example assumes a `books` table with an auto-generated integer key and columns `title`, `size`, `visible`, `body` and nullable text `embedding`.

```vela
import orm
import ormSearchProfile
import ormSemantic

fn books() -> ormSearchProfile.Profile {
    return ormSearchProfile.Profile("books", "id, title, size", "title", "size", "size, id")
}

fn visible(database: string) -> orm.Query {
    return orm.where(orm.table(database, "books"), "visible", "1")
}

fn bookVectors() -> ormSemantic.Index {
    return ormSemantic.Index("books_v1", "title, body", "embedding", 2)
}

fn publish(database: string) -> Result {
    ormSearchProfile.watchBoth(visible(database), books(), bookVectors())?
    return orm.insert(database, "books", "{\"title\":\"Islands\",\"size\":24,\"visible\":1}")
}
```

The five profile fields are the index name, public projection, searchable fields, filterable fields and sortable fields. The projection must include `id`. Settings can only name projected columns. The semantic index specifies its own text inputs. Only send fields that the embedding provider may process. Supply the actual dimension of the selected model in place of the two-dimensional test example.

Use `watch(visible(database), books())` for keywords alone or `watchEmbeddings(visible(database), bookVectors())` for embeddings alone. Register before opening a transaction. The visibility query controls delivery. Authorize the write separately. Use the same database string and model name everywhere. A request can register up to 64 models with one profile per database and table. Repeating an identical registration succeeds. To switch profiles, call `ormSearchProfile.forget(database, "books")?` outside a transaction. This preserves existing outbox entries.

## Write and roll back

Automatic capture covers synchronous inserts, single related inserts, updates, increments and deletes. Changes to existing rows need a top-level `id` equality filter with the canonical key. Generated IDs use the same [driver rules](database.md#synchronize-models-after-commit) as explicit synchronization. A registered write opens a transaction or a savepoint. Failure to queue either destination rolls back that write. An outer rollback discards its model changes and outbox records together. Do not mix explicit search transactions with registered writes.

With an unfiltered query, updates schedule only the destinations whose fields appear in the write. A visibility filter can depend on additional columns, so a scoped profile schedules every update. A write to the embedding column alone never enqueues itself. Keep that column out of visibility predicates. Use [explicit repair](database.md#repair-and-backfill-the-search-index) for bulk and asynchronous writes, joined updates, raw SQL, triggers and changes to related tables. Save IDs before deleting rows.

## Deploy settings and run workers

For Meilisearch, call `ormSearchProfile.configure(books())?` from a deployment command with an index-scoped settings key in `VELA_MEILI_API_KEY`. It submits a PATCH for searchable, filterable and sortable attributes and adds `id` to the filters. Check the returned task with `ormsearch.task` before using the new settings. Use `ormSearchProfile.options(books())` to build [typed searches](database.md#filter-sort-and-load-related-search-results). Other keyword providers use their existing index configuration.

Run both deliveries from a recurring worker. Keep the provider, database, visibility query, column lists and index names identical to the writers. Use the primary database for delivery and for any visibility check that must reflect the latest writes. If read replicas are configured, call `ormConnections.useWriter(database)?` first. The following worker body uses the definitions above and imports `ormsearch` as well.

```vela
profile = books()
words = ormsearch.drain(visible(database), profile.index, profile.columns, 20)?
vectorsDone = ormSearchProfile.refresh(visible(database), bookVectors(), 20, provider, model)?
print(words.failed + vectorsDone.failed)
```

Only `refresh` and `nearest` in this module call an AI provider. Pass an explicitly configured `openai` or `gemini` provider and a matching model, or use [custom encoders](database.md#refresh-embeddings-after-commit) for local inference. Monitor delivery results and parked IDs. Backfill existing rows with `ormsearch.enqueueAll` and `ormSemantic.enqueueAll`. When changing embedding models, choose a fresh name and column and complete a new backfill.

[Regression tests](../test_search_profiles.py) use disposable SQLite, a loopback settings endpoint and fake AI responses.
