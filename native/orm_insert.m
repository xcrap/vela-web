#import "orm_relations.h"

// All rows share one column list and one atomic INSERT statement.
static id insert(VWConnection *connection, NSString *table, NSArray *rows, NSString *suffix,
                 BOOL returning, NSString **error) {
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
    if (returning) sql = [sql stringByAppendingString:@" RETURNING id"];
    if (returning && !connection.postgres) {
        // Keep SQLite's read-only statement check intact. This is a write
        // on the pinned connection, even though we consume its result rows.
        connection.returningIDs = YES;
        id saved = [connection query:sql values:values read:NO error:error];
        connection.returningIDs = NO;
        return saved;
    }
    return [connection query:sql values:values read:returning error:error];
}

id vwInsertRows(VWConnection *db, NSString *table, NSArray *rows, NSString **error) {
    return insert(db, table, rows, nil, NO, error);
}

// Get generated IDs on the same connection, before any other insert. The
// ordinary mutation result and observer payload stay unchanged.
id vwSearchInsert(VWConnection *db, NSString *table, NSDictionary *row, NSString **error) {
    if (![row isKindOfClass:NSDictionary.class]) return vwDatabaseError(error, @"Expected a model object");
    id key = row[@"id"];
    if (db.postgres) {
        NSArray *saved = insert(db, table, @[row], nil, YES, error);
        if (!saved) return nil;
        if (!saved.count) return @0;
        key = saved.firstObject[@"id"];
    } else {
        BOOL generating = !key || key == NSNull.null;
        // A pooled session may retain a value from a previous insert.
        if (db.mysql && generating &&
            ![db query:@"SELECT LAST_INSERT_ID(0) AS id" values:@[] read:YES error:error]) return nil;
        id result = vwInsertRows(db, table, @[row], error);
        if (![result longLongValue]) return result;
        if (generating) {
            NSString *sql = db.mysql ? @"SELECT LAST_INSERT_ID() AS id" : @"SELECT last_insert_rowid() AS id";
            NSArray *saved = [db query:sql values:@[] read:YES error:error];
            if (!saved) return nil;
            key = saved.firstObject[@"id"];
            if (db.mysql && [[key description] isEqual:@"0"])
                return vwDatabaseError(error, @"Expected a generated search ID");
        }
    }
    [db.searchKeys addObject:[key description]];
    return @1;
}

// RETURNING exposes the actual stored primary key even when an upsert
// matched a different unique field and ignored the input row's id.
static id returningIDs(VWConnection *db, NSString *table, NSArray *rows, NSString *suffix, NSString **error) {
    NSArray *saved = insert(db, table, rows, suffix, YES, error);
    if (!saved) return nil;
    if (saved.count != rows.count)
        return vwDatabaseError(error, @"Expected one saved ID per search document");
    for (NSDictionary *row in saved) [db.searchKeys addObject:[row[@"id"] description]];
    return @(rows.count);
}

id vwSearchInsertMany(VWConnection *db, NSString *table, NSArray *rows, NSString **error) {
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 100 ||
        ![rows.firstObject isKindOfClass:NSDictionary.class])
        return vwDatabaseError(error, @"Expected 1 to 100 searchable rows");
    if (!db.mysql) return returningIDs(db, table, rows, nil, error);
    // MySQL exposes just one generated key per statement. Explicit keys
    // use a single insert, then the caller verifies the exact stored set.
    NSDictionary *first = rows.firstObject;
    BOOL explicit = YES;
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class]) return vwDatabaseError(error, @"Expected a model object");
        if (!row[@"id"] || row[@"id"] == NSNull.null) explicit = NO;
    }
    if (explicit) {
        id saved = vwInsertRows(db, table, rows, error);
        if (!saved) return nil;
        for (NSDictionary *row in rows) [db.searchKeys addObject:[row[@"id"] description]];
        return saved;
    }
    // Never infer contiguous keys. Keep the same shape and binding limits
    // as one bulk statement, and issue one insert per generated key.
    if (first.count * rows.count > 128) return vwDatabaseError(error, @"Too many bound values");
    NSSet *columns = [NSSet setWithArray:first.allKeys];
    for (NSDictionary *row in rows) {
        if (![columns isEqual:[NSSet setWithArray:row.allKeys]])
            return vwDatabaseError(error, @"Insert rows must share the same columns");
        id saved = vwSearchInsert(db, table, row, error);
        if (!saved) return nil;
        if ([saved unsignedLongLongValue] != 1)
            return vwDatabaseError(error, @"Expected one saved row");
    }
    return @(rows.count);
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

// MySQL has no INSERT ... RETURNING. After the guarded upsert, resolve
// each non-null conflict tuple under the same writer lock. The input id
// can belong to a row that was never inserted.
static BOOL mysqlSavedKeys(VWConnection *db, NSString *table, NSArray *rows, NSArray *keys, NSString **error) {
    NSMutableArray *clauses = [NSMutableArray array];
    for (NSString *name in keys)
        [clauses addObject:[vwIdentifier(name, YES) stringByAppendingString:@" = ?"]];
    NSString *sql = [NSString stringWithFormat:@"SELECT id FROM %@ WHERE %@ LIMIT 2 FOR UPDATE",
                     table, [clauses componentsJoinedByString:@" AND "]];
    for (NSDictionary *row in rows) {
        NSMutableArray *values = [NSMutableArray array];
        for (NSString *name in keys) vwBind(values, row[name], NO);
        NSArray *saved = [db query:sql values:values read:YES error:error];
        if (!saved) return NO;
        if (saved.count != 1) {
            vwDatabaseError(error, @"Expected one row per searchable upsert identity");
            return NO;
        }
        [db.searchKeys addObject:[saved.firstObject[@"id"] description]];
    }
    return YES;
}

id vwUpsert(VWConnection *db, NSString *table, NSArray *args, BOOL capture, NSString **error) {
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
    if (capture) {
        if (rows.count > 100) return vwDatabaseError(error, @"Expected up to 100 searchable rows");
        for (NSString *field in changed)
            if (!vwWritableColumn(db, vwIdentifier(field, db.mysql)))
                return vwDatabaseError(error, @"Cannot change a searchable ID");
    }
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
    if (capture && !db.mysql) return returningIDs(db, table, rows, suffix, error);
    NSNumber *saved = insert(db, table, rows, suffix, NO, error);
    if (!saved) return nil;
    if (capture && !mysqlSavedKeys(db, table, rows, keys, error)) return nil;
    // Both SQLite and PostgreSQL count one row per conflict update. A
    // trigger may instead skip an outbox write without raising an error.
    // MySQL reports two for an update and has no trigger skip equivalent.
    if (!db.mysql && [table isEqual:vwIdentifier(@"_vx_search_outbox", NO)] &&
        saved.unsignedLongLongValue != rows.count)
        return vwDatabaseError(error, @"Search outbox did not persist every key");
    return @(rows.count);
}
