#import "orm_relations.h"

// A joined write can have the same column on both sides. A missing inner
// field in a correlated query must never resolve to the outer column.
static NSString *columnName(NSString *model, NSString *field, BOOL mysql) {
    NSString *column = vwIdentifier(field, mysql);
    if (!column) return nil;
    return [NSString stringWithFormat:@"%@.%@", vwIdentifier(model, mysql), column];
}

// Quote each term for both ordinary and ranked searches. Request punctuation
// must never become an operator in the FTS5 query language.
NSString *vwFTS5Terms(NSString *words, NSMutableArray *values) {
    NSMutableArray *terms = [NSMutableArray array];
    for (NSString *term in [words componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]) {
        if (!term.length) continue;
        NSString *escaped = [term stringByReplacingOccurrencesOfString:@"\"" withString:@"\"\""];
        [terms addObject:[NSString stringWithFormat:@"\"%@\"", escaped]];
    }
    return vwBind(values, [terms componentsJoinedByString:@" AND "], NO);
}

static NSString *fullText(NSString *model, NSString *field, NSString *column, NSString *words,
                          VWConnection *db, NSMutableArray *values) {
    if (![words isKindOfClass:NSString.class] || words.length > 512) return nil;
    words = [words stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (!words.length) return @"1 = 0";
    if (db.postgres || db.mysql) {
        NSString *mark = vwBind(values, words, db.postgres);
        if (!mark) return nil;
        if (db.postgres) return [NSString stringWithFormat:
            @"to_tsvector('simple', coalesce(%@, '')) @@ plainto_tsquery('simple', %@)", column, mark];
        return [NSString stringWithFormat:@"MATCH(%@) AGAINST (%@ IN NATURAL LANGUAGE MODE)", column, mark];
    }
    NSString *index = vwIdentifier([NSString stringWithFormat:@"%@_%@_search", model, field], NO);
    if (!index) return nil;
    NSString *mark = vwFTS5Terms(words, values);
    return mark ? [NSString stringWithFormat:@"%@.id IN (SELECT rowid FROM %@ WHERE %@ MATCH %@)",
                   vwIdentifier(model, NO), index, index, mark] : nil;
}

// Bound both the depth and the total size, including nested groups and
// subqueries. All levels share one ordered list of bound parameters.
static NSMutableArray *clauses(VWConnection *, NSString *, NSArray *, NSMutableArray *, BOOL *,
                               unsigned depth, NSUInteger *remaining);

static BOOL comparison(id op) {
    return [@[@"=", @"<>", @"<", @">", @"<=", @">="] containsObject:op];
}

static NSString *predicate(NSString *model, NSArray *pair, VWConnection *connection, NSMutableArray *values,
                           BOOL *bulk, unsigned depth, NSUInteger *remaining) {
    if (![pair isKindOfClass:NSArray.class] || pair.count != 3) return nil;
    if (pair[0] == NSNull.null && [pair[1] isEqual:@"has"])
        return vwRelatedCondition(connection, model, pair[2], values);
    if (pair[0] == NSNull.null && [@[@"exists", @"absent"] containsObject:pair[1]]) {
        NSArray *query = pair[2];
        if (![query isKindOfClass:NSArray.class] || query.count != 3) return nil;
        NSString *table = vwIdentifier(query[0], connection.mysql);
        if (!table) return nil;
        NSArray *inner = clauses(connection, query[0], query[1], values, bulk, depth + 1, remaining);
        if (!inner) return nil;
        NSString *where = inner.count ? [@" WHERE " stringByAppendingString:[inner componentsJoinedByString:@" AND "]] : @"";
        NSString *alias = [model.lowercaseString isEqual:@"b"] ? @"b2" : @"b";
        NSString *on = vwJoinCondition(connection, query[2], vwIdentifier(model, connection.mysql), alias);
        if (!on) return nil;
        *bulk = YES;
        return [NSString stringWithFormat:@"%@EXISTS (SELECT 1 FROM (SELECT * FROM %@%@) %@ WHERE %@)",
                [pair[1] isEqual:@"absent"] ? @"NOT " : @"", table, where, alias, on];
    }
    if (pair[0] == NSNull.null && [@[@"all", @"any", @"not"] containsObject:pair[1]]) {
        NSArray *group = clauses(connection, model, pair[2], values, bulk, depth + 1, remaining);
        if (!group.count) return nil;
        NSString *join = [pair[1] isEqual:@"any"] ? @" OR " : @" AND ";
        return [NSString stringWithFormat:@"%@(%@)", [pair[1] isEqual:@"not"] ? @"NOT " : @"",
                [group componentsJoinedByString:join]];
    }
    NSString *column = columnName(model, pair[0], connection.mysql);
    if (!column) return nil;
    if ([@[@"jsonHas", @"jsonEqual", @"jsonContains", @"jsonLength"] containsObject:pair[1]])
        return vwJSONCondition(connection, column, pair[1], pair[2], values);
    if ([@[@"date", @"time", @"datePart"] containsObject:pair[1]])
        return vwDateCondition(connection, column, pair[1], pair[2], values);
    if (pair[2] == NSNull.null) {
        if (pair[1] == NSNull.null) return [column stringByAppendingString:@" IS NULL"];
        if ([pair[1] isEqual:@"IS NOT NULL"]) return [column stringByAppendingString:@" IS NOT NULL"];
        return nil;
    }
    if ([pair[1] isEqual:@"fullText"]) return fullText(model, pair[0], column, pair[2], connection, values);
    if ([pair[1] isEqual:@"subquery"]) {
        NSArray *query = pair[2];
        if (![query isKindOfClass:NSArray.class] || query.count != 3) return nil;
        NSString *table = vwIdentifier(query[0], connection.mysql), *key = vwIdentifier(query[1], connection.mysql);
        if (!table || !key) return nil;
        NSArray *inner = clauses(connection, query[0], query[2], values, bulk, depth + 1, remaining);
        if (!inner) return nil;
        *bulk = YES;
        NSString *where = inner.count ? [@" WHERE " stringByAppendingString:[inner componentsJoinedByString:@" AND "]] : @"";
        return [NSString stringWithFormat:@"%@ IN (SELECT %@.%@ FROM %@%@)", column, table, key, table, where];
    }
    if ([pair[1] isEqual:@"column"]) {
        NSArray *args = pair[2];
        if (![args isKindOfClass:NSArray.class] || args.count != 2 || !comparison(args[0])) return nil;
        NSString *other = columnName(model, args[1], connection.mysql);
        return other ? [NSString stringWithFormat:@"%@ %@ %@", column, args[0], other] : nil;
    }
    if ([pair[1] isEqual:@"BETWEEN"] || [pair[1] isEqual:@"NOT BETWEEN"]) {
        NSArray *ends = pair[2];
        if (![ends isKindOfClass:NSArray.class] || ends.count != 2 || [ends containsObject:NSNull.null]) return nil;
        NSString *low = vwBind(values, ends[0], connection.postgres);
        NSString *high = vwBind(values, ends[1], connection.postgres);
        return low && high ? [NSString stringWithFormat:@"%@ %@ %@ AND %@", column, pair[1], low, high] : nil;
    }
    if (([pair[1] isEqual:@"IN"] || [pair[1] isEqual:@"NOT IN"]) && [pair[2] isKindOfClass:NSString.class]) {
        *bulk = YES;
        NSArray *items = vwParse(pair[2]);
        if (![items isKindOfClass:NSArray.class] || items.count > 128) return nil;
        if (!items.count) return [pair[1] isEqual:@"IN"] ? @"1 = 0" : nil;
        NSMutableArray *marks = [NSMutableArray array];
        for (id item in items) {
            NSString *mark = vwBind(values, item, connection.postgres);
            if (!mark || item == NSNull.null) return nil;
            [marks addObject:mark];
        }
        return [NSString stringWithFormat:@"%@ %@ (%@)", column, pair[1], [marks componentsJoinedByString:@", "]];
    }
    BOOL prefix = [pair[1] isEqual:@"prefix"];
    if ((prefix || [pair[1] isEqual:@"contains"]) && [pair[2] isKindOfClass:NSString.class]) {
        NSString *needle = [pair[2] stringByReplacingOccurrencesOfString:@"!" withString:@"!!"];
        needle = [needle stringByReplacingOccurrencesOfString:@"%" withString:@"!%"];
        needle = [needle stringByReplacingOccurrencesOfString:@"_" withString:@"!_"];
        NSString *pattern = [NSString stringWithFormat:prefix ? @"%@%%" : @"%%%@%%", needle];
        NSString *mark = vwBind(values, pattern, connection.postgres);
        return mark ? [NSString stringWithFormat:@"LOWER(%@) LIKE LOWER(%@) ESCAPE '!'", column, mark] : nil;
    }
    if (!comparison(pair[1]) && ![pair[1] isEqual:@"LIKE"] && ![pair[1] isEqual:@"NOT LIKE"]) return nil;
    NSString *mark = vwBind(values, pair[2], connection.postgres);
    return mark ? [NSString stringWithFormat:@"%@ %@ %@", column, pair[1], mark] : nil;
}

static NSMutableArray *clauses(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values,
                               BOOL *bulk, unsigned depth, NSUInteger *remaining) {
    if (depth > 8 || ![pairs isKindOfClass:NSArray.class] || pairs.count > *remaining) return nil;
    *remaining -= pairs.count;
    NSMutableArray *parts = [NSMutableArray array];
    for (NSArray *pair in pairs) {
        NSString *condition = predicate(model, pair, db, values, bulk, depth, remaining);
        if (!condition || values.count > 128) return nil;
        [parts addObject:condition];
    }
    return parts;
}

NSMutableArray *vwPredicates(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values, BOOL *bulk) {
    NSUInteger remaining = 64;
    return clauses(db, model, pairs, values, bulk, 0, &remaining);
}
