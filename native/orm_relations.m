#import "orm_relations.h"

enum { parentLimit = 128, branchLimit = 1000, graphLimit = 4096 };

static NSString *keyText(id value) {
    if ([value isKindOfClass:NSString.class]) return value;
    if ([value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID())
        return [value stringValue];
    return nil;
}

// The model map is supplied by the app. A stored discriminator selects an
// entry in that map, never a table name taken directly from a database row.
static NSDictionary *collectKeys(VWRelation *plan, NSArray *parents, NSString **error) {
    NSMutableDictionary *sets = [NSMutableDictionary dictionary];
    for (NSDictionary *parent in parents) {
        if (parent[plan.name]) return vwDatabaseError(error, @"Relationship would overwrite a field");
        id value = parent[plan.source];
        NSString *model = plan.model;
        if (plan.models) {
            id kind = parent[plan.discriminator];
            if (value == NSNull.null && kind == NSNull.null) continue;
            if (![kind isKindOfClass:NSString.class] || !(model = plan.models[kind]) || value == NSNull.null)
                return vwDatabaseError(error, @"Unknown or incomplete polymorphic target");
        } else if (value == NSNull.null && ![plan.source isEqual:@"id"]) continue;
        NSString *key = keyText(value);
        if (!key) return vwDatabaseError(error, @"Missing parent or foreign key");
        if (!sets[model]) sets[model] = [NSMutableOrderedSet orderedSet];
        [sets[model] addObject:key];
    }
    return sets;
}

// Deduplicate parent keys across the entire level, including shared owners.
// Batches reserve parameter slots for the related table's filters.
static NSDictionary *fetchGroups(VWConnection *db, VWRelation *plan, NSDictionary *sets, NSString **error) {
    NSMutableDictionary *groups = [NSMutableDictionary dictionary];
    NSUInteger remaining = branchLimit;
    NSUInteger batch = 128 - plan.filters.count;
    for (NSString *model in [sets.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
        NSMutableDictionary *byKey = [NSMutableDictionary dictionary];
        groups[model] = byKey;
        NSArray *keys = [sets[model] array];
        for (NSUInteger i = 0; i < keys.count; i += batch) {
            NSArray *part = [keys subarrayWithRange:NSMakeRange(i, MIN(batch, keys.count - i))];
            NSArray *rows = vwFetchRelation(db, plan, model, part, remaining, error);
            if (!rows) return nil;
            if (rows.count > remaining)
                return vwDatabaseError(error, @"Eager result exceeds 1000 rows. Use a smaller page");
            remaining -= rows.count;
            for (NSDictionary *row in rows) {
                NSString *key = keyText(row[plan.aggregate || plan.columns ? @"__vw_owner" : plan.target]);
                if (!key) return vwDatabaseError(error, @"Missing relation key");
                if (plan.aggregate) {
                    byKey[key] = row[@"__vw_value"];
                } else {
                    if (!byKey[key]) byKey[key] = [NSMutableArray array];
                    if (!plan.single || ![byKey[key] count]) [byKey[key] addObject:row];
                }
            }
        }
    }
    return groups;
}

// Attach one level first. The next level sees only rows actually attached,
// so a missing owner or an empty branch needs no query at any deeper level.
static BOOL load(VWConnection *db, VWRelation *plan, NSArray *parents, NSUInteger *budget, NSString **error) {
    if (!parents.count) return YES;
    NSDictionary *sets = collectKeys(plan, parents, error);
    if (!sets) return NO;
    NSDictionary *groups = fetchGroups(db, plan, sets, error);
    if (!groups) return NO;
    NSMutableArray *level = [NSMutableArray array];
    for (NSMutableDictionary *parent in parents) {
        NSString *key = keyText(parent[plan.source]);
        NSString *model = plan.models ? plan.models[parent[plan.discriminator]] : plan.model;
        id match = key ? groups[model][key] : nil;
        if (plan.aggregate) {
            if ([plan.aggregate isEqual:@"exists"]) parent[plan.name] = [NSNumber numberWithBool:match != nil];
            else if ([plan.aggregate isEqual:@"count"]) parent[plan.name] = match ?: @0;
            else if ([plan.aggregate isEqual:@"sum"]) parent[plan.name] = match && match != NSNull.null ? match : @0;
            else parent[plan.name] = match ?: NSNull.null;
            continue;
        }
        NSMutableArray *records = [NSMutableArray array];
        for (NSDictionary *row in match) {
            if (!*budget || level.count == branchLimit) {
                *error = @"Eager graph exceeds the result limit. Use a smaller page";
                return NO;
            }
            --*budget;
            NSMutableDictionary *record = [row mutableCopy];
            if (plan.intermediate || plan.columns) [record removeObjectForKey:@"__vw_owner"];
            if (plan.take) [record removeObjectForKey:@"__vw_rank"];
            if (plan.pivotColumns) {
                if (record[@"pivot"]) {
                    *error = @"Pivot would overwrite a related field";
                    return NO;
                }
                NSMutableDictionary *pivot = [NSMutableDictionary dictionary];
                for (NSUInteger i = 0; i < plan.pivotColumns.count; i++) {
                    NSString *key = [NSString stringWithFormat:@"__vw_pivot%lu", (unsigned long)i];
                    pivot[plan.pivotColumns[i]] = record[key];
                    [record removeObjectForKey:key];
                }
                record[@"pivot"] = pivot;
            }
            [records addObject:record];
            [level addObject:record];
        }
        parent[plan.name] = plan.single ? (records.firstObject ?: NSNull.null) : records;
    }
    for (VWRelation *child in plan.children)
        if (!load(db, child, level, budget, error)) return NO;
    return YES;
}

NSArray *vwLoad(VWConnection *db, NSArray *rows, NSString *name, NSArray *definition, NSString **error) {
    VWRelation *plan = vwPlanRelation(name, definition);
    if (!plan) return vwDatabaseError(error, @"Invalid relationship");
    if (![rows isKindOfClass:NSArray.class] || rows.count > parentLimit)
        return vwDatabaseError(error, @"Eager loading accepts up to 128 parents per page");
    NSMutableArray *parents = [NSMutableArray array];
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class])
            return vwDatabaseError(error, @"Expected parent objects");
        [parents addObject:[row mutableCopy]];
    }
    NSUInteger budget = graphLimit;
    return load(db, plan, parents, &budget, error) ? parents : nil;
}

vx_result vx_ext_ormLoad(const char *database, const char *rows, const char *name, const char *definition) {
    @autoreleasepool {
        NSString *error;
        VWConnection *db = vwConnect(@(database), &error);
        NSArray *result = db ? vwLoad(db, vwParse(@(rows)), @(name), vwParse(@(definition)), &error) : nil;
        return vwDatabaseResult(result, error);
    }
}
