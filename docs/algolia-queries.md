# Filter and sort Algolia results

Use [typed search queries](../starter/ormSearchQuery.vel) with the [Algolia connection](database.md#algolia-and-typesense-indexes). The provider filters and ranks before pagination. Vela checks each hit's `objectID` against its stored `id`, loads authorized rows from SQL and preserves their rank. Hidden or deleted records leave a shorter page. Keep all access controls in the SQL query.

## Filter the primary index

Set `VELA_SEARCH_PROVIDER=algolia`, `VELA_ALGOLIA_APP_ID` and an index-scoped `VELA_ALGOLIA_SEARCH_KEY`. Configure text and boolean fields in Algolia's [attributesForFaceting](https://www.algolia.com/doc/api-reference/api-parameters/attributesForFaceting) setting. For example, use `filterOnly(category)` and `filterOnly(printed)` if you do not need facet counts. Allow numeric filtering on `price`. Configure these fields on each replica as well.

```vela
import orm
import ormSearchQuery

fn books(database: string, tenant: string, words: string, cheapest: bool) -> Result {
    visible = orm.where(orm.table(database, "books"), "tenant", tenant)
    options = ormSearchQuery.options("category,printed,price", "price,id")
    options = ormSearchQuery.whereIn(options, "category", "[\"history\",\"travel\"]")
    options = ormSearchQuery.whereBoolean(options, "printed", "=", true)
    options = ormSearchQuery.whereInteger(options, "price", "<=", i64(50))
    if cheapest {
        options = ormSearchQuery.orderBy(options, "price", false)
        options = ormSearchQuery.orderBy(options, "id", false)
    }
    return ormSearchQuery.models(visible, "books", "id,title,price", words, options, 0, 20)
}
```

With `cheapest` false, the query uses the primary index and its normal relevance ranking. Text, boolean and ID comparisons use [facetFilters](https://www.algolia.com/doc/api-reference/api-parameters/facetFilters). Leading minus signs in text are escaped. ID filters match the canonical text `objectID`. Integers use [numericFilters](https://www.algolia.com/doc/api-reference/api-parameters/numericFilters), with values from −4,611,686,018,427,387 to 4,611,686,018,427,387. A membership list matches any of its values. Exclusion requires every value to be absent.

Use at most 512 UTF-8 bytes for the query text, 16 filter clauses and 100 values per list. The total number of filter values must stay within 1,000. Keep field lists in application code. The provider applies its own facet matching and pagination settings.

## Map a sort order to a replica

Create a [standard replica](https://www.algolia.com/doc/guides/managing-results/refine-results/sorting/how-to/sort-by-attribute) with the required ranking. For the example above, sort by numeric price ascending and then numeric ID ascending. Restrict the search key to the primary and intended replicas. Configure the web process with a JSON array of mappings.

```sh
export VELA_ALGOLIA_INDEX_PREFIX=production_
export VELA_ALGOLIA_REPLICAS='[["books",[["price","asc"],["id","asc"]],"books_cheapest"]]'
```

Each entry contains the logical primary name, the complete list of field and direction pairs, and the logical replica name. The prefix applies once to either destination. The example uses `production_books` for relevance and `production_books_cheapest` for the requested sort. Deploy the replica and verify its ranking in Algolia before registering it. Web never creates or modifies replica settings.

Allow at most 64 mappings in 64 KiB, with up to eight distinct sort fields per mapping. A replica can occur only once and cannot also be a primary. An unknown order, missing mapping or invalid configuration rejects a sorted query before connecting. Queries without an order and all writes continue to use their original index.

[Loopback tests](../test_orm_search_query.py) check TLS, search credentials, exact replica selection, filter grouping, malformed responses and SQL visibility with synthetic records.
