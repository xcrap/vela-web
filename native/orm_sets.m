#import "orm_relations.h"

// Build each input independently. In particular, a right-side condition of a
// LEFT JOIN belongs inside that input so it cannot discard unmatched parents.
static NSString *filtered(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values) {
    NSString *table = vwIdentifier(model, db.mysql);
    if (!table) return nil;
    BOOL bulk = NO;
    NSArray *parts = vwPredicates(db, model, pairs, values, &bulk);
    if (!parts) return nil;
    return parts.count ? [table stringByAppendingFormat:@" WHERE %@", [parts componentsJoinedByString:@" AND "]] : table;
}

// Accept one identifier per field. Join projections can also name an output
// alias, e.g. "id AS author_id", so the two IDs never overwrite each other.
static NSString *projection(VWConnection *db, NSString *fields, NSString *side, NSMutableArray *names) {
    if (![fields isKindOfClass:NSString.class]) return nil;
    NSMutableArray *columns = [NSMutableArray array];
    for (NSString *item in [fields componentsSeparatedByString:@","]) {
        NSMutableArray *words = [NSMutableArray array];
        for (NSString *word in [item componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceCharacterSet])
            if (word.length) [words addObject:word];
        if (words.count != 1 && !(side && words.count == 3 && [[words[1] uppercaseString] isEqual:@"AS"])) return nil;
        NSString *field = vwIdentifier(words.firstObject, db.mysql), *name = vwIdentifier(words.lastObject, db.mysql);
        if (!field || !name || names.count >= 64) return nil;
        for (NSString *other in names) if ([name caseInsensitiveCompare:other] == NSOrderedSame) return nil;
        [names addObject:name];
        [columns addObject:side ? [NSString stringWithFormat:@"%@.%@ AS %@", side, field, name] : field];
    }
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

static NSString *combine(VWConnection *db, NSString *from, NSString *op, NSArray *args,
                         NSMutableArray *names, NSMutableArray *values) {
    if (args.count != 6) return nil;
    NSString *other = filtered(db, args[0], args[1], values);
    if (!other) return nil;
    if ([op isEqual:@"union"] || [op isEqual:@"unionAll"]) {
        if (![args[2] isEqual:@""] || ![args[3] isEqual:@""] || ![args[5] isEqual:@""]) return nil;
        NSString *fields = projection(db, args[4], nil, names);
        if (!fields) return nil;
        return [NSString stringWithFormat:@"SELECT %@ FROM %@ UNION %@SELECT %@ FROM %@",
                fields, from, [op isEqual:@"unionAll"] ? @"ALL " : @"", fields, other];
    }
    NSString *a = vwIdentifier(args[2], db.mysql), *b = vwIdentifier(args[3], db.mysql);
    NSString *left = projection(db, args[4], @"a", names), *right = projection(db, args[5], @"b", names);
    if (!a || !b || !left || !right) return nil;
    return [NSString stringWithFormat:
            @"SELECT %@, %@ FROM (SELECT * FROM %@) a %@ JOIN (SELECT * FROM %@) b ON a.%@ = b.%@",
            left, right, from, [op isEqual:@"leftJoin"] ? @"LEFT" : @"INNER", other, a, b];
}

NSArray *vwSetQuery(VWConnection *db, NSString *model, NSArray *pairs, NSString *op, NSArray *args,
                    NSString *order, uint64_t page, uint64_t size, NSString **error) {
    if (!page && !size) { page = 1; size = 100; }
    if (!page || !size || size > 1000 || page - 1 > INT64_MAX / size)
        return vwDatabaseError(error, @"Expected a positive page and a page size from 1 to 1000");
    if (![args isKindOfClass:NSArray.class]) return vwDatabaseError(error, @"Invalid query arguments");
    NSMutableArray *values = [NSMutableArray array], *names = [NSMutableArray array];
    NSString *from = filtered(db, model, pairs, values);
    if (!from) return vwDatabaseError(error, @"Invalid filter");
    BOOL group = [op isEqual:@"grouped"];
    NSString *statement = group ? grouped(db, from, args, names, values) : combine(db, from, op, args, names, values);
    if (!statement || values.count > 128)
        return vwDatabaseError(error, @"Invalid projection, grouping or input query");
    BOOL join = [op isEqual:@"join"] || [op isEqual:@"leftJoin"];
    NSMutableArray *sort = [NSMutableArray array];
    if (order.length) {
        NSString *column = vwIdentifier([order substringFromIndex:1], db.mysql);
        if (!column || (![names containsObject:column] && !(group && [column isEqual:vwIdentifier(@"aggregate", db.mysql)])))
            return vwDatabaseError(error, @"Order by a selected output field");
        [sort addObject:[column stringByAppendingString:[order hasPrefix:@"-"] ? @" DESC" : @" ASC"]];
        [names removeObject:column];
    }
    if (join) [sort addObjectsFromArray:@[@"a.id", @"b.id"]];
    else [sort addObjectsFromArray:names];
    NSString *sql = [NSString stringWithFormat:@"%@ ORDER BY %@ LIMIT %llu OFFSET %llu", statement,
                     [sort componentsJoinedByString:@", "], (unsigned long long)size,
                     (unsigned long long)((page - 1) * size)];
    return [db query:sql values:values read:YES error:error];
}
