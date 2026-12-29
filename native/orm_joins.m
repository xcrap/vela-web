#import "orm_relations.h"

NSString *vwSameValue(VWConnection *db, NSString *a, NSString *b) {
    NSString *op = db.mysql ? @"<=>" : db.postgres ? @"IS NOT DISTINCT FROM" : @"IS";
    return [NSString stringWithFormat:@"%@ %@ %@", a, op, b];
}

// Each leaf references both inputs. Operators and identifiers are validated
// independently. An invalid arm invalidates the entire expression.
static NSString *condition(VWConnection *db, NSArray *node, NSString *left, NSString *right,
                           unsigned depth, unsigned *leaves) {
    if (depth > 16 || ![node isKindOfClass:NSArray.class] || node.count != 3) return nil;
    if ([node[1] isEqual:@"and"] || [node[1] isEqual:@"or"]) {
        NSString *a = condition(db, node[0], left, right, depth + 1, leaves);
        if (!a) return nil;
        NSString *b = condition(db, node[2], left, right, depth + 1, leaves);
        return b ? [NSString stringWithFormat:@"(%@ %@ %@)", a, [node[1] uppercaseString], b] : nil;
    }
    if (++*leaves > 32) return nil;
    NSString *a = vwIdentifier(node[0], db.mysql), *b = vwIdentifier(node[2], db.mysql);
    if (!a || !b) return nil;
    a = [left stringByAppendingFormat:@".%@", a];
    b = [right stringByAppendingFormat:@".%@", b];
    if ([node[1] isEqual:@"same"]) return vwSameValue(db, a, b);
    if (![@[@"=", @"<>", @"<", @"<=", @">", @">=", @"LIKE", @"NOT LIKE"] containsObject:node[1]]) return nil;
    return [NSString stringWithFormat:@"%@ %@ %@", a, node[1], b];
}

NSString *vwJoinCondition(VWConnection *db, id definition, NSString *left, NSString *right) {
    if (![definition isKindOfClass:NSString.class] || [definition length] > 8192) return nil;
    unsigned leaves = 0;
    return condition(db, vwParse(definition), left, right, 0, &leaves);
}

BOOL vwWritableColumn(VWConnection *db, NSString *column) {
    if (!column) return NO;
    for (NSString *key in @[@"id", @"rowid", @"_rowid_", @"oid"])
        if ([column caseInsensitiveCompare:vwIdentifier(key, db.mysql)] == NSOrderedSame) return NO;
    return YES;
}

// One statement chooses the smallest (or largest) matching source ID.
// The anti-join uses exactly the same filtered source as the copied fields.
// Apply target filters to the row being written, never to an earlier ID list.
id vwUpdateFrom(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op, NSString **error) {
    if (![args isKindOfClass:NSArray.class] || args.count != 6 || !vwIdentifier(args[0], db.mysql) ||
        [model caseInsensitiveCompare:args[0]] == NSOrderedSame)
        return vwDatabaseError(error, @"Expected a different source table");
    NSString *target = vwIdentifier(model, db.mysql);
    NSString *source = [model.lowercaseString isEqual:@"b"] ? @"b2" : @"b";
    NSString *other = [model.lowercaseString isEqual:@"c"] ? @"c2" : @"c";
    NSString *on = vwJoinCondition(db, args[2], target, source);
    NSString *alternative = vwJoinCondition(db, args[2], target, other);
    if (!on || !alternative) return vwDatabaseError(error, @"Invalid source match");

    NSMutableArray *values = [NSMutableArray array];
    NSString *from = vwFilteredTable(db, args[0], args[1], values);
    if (!from) return vwDatabaseError(error, @"Invalid source filters");
    NSUInteger bindings = values.count;
    BOOL bulk = NO;
    NSMutableArray *clauses = vwPredicates(db, model, pairs, values, &bulk);
    if (!clauses.count) return vwDatabaseError(error, @"Expected a filtered target query");
    // PostgreSQL placeholders are numbered and reused. Positional drivers
    // need the source values repeated after all target bindings.
    if (!db.postgres && bindings) [values addObjectsFromArray:[values subarrayWithRange:NSMakeRange(0, bindings)]];
    if ([op isEqual:@"updateFromSum"]) {
        NSString *field = vwIdentifier(args[3], db.mysql), *amount = vwIdentifier(args[5], db.mysql);
        if (!vwWritableColumn(db, field) || !amount || ![@[@"=", @"+", @"-"] containsObject:args[4]])
            return vwDatabaseError(error, @"Invalid sum assignment");
        NSString *prior = [args[4] isEqual:@"="] ? @"" :
            [NSString stringWithFormat:@"%@.%@ %@ ", target, field, args[4]];
        NSString *input = [NSString stringWithFormat:@"FROM (SELECT * FROM %@) %@ WHERE %@ AND %@.%@ IS NOT NULL",
                           from, source, on, source, amount];
        [clauses addObject:[NSString stringWithFormat:@"EXISTS (SELECT 1 %@)", input]];
        NSString *sql = [NSString stringWithFormat:@"UPDATE %@ SET %@ = %@(SELECT SUM(%@.%@) %@) WHERE %@",
                         target, field, prior, source, amount, input, [clauses componentsJoinedByString:@" AND "]];
        return [db query:sql values:values read:NO error:error];
    }

    NSArray *fields = vwProjection(db, args[4], YES, [NSMutableArray array]);
    if (!fields.count || ![args[3] isEqual:@""] || ![args[5] isEqual:@""])
        return vwDatabaseError(error, @"Expected column mappings");
    NSMutableArray *changes = [NSMutableArray array];
    for (NSArray *pair in fields) {
        NSString *field = pair[1];
        if (!vwWritableColumn(db, field)) return vwDatabaseError(error, @"Cannot update model identity");
        if (db.mysql) field = [target stringByAppendingFormat:@".%@", field];
        [changes addObject:[NSString stringWithFormat:@"%@ = %@.%@", field, source, pair[0]]];
    }
    BOOL latest = [op isEqual:@"updateFromLatest"];
    [clauses addObject:[NSString stringWithFormat:
        @"NOT EXISTS (SELECT 1 FROM (SELECT * FROM %@) %@ WHERE %@.id %@ %@.id AND %@)",
        from, other, other, latest ? @">" : @"<", source, alternative]];
    NSString *assignments = [changes componentsJoinedByString:@", "];
    NSString *where = [clauses componentsJoinedByString:@" AND "];
    NSString *sql = db.mysql
        ? [NSString stringWithFormat:@"UPDATE %@ JOIN (SELECT * FROM %@) %@ ON %@ SET %@ WHERE %@",
           target, from, source, on, assignments, where]
        : [NSString stringWithFormat:@"UPDATE %@ SET %@ FROM (SELECT * FROM %@) %@ WHERE %@ AND %@",
           target, assignments, from, source, on, where];
    return [db query:sql values:values read:NO error:error];
}
