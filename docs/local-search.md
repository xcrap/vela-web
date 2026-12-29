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

## Match a prefix or rank full-text results

`ormLocalSearch.prefix` uses the same visibility, projection, order and page controls as `database`. It matches the literal beginning of any searchable field. For example, `Red` matches `Red Island` and skips `The Red Island`. Use `prefixQuery` in place of `databaseQuery` to prepare an asynchronous read.

For relevance ordering, create a `fulltext` index on one searchable column using a [schema migration](database.md). An existing `books` table with a text `title` column can use this migration.

```json
{"schema":[{"alter":"books","fulltext":["title"]}]}
```

```vela
import orm
import ormLocalSearch
import ormSearchProfile

fn bookMatches(database: string, tenant: string, words: string, ranked: bool) -> Result {
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    profile = ormSearchProfile.Profile("books", "id, title, summary", "title, summary", "", "title")
    if ranked {
        return ormLocalSearch.fullText(visible, profile, "title", words, 1, 20)
    }
    return ormLocalSearch.prefix(visible, profile, words, 1, 20)
}
```

`fullText` runs one synchronous statement. Supply an unordered, unpaged scope, an indexed field declared searchable, and 1–512 bytes of nonblank plain text. The database applies visibility and matching before pagination. It returns projected rows in relevance order with ascending ID as the tie-breaker. Scores stay in the database. Some engines calculate relevance using statistics for the entire index.

| Driver | Matching and ordering |
| --- | --- |
| SQLite | FTS5 joins the migration's `books_title_search` index by row ID to the integer primary key `books.id`. Whitespace-separated terms are quoted and joined with `AND`. Smaller `bm25` values rank first. Migration triggers maintain the index. |
| PostgreSQL | The GIN index uses `to_tsvector('simple', coalesce(title, ''))`. The query binds terms through `plainto_tsquery` with the simple dictionary. Larger `ts_rank` values rank first. |
| MySQL and MariaDB | A single-column FULLTEXT index supports `MATCH(title) AGAINST (? IN NATURAL LANGUAGE MODE)`. Larger scores rank first. Minimum token lengths and stop words depend on server settings. |

Term parsing and scoring vary across engines. Use the literal readers for punctuation-sensitive matches. Use `orm.fullText` with the ordinary query builder to control order independently of relevance.

[SQLite tests](../test_local_search.py) cover visibility, projections, literal matches, prefixes, ranking, paging, index maintenance and discarded reads.
