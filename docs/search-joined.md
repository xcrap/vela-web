# Synchronize joined updates

Enable [bulk capture](search-bulk.md) on the **target table** before a [joined update](database.md#update-from-another-table). Each matched target contributes one ID per affected search destination. The source can contain many rows for that ID. A target with no qualifying source stays out of the outbox.

Install the [search outbox](database.md#durable-search-outbox) during setup. In this example both tables have an integer primary key named `id`, a tenant and a SKU. The caller has permission to edit the given tenant's stock cards. The worker publishes only visible cards.

```vela
import orm
import ormSearchProfile

fn refreshPrices(database: string, tenant: string) -> Result {
    cards = orm.table(database, "stock_cards")
    visible = orm.where(cards, "visible", "1")
    profile = ormSearchProfile.Profile("cards", "id, label, cost", "label", "cost", "cost")
    ormSearchProfile.watch(visible, profile)?
    ormSearchProfile.watchBulk(database, "stock_cards")?
    targets = orm.where(cards, "tenant", tenant)
    source = orm.where(orm.table(database, "price_events"), "state", "live")
    match = orm.andOn(orm.on("tenant", "=", "tenant"), orm.on("sku", "=", "sku"))
    return orm.updateFromLatest(targets, source, match, "price AS cost, title AS label")
}
```

`updateFrom` copies the lowest-ID source row and `updateFromLatest` copies the highest. For `updateFromSum`, a target qualifies only if at least one matching source amount is non-null. For example, `orm.updateFromSum(targets, source, match, "cost", "=", "price")` stores the total of the matching prices.

The writer locks up to 100 matching target IDs in primary key order and rejects larger sets. The mutation checks the original filters and join again and is limited to the captured IDs. If a target no longer qualifies, the affected count changes, a target ID changes or an outbox write fails, the transaction rolls back. Source rows can still change between selection and mutation. Use a stable source batch when the exact values matter. The same rules apply to [model futures](search-futures.md).

An unfiltered [search profile](search-profiles.md) uses the **destination columns** in the mapping to decide which indexes need work. A profile with a visibility filter refreshes every destination, except when the only change is to the stored embedding. Updating a source table independently does not run the join again.

The [joined update tests](../test_search_joined.py) use synthetic rows to exercise duplicate matches, null values, tenant isolation, rollback, identity changes and the 100-row limit.
