#import "orm.h"

// All rows share one column list and one atomic INSERT statement.
static id insert(VWConnection *connection, NSString *table, NSArray *rows, NSString *suffix, NSString **error) {
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 128 ||
        ![rows.firstObject isKindOfClass:NSDictionary.class])
        return vwDatabaseError(error, @"Expected a nonempty array of objects");
    NSArray *keys = [[rows.firstObject allKeys] sortedArrayUsingSelector:@selector(compare:)];
    if (!keys.count || keys.count > 64 || rows.count * keys.count > 128)
        return vwDatabaseError(error, @"Expected 1 to 64 fields and up to 128 total bindings");
    NSMutableArray *columns = [NSMutableArray array], *groups = [NSMutableArray array];
    NSMutableArray *values = [NSMutableArray array];
    for (NSString *key in keys) {
        NSString *name = vwIdentifier(key, connection.mysql);
        if (!name) return vwDatabaseError(error, @"Invalid insert column");
        [columns addObject:name];
    }
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class] || row.count != keys.count)
            return vwDatabaseError(error, @"Insert rows must share the same columns");
        NSMutableArray *marks = [NSMutableArray array];
        for (NSString *key in keys) {
            NSString *mark = vwBind(values, row[key], connection.postgres);
            if (!mark) return vwDatabaseError(error, @"Missing insert column or non-scalar value");
            [marks addObject:mark];
        }
        [groups addObject:[NSString stringWithFormat:@"(%@)", [marks componentsJoinedByString:@", "]]];
    }
    NSString *sql = [NSString stringWithFormat:@"INSERT INTO %@ (%@) VALUES %@", table,
                     [columns componentsJoinedByString:@", "], [groups componentsJoinedByString:@", "]];
    if (suffix) sql = [sql stringByAppendingString:suffix];
    return [connection query:sql values:values read:NO error:error];
}

id vwInsertRows(VWConnection *db, NSString *table, NSArray *rows, NSString **error) {
    return insert(db, table, rows, nil, error);
}

static NSArray *fields(NSString *list, NSDictionary *row, NSMutableSet *seen) {
    if (![list isKindOfClass:NSString.class] || !list.length || list.length > 4096) return nil;
    NSMutableArray *names = [NSMutableArray array];
    for (NSString *item in [list componentsSeparatedByString:@","]) {
        NSString *name = [item stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (!row[name] || !vwIdentifier(name, NO) || [seen containsObject:name.lowercaseString]) return nil;
        [names addObject:name];
        [seen addObject:name.lowercaseString];
    }
    return names.count ? names : nil;
}

id vwUpsert(VWConnection *db, NSString *table, NSArray *args, NSString **error) {
    if (![args isKindOfClass:NSArray.class] || args.count != 3 || ![args[0] isKindOfClass:NSString.class])
        return vwDatabaseError(error, @"Expected upsert rows and columns");
    NSArray *rows = vwParse(args[0]);
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 128 ||
        ![rows.firstObject isKindOfClass:NSDictionary.class])
        return vwDatabaseError(error, @"Expected a nonempty array of upsert rows");
    NSMutableSet *seen = [NSMutableSet set];
    for (NSString *key in rows.firstObject) {
        if ([seen containsObject:key.lowercaseString]) return vwDatabaseError(error, @"Ambiguous insert columns");
        [seen addObject:key.lowercaseString];
    }
    [seen removeAllObjects];
    NSArray *keys = fields(args[1], rows.firstObject, seen);
    NSArray *changed = fields(args[2], rows.firstObject, seen);
    if (!keys || !changed) return vwDatabaseError(error, @"Expected distinct identity and update columns");
    [seen removeAllObjects];
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class]) return vwDatabaseError(error, @"Invalid upsert row");
        NSMutableArray *identity = [NSMutableArray array];
        for (NSString *key in keys) {
            if (!vwBind(identity, row[key], NO) || row[key] == NSNull.null)
                return vwDatabaseError(error, @"Expected non-null identity fields");
        }
        if ([seen containsObject:identity]) return vwDatabaseError(error, @"Repeated upsert identity");
        [seen addObject:identity];
    }

    NSMutableArray *matches = [NSMutableArray array], *updates = [NSMutableArray array];
    for (NSString *key in keys) {
        NSString *col = vwIdentifier(key, db.mysql);
        [matches addObject:db.mysql ? [NSString stringWithFormat:@"%@ <=> VALUES(%@)", col, col] : col];
    }
    NSString *conflict = [matches componentsJoinedByString:db.mysql ? @" AND " : @", "];
    for (NSString *field in changed) {
        NSString *col = vwIdentifier(field, db.mysql);
        // MySQL selects *any* conflicting unique index. A mismatched identity
        // must abort the statement. A two-row scalar subquery raises ER_SUBQUERY_NO_1_ROW.
        NSString *assignment = db.mysql ?
            [NSString stringWithFormat:@"%@ = IF(%@, VALUES(%@), (SELECT 1 UNION ALL SELECT 2))", col, conflict, col] :
            [NSString stringWithFormat:@"%@ = excluded.%@", col, col];
        [updates addObject:assignment];
    }
    NSString *action = db.mysql ? @" ON DUPLICATE KEY UPDATE " :
        [NSString stringWithFormat:@" ON CONFLICT (%@) DO UPDATE SET ", conflict];
    NSString *suffix = [action stringByAppendingString:[updates componentsJoinedByString:@", "]];
    return insert(db, table, rows, suffix, error) ? @(rows.count) : nil;
}
