#import "orm.h"

NSArray *vwRelation(NSString *definition, BOOL mysql) {
    NSArray *spec = vwParse(definition);
    if (![spec isKindOfClass:NSArray.class]) return nil;
    if (spec.count == 3 && [@[@"children", @"one", @"owner"] containsObject:spec[0]]) {
        if (vwIdentifier(spec[1], mysql) && vwIdentifier(spec[2], mysql)) return spec;
    }
    if (spec.count == 5 && [spec[0] isEqual:@"pivot"]) {
        for (int i = 1; i < 5; i++) if (!vwIdentifier(spec[i], mysql)) return nil;
        if ([spec[3] caseInsensitiveCompare:spec[4]] != NSOrderedSame) return spec;
    }
    return nil;
}

static NSString *keyText(id value) {
    if ([value isKindOfClass:NSString.class]) return value;
    if ([value isKindOfClass:NSNumber.class]) return [value stringValue];
    return nil;
}

// The relation query is independent of the number of parent rows. A single
// JOIN loads many-to-many rows and groups them by the pivot's owner column.
static NSArray *fetch(VWConnection *db, NSArray *relation, NSArray *keys, NSString **error) {
    BOOL pivot = [relation[0] isEqual:@"pivot"];
    NSString *table = vwIdentifier(relation[1], db.mysql);
    NSString *key = [relation[0] isEqual:@"owner"] ? @"id" : vwIdentifier(relation[2], db.mysql);
    NSMutableArray *values = [NSMutableArray array], *marks = [NSMutableArray array];
    for (NSString *value in keys) {
        NSString *mark = vwBind(values, value, db.postgres);
        if (!mark) return vwDatabaseError(error, @"Invalid relation key");
        [marks addObject:mark];
    }
    NSString *list = [marks componentsJoinedByString:@", "];
    NSString *sql;
    if (pivot) {
        NSString *owner = vwIdentifier(relation[3], db.mysql), *child = vwIdentifier(relation[4], db.mysql);
        sql = [NSString stringWithFormat:
            @"SELECT t.*, p.%@ AS __vw_owner FROM %@ t JOIN %@ p ON p.%@ = t.id "
             "WHERE p.%@ IN (%@) ORDER BY p.%@, t.id LIMIT 1001", owner, table, key, child, owner, list, owner];
    } else {
        sql = [NSString stringWithFormat:@"SELECT * FROM %@ WHERE %@ IN (%@) ORDER BY id LIMIT 1001",
               table, key, list];
    }
    return [db query:sql values:values read:YES error:error];
}

NSArray *vwLoad(VWConnection *db, NSArray *rows, NSString *name, NSArray *relation, NSString **error) {
    if (!relation || !vwIdentifier(name, db.mysql)) return vwDatabaseError(error, @"Invalid relationship");
    if (![rows isKindOfClass:NSArray.class] || rows.count > 128)
        return vwDatabaseError(error, @"Eager loading accepts up to 128 parents per page");
    BOOL owner = [relation[0] isEqual:@"owner"], pivot = [relation[0] isEqual:@"pivot"];
    BOOL single = owner || [relation[0] isEqual:@"one"];
    NSString *source = owner ? relation[2] : @"id";
    NSString *target = owner ? @"id" : pivot ? @"__vw_owner" : relation[2];
    NSMutableOrderedSet *keys = [NSMutableOrderedSet orderedSet];
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class] || row[name])
            return vwDatabaseError(error, @"Expected parent objects without a conflicting relation field");
        if (owner && row[source] == NSNull.null) continue;
        NSString *value = keyText(row[source]);
        if (!value) return vwDatabaseError(error, @"Missing parent or foreign key");
        [keys addObject:value];
    }
    NSArray *related = keys.count ? fetch(db, relation, keys.array, error) : @[];
    if (!related) return nil;
    if (related.count > 1000) return vwDatabaseError(error, @"Eager result exceeds 1000 rows. Use a smaller page");
    NSMutableDictionary *groups = [NSMutableDictionary dictionary];
    for (NSDictionary *row in related) {
        NSString *value = keyText(row[target]);
        if (!value) return vwDatabaseError(error, @"Missing relation key");
        if (!groups[value]) groups[value] = [NSMutableArray array];
        NSMutableDictionary *record = [row mutableCopy];
        if (pivot) [record removeObjectForKey:target];
        [groups[value] addObject:record];
    }
    NSMutableArray *result = [NSMutableArray array];
    for (NSDictionary *row in rows) {
        NSMutableDictionary *record = [row mutableCopy];
        NSString *value = keyText(row[source]);
        NSArray *matches = value ? groups[value] : nil;
        record[name] = single ? (matches.firstObject ?: NSNull.null) : (matches ?: @[]);
        [result addObject:record];
    }
    return result;
}

vx_result vx_ext_ormLoad(const char *database, const char *rows, const char *name, const char *definition) {
    @autoreleasepool {
        NSString *error;
        VWConnection *db = vwConnect(@(database), &error);
        NSArray *relation = vwRelation(@(definition), db.mysql);
        NSArray *result = db ? vwLoad(db, vwParse(@(rows)), @(name), relation, &error) : nil;
        return vwDatabaseResult(result, error);
    }
}
