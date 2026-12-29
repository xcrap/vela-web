#import "orm_relations.h"

// One scoped SELECT keeps ranking, pagination and projection on the same
// snapshot. Neither the engine score nor a hidden row leaves the database.
static id ranked(VWConnection *db, NSString *model, NSArray *filters, NSString *columns, NSString *field,
                 NSString *words, uint64_t page, uint64_t size, NSString **error) {
    NSString *table = vwIdentifier(model, db.mysql), *key = vwIdentifier(field, db.mysql);
    NSMutableArray *names = [NSMutableArray array];
    if (!table || !key || !vwProjection(db, columns, NO, names) || ![names containsObject:key] ||
        ![names containsObject:vwIdentifier(@"id", db.mysql)])
        return vwDatabaseError(error, @"Expected a full-text projection with id and the search column");
    NSMutableArray *projection = [NSMutableArray array];
    for (NSString *name in names) [projection addObject:[NSString stringWithFormat:@"%@.%@", table, name]];
    NSMutableArray *values = [NSMutableArray array];
    BOOL bulk = NO;
    NSMutableArray *where = vwPredicates(db, model, filters, values, &bulk);
    if (!where) return vwDatabaseError(error, @"Invalid search scope");
    NSString *column = [NSString stringWithFormat:@"%@.%@", table, key];
    NSString *from = table, *rank;
    if (db.postgres) {
        NSString *vector = [NSString stringWithFormat:@"to_tsvector('simple', coalesce(%@, ''))", column];
        NSString *query = [NSString stringWithFormat:@"plainto_tsquery('simple', %@)", vwBind(values, words, YES)];
        [where addObject:[NSString stringWithFormat:@"%@ @@ %@", vector, query]];
        rank = [NSString stringWithFormat:@"ts_rank(%@, %@) DESC", vector, query];
    } else if (db.mysql) {
        // MySQL binds each positional placeholder separately.
        NSString *match = [NSString stringWithFormat:@"MATCH(%@) AGAINST (? IN NATURAL LANGUAGE MODE)", column];
        vwBind(values, words, NO);
        [where addObject:match];
        vwBind(values, words, NO);
        rank = [match stringByAppendingString:@" DESC"];
    } else {
        NSString *index = vwIdentifier([NSString stringWithFormat:@"%@_%@_search", model, field], NO);
        if (!index) return vwDatabaseError(error, @"Invalid full-text index name");
        from = [NSString stringWithFormat:@"%@ JOIN %@ ON %@.rowid = %@.id", table, index, index, table];
        [where addObject:[NSString stringWithFormat:@"%@ MATCH %@", index, vwFTS5Terms(words, values)]];
        // SQLite's bm25 returns smaller values for stronger matches.
        rank = [NSString stringWithFormat:@"bm25(%@) ASC", index];
    }
    NSString *sql = [NSString stringWithFormat:
        @"SELECT %@ FROM %@ WHERE %@ ORDER BY %@, %@.id ASC LIMIT %llu OFFSET %llu",
        [projection componentsJoinedByString:@", "], from, [where componentsJoinedByString:@" AND "],
        rank, table, (unsigned long long)size, (unsigned long long)((page - 1) * size)];
    return [db query:sql values:values read:YES error:error];
}

vx_result vx_ext_ormRankText(const char *dsn, const char *table, const char *filters, const char *columns,
                             const char *field, const char *terms, uint64_t page, uint64_t size) {
    @autoreleasepool {
        if (!page || !size || size > 100 || page - 1 > 1000000 / size ||
            vx_len(table) > 63 || vx_len(field) > 63 || vx_len(columns) > 4096 ||
            vx_len(filters) > 1024 * 1024 || vx_len(terms) > 512)
            return vx_error("Invalid full-text search bounds");
        NSString *database = vwText(dsn, vx_len(dsn)), *model = vwText(table, vx_len(table));
        NSString *projection = vwText(columns, vx_len(columns)), *key = vwText(field, vx_len(field));
        NSString *scope = vwText(filters, vx_len(filters)), *words = vwText(terms, vx_len(terms));
        words = [words stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if (!database.length || !model || !projection || !key || !scope || !words.length)
            return vx_error("Invalid full-text query");
        NSString *error = nil;
        VWConnection *db = vwConnect(database, &error);
        id rows = db ? ranked(db, model, vwParse(scope), projection, key, words, page, size, &error) : nil;
        return vwDatabaseResult(rows, error);
    }
}
