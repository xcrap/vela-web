#import "orm_relations.h"

// The only dynamic SQL fragments are validated identifiers and bound marks.
// Each query fetches a batch of distinct keys, including on the joined paths.
NSArray *vwFetchRelation(VWConnection *db, VWRelation *plan, NSString *model,
                         NSArray *keys, NSUInteger limit, NSString **error) {
    NSString *table = vwIdentifier(model, db.mysql);
    NSString *join = @"", *projection = @"t.*";
    NSString *group = [@"t." stringByAppendingString:vwIdentifier(plan.target, db.mysql)];
    if (plan.intermediate) {
        NSString *intermediate = vwIdentifier(plan.intermediate, db.mysql);
        NSString *owner = vwIdentifier(plan.ownerKey, db.mysql);
        NSString *link = vwIdentifier(plan.joinKey, db.mysql);
        join = [NSString stringWithFormat:plan.pivot ? @" JOIN %@ p ON p.%@ = t.id" : @" JOIN %@ p ON t.%@ = p.id",
                intermediate, link];
        group = [@"p." stringByAppendingString:owner];
        projection = [NSString stringWithFormat:@"t.*, %@ AS __vw_owner", group];
    }
    if (plan.columns) {
        NSMutableArray *fields = [NSMutableArray array];
        for (NSString *key in plan.columns)
            [fields addObject:[@"t." stringByAppendingString:vwIdentifier(key, db.mysql)]];
        [fields addObject:[group stringByAppendingString:@" AS __vw_owner"]];
        projection = [fields componentsJoinedByString:@", "];
    }
    if (plan.counted)
        projection = [NSString stringWithFormat:@"%@ AS __vw_owner, COUNT(*) AS __vw_count", group];

    NSMutableArray *values = [NSMutableArray array], *marks = [NSMutableArray array];
    for (NSString *key in keys) {
        NSString *mark = vwBind(values, key, db.postgres);
        if (!mark) return vwDatabaseError(error, @"Invalid relation key");
        [marks addObject:mark];
    }
    NSMutableString *sql = [NSMutableString stringWithFormat:@"SELECT %@ FROM %@ t%@ WHERE %@ IN (%@)",
                            projection, table, join, group, [marks componentsJoinedByString:@", "]];
    for (NSArray *pair in plan.filters) {
        NSString *mark = vwBind(values, pair[1], db.postgres);
        if (!mark) return vwDatabaseError(error, @"Invalid relation filter");
        [sql appendFormat:@" AND t.%@ = %@", vwIdentifier(pair[0], db.mysql), mark];
    }
    if (plan.counted) [sql appendFormat:@" GROUP BY %@", group];
    else [sql appendFormat:@" ORDER BY t.id %@", plan.latest ? @"DESC" : @"ASC"];
    [sql appendFormat:@" LIMIT %lu", (unsigned long)limit + 1];
    // A single related lookup in a loop can be just as expensive as find().
    // Do not flag the last short batch of a larger eager read.
    NSString *lookup = keys.count == 1 && limit == 1000 ? model : nil;
    return [db query:sql values:values read:YES lookup:lookup error:error];
}
