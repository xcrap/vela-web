# Provision hosted search indexes

Use [ormSearchSetup](../starter/ormSearchSetup.vel) in a deployment command to apply Algolia settings or create a Typesense collection from a trusted [search profile](search-profiles.md). Registration and model writes never run setup. The host rejects setup during an HTTP request.

## Configure a deployment key

Use the [provider connection](database.md#algolia-and-typesense-indexes) for the target environment. The configured index prefix applies once. Grant a separate key the minimum permissions for the intended physical index or collection. Set it only for the deployment command. Never give it to a web process or a queue worker.

| Provider | Deployment key | Operation |
| --- | --- | --- |
| `algolia` | `VELA_ALGOLIA_SETUP_KEY` | [Set settings](https://www.algolia.com/doc/rest-api/search/set-settings) on the prefixed index |
| `typesense` | `VELA_TYPESENSE_SETUP_KEY` | [Create a collection](https://typesense.org/docs/latest/api/collections.html) with the prefixed name |

Setup requires verified HTTPS. It rejects a deployment key that matches the provider's search or write key. The deployment process can omit both runtime keys.

```vela
import ormSearchProfile
import ormSearchSetup
import ormsearch

fn provisionBooks() -> Result {
    books = ormSearchProfile.Profile("books", "id, title, summary, price, printed",
        "summary, title", "printed, price", "price, title")
    provider = ormsearch.provider()?
    if provider == "algolia" { return ormSearchSetup.algolia(books) }
    if provider == "typesense" {
        return ormSearchSetup.createTypesense(books, "price", "printed")
    }
    return failure("Choose Algolia or Typesense for this command")
}
```

All names come from application code. The projected columns must include `id`. Choose a new index name when switching an existing search deployment to an incompatible schema. [Backfill existing rows](database.md#repair-and-backfill-the-search-index) after provisioning.

## Apply Algolia settings

`algolia(profile)` replaces the searchable attributes in the given order and sets the faceting list to `filterOnly(...)` for the filterable fields. An empty filter list clears the previous facet settings. ID filters use Algolia's built-in `objectID`. Keep that reserved field out of the projection. Check any existing facets before applying changes. Ranking, [sort replicas](algolia-queries.md) and their settings remain under operator control.

A successful submission returns a receipt with `status` set to `enqueued`, the logical `indexUid` and a numeric `taskUid`. In a process with the write key, call `ormsearch.task("books", uid)` with the decimal task ID as text. Wait for `succeeded` before using the settings.

## Create a Typesense collection

`createTypesense(profile, integers, flags)` accepts two comma-separated column lists. The first selects `int64` fields and the second selects `bool` fields. Supply an empty string for an unused list. Each column can occur in only one list. Other projected columns use `string`. Typesense supplies its own text `id`. Omit it from both lists, the searchable fields and the sortable fields.

The schema marks all declared fields optional. Searchable text, filterable fields and sortable fields are indexed. Filterable fields enable faceting and sortable fields enable sorting. Set `VELA_TYPESENSE_QUERY_BY=summary,title` for searches with the example. Choose 1–16 searchable text fields.

The command checks the returned collection name, field names and types before returning a `succeeded` receipt. An existing collection causes a conflict. After a timeout, check the collection before retrying. This helper never drops or replaces a collection.

The [setup tests](../test_search_setup.py) use local TLS, synthetic credentials and a disposable web worker.
