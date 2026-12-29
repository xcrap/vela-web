# Search without an external index

Use [ormLocalSearch](../starter/ormLocalSearch.vel) to read from a model table or disable search in an environment. Choose the engine in application code. Both modes work without an outbox, search credentials or an embedding provider. They ignore `VELA_SEARCH_PROVIDER` and leave existing hosted searches and [write subscriptions](search-profiles.md) unchanged.

```vela
import orm
import ormLocalSearch
import ormSearchProfile

fn searchBooks(database: string, tenant: string, phrase: string, enabled: bool) -> Result {
    profile = ormSearchProfile.Profile("books", "id, title, summary", "title, summary", "", "title")
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    engine = "discard"
    if enabled { engine = "database" }
    return ormLocalSearch.models(engine, visible, profile, phrase, 1, 20)
}
```

With `database`, the ORM returns only the projected fields of rows visible to the authorized tenant. It matches the **entire phrase** in either title or summary. A match in the second field still requires the tenant predicate. The ORM binds the text and treats `%`, `_` and `!` literally. Its `LOWER` and `LIKE` behavior for non-ASCII text depends on the database. Substring searches can scan many rows.

Supply an unpaged query, a trusted [profile](search-profiles.md) with `id` and searchable text columns, and 1–4,096 bytes of nonblank text. Pages start at 1, with 1–100 rows and a maximum offset of 1,000,000. The database orders by ascending ID by default. To sort, pass a query with `orm.orderBy` on a field in the profile's sortable list. ID breaks ties. Budget one grouped predicate plus one predicate per searchable field within the ORM limit of 64.

With `discard`, `models` returns `[]` immediately, without opening the database. Other engine names fail. To disable external indexing too, omit calls that register profiles or publish documents in that environment.

For a [database future](database.md#database-futures), prepare the database query first and pass the same projection to the asynchronous reader.

```vela
import db
import orm
import ormAsync
import ormLocalSearch
import ormSearchProfile

fn findBooks(visible: orm.Query, profile: ormSearchProfile.Profile, words: string) -> Result<db.Future> {
    query = ormLocalSearch.databaseQuery(visible, profile, words, 1, 20)?
    return ormAsync.select(query, profile.columns, 5000)
}
```

[SQLite tests](../test_local_search.py) cover visibility, projections, literal matches, paging, current data and discarded reads.
