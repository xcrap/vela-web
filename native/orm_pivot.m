#import "orm_relations.h"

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

// A polymorphic link has an additional, app-declared discriminator. Every
// read, update and deletion must constrain both the owner and its kind.
static NSString *ownerFilter(VWConnection *db, NSArray *spec, NSNumber *owner, NSMutableArray *values) {
    NSString *where = [NSString stringWithFormat:@"%@ = %@", vwIdentifier(spec[3], db.mysql),
                       vwBind(values, owner, db.postgres)];
    if (spec.count == 7) where = [where stringByAppendingFormat:@" AND %@ = %@",
                                  vwIdentifier(spec[5], db.mysql), vwBind(values, spec[6], db.postgres)];
    return where;
}

static BOOL validFields(NSArray *spec, NSDictionary *fields) {
    if (![fields isKindOfClass:NSDictionary.class] || !fields.count) return NO;
    NSMutableSet *seen = [NSMutableSet setWithObjects:[spec[3] lowercaseString], [spec[4] lowercaseString], nil];
    if (spec.count == 7) [seen addObject:[spec[5] lowercaseString]];
    if (fields.count + seen.count > 64) return NO;
    NSMutableArray *values = [NSMutableArray array];
    for (NSString *key in fields) {
        if (!vwIdentifier(key, NO) || [seen containsObject:key.lowercaseString] ||
            !vwBind(values, fields[key], NO)) return NO;
        [seen addObject:key.lowercaseString];
    }
    return YES;
}

static BOOL insertLinks(VWConnection *db, NSArray *spec, NSNumber *owner, NSArray *keys,
                        NSDictionary *fields, NSString **error) {
    NSUInteger batch = 128 / (fields.count + (spec.count == 7 ? 3 : 2));
    for (NSUInteger i = 0; i < keys.count; i += batch) {
        NSMutableArray *rows = [NSMutableArray array];
        for (NSUInteger j = i; j < MIN(i+batch, keys.count); j++) {
            NSMutableDictionary *row = [fields mutableCopy] ?: [NSMutableDictionary dictionary];
            row[spec[3]] = owner;
            row[spec[4]] = keys[j];
            if (spec.count == 7) row[spec[5]] = spec[6];
            [rows addObject:row];
        }
        if (!vwInsertRows(db, vwIdentifier(spec[2], db.mysql), rows, error)) return NO;
    }
    return YES;
}

static NSNumber *changeLinks(VWConnection *db, NSArray *spec, NSNumber *owner, NSArray *keys,
                             NSDictionary *fields, NSString **error) {
    NSUInteger batch = 128 - fields.count - (spec.count == 7 ? 2 : 1);
    NSUInteger total = 0;
    for (NSUInteger i = 0; i < keys.count; i += batch) {
        NSMutableArray *values = [NSMutableArray array];
        NSString *table = vwIdentifier(spec[2], db.mysql);
        NSString *command = [@"DELETE FROM " stringByAppendingString:table];
        if (fields) {
            NSMutableArray *changes = [NSMutableArray array];
            for (NSString *key in [fields.allKeys sortedArrayUsingSelector:@selector(compare:)])
                [changes addObject:[NSString stringWithFormat:@"%@ = %@", vwIdentifier(key, db.mysql),
                                    vwBind(values, fields[key], db.postgres)]];
            command = [NSString stringWithFormat:@"UPDATE %@ SET %@", table, [changes componentsJoinedByString:@", "]];
        }
        NSString *where = ownerFilter(db, spec, owner, values);
        NSArray *part = [keys subarrayWithRange:NSMakeRange(i, MIN(batch, keys.count-i))];
        NSString *sql = [NSString stringWithFormat:@"%@ WHERE %@ AND %@ IN (%@)",
                         command, where, vwIdentifier(spec[4], db.mysql), marks(db, values, part)];
        NSNumber *affected = [db query:sql values:values read:NO error:error];
        if (!affected) return nil;
        total += affected.unsignedIntegerValue;
    }
    return @(total);
}

static id reconcile(VWConnection *db, NSString *model, NSNumber *owner, NSArray *spec, NSString *op,
                    NSMutableOrderedSet *wanted, NSDictionary *fields, NSString **error) {
    // Lock the owner even when it has zero links. Concurrent sync operations
    // using this helper then see the preceding transaction's complete result.
    NSString *lock = db.mysql || db.postgres ? @" FOR UPDATE" : @"";
    NSString *mark = db.postgres ? @"$1" : @"?";
    NSString *sql = [NSString stringWithFormat:@"SELECT id FROM %@ WHERE id = %@%@", model, mark, lock];
    NSArray *rows = [db query:sql values:@[owner.stringValue] read:YES error:error];
    if (!rows) return nil;
    if (!rows.count) return vwDatabaseError(error, @"Missing relationship owner");

    NSString *related = vwIdentifier(spec[4], db.mysql);
    NSMutableArray *bindings = [NSMutableArray array];
    sql = [NSString stringWithFormat:@"SELECT %@ AS linked FROM %@ WHERE %@ ORDER BY %@ LIMIT 129%@",
           related, vwIdentifier(spec[2], db.mysql), ownerFilter(db, spec, owner, bindings), related, lock];
    NSArray *links = [db query:sql values:bindings read:YES error:error];
    if (!links) return nil;
    NSMutableOrderedSet *current = parseKeys([links valueForKey:@"linked"]);
    if (!current) return vwDatabaseError(error, @"Expected up to 128 distinct positive pivot keys");
    NSMutableOrderedSet *add = [wanted mutableCopy], *drop = [current mutableCopy];
    [add minusOrderedSet:current];
    NSMutableOrderedSet *change = [NSMutableOrderedSet orderedSet];
    if ([op isEqual:@"updatePivot"]) {
        if (add.count) return vwDatabaseError(error, @"Missing pivot record");
        [drop removeAllObjects];
        change = wanted;
    } else if ([op isEqual:@"sync"]) {
        [drop minusOrderedSet:wanted];
        if (fields) {
            change = [wanted mutableCopy];
            [change intersectOrderedSet:current];
        }
    } else if ([op isEqual:@"attach"]) [drop removeAllObjects];
    else {
        [drop intersectOrderedSet:wanted];
        if ([op isEqual:@"detach"]) [add removeAllObjects];
    }
    if (current.count - drop.count + add.count > maxLinks)
        return vwDatabaseError(error, @"Too many related keys");
    BOOL observed = [db.observed containsObject:spec[2]];
    if (observed && db.events.count + db.reservedEvents + (add.count > 0) + (drop.count > 0) + (change.count > 0) > 1024)
        return vwDatabaseError(error, @"Drain pending model events before writing");
    if (add.count) {
        NSMutableArray *values = [NSMutableArray array];
        sql = [NSString stringWithFormat:@"SELECT id FROM %@ WHERE id IN (%@)",
               vwIdentifier(spec[1], db.mysql), marks(db, values, add.array)];
        NSArray *targets = [db query:sql values:values read:YES error:error];
        if (!targets) return nil;
        if (targets.count != add.count) return vwDatabaseError(error, @"Missing related record");
    }
    if (!changeLinks(db, spec, owner, drop.array, nil, error) ||
        !insertLinks(db, spec, owner, add.array, fields, error)) return nil;
    NSNumber *updated = changeLinks(db, spec, owner, change.array, fields, error);
    if (!updated) return nil;
    if (observed) {
        vwMutation(db, @"delete", spec[2], nil, @[], @(drop.count));
        vwMutation(db, @"insertMany", spec[2], nil, @[], @(add.count));
        vwMutation(db, @"update", spec[2], nil, @[], updated);
    }
    if ([op isEqual:@"updatePivot"]) return updated;
    return @{@"attached":add.array, @"detached":drop.array};
}

static id operation(VWConnection *db, NSString *model, NSNumber *owner, NSArray *spec,
                    NSString *op, NSArray *keys, NSString **error) {
    if (!model || !owner || !spec)
        return vwDatabaseError(error, @"Expected an owner, positive integer id and a many-to-many relation");
    if ([op isEqual:@"related"]) {
        VWRelation *plan = vwPlanRelation(@"related", spec);
        if (!plan.pivot || plan.aggregate || plan.single)
            return vwDatabaseError(error, @"Expected a many-to-many collection");
        NSArray *rows = vwLoad(db, @[@{@"id":owner}], @"related", spec, error);
        return rows.firstObject[@"related"];
    }
    NSDictionary *fields = nil;
    if ([@[@"attachWithPivot", @"syncWithPivot", @"updatePivot"] containsObject:op]) {
        if (![keys isKindOfClass:NSArray.class] || keys.count != 2 || ![keys[0] isKindOfClass:NSString.class] ||
            ![keys[1] isKindOfClass:NSString.class] || !validFields(spec, fields = vwParse(keys[1])))
            return vwDatabaseError(error, @"Expected scalar pivot fields excluding link keys and discriminator");
        keys = [op isEqual:@"updatePivot"] ? @[keys[0]] : vwParse(keys[0]);
        if ([op isEqual:@"attachWithPivot"]) op = @"attach";
        if ([op isEqual:@"syncWithPivot"]) op = @"sync";
    }
    NSMutableOrderedSet *wanted = parseKeys(keys);
    if (!wanted || ![@[@"attach", @"detach", @"sync", @"toggle", @"updatePivot"] containsObject:op])
        return vwDatabaseError(error, @"Expected a link operation and up to 128 distinct positive integer keys");
    if (![db transaction:@"begin" error:error]) return nil;
    id result = reconcile(db, model, owner, spec, op, wanted, fields, error);
    return [db transaction:result ? @"commit" : @"rollback" error:error] ? result : nil;
}

id vwRunLink(VWConnection *db, NSString *table, NSString *key, NSString *definition,
             NSString *op, NSString *keys, NSString **error) {
    NSArray *spec = [op isEqual:@"related"] ? vwParse(definition) : vwPivot(definition);
    return operation(db, vwIdentifier(table, db.mysql), positive(key), spec, op, vwParse(keys), error);
}

vx_result vx_ext_ormLink(const char *database, const char *table, const char *key, const char *definition,
                         const char *op, const char *keys) {
    @autoreleasepool {
        NSString *error;
        VWConnection *db = vwConnect(@(database), &error);
        id result = db ? vwRunLink(db, @(table), @(key), @(definition), @(op), @(keys), &error) : nil;
        return vwDatabaseResult(result, error);
    }
}
