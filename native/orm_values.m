#import "orm_relations.h"

static BOOL compare(id value) {
    return [@[@"=", @"<>", @"<", @"<=", @">", @">="] containsObject:value];
}

static BOOL integer(id value, NSInteger low, NSInteger high) {
    if (![value isKindOfClass:NSNumber.class]) return NO;
    NSInteger number = [value integerValue];
    return number >= low && number <= high && [@(number) isEqual:value];
}

static BOOL digits(NSString *text) {
    if (!text.length) return NO;
    for (NSUInteger i = 0; i < text.length; i++) {
        unichar c = [text characterAtIndex:i];
        if (c < '0' || c > '9') return NO;
    }
    return YES;
}

// A path is bound once per SQL occurrence. PostgreSQL takes a text array,
// while SQLite and both MySQL drivers take a path rooted at $.
static NSString *jsonPath(NSString *path, BOOL postgres) {
    if (![path isKindOfClass:NSString.class] || path.length > 512) return nil;
    NSMutableArray *keys = [NSMutableArray array];
    if (path.length) for (NSString *piece in [path componentsSeparatedByString:@"."]) {
        NSArray *chunks = [piece componentsSeparatedByString:@"["];
        if (vwIdentifier(chunks.firstObject, NO)) [keys addObject:chunks.firstObject];
        else if (keys.count || [chunks.firstObject length] || chunks.count == 1) return nil;
        for (NSUInteger i = 1; i < chunks.count; i++) {
            NSString *chunk = chunks[i];
            if (![chunk hasSuffix:@"]"] || chunk.length > 10) return nil;
            NSString *offset = [chunk substringToIndex:chunk.length - 1];
            if (!digits(offset) || (offset.length > 1 && [offset hasPrefix:@"0"])) return nil;
            [keys addObject:offset];
        }
    }
    if (keys.count > 16) return nil;
    if (postgres) return [NSString stringWithFormat:@"{%@}", [keys componentsJoinedByString:@","]];
    return [NSString stringWithFormat:@"$%@%@", [path hasPrefix:@"["] || !path.length ? @"" : @".", path];
}

static BOOL scalar(NSString *text) {
    if (![text isKindOfClass:NSString.class] || !text.length || text.length > 65536) return NO;
    NSArray *items = vwParse([NSString stringWithFormat:@"[%@]", text]);
    return [items isKindOfClass:NSArray.class] && items.count == 1 &&
           (items[0] == NSNull.null || [items[0] isKindOfClass:NSString.class] || [items[0] isKindOfClass:NSNumber.class]);
}

NSString *vwJSONCondition(VWConnection *db, NSString *column, NSString *op, NSArray *args, NSMutableArray *values) {
    BOOL length = [op isEqual:@"jsonLength"], contains = [op isEqual:@"jsonContains"], has = [op isEqual:@"jsonHas"];
    if (![args isKindOfClass:NSArray.class] || args.count != (length ? 3 : 2)) return nil;
    NSString *path = jsonPath(args[0], db.postgres);
    if (!path || (length && (!compare(args[1]) || !integer(args[2], 0, INT_MAX)))) return nil;
    if (has && ![args[1] isEqual:@""]) return nil;
    if (!has && !length && !scalar(args[1])) return nil;
    if (db.postgres) {
        NSString *mark = vwBind(values, path, YES);
        NSString *item = [NSString stringWithFormat:@"(CAST(%@ AS jsonb) #> CAST(%@ AS text[]))", column, mark];
        if (has) return [item stringByAppendingString:@" IS NOT NULL"];
        if (length) return [NSString stringWithFormat:
            @"CASE WHEN jsonb_typeof(%@) = 'array' THEN jsonb_array_length(%@) END %@ CAST(%@ AS BIGINT)",
            item, item, args[1], vwBind(values, args[2], YES)];
        NSString *value = vwBind(values, args[1], YES);
        if (!value) return nil;
        if (contains) return [NSString stringWithFormat:@"%@ @> jsonb_build_array(CAST(%@ AS jsonb))", item, value];
        return [NSString stringWithFormat:@"%@ = CAST(%@ AS jsonb)", item, value];
    }
    if (db.mysql) {
        // MySQL treats a scalar followed by [0] as a one-element array.
        // Only permit positions whose parent is an actual JSON array.
        NSMutableString *guard = [NSMutableString string];
        for (NSUInteger i = 0; i < path.length; i++) {
            if ([path characterAtIndex:i] != '[') continue;
            vwBind(values, [path substringToIndex:i], NO);
            [guard appendFormat:@"JSON_TYPE(JSON_EXTRACT(%@, ?)) = 'ARRAY' AND ", column];
        }
        vwBind(values, path, NO);
        if (has) return [NSString stringWithFormat:@"(%@JSON_CONTAINS_PATH(%@, 'one', ?))", guard, column];
        NSString *item = [NSString stringWithFormat:@"JSON_EXTRACT(%@, ?)", column];
        vwBind(values, path, NO);
        if (length) return [NSString stringWithFormat:
            @"(%@CASE WHEN JSON_TYPE(%@) = 'ARRAY' THEN JSON_LENGTH(%@) END %@ CAST(%@ AS SIGNED))",
            guard, item, item, args[1], vwBind(values, args[2], NO)];
        NSString *value = vwBind(values, args[1], NO);
        if (!value) return nil;
        return [NSString stringWithFormat:@"(%@JSON_TYPE(%@) %@ AND JSON_CONTAINS(%@, %@))", guard, item,
                contains ? @"= 'ARRAY'" : @"NOT IN ('ARRAY', 'OBJECT')", item, value];
    }
    vwBind(values, path, NO);
    if (has) return [NSString stringWithFormat:@"json_type(%@, ?) IS NOT NULL", column];
    if (length) {
        vwBind(values, path, NO);
        vwBind(values, args[2], NO);
        return [NSString stringWithFormat:
                @"CASE WHEN json_type(%@, ?) = 'array' THEN json_array_length(%@, ?) END %@ CAST(? AS INTEGER)",
                column, column, args[1]];
    }
    // SQLite returns JSON true as integer 1. Compare both type and value.
    if (contains) vwBind(values, path, NO);
    if (!vwBind(values, args[1], NO)) return nil;
    if (!contains) vwBind(values, path, NO);
    vwBind(values, args[1], NO);
    if (contains) return [NSString stringWithFormat:
        @"(json_type(%@, ?) = 'array' AND EXISTS (SELECT 1 FROM json_each(%@, ?) x "
         "WHERE x.type = json_type(?) AND x.value IS json_extract(?, '$')))", column, column];
    return [NSString stringWithFormat:@"(json_type(%@, ?) = json_type(?) AND json_extract(%@, ?) IS json_extract(?, '$'))",
            column, column];
}

static BOOL validValue(NSString *value, BOOL day) {
    if (![value isKindOfClass:NSString.class] || value.length != (day ? 10 : 8)) return NO;
    NSArray *parts = [value componentsSeparatedByString:day ? @"-" : @":"];
    if (parts.count != 3 || [parts[1] length] != 2 || [parts[2] length] != 2) return NO;
    for (NSString *item in parts) if (!digits(item)) return NO;
    NSInteger a = [parts[0] integerValue], b = [parts[1] integerValue], c = [parts[2] integerValue];
    if (!day) return a < 24 && b < 60 && c < 60;
    if (!a || !b || b > 12 || !c) return NO;
    NSInteger last[] = {0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (a % 4 == 0 && (a % 100 != 0 || a % 400 == 0)) last[2]++;
    return c <= last[b];
}

NSString *vwDateCondition(VWConnection *db, NSString *column, NSString *op, NSArray *args, NSMutableArray *values) {
    if (![args isKindOfClass:NSArray.class]) return nil;
    if ([op isEqual:@"datePart"]) {
        if (args.count != 3 || !compare(args[1])) return nil;
        NSUInteger i = [@[@"year", @"month", @"day", @"hour", @"minute", @"second"] indexOfObject:args[0]];
        NSInteger high[] = {9999, 12, 31, 23, 59, 59};
        if (i == NSNotFound || !integer(args[2], i < 3 ? 1 : 0, high[i])) return nil;
        NSString *part = [args[0] uppercaseString], *mark = vwBind(values, args[2], db.postgres);
        if (db.postgres) return [NSString stringWithFormat:
            @"FLOOR(EXTRACT(%@ FROM CAST(%@ AS TIMESTAMP))) %@ CAST(%@ AS INTEGER)", part, column, args[1], mark];
        if (db.mysql) return [NSString stringWithFormat:@"%@(%@) %@ CAST(%@ AS SIGNED)", part, column, args[1], mark];
        NSString *format = @[@"%Y", @"%m", @"%d", @"%H", @"%M", @"%S"][i];
        return [NSString stringWithFormat:@"CAST(strftime('%@', %@) AS INTEGER) %@ CAST(? AS INTEGER)", format, column, args[1]];
    }
    BOOL day = [op isEqual:@"date"];
    if (args.count != 2 || !compare(args[0]) || !validValue(args[1], day)) return nil;
    NSString *mark = vwBind(values, args[1], db.postgres);
    // Oracle MySQL may coerce a prepared CAST(? AS TIME) to midnight.
    // Compare the validated fixed-width clock text in both MySQL drivers.
    if (db.mysql && !day) return [NSString stringWithFormat:
        @"TIME_FORMAT(TIME(%@), '%%H:%%i:%%s') %@ ?", column, args[0]];
    if (db.postgres || db.mysql) return [NSString stringWithFormat:@"CAST(%@ AS %@) %@ CAST(%@ AS %@)",
                             column, op, args[0], mark, op];
    return [NSString stringWithFormat:@"%@(%@) %@ %@(%@)", op, column, args[0], op, mark];
}
