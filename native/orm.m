#import "orm_relations.h"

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

id vwRunModel(VWConnection *connection, NSString *model, NSString *op, NSString *filters,
              NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error) {
    BOOL postgres = connection.postgres, mysql = connection.mysql;
    if (connection.searchModel && connection.depth == 1 && [@[@"commit", @"rollback"] containsObject:op])
        return vwDatabaseError(error, @"Leave the outer transaction to ormsearch");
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
    if ([@[@"grouped", @"distinct", @"join", @"leftJoin", @"joinOn", @"leftJoinOn", @"rightJoinOn", @"fullJoinOn",
           @"crossJoin", @"union", @"unionAll", @"intersect", @"except"] containsObject:op])
        return vwSetQuery(connection, model, pairs, op, vwParse(fields), order, page, size, error);

    BOOL upsert = [op isEqual:@"upsert"];
    BOOL insert = upsert || [op isEqual:@"insert"] || [op isEqual:@"insertMany"] || [op isEqual:@"insertRelated"];
    BOOL joined = [@[@"updateFrom", @"updateFromLatest", @"updateFromSum"] containsObject:op];
    BOOL update = joined || [op isEqual:@"update"], remove = [op isEqual:@"delete"], increment = [op isEqual:@"increment"];
    BOOL scalar = [op isEqual:@"value"], pluck = [op isEqual:@"pluck"];
    BOOL first = scalar || [op isEqual:@"first"], exists = [op isEqual:@"exists"];
    BOOL simple = [op isEqual:@"simplePaginate"], paginate = simple || [op isEqual:@"paginate"];
    BOOL aggregate = [@[@"count", @"sum", @"avg", @"min", @"max"] containsObject:op];
    BOOL select = [op isEqual:@"select"], lock = [op isEqual:@"forUpdate"];
    BOOL cursor = [op isEqual:@"cursor"];
    BOOL read = cursor || first || aggregate || exists || select || lock || paginate || pluck || [op isEqual:@"all"];
    if (lock && !connection.depth) return vwDatabaseError(error, @"Row locks require a transaction");
    if (!read && !insert && !update && !remove && !increment) return vwDatabaseError(error, @"Unknown model operation");
    if ((update || remove || increment) && !pairs.count) return vwDatabaseError(error, @"A write requires a filter");
    if (!read && (order.length || page || size || (insert && pairs.count)))
        return vwDatabaseError(error, @"Invalid filters, order or page on a write");
    BOOL observed = !read && [connection.observed containsObject:model];
    BOOL tracked = !read && [connection.searchModel isEqual:model];
    NSString *searchKey = nil;
    if (tracked && !insert) {
        for (id pair in pairs) {
            if ([pair isKindOfClass:NSArray.class] && [pair count] == 3 && [pair[0] isEqual:@"id"] &&
                [pair[1] isEqual:@"="] && [pair[2] isKindOfClass:NSString.class]) searchKey = pair[2];
        }
    }
    if (tracked && (searchKey || [op isEqual:@"insert"] || [op isEqual:@"insertRelated"]) &&
        connection.searchKeys.count >= 100)
        return vwDatabaseError(error, @"Too many searchable writes in one transaction");
    if (observed && connection.events.count + connection.reservedEvents >= 1024)
        return vwDatabaseError(error, @"Drain pending model events before writing");
    if (joined) {
        id result = vwUpdateFrom(connection, model, pairs, vwParse(fields), op, error);
        if (searchKey && [result longLongValue] == 1) [connection.searchKeys addObject:searchKey];
        return observed ? vwMutation(connection, op, model, nil, pairs, result) : result;
    }

    NSMutableString *sql = [NSMutableString string];
    NSMutableArray *values = [NSMutableArray array];
    if (insert) {
        id data = vwParse(fields);
        if (!data) return vwDatabaseError(error, @"Expected valid JSON");
        BOOL watchedBulk = tracked && [vwSearchProfile(connection, model)[@"bulk"] boolValue];
        if (upsert) {
            id result = vwUpsert(connection, table, data, watchedBulk, error);
            return observed ? vwMutation(connection, op, model, nil, pairs, result) : result;
        }
        if ([op isEqual:@"insertRelated"]) {
            NSArray *args = data;
            if (![args isKindOfClass:NSArray.class] || args.count != 3 || !vwIdentifier(args[0], mysql) ||
                ![args[2] isKindOfClass:NSString.class] || args[1] == NSNull.null)
                return vwDatabaseError(error, @"Invalid relationship insert");
            id input = vwParse(args[2]);
            NSArray *rows = [input isKindOfClass:NSDictionary.class] ? @[input] : input;
            if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 128)
                return vwDatabaseError(error, @"Expected one or more related rows");
            NSMutableArray *linked = [NSMutableArray array];
            for (NSDictionary *row in rows) {
                if (![row isKindOfClass:NSDictionary.class]) return vwDatabaseError(error, @"Expected a related row");
                for (NSString *key in row)
                    if ([key caseInsensitiveCompare:args[0]] == NSOrderedSame)
                        return vwDatabaseError(error, @"Related rows cannot supply their foreign key");
                NSMutableDictionary *child = [row mutableCopy];
                child[args[0]] = args[1];
                [linked addObject:child];
            }
            data = linked;
        }
        NSArray *rows = [op isEqual:@"insert"] ? @[data] : data;
        BOOL single = tracked && ![op isEqual:@"insertMany"] && [rows count] == 1;
        id result = watchedBulk && ![op isEqual:@"insert"]
            ? vwSearchInsertMany(connection, table, rows, error)
            : single ? vwSearchInsert(connection, table, rows.firstObject, error)
                     : vwInsertRows(connection, table, rows, error);
        if (observed && [op isEqual:@"insertRelated"] && [data count] == 1) data = [data firstObject];
        return observed ? vwMutation(connection, op, model, data, pairs, result) : result;
    } else if (increment) {
        NSArray *args = vwParse(fields);
        if (![args isKindOfClass:NSArray.class] || args.count != 2 || ![args[1] isKindOfClass:NSNumber.class])
            return vwDatabaseError(error, @"Expected increment column and amount");
        NSString *column = vwIdentifier(args[0], mysql);
        if (!column) return vwDatabaseError(error, @"Invalid increment column");
        if (tracked && !vwWritableColumn(connection, column))
            return vwDatabaseError(error, @"Cannot change a searchable ID");
        [sql appendFormat:@"UPDATE %@ SET %@ = %@ + %@", table, column, column, vwBind(values, args[1], postgres)];
    } else if (update) {
        NSDictionary *data = vwParse(fields);
        if (![data isKindOfClass:NSDictionary.class] || !data.count || data.count > 64)
            return vwDatabaseError(error, @"Expected 1 to 64 fields");
        NSMutableArray *marks = [NSMutableArray array];
        for (NSString *key in [data.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
            NSString *column = vwIdentifier(key, mysql);
            if (tracked && !vwWritableColumn(connection, column))
                return vwDatabaseError(error, @"Cannot change a searchable ID");
            NSString *mark = vwBind(values, data[key], postgres);
            if (!column || !mark) return vwDatabaseError(error, @"Invalid column or non-scalar value");
            [marks addObject:[NSString stringWithFormat:@"%@ = %@", column, mark]];
        }
        [sql appendFormat:@"UPDATE %@ SET %@", table, [marks componentsJoinedByString:@", "]];
    } else if (remove) {
        [sql appendFormat:@"DELETE FROM %@", table];
    } else {
        NSString *projection = exists ? @"1" : @"*";
        if (scalar || pluck) {
            projection = vwIdentifier(fields, mysql);
            if (!projection) return vwDatabaseError(error, @"Expected a single column");
            projection = [projection stringByAppendingString:@" AS __vw_value"];
        }
        if (aggregate) {
            NSString *column = [op isEqual:@"count"] ? @"*" : vwIdentifier(fields, mysql);
            if (!column) return vwDatabaseError(error, @"Invalid aggregate column");
            projection = [NSString stringWithFormat:@"%@(%@) AS total", op.uppercaseString, column];
        }
        // A locking read may request the same bounded projection as select.
        // Ordinary forUpdate callers keep the full model row.
        if (select || (lock && fields.length)) {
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

    BOOL bulk = NO;
    NSMutableArray *clauses = vwPredicates(connection, model, pairs, values, &bulk);
    if (!clauses) return vwDatabaseError(error, @"Invalid filter column, comparison or value");
    if (cursor) return vwCursor(connection, model, order, clauses, values, fields, size, error);
    NSString *where = clauses.count ? [@" WHERE " stringByAppendingString:[clauses componentsJoinedByString:@" AND "]] : @"";
    [sql appendString:where];
    if (exists) [sql appendString:@" LIMIT 1"];
    else if (read && !aggregate) {
        if (!paginate && !page && !size) { page = 1; size = 100; }
        if (!page || !size || size > 1000 || page-1 > INT64_MAX/size)
            return vwDatabaseError(error, @"Expected a positive page and a page size from 1 to 1000");
        NSString *column = vwIdentifier(order.length ? [order substringFromIndex:1] : @"id", mysql);
        if (!column) return vwDatabaseError(error, @"Invalid sort column");
        [sql appendFormat:@" ORDER BY %@ %@", column, [order hasPrefix:@"-"] ? @"DESC" : @"ASC"];
        if (![column isEqual:vwIdentifier(@"id", mysql)]) [sql appendString:@", id ASC"];
        [sql appendFormat:@" LIMIT %llu OFFSET %llu", (unsigned long long)(first ? 1 : size + (simple ? 1 : 0)),
                          (unsigned long long)((page - 1) * size)];
        if (lock && (postgres || mysql)) [sql appendString:@" FOR UPDATE"];
    }
    // Per-row lookups have a bound filter. A bulk IN or a paginated scan
    // already retrieves a set, and should not produce a lazy-load warning.
    BOOL lookup = read && !lock && !bulk && values.count && page <= 1;
    id result = [connection query:sql values:values read:read lookup:lookup ? model : nil error:error];
    if (!result) return nil;
    if (paginate) {
        NSArray *rows = result;
        NSUInteger count = MIN(rows.count, size);
        uint64_t offset = (page - 1) * size;
        NSMutableDictionary *out = [@{@"data":rows.count == count ? rows : [rows subarrayWithRange:NSMakeRange(0, count)],
            @"current_page":@(page), @"per_page":@(size), @"from":count ? @(offset + 1) : NSNull.null,
            @"to":count ? @(offset + count) : NSNull.null, @"prev_page":page > 1 ? @(page - 1) : NSNull.null} mutableCopy];
        BOOL more = rows.count > size;
        if (!simple) {
            NSString *tally = [NSString stringWithFormat:@"SELECT COUNT(*) AS total FROM %@%@", table, where];
            NSArray *totals = [connection query:tally values:values read:YES error:error];
            if (!totals) return nil;
            uint64_t total = [totals.firstObject[@"total"] unsignedLongLongValue];
            uint64_t last = total ? (total - 1) / size + 1 : 1;
            out[@"total"] = @(total);
            out[@"last_page"] = @(last);
            more = page < last;
        }
        out[@"has_more_pages"] = [NSNumber numberWithBool:more];
        out[@"next_page"] = more ? @(page + 1) : NSNull.null;
        return out;
    }
    if (scalar) return [result firstObject][@"__vw_value"] ?: NSNull.null;
    if (pluck) return [result valueForKey:@"__vw_value"];
    if (first) return [result firstObject] ?: NSNull.null;
    if (exists) return [NSNumber numberWithBool:[result count] != 0];
    if (aggregate) return [result firstObject][@"total"];
    if (searchKey && [result longLongValue] == 1) [connection.searchKeys addObject:searchKey];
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
        VWConnection *db = vwConnect(@(database), &error);
        id value = db ? vwRegisteredModel(db, @(model), @(op), @(filters), @(order), page, size, @(fields), &error) : nil;
        return vwDatabaseResult(value, error);
    }
}
