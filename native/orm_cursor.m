#import "orm.h"

// Cursors carry public order values. Always rebuild the caller's filters before
// applying an untrusted cursor, including any tenant or authorization scope.
static NSString *encode(NSArray *scope, NSDictionary *row, NSString *key, BOOL back) {
    NSArray *anchor = @[scope, back ? @"previous" : @"next", row[key], row[@"id"]];
    NSData *bytes = [NSJSONSerialization dataWithJSONObject:anchor options:0 error:NULL];
    NSString *base64 = [bytes base64EncodedStringWithOptions:0];
    if (base64.length > 4096) return nil;
    base64 = [base64 stringByReplacingOccurrencesOfString:@"+" withString:@"-"];
    base64 = [base64 stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
    return [base64 stringByReplacingOccurrencesOfString:@"=" withString:@""];
}

static BOOL scalar(id value) {
    return [value isKindOfClass:NSString.class] || [value isKindOfClass:NSNumber.class];
}

static NSArray *decode(NSArray *scope, NSString *token) {
    if (token.length > 4096 || token.length % 4 == 1) return nil;
    NSString *base64 = [token stringByReplacingOccurrencesOfString:@"-" withString:@"+"];
    base64 = [base64 stringByReplacingOccurrencesOfString:@"_" withString:@"/"];
    while (base64.length % 4) base64 = [base64 stringByAppendingString:@"="];
    NSData *bytes = [[NSData alloc] initWithBase64EncodedString:base64 options:0];
    if (!bytes) return nil;
    NSArray *row = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
    if (![row isKindOfClass:NSArray.class] || row.count != 4 || ![scope isEqual:row[0]] ||
        ![@[@"next", @"previous"] containsObject:row[1]] || !scalar(row[2]) || !scalar(row[3])) return nil;
    return row;
}

id vwCursor(VWConnection *connection, NSString *model, NSString *order, NSMutableArray *clauses,
            NSMutableArray *values, NSString *token, uint64_t size, NSString **error) {
    if (size < 1 || size > 1000) return vwDatabaseError(error, @"Expected a cursor size from 1 to 1000");
    NSString *field = order.length ? [order substringFromIndex:1] : @"id";
    NSString *column = vwIdentifier(field, connection.mysql);
    NSString *table = vwIdentifier(model, connection.mysql);
    if (!column || !table) return vwDatabaseError(error, @"Invalid cursor column");
    NSArray *scope = @[model, order];
    NSArray *anchor = token.length ? decode(scope, token) : nil;
    if (token.length && !anchor) return vwDatabaseError(error, @"Invalid cursor or changed ordering");
    BOOL back = [anchor[1] isEqual:@"previous"];
    BOOL desc = [order hasPrefix:@"-"] != back;
    BOOL tie = ![field isEqual:@"id"];
    if (anchor) {
        NSString *first = vwBind(values, anchor[2], connection.postgres);
        if (!first) return vwDatabaseError(error, @"Invalid cursor value");
        NSString *boundary = [NSString stringWithFormat:@"%@ %@ %@", column, desc ? @"<" : @">", first];
        if (tie) {
            NSString *equal = vwBind(values, anchor[2], connection.postgres);
            NSString *mark = vwBind(values, anchor[3], connection.postgres);
            if (!mark) return vwDatabaseError(error, @"Invalid cursor ID");
            boundary = [NSString stringWithFormat:@"(%@ OR (%@ = %@ AND id %@ %@))",
                        boundary, column, equal, back ? @"<" : @">", mark];
        }
        [clauses addObject:boundary];
    }
    NSMutableString *sql = [NSMutableString stringWithFormat:@"SELECT * FROM %@", table];
    if (clauses.count) [sql appendFormat:@" WHERE %@", [clauses componentsJoinedByString:@" AND "]];
    [sql appendFormat:@" ORDER BY %@ %@", column, desc ? @"DESC" : @"ASC"];
    if (tie) [sql appendString:back ? @", id DESC" : @", id ASC"];
    [sql appendFormat:@" LIMIT %llu", (unsigned long long)(size + 1)];
    NSArray *rows = [connection query:sql values:values read:YES error:error];
    if (!rows) return nil;
    for (NSDictionary *row in rows) {
        if (!scalar(row[field]) || !scalar(row[@"id"]))
            return vwDatabaseError(error, @"Cursor ordering needs non-null values and an id");
    }
    BOOL more = rows.count > size;
    if (more) rows = [rows subarrayWithRange:NSMakeRange(0, size)];
    if (back) rows = rows.reverseObjectEnumerator.allObjects;
    id previous = NSNull.null, next = NSNull.null;
    if (rows.count && (back ? more : anchor != nil)) previous = encode(scope, rows.firstObject, field, YES);
    if (rows.count && (back ? anchor != nil : more)) next = encode(scope, rows.lastObject, field, NO);
    if (!previous || !next) return vwDatabaseError(error, @"Cursor order value exceeds the token limit");
    return @{@"data":rows, @"per_page":@(size), @"previous_cursor":previous, @"next_cursor":next};
}
