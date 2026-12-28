#import "orm.h"

static BOOL validFields(NSDictionary *fields) {
    if (![fields isKindOfClass:NSDictionary.class] || fields.count > 64) return NO;
    for (NSString *key in fields) {
        id value = fields[key];
        if (!vwIdentifier(key, NO) || (value != NSNull.null && ![value isKindOfClass:NSString.class] &&
                                       ![value isKindOfClass:NSNumber.class])) return NO;
    }
    return YES;
}

static NSArray *generate(NSDictionary *defaults, NSArray *overrides, NSArray *steps,
                         uint64_t start, uint64_t count, NSString **error) {
    if (!validFields(defaults) || ![overrides isKindOfClass:NSArray.class] || overrides.count > 64 ||
        ![steps isKindOfClass:NSArray.class] || !steps.count || steps.count > 1000)
        return vwDatabaseError(error, @"Expected defaults, up to 64 states and a non-empty sequence");
    NSMutableDictionary *state = [NSMutableDictionary dictionary];
    for (id text in overrides) {
        NSDictionary *fields = [text isKindOfClass:NSString.class] ? vwParse(text) : nil;
        if (!validFields(fields)) return vwDatabaseError(error, @"Expected a factory state object");
        [state addEntriesFromDictionary:fields];
    }
    for (NSDictionary *step in steps)
        if (!validFields(step)) return vwDatabaseError(error, @"Invalid factory sequence entry");
    NSMutableArray *rows = [NSMutableArray array];
    NSSet *columns = nil;
    NSUInteger total = 0;
    for (uint64_t i = 0; i < count; i++) {
        NSMutableDictionary *row = [defaults mutableCopy];
        [row addEntriesFromDictionary:steps[i % steps.count]];
        [row addEntriesFromDictionary:state];
        NSSet *keys = [NSSet setWithArray:row.allKeys];
        if (!keys.count || keys.count > 64 || (columns && ![columns isEqual:keys]))
            return vwDatabaseError(error, @"Factory rows must share the same 1 to 64 columns");
        columns = keys;
        NSNumber *index = @(start+i);
        for (NSString *key in keys) {
            NSString *text = row[key];
            if (![text isKindOfClass:NSString.class]) continue;
            if ([text isEqual:@"{index}"]) row[key] = index;
            else row[key] = [text stringByReplacingOccurrencesOfString:@"{index}" withString:index.stringValue];
        }
        NSData *bytes = [NSJSONSerialization dataWithJSONObject:row options:0 error:NULL];
        total += bytes.length + 1;
        if (!bytes || total > 4 * 1024 * 1024) return vwDatabaseError(error, @"Factory output exceeds 4 MiB");
        [rows addObject:row];
    }
    return rows;
}

// Chunk by binding count. All chunks share one transaction or nested savepoint.
static id persist(VWConnection *db, NSString *model, NSArray *rows, NSString **error) {
    BOOL tracked = [db.observed containsObject:model];
    if (tracked && db.events.count >= 1024) return vwDatabaseError(error, @"Drain pending model events before writing");
    if (![db transaction:@"begin" error:error]) return nil;
    NSUInteger size = 128 / [rows.firstObject count];
    NSString *table = vwIdentifier(model, db.mysql);
    for (NSUInteger i = 0; i < rows.count; i += size) {
        NSArray *part = [rows subarrayWithRange:NSMakeRange(i, MIN(rows.count-i, size))];
        if (!vwInsertRows(db, table, part, error)) {
            [db transaction:@"rollback" error:error];
            return nil;
        }
    }
    if (tracked) vwMutation(db, @"insertMany", model, nil, @[], @(rows.count));
    return [db transaction:@"commit" error:error] ? @(rows.count) : nil;
}

vx_result vx_ext_ormFactory(const char *database, const char *table, const char *defaults, const char *states,
                            const char *sequence, uint64_t start, uint64_t count, uint64_t create) {
    @autoreleasepool {
        if (!count || count > 1000 || start > INT64_MAX - (count-1) || !vwIdentifier(@(table), NO))
            return vx_error("Expected a table and 1 to 1000 rows with signed integer indexes");
        if (vx_len(defaults) + vx_len(states) + vx_len(sequence) > 65536)
            return vx_error("Factory input exceeds 64 KiB");
        NSString *error;
        NSArray *rows = generate(vwParse(@(defaults)), vwParse(@(states)), vwParse(@(sequence)), start, count, &error);
        if (!rows || !create) return vwDatabaseResult(rows, error);
        VWConnection *db = vwConnect(@(database), &error);
        id result = db ? persist(db, @(table), rows, &error) : nil;
        return vwDatabaseResult(result, error);
    }
}
