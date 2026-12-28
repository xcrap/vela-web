#import "orm.h"

NSString *vwIdentifier(id name, BOOL mysql) {
    if (![name isKindOfClass:NSString.class] || ![name length] || [name length] > 63) return nil;
    for (NSUInteger i = 0; i < [name length]; i++) {
        unichar c = [name characterAtIndex:i];
        if (c != '_' && !(c >= 'A' && c <= 'Z') && !(c >= 'a' && c <= 'z') &&
            !(i && c >= '0' && c <= '9')) return nil;
    }
    return [NSString stringWithFormat:mysql ? @"`%@`" : @"\"%@\"", name];
}

id vwParse(NSString *text) {
    return [NSJSONSerialization JSONObjectWithData:[text dataUsingEncoding:NSUTF8StringEncoding]
                                           options:0 error:NULL];
}

NSString *vwBind(NSMutableArray *values, id value, BOOL postgres) {
    if ([value isKindOfClass:NSNumber.class]) value = [value stringValue];
    if (value != NSNull.null) {
        if (![value isKindOfClass:NSString.class] ||
            strlen([value UTF8String]) != [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding]) return nil;
    }
    [values addObject:value];
    return postgres ? [NSString stringWithFormat:@"$%lu", (unsigned long)values.count] : @"?";
}

// All rows share one column list and one atomic INSERT statement.
id vwInsertRows(VWConnection *connection, NSString *table, NSArray *rows, NSString **error) {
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
    return [connection query:sql values:values read:NO error:error];
}

static NSString *fullText(NSString *model, NSString *field, NSString *words,
                          VWConnection *db, NSMutableArray *values) {
    if (![words isKindOfClass:NSString.class] || words.length > 512) return nil;
    NSString *column = vwIdentifier(field, db.mysql);
    if (!column) return nil;
    words = [words stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if (!words.length) return @"1 = 0";
    if (db.postgres || db.mysql) {
        NSString *mark = vwBind(values, words, db.postgres);
        if (!mark) return nil;
        if (db.postgres) return [NSString stringWithFormat:
            @"to_tsvector('simple', coalesce(%@, '')) @@ plainto_tsquery('simple', %@)", column, mark];
        return [NSString stringWithFormat:@"MATCH(%@) AGAINST (%@ IN NATURAL LANGUAGE MODE)", column, mark];
    }
    // Bind quoted terms to FTS5 so request punctuation cannot become operators.
    NSString *index = vwIdentifier([NSString stringWithFormat:@"%@_%@_search", model, field], NO);
    if (!index) return nil;
    NSMutableArray *terms = [NSMutableArray array];
    for (NSString *term in [words componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]) {
        if (!term.length) continue;
        NSString *escaped = [term stringByReplacingOccurrencesOfString:@"\"" withString:@"\"\""];
        [terms addObject:[NSString stringWithFormat:@"\"%@\"", escaped]];
    }
    NSString *mark = vwBind(values, [terms componentsJoinedByString:@" AND "], NO);
    return mark ? [NSString stringWithFormat:@"id IN (SELECT rowid FROM %@ WHERE %@ MATCH %@)", index, index, mark] : nil;
}

static NSString *predicate(NSString *model, NSArray *pair, VWConnection *connection, NSMutableArray *values) {
    if (![pair isKindOfClass:NSArray.class] || pair.count != 3) return nil;
    NSString *column = vwIdentifier(pair[0], connection.mysql);
    if (!column) return nil;
    if (pair[2] == NSNull.null) {
        if (pair[1] == NSNull.null) return [column stringByAppendingString:@" IS NULL"];
        if ([pair[1] isEqual:@"IS NOT NULL"]) return [column stringByAppendingString:@" IS NOT NULL"];
        return nil;
    }
    if ([pair[1] isEqual:@"fullText"]) return fullText(model, pair[0], pair[2], connection, values);
    if ([pair[1] isEqual:@"IN"] && [pair[2] isKindOfClass:NSString.class]) {
        NSArray *items = vwParse(pair[2]);
        if (![items isKindOfClass:NSArray.class] || items.count > 128) return nil;
        if (!items.count) return @"1 = 0";
        NSMutableArray *marks = [NSMutableArray array];
        for (id item in items) {
            NSString *mark = vwBind(values, item, connection.postgres);
            if (!mark || item == NSNull.null) return nil;
            [marks addObject:mark];
        }
        return [NSString stringWithFormat:@"%@ IN (%@)", column, [marks componentsJoinedByString:@", "]];
    }
    if ([pair[1] isEqual:@"contains"] && [pair[2] isKindOfClass:NSString.class]) {
        NSString *needle = [pair[2] stringByReplacingOccurrencesOfString:@"!" withString:@"!!"];
        needle = [needle stringByReplacingOccurrencesOfString:@"%" withString:@"!%"];
        needle = [needle stringByReplacingOccurrencesOfString:@"_" withString:@"!_"];
        NSString *pattern = [NSString stringWithFormat:@"%%%@%%", needle];
        NSString *mark = vwBind(values, pattern, connection.postgres);
        return mark ? [NSString stringWithFormat:@"LOWER(%@) LIKE LOWER(%@) ESCAPE '!'", column, mark] : nil;
    }
    if (![@[@"=", @"<>", @"<", @">", @"<=", @">=", @"LIKE"] containsObject:pair[1]]) return nil;
    NSString *mark = vwBind(values, pair[2], connection.postgres);
    return mark ? [NSString stringWithFormat:@"%@ %@ %@", column, pair[1], mark] : nil;
}

static id execute(NSString *database, NSString *model, NSString *op, NSString *filters,
                  NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error) {
    VWConnection *connection = vwConnect(database, error);
    if (!connection) return nil;
    BOOL postgres = connection.postgres, mysql = connection.mysql;
    if ([@[@"begin", @"commit", @"rollback"] containsObject:op])
        return [connection transaction:op error:error] ? @0 : nil;
    if ([@[@"observe", @"mute", @"events", @"nextEvent", @"statements"] containsObject:op])
        return vwWatch(connection, op, model, error);
    if ([op isEqual:@"schema"]) {
        NSString *sql = [fields stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if ([sql hasSuffix:@";"]) sql = [sql substringToIndex:sql.length-1];
        if (![sql.uppercaseString hasPrefix:@"CREATE TABLE "] || [sql containsString:@";"])
            return vwDatabaseError(error, @"Expected a single trusted CREATE TABLE statement");
        if (mysql && connection.depth) return vwDatabaseError(error, @"MySQL DDL commits implicitly");
        return [connection query:sql values:@[] read:NO error:error];
    }

    NSString *table = vwIdentifier(model, mysql);
    NSArray *pairs = vwParse(filters);
    if (!table || ![pairs isKindOfClass:NSArray.class] || pairs.count > 64)
        return vwDatabaseError(error, @"Invalid model name or filters");

    BOOL insert = [op isEqual:@"insert"] || [op isEqual:@"insertMany"];
    BOOL update = [op isEqual:@"update"], remove = [op isEqual:@"delete"], increment = [op isEqual:@"increment"];
    BOOL first = [op isEqual:@"first"], exists = [op isEqual:@"exists"];
    BOOL aggregate = [@[@"count", @"sum", @"avg", @"min", @"max"] containsObject:op];
    BOOL select = [op isEqual:@"select"], lock = [op isEqual:@"forUpdate"];
    BOOL cursor = [op isEqual:@"cursor"];
    BOOL read = cursor || first || aggregate || exists || select || lock || [op isEqual:@"all"];
    if (lock && !connection.depth) return vwDatabaseError(error, @"Row locks require a transaction");
    if (!read && !insert && !update && !remove && !increment) return vwDatabaseError(error, @"Unknown model operation");
    if ((update || remove || increment) && !pairs.count) return vwDatabaseError(error, @"A write requires a filter");
    if (!read && (order.length || page || size || (insert && pairs.count)))
        return vwDatabaseError(error, @"Invalid filters, order or page on a write");
    BOOL observed = !read && [connection.observed containsObject:model];
    if (observed && connection.events.count >= 1024)
        return vwDatabaseError(error, @"Drain pending model events before writing");

    NSMutableString *sql = [NSMutableString string];
    NSMutableArray *values = [NSMutableArray array];
    if (insert) {
        id data = vwParse(fields);
        if (!data) return vwDatabaseError(error, @"Expected valid JSON");
        id result = vwInsertRows(connection, table, [op isEqual:@"insert"] ? @[data] : data, error);
        return observed ? vwMutation(connection, op, model, data, pairs, result) : result;
    } else if (increment) {
        NSArray *args = vwParse(fields);
        if (![args isKindOfClass:NSArray.class] || args.count != 2 || ![args[1] isKindOfClass:NSNumber.class])
            return vwDatabaseError(error, @"Expected increment column and amount");
        NSString *column = vwIdentifier(args[0], mysql);
        if (!column) return vwDatabaseError(error, @"Invalid increment column");
        [sql appendFormat:@"UPDATE %@ SET %@ = %@ + %@", table, column, column, vwBind(values, args[1], postgres)];
    } else if (update) {
        NSDictionary *data = vwParse(fields);
        if (![data isKindOfClass:NSDictionary.class] || !data.count || data.count > 64)
            return vwDatabaseError(error, @"Expected 1 to 64 fields");
        NSMutableArray *marks = [NSMutableArray array];
        for (NSString *key in [data.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
            NSString *column = vwIdentifier(key, mysql);
            NSString *mark = vwBind(values, data[key], postgres);
            if (!column || !mark) return vwDatabaseError(error, @"Invalid column or non-scalar value");
            [marks addObject:[NSString stringWithFormat:@"%@ = %@", column, mark]];
        }
        [sql appendFormat:@"UPDATE %@ SET %@", table, [marks componentsJoinedByString:@", "]];
    } else if (remove) {
        [sql appendFormat:@"DELETE FROM %@", table];
    } else {
        NSString *projection = exists ? @"1" : @"*";
        if (aggregate) {
            NSString *column = [op isEqual:@"count"] ? @"*" : vwIdentifier(fields, mysql);
            if (!column) return vwDatabaseError(error, @"Invalid aggregate column");
            projection = [NSString stringWithFormat:@"%@(%@) AS total", op.uppercaseString, column];
        }
        if (select) {
            NSMutableArray *names = [NSMutableArray array];
            for (NSString *key in [fields componentsSeparatedByString:@","]) {
                NSString *name = vwIdentifier([key stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet], mysql);
                if (!name || [names containsObject:name] || names.count >= 64)
                    return vwDatabaseError(error, @"Expected 1 to 64 distinct columns");
                [names addObject:name];
            }
            projection = [names componentsJoinedByString:@", "];
        }
        [sql appendFormat:@"SELECT %@ FROM %@", projection, table];
    }

    NSMutableArray *clauses = [NSMutableArray array];
    for (NSArray *pair in pairs) {
        NSString *condition = predicate(model, pair, connection, values);
        if (!condition) return vwDatabaseError(error, @"Invalid filter column, comparison or value");
        [clauses addObject:condition];
    }
    if (cursor) return vwCursor(connection, model, order, clauses, values, fields, size, error);
    if (clauses.count) [sql appendFormat:@" WHERE %@", [clauses componentsJoinedByString:@" AND "]];
    if (exists) [sql appendString:@" LIMIT 1"];
    else if (read && !aggregate) {
        if (!page && !size) { page = 1; size = 100; }
        if (!page || !size || size > 1000 || page-1 > INT64_MAX/size)
            return vwDatabaseError(error, @"Expected a positive page and a page size from 1 to 1000");
        NSString *column = vwIdentifier(order.length ? [order substringFromIndex:1] : @"id", mysql);
        if (!column) return vwDatabaseError(error, @"Invalid sort column");
        [sql appendFormat:@" ORDER BY %@ %@", column, [order hasPrefix:@"-"] ? @"DESC" : @"ASC"];
        if (![column isEqual:vwIdentifier(@"id", mysql)]) [sql appendString:@", id ASC"];
        [sql appendFormat:@" LIMIT %llu OFFSET %llu", first ? 1ULL : size, (page-1)*size];
        if (lock && (postgres || mysql)) [sql appendString:@" FOR UPDATE"];
    }
    // Per-row lookups have a bound filter. A bulk IN or a paginated scan
    // already retrieves a set, and should not produce a lazy-load warning.
    BOOL lookup = read && !lock && values.count && page <= 1;
    for (NSArray *pair in pairs) {
        if ([pair[1] isEqual:@"IN"]) lookup = NO;
    }
    id result = [connection query:sql values:values read:read lookup:lookup ? model : nil error:error];
    if (!result) return nil;
    if (first) return [result firstObject] ?: NSNull.null;
    if (exists) return [result count] ? @YES : @NO;
    if (aggregate) return [result firstObject][@"total"];
    if (observed) return vwMutation(connection, op, model, nil, pairs, result);
    return result;
}

const char *vx_ext_ormConnection(const char *fallback) {
    const char *url = getenv("VELA_DATABASE_URL");
    if (!url || !*url) {
        vx_retain(fallback);
        return fallback;
    }
    vx_result result = vx_ok(url, strlen(url));
    vx_release(result.error);
    return result.value;
}

vx_result vx_ext_ormRun(const char *database, const char *model, const char *op, const char *filters,
                         const char *order, uint64_t page, uint64_t size, const char *fields) {
    @autoreleasepool {
        NSString *error;
        id value = execute(@(database), @(model), @(op), @(filters), @(order), page, size, @(fields), &error);
        return vwDatabaseResult(value, error);
    }
}
