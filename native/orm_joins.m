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

// EXISTS returns one target even if multiple source rows tie for a match.
// Keep the source first to match the ordering of positional bindings.
static NSArray *lockMatches(VWConnection *db, NSString *target, NSString *input, NSArray *clauses,
                            NSArray *values, NSString **error) {
    NSString *sql = [NSString stringWithFormat:
        @"SELECT %@.id FROM %@ WHERE EXISTS (SELECT 1 %@) AND %@ ORDER BY %@.id LIMIT 101%@",
        target, target, input, [clauses componentsJoinedByString:@" AND "], target,
        db.postgres || db.mysql ? @" FOR UPDATE" : @""];
    return [db query:sql values:values read:YES error:error];
}

// Both the optional search lock and the actual write use the same validated
// join, source scope, target predicates and assignment rules.
static id joined(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op,
                 NSSet **changed, NSString **error) {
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
    if (!changed && !db.postgres && bindings)
        [values addObjectsFromArray:[values subarrayWithRange:NSMakeRange(0, bindings)]];
    NSString *input = [NSString stringWithFormat:@"FROM (SELECT * FROM %@) %@ WHERE %@", from, source, on];
    if ([op isEqual:@"updateFromSum"]) {
        NSString *field = vwIdentifier(args[3], db.mysql), *amount = vwIdentifier(args[5], db.mysql);
        if (!vwWritableColumn(db, field) || !amount || ![@[@"=", @"+", @"-"] containsObject:args[4]])
            return vwDatabaseError(error, @"Invalid sum assignment");
        NSString *prior = [args[4] isEqual:@"="] ? @"" :
            [NSString stringWithFormat:@"%@.%@ %@ ", target, field, args[4]];
        input = [input stringByAppendingFormat:@" AND %@.%@ IS NOT NULL", source, amount];
        if (changed) {
            *changed = [NSSet setWithObject:[args[3] lowercaseString]];
            return lockMatches(db, target, input, clauses, values, error);
        }
        [clauses addObject:[NSString stringWithFormat:@"EXISTS (SELECT 1 %@)", input]];
        NSString *sql = [NSString stringWithFormat:@"UPDATE %@ SET %@ = %@(SELECT SUM(%@.%@) %@) WHERE %@",
                         target, field, prior, source, amount, input, [clauses componentsJoinedByString:@" AND "]];
        return [db query:sql values:values read:NO error:error];
    }

    NSArray *fields = vwProjection(db, args[4], YES, [NSMutableArray array]);
    if (!fields.count || ![args[3] isEqual:@""] || ![args[5] isEqual:@""])
        return vwDatabaseError(error, @"Expected column mappings");
    NSMutableArray *changes = [NSMutableArray array];
    NSMutableSet *columns = changed ? [NSMutableSet set] : nil;
    for (NSArray *pair in fields) {
        NSString *field = pair[1];
        if (!vwWritableColumn(db, field)) return vwDatabaseError(error, @"Cannot update model identity");
        if (changed) {
            // vwProjection quotes each identifier once for the current driver.
            [columns addObject:[[field substringWithRange:NSMakeRange(1, field.length - 2)] lowercaseString]];
            continue;
        }
        if (db.mysql) field = [target stringByAppendingFormat:@".%@", field];
        [changes addObject:[NSString stringWithFormat:@"%@ = %@.%@", field, source, pair[0]]];
    }
    if (changed) {
        *changed = columns;
        return lockMatches(db, target, input, clauses, values, error);
    }

    // The anti-join picks the smallest (or largest) matching source ID.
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

NSArray *vwLockJoinedRows(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op,
                          NSSet **changed, NSString **error) {
    if (!db.depth || !changed || !vwIdentifier(model, db.mysql))
        return vwDatabaseError(error, @"Expected a joined update in a transaction");
    return joined(db, model, pairs, args, op, changed, error);
}

id vwUpdateFrom(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op, NSString **error) {
    return joined(db, model, pairs, args, op, NULL, error);
}
