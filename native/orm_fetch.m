#import "orm_relations.h"

// One join plan serves eager loading and correlated parent filters. Keep
// aliases distinct from the outer table, including self-referential models.
static NSString *source(VWConnection *db, VWRelation *plan, NSString *model,
                        NSString *outer, NSString **alias, NSString **group) {
    NSString *t = [outer.lowercaseString isEqual:@"t"] ? @"t2" : @"t";
    NSString *p = [outer.lowercaseString isEqual:@"p"] ? @"p2" : @"p";
    NSString *table = vwIdentifier(model, db.mysql);
    *alias = t;
    if (!plan.intermediate) {
        *group = [NSString stringWithFormat:@"%@.%@", t, vwIdentifier(plan.target, db.mysql)];
        return [NSString stringWithFormat:@"%@ %@", table, t];
    }
    *group = [NSString stringWithFormat:@"%@.%@", p, vwIdentifier(plan.ownerKey, db.mysql)];
    NSString *link = vwIdentifier(plan.joinKey, db.mysql);
    NSString *on = [NSString stringWithFormat:@"%@.%@ = %@.id", plan.pivot ? p : t, link, plan.pivot ? t : p];
    return [NSString stringWithFormat:@"%@ %@ JOIN %@ %@ ON %@", table, t,
            vwIdentifier(plan.intermediate, db.mysql), p, on];
}

static BOOL filters(VWConnection *db, VWRelation *plan, NSString *alias, NSString *outer,
                    NSMutableString *sql, NSMutableArray *values) {
    for (NSArray *pair in plan.filters) {
        NSString *mark = vwBind(values, pair[2], db.postgres);
        if (!mark) return NO;
        NSString *table = [pair[3] boolValue] ? ([outer.lowercaseString isEqual:@"p"] ? @"p2" : @"p") : alias;
        [sql appendFormat:@" AND %@.%@ %@ %@", table, vwIdentifier(pair[0], db.mysql), pair[1], mark];
    }
    return YES;
}

NSString *vwRelatedCondition(VWConnection *db, NSString *outer, NSArray *spec, NSMutableArray *values) {
    if (![spec isKindOfClass:NSArray.class] || spec.count != 3 ||
        ![spec[2] isKindOfClass:NSString.class] || [spec[2] length] > 19) return nil;
    VWRelation *plan = vwPlanRelation(@"related", spec[0]);
    if (!plan || plan.aggregate || plan.columns || plan.children.count || plan.models ||
        (plan.take && !plan.single) || plan.order || plan.pivotColumns) return nil;
    NSString *op = spec[1], *threshold = spec[2];
    BOOL exists = [op isEqual:@"exists"], absent = [op isEqual:@"absent"];
    if (!exists && !absent && (plan.single || ![@[@"=", @"<>", @"<", @"<=", @">", @">="] containsObject:op]))
        return nil;
    long long n = threshold.longLongValue;
    if (n < 0 || ![@(n).stringValue isEqual:threshold]) return nil;
    NSString *alias, *group;
    NSString *from = source(db, plan, plan.model, outer, &alias, &group);
    NSMutableString *sql = [NSMutableString stringWithFormat:@"SELECT %@ FROM %@ WHERE %@ = %@.%@",
        exists || absent ? @"1" : @"COUNT(*)", from, group, vwIdentifier(outer, db.mysql),
        vwIdentifier(plan.source, db.mysql)];
    if (!filters(db, plan, alias, outer, sql, values)) return nil;
    if (exists || absent) return [NSString stringWithFormat:@"%@EXISTS (%@)", absent ? @"NOT " : @"", sql];
    // SQLite compares COUNT(*) against a text binding by storage class.
    NSString *mark = vwBind(values, threshold, db.postgres);
    return mark ? [NSString stringWithFormat:@"(%@) %@ CAST(%@ AS %@)", sql, op, mark, db.mysql ? @"SIGNED" : @"BIGINT"] : nil;
}

static NSString *ordering(VWConnection *db, VWRelation *plan) {
    if (!plan.order) return plan.latest ? @"t.id DESC" : @"t.id ASC";
    NSString *column = [NSString stringWithFormat:@"%@.%@", plan.pivotOrder ? @"p" : @"t",
                        vwIdentifier(plan.order, db.mysql)];
    // Keep nulls last on every driver, then resolve ties with the primary key.
    return [NSString stringWithFormat:@"CASE WHEN %@ IS NULL THEN 1 ELSE 0 END, %@ %@, t.id ASC",
            column, column, plan.direction];
}

NSArray *vwFetchRelation(VWConnection *db, VWRelation *plan, NSString *model,
                         NSArray *keys, NSUInteger limit, NSString **error) {
    NSString *alias, *group;
    NSString *from = source(db, plan, model, nil, &alias, &group);
    NSString *projection = plan.intermediate ? [NSString stringWithFormat:@"t.*, %@ AS __vw_owner", group] : @"t.*";
    if (plan.columns) {
        NSMutableArray *fields = [NSMutableArray array];
        for (NSString *key in plan.columns)
            [fields addObject:[@"t." stringByAppendingString:vwIdentifier(key, db.mysql)]];
        [fields addObject:[group stringByAppendingString:@" AS __vw_owner"]];
        projection = [fields componentsJoinedByString:@", "];
    }
    for (NSUInteger i = 0; i < plan.pivotColumns.count; i++) {
        projection = [projection stringByAppendingFormat:@", p.%@ AS __vw_pivot%lu",
                      vwIdentifier(plan.pivotColumns[i], db.mysql), (unsigned long)i];
    }
    if (plan.take) {
        projection = [projection stringByAppendingFormat:
            @", ROW_NUMBER() OVER (PARTITION BY %@ ORDER BY %@) AS __vw_rank", group, ordering(db, plan)];
    }
    if (plan.aggregate) {
        NSString *value = @"COUNT(*)";
        if (plan.measure) value = [NSString stringWithFormat:@"%@(t.%@)", plan.aggregate.uppercaseString,
                                   vwIdentifier(plan.measure, db.mysql)];
        projection = [NSString stringWithFormat:@"%@ AS __vw_owner, %@ AS __vw_value", group, value];
    }
    NSMutableArray *values = [NSMutableArray array], *marks = [NSMutableArray array];
    for (NSString *key in keys) {
        NSString *mark = vwBind(values, key, db.postgres);
        if (!mark) return vwDatabaseError(error, @"Invalid relation key");
        [marks addObject:mark];
    }
    NSMutableString *sql = [NSMutableString stringWithFormat:@"SELECT %@ FROM %@ WHERE %@ IN (%@)",
                            projection, from, group, [marks componentsJoinedByString:@", "]];
    if (!filters(db, plan, alias, nil, sql, values)) return vwDatabaseError(error, @"Invalid relation filter");
    if (plan.aggregate) [sql appendFormat:@" GROUP BY %@", group];
    else if (plan.take) {
        sql = [NSMutableString stringWithFormat:
               @"SELECT * FROM (%@) rw WHERE __vw_rank <= %lu ORDER BY __vw_rank", sql, (unsigned long)plan.take];
    } else [sql appendFormat:@" ORDER BY %@", ordering(db, plan)];
    [sql appendFormat:@" LIMIT %lu", (unsigned long)limit + 1];
    NSString *lookup = keys.count == 1 && limit == 1000 ? model : nil;
    return [db query:sql values:values read:YES lookup:lookup error:error];
}
