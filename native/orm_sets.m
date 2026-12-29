#import "orm_relations.h"

// Build each input independently. In particular, a right-side condition of a
// LEFT JOIN belongs inside that input so it cannot discard unmatched parents.
NSString *vwFilteredTable(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values) {
    NSString *table = vwIdentifier(model, db.mysql);
    if (!table) return nil;
    BOOL bulk = NO;
    NSArray *parts = vwPredicates(db, model, pairs, values, &bulk);
    if (!parts) return nil;
    return parts.count ? [table stringByAppendingFormat:@" WHERE %@", [parts componentsJoinedByString:@" AND "]] : table;
}

// Accept one identifier per field. Join projections can also name an output
// alias, e.g. "id AS author_id", so the two IDs never overwrite each other.
NSArray *vwProjection(VWConnection *db, NSString *fields, BOOL aliases, NSMutableArray *names) {
    if (![fields isKindOfClass:NSString.class]) return nil;
    NSMutableArray *columns = [NSMutableArray array];
    for (NSString *item in [fields componentsSeparatedByString:@","]) {
        NSMutableArray *words = [NSMutableArray array];
        for (NSString *word in [item componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceCharacterSet])
            if (word.length) [words addObject:word];
        if (words.count != 1 && !(aliases && words.count == 3 && [[words[1] uppercaseString] isEqual:@"AS"])) return nil;
        NSString *field = vwIdentifier(words.firstObject, db.mysql), *name = vwIdentifier(words.lastObject, db.mysql);
        if (!field || !name || names.count >= 64) return nil;
        for (NSString *other in names) if ([name caseInsensitiveCompare:other] == NSOrderedSame) return nil;
        [names addObject:name];
        [columns addObject:@[field, name]];
    }
    return columns;
}

static NSString *projection(VWConnection *db, NSString *fields, NSString *side, NSMutableArray *names) {
    NSArray *pairs = vwProjection(db, fields, side != nil, names);
    if (!pairs) return nil;
    NSMutableArray *columns = [NSMutableArray array];
    for (NSArray *pair in pairs)
        [columns addObject:side ? [NSString stringWithFormat:@"%@.%@ AS %@", side, pair[0], pair[1]] : pair[0]];
    return [columns componentsJoinedByString:@", "];
}

// Validate a portable numeric threshold before binding it. Some engines
// silently coerce invalid or truncated decimal text to a different number.
static BOOL decimalText(NSString *text) {
    if (![text isKindOfClass:NSString.class] || !text.length || text.length > 29) return NO;
    NSUInteger start = [text hasPrefix:@"-"] ? 1 : 0, i = start;
    while (i < text.length && [text characterAtIndex:i] >= '0' && [text characterAtIndex:i] <= '9') i++;
    if (i == start || i - start > 19) return NO;
    if (i == text.length) return YES;
    if ([text characterAtIndex:i] != '.' || text.length - i < 2 || text.length - i > 9) return NO;
    for (i++; i < text.length; i++) {
        unichar c = [text characterAtIndex:i];
        if (c < '0' || c > '9') return NO;
    }
    return YES;
}

static NSString *grouped(VWConnection *db, NSString *from, NSArray *args, NSMutableArray *names, NSMutableArray *values) {
    if (args.count != 4 || ![@[@"count", @"sum", @"avg", @"min", @"max"] containsObject:args[0]]) return nil;
    NSArray *having = args[3];
    if (![having isKindOfClass:NSArray.class] || having.count > 8) return nil;
    NSString *alias = vwIdentifier(@"aggregate", db.mysql);
    [names addObject:alias];
    NSString *keys = projection(db, args[2], nil, names);
    if (!keys) return nil;
    [names removeObjectAtIndex:0]; // Group keys are the default sort, not the statistic.
    BOOL count = [args[0] isEqual:@"count"];
    NSString *column = count ? @"*" : vwIdentifier(args[1], db.mysql);
    if (!column || (count && ![args[1] isEqual:@""])) return nil;
    NSString *measure = [NSString stringWithFormat:@"%@(%@)", [args[0] uppercaseString], column];
    NSMutableString *sql = [NSMutableString stringWithFormat:@"SELECT %@, %@ AS %@ FROM %@ GROUP BY %@",
                            keys, measure, alias, from, keys];
    NSMutableArray *tests = [NSMutableArray array];
    for (NSArray *test in having) {
        if (![test isKindOfClass:NSArray.class] || test.count != 2 || !decimalText(test[1]) ||
            ![@[@"=", @"<>", @"<", @"<=", @">", @">="] containsObject:test[0]]) return nil;
        NSString *mark = vwBind(values, test[1], db.postgres);
        if (!mark) return nil;
        [tests addObject:[NSString stringWithFormat:@"%@ %@ CAST(%@ AS DECIMAL(27,8))", measure, test[0], mark]];
    }
    if (tests.count) [sql appendFormat:@" HAVING %@", [tests componentsJoinedByString:@" AND "]];
    return sql;
}

// Reversing a LEFT JOIN also works on older SQLite. Use CTEs to keep bound
// values in input order. Internal names contain spaces, so they cannot shadow
// any identifier accepted by the builder.
static NSString *outerJoin(VWConnection *db, NSString *from, NSString *other, NSString *fields,
                           NSString *on, NSArray *names, BOOL full) {
    NSString *left = db.mysql ? @"`left input`" : @"\"left input\"";
    NSString *right = db.mysql ? @"`right input`" : @"\"right input\"";
    NSString *prefix = [NSString stringWithFormat:@"WITH %@ AS (SELECT * FROM %@), %@ AS (SELECT * FROM %@)",
                        left, from, right, other];
    NSString *reverse = [NSString stringWithFormat:@"%@ b LEFT JOIN %@ a ON %@", right, left, on];
    if (!full) return [NSString stringWithFormat:@"%@ SELECT %@ FROM %@", prefix, fields, reverse];
    // Keep every matching pair and every left-only row. Append only
    // right-only rows so repeated equal projections are never collapsed.
    NSString *all = [names componentsJoinedByString:@", "];
    NSString *ids = db.mysql ? @"a.id AS `left id`, b.id AS `right id`" : @"a.id AS \"left id\", b.id AS \"right id\"";
    return [NSString stringWithFormat:
            @"%@ SELECT %@ FROM (SELECT %@, %@ FROM %@ a LEFT JOIN %@ b ON %@ "
             "UNION ALL SELECT %@, %@ FROM %@ WHERE a.id IS NULL) matches_all",
            prefix, all, fields, ids, left, right, on, fields, ids, reverse];
}

static NSString *combine(VWConnection *db, NSString *from, NSString *op, NSArray *args,
                         NSMutableArray *names, NSMutableArray *values, NSMutableArray *ties) {
    if ([op isEqual:@"distinct"]) {
        NSString *fields = args.count == 1 ? projection(db, args[0], nil, names) : nil;
        return fields ? [NSString stringWithFormat:@"SELECT DISTINCT %@ FROM %@", fields, from] : nil;
    }
    if (args.count != 6) return nil;
    NSString *other = vwFilteredTable(db, args[0], args[1], values);
    if (!other) return nil;
    if ([@[@"union", @"unionAll", @"intersect", @"except"] containsObject:op]) {
        if (![args[2] isEqual:@""] || ![args[3] isEqual:@""] || ![args[5] isEqual:@""]) return nil;
        NSString *fields = projection(db, args[4], nil, names);
        if (!fields) return nil;
        if ([op isEqual:@"intersect"] || [op isEqual:@"except"]) {
            NSMutableArray *tests = [NSMutableArray array], *output = [NSMutableArray array];
            for (NSString *name in names) {
                NSString *a = [@"a." stringByAppendingString:name];
                [output addObject:a];
                [tests addObject:vwSameValue(db, a, [@"b." stringByAppendingString:name])];
            }
            return [NSString stringWithFormat:
                    @"SELECT DISTINCT %@ FROM (SELECT * FROM %@) a WHERE %@EXISTS (SELECT 1 FROM (SELECT * FROM %@) b WHERE %@)",
                    [output componentsJoinedByString:@", "], from, [op isEqual:@"except"] ? @"NOT " : @"",
                    other, [tests componentsJoinedByString:@" AND "]];
        }
        return [NSString stringWithFormat:@"SELECT %@ FROM %@ UNION %@SELECT %@ FROM %@",
                fields, from, [op isEqual:@"unionAll"] ? @"ALL " : @"", fields, other];
    }
    NSString *left = projection(db, args[4], @"a", names), *right = projection(db, args[5], @"b", names);
    if (!left || !right) return nil;
    NSString *fields = [left stringByAppendingFormat:@", %@", right];
    BOOL full = [op isEqual:@"fullJoinOn"];
    if (full) {
        NSString *a = db.mysql ? @"`left id`" : @"\"left id\"";
        [ties addObjectsFromArray:@[[a stringByAppendingString:@" IS NULL"], a, db.mysql ? @"`right id`" : @"\"right id\""]];
    } else {
        if ([op isEqual:@"rightJoinOn"]) [ties addObject:@"a.id IS NULL"];
        [ties addObjectsFromArray:@[@"a.id", @"b.id"]];
    }
    if ([op isEqual:@"crossJoin"]) {
        if (![args[2] isEqual:@""] || ![args[3] isEqual:@""]) return nil;
        return [NSString stringWithFormat:@"SELECT %@ FROM (SELECT * FROM %@) a CROSS JOIN (SELECT * FROM %@) b",
                fields, from, other];
    }
    NSString *on;
    if ([op isEqual:@"join"] || [op isEqual:@"leftJoin"]) {
        NSString *a = vwIdentifier(args[2], db.mysql), *b = vwIdentifier(args[3], db.mysql);
        if (!a || !b) return nil;
        on = [NSString stringWithFormat:@"a.%@ = b.%@", a, b];
    } else {
        if (![args[3] isEqual:@""]) return nil;
        on = vwJoinCondition(db, args[2], @"a", @"b");
        if (!on) return nil;
    }
    if (full || [op isEqual:@"rightJoinOn"]) return outerJoin(db, from, other, fields, on, names, full);
    return [NSString stringWithFormat:@"SELECT %@ FROM (SELECT * FROM %@) a %@ JOIN (SELECT * FROM %@) b ON %@",
            fields, from, [op hasPrefix:@"left"] ? @"LEFT" : @"INNER", other, on];
}

NSArray *vwSetQuery(VWConnection *db, NSString *model, NSArray *pairs, NSString *op, NSArray *args,
                    NSString *order, uint64_t page, uint64_t size, NSString **error) {
    if (!page && !size) { page = 1; size = 100; }
    if (!page || !size || size > 1000 || page - 1 > INT64_MAX / size)
        return vwDatabaseError(error, @"Expected a positive page and a page size from 1 to 1000");
    if (![args isKindOfClass:NSArray.class]) return vwDatabaseError(error, @"Invalid query arguments");
    NSMutableArray *values = [NSMutableArray array], *names = [NSMutableArray array];
    NSString *from = vwFilteredTable(db, model, pairs, values);
    if (!from) return vwDatabaseError(error, @"Invalid filter");
    BOOL group = [op isEqual:@"grouped"];
    NSMutableArray *ties = [NSMutableArray array];
    NSString *statement = group ? grouped(db, from, args, names, values) : combine(db, from, op, args, names, values, ties);
    if (!statement || values.count > 128)
        return vwDatabaseError(error, @"Invalid projection, grouping or input query");
    NSMutableArray *sort = [NSMutableArray array];
    if (order.length) {
        NSString *column = vwIdentifier([order substringFromIndex:1], db.mysql);
        if (!column || (![names containsObject:column] && !(group && [column isEqual:vwIdentifier(@"aggregate", db.mysql)])))
            return vwDatabaseError(error, @"Order by a selected output field");
        [sort addObject:[column stringByAppendingString:[order hasPrefix:@"-"] ? @" DESC" : @" ASC"]];
        [names removeObject:column];
    }
    [sort addObjectsFromArray:ties.count ? ties : names];
    NSString *sql = [NSString stringWithFormat:@"%@ ORDER BY %@ LIMIT %llu OFFSET %llu", statement,
                     [sort componentsJoinedByString:@", "], (unsigned long long)size,
                     (unsigned long long)((page - 1) * size)];
    return [db query:sql values:values read:YES error:error];
}
