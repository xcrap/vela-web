#import "orm.h"

enum { maxLinks = 128 };

// Join keys must round-trip without numeric coercion on any of the drivers.
static NSNumber *positive(id value) {
    if ([value isKindOfClass:NSNumber.class]) {
        if (CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID()) return nil;
        value = [value stringValue];
    }
    if (![value isKindOfClass:NSString.class] || [value length] > 19) return nil;
    NSNumber *number = @([value longLongValue]);
    return number.longLongValue > 0 && [number.stringValue isEqual:value] ? number : nil;
}

static NSMutableOrderedSet *parseKeys(NSArray *keys) {
    if (![keys isKindOfClass:NSArray.class] || keys.count > maxLinks) return nil;
    NSMutableOrderedSet *ids = [NSMutableOrderedSet orderedSet];
    for (id key in keys) {
        NSNumber *value = positive(key);
        if (!value || [ids containsObject:value]) return nil;
        [ids addObject:value];
    }
    return ids;
}

static NSString *marks(VWConnection *db, NSMutableArray *values, NSArray *keys) {
    NSMutableArray *list = [NSMutableArray array];
    for (NSNumber *key in keys) [list addObject:vwBind(values, key, db.postgres)];
    return [list componentsJoinedByString:@", "];
}

static BOOL insertLinks(VWConnection *db, NSArray *spec, NSNumber *owner, NSArray *keys, NSString **error) {
    // At most 64 rows of two bindings per INSERT, in one transaction.
    for (NSUInteger i = 0; i < keys.count; i += 64) {
        NSMutableArray *rows = [NSMutableArray array];
        for (NSUInteger j = i; j < MIN(i+64, keys.count); j++)
            [rows addObject:@{spec[3]:owner, spec[4]:keys[j]}];
        if (!vwInsertRows(db, vwIdentifier(spec[2], db.mysql), rows, error)) return NO;
    }
    return YES;
}

static BOOL removeLinks(VWConnection *db, NSArray *spec, NSNumber *owner, NSArray *keys, NSString **error) {
    for (NSUInteger i = 0; i < keys.count; i += 127) {
        NSMutableArray *values = [NSMutableArray array];
        NSString *first = vwBind(values, owner, db.postgres);
        NSArray *part = [keys subarrayWithRange:NSMakeRange(i, MIN(127, keys.count-i))];
        NSString *sql = [NSString stringWithFormat:@"DELETE FROM %@ WHERE %@ = %@ AND %@ IN (%@)",
            vwIdentifier(spec[2], db.mysql), vwIdentifier(spec[3], db.mysql), first,
            vwIdentifier(spec[4], db.mysql), marks(db, values, part)];
        if (![db query:sql values:values read:NO error:error]) return NO;
    }
    return YES;
}

static id reconcile(VWConnection *db, NSString *model, NSNumber *owner, NSArray *spec, NSString *op,
                    NSMutableOrderedSet *wanted, NSString **error) {
    // Lock the owner even when it has zero links. Concurrent sync operations
    // using this helper then see the preceding transaction's complete result.
    NSString *lock = db.mysql || db.postgres ? @" FOR UPDATE" : @"";
    NSString *mark = db.postgres ? @"$1" : @"?";
    NSString *sql = [NSString stringWithFormat:@"SELECT id FROM %@ WHERE id = %@%@", model, mark, lock];
    NSArray *rows = [db query:sql values:@[owner.stringValue] read:YES error:error];
    if (!rows) return nil;
    if (!rows.count) return vwDatabaseError(error, @"Missing relationship owner");

    NSString *related = vwIdentifier(spec[4], db.mysql);
    sql = [NSString stringWithFormat:@"SELECT %@ AS linked FROM %@ WHERE %@ = %@ ORDER BY %@ LIMIT 129%@",
           related, vwIdentifier(spec[2], db.mysql), vwIdentifier(spec[3], db.mysql), mark, related, lock];
    NSArray *links = [db query:sql values:@[owner.stringValue] read:YES error:error];
    if (!links) return nil;
    NSMutableOrderedSet *current = parseKeys([links valueForKey:@"linked"]);
    if (!current) return vwDatabaseError(error, @"Expected up to 128 distinct positive pivot keys");
    NSMutableOrderedSet *add = [wanted mutableCopy], *drop = [current mutableCopy];
    [add minusOrderedSet:current];
    if ([op isEqual:@"sync"]) [drop minusOrderedSet:wanted];
    else if ([op isEqual:@"attach"]) [drop removeAllObjects];
    else {
        [drop intersectOrderedSet:wanted];
        if ([op isEqual:@"detach"]) [add removeAllObjects];
    }
    if (current.count - drop.count + add.count > maxLinks)
        return vwDatabaseError(error, @"Too many related keys");
    BOOL observed = [db.observed containsObject:spec[2]];
    if (observed && db.events.count + (add.count > 0) + (drop.count > 0) > 1024)
        return vwDatabaseError(error, @"Drain pending model events before writing");
    if (add.count) {
        NSMutableArray *values = [NSMutableArray array];
        sql = [NSString stringWithFormat:@"SELECT id FROM %@ WHERE id IN (%@)",
               vwIdentifier(spec[1], db.mysql), marks(db, values, add.array)];
        NSArray *targets = [db query:sql values:values read:YES error:error];
        if (!targets) return nil;
        if (targets.count != add.count) return vwDatabaseError(error, @"Missing related record");
    }
    if (!removeLinks(db, spec, owner, drop.array, error) ||
        !insertLinks(db, spec, owner, add.array, error)) return nil;
    if (observed) {
        vwMutation(db, @"delete", spec[2], nil, @[], @(drop.count));
        vwMutation(db, @"insertMany", spec[2], nil, @[], @(add.count));
    }
    return @{@"attached":add.array, @"detached":drop.array};
}

static id operation(VWConnection *db, NSString *model, NSNumber *owner, NSArray *spec,
                    NSString *op, NSArray *keys, NSString **error) {
    if (!model || !owner || ![spec[0] isEqual:@"pivot"])
        return vwDatabaseError(error, @"Expected an owner, positive integer id and a many-to-many relation");
    if ([op isEqual:@"related"]) {
        NSArray *rows = vwLoad(db, @[@{@"id":owner}], @"related", spec, error);
        return rows.firstObject[@"related"];
    }
    NSMutableOrderedSet *wanted = parseKeys(keys);
    if (!wanted || ![@[@"attach", @"detach", @"sync", @"toggle"] containsObject:op])
        return vwDatabaseError(error, @"Expected a link operation and up to 128 distinct positive integer keys");
    if (![db transaction:@"begin" error:error]) return nil;
    id result = reconcile(db, model, owner, spec, op, wanted, error);
    return [db transaction:result ? @"commit" : @"rollback" error:error] ? result : nil;
}

vx_result vx_ext_ormLink(const char *database, const char *table, const char *key, const char *definition,
                         const char *op, const char *keys) {
    @autoreleasepool {
        NSString *error;
        VWConnection *db = vwConnect(@(database), &error);
        id result = db ? operation(db, vwIdentifier(@(table), db.mysql), positive(@(key)),
                                   vwRelation(@(definition), db.mysql), @(op), vwParse(@(keys)), &error) : nil;
        return vwDatabaseResult(result, error);
    }
}
