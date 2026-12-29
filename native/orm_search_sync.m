#import "orm_relations.h"
#import "auth_crypto.h"
#import "transport.h"

extern uint64_t VWClockNow(void);
BOOL VWSearchName(NSString *key);

// Persist a fixed-size identifier for the exact application-defined scope.
// Neither the visibility filters nor a database URL belongs in an outbox.
static NSString *fingerprint(const char *scope, size_t length) {
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(scope, (CC_LONG)length, hash);
    static const char digits[] = "0123456789abcdef";
    char text[sizeof(hash) * 2];
    for (size_t i = 0; i < sizeof(hash); ++i) {
        text[i*2] = digits[hash[i] >> 4];
        text[i*2+1] = digits[hash[i] & 15];
    }
    return [[NSString alloc] initWithBytes:text length:sizeof(text) encoding:NSASCIIStringEncoding];
}

vx_result vx_ext_ormSearchFingerprint(const char *scope) {
    if (vx_len(scope) > 1024 * 1024) return vx_error("Search scope exceeds 1 MiB");
    @autoreleasepool {
        return vx_ok(fingerprint(scope, vx_len(scope)).UTF8String, 64);
    }
}

// Keep key capture separate from application observers. The caller owns the
// outermost transaction. Nested ORM transactions still use normal savepoints.
vx_result vx_ext_ormSearchScope(const char *dsn, const char *table, const char *fields, const char *action) {
    @autoreleasepool {
        if (!*dsn || vx_len(dsn) != strlen(dsn) || vx_len(table) != strlen(table) ||
            vx_len(fields) != strlen(fields) || vx_len(fields) > 4096)
            return vx_error("Invalid search scope");
        NSString *error = nil, *model = @(table);
        VWConnection *db = vwConnect(@(dsn), &error);
        if (!db) return vx_error(error.UTF8String);
        BOOL validate = !strcmp(action, "validate");
        if (validate || !strcmp(action, "begin") || !strcmp(action, "check")) {
            if (!validate && db.depth) return vx_error("Search sync requires an outermost transaction");
            if (validate && [model.lowercaseString isEqual:@"_vx_search_outbox"])
                return vx_error("Cannot index the search outbox");
            if (!vwIdentifier(model, db.mysql)) return vx_error("Invalid searchable model");
            NSMutableArray *columns = [NSMutableArray array];
            if (!vwProjection(db, @(fields), NO, columns) ||
                ![columns containsObject:vwIdentifier(@"id", db.mysql)])
                return vx_error("Expected distinct search columns including id");
            if (!strcmp(action, "begin")) {
                if (![db transaction:@"begin" error:&error]) return vx_error(error.UTF8String);
                db.searchModel = model;
                db.searchKeys = [NSMutableArray array];
            }
            return vwDatabaseResult(@[], nil);
        }
        if (![db.searchModel isEqual:model] || !db.depth)
            return vx_error("Search transaction is no longer active");
        if (!strcmp(action, "keys")) {
            if (db.depth != 1 || db.failed) return vx_error("Failed or unbalanced search transaction");
            return vwDatabaseResult(db.searchKeys, nil);
        }
        BOOL commit = !strcmp(action, "commit");
        if (!commit && strcmp(action, "rollback")) return vx_error("Invalid search scope operation");
        if (commit && db.depth == 1 && !db.failed) {
            NSArray *keys = db.searchKeys;
            if (![db transaction:@"commit" error:&error]) return vx_error(error.UTF8String);
            return vwDatabaseResult(keys, nil);
        }
        while (db.depth) {
            if (![db transaction:@"rollback" error:&error]) return vx_error(error.UTF8String);
        }
        if (commit) return vx_error("Rolled back a failed or unbalanced search transaction");
        return vwDatabaseResult(@[], nil);
    }
}

// Request state lives independently of the connection cache. A switch of
// databases cannot lose a registration or apply it to a different DSN.
static NSString *const profilesKey = @"vela.orm.search.profiles";

void vwResetSearchProfiles(void) {
    [NSThread.currentThread.threadDictionary removeObjectForKey:profilesKey];
}

static NSSet *fieldSet(NSString *fields) {
    NSMutableSet *names = [NSMutableSet set];
    for (NSString *raw in [fields componentsSeparatedByString:@","]) {
        NSString *name = [raw stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (!vwIdentifier(name, NO) || names.count >= 64) return nil;
        [names addObject:name.lowercaseString];
    }
    return names;
}

vx_result vx_ext_ormSearchWatch(const char *dsn, const char *table, const char *keys, const char *fields,
                                const char *vectors, const char *inputs, const char *column, uint64_t filtered) {
    @autoreleasepool {
        if (!*dsn || vx_len(dsn) != strlen(dsn) || vx_len(table) != strlen(table) ||
            vx_len(fields) > 4096 || vx_len(inputs) > 4096 || vx_len(column) > 63 ||
            vx_len(keys) > 64 || vx_len(vectors) > 64)
            return vx_error("Invalid search profile");
        NSString *error = nil, *model = @(table);
        VWConnection *db = vwConnect(@(dsn), &error);
        if (!db) return vx_error(error.UTF8String);
        if (db.depth || !vwIdentifier(model, db.mysql) || [model.lowercaseString isEqual:@"_vx_search_outbox"] ||
            [db.database isEqual:@":memory:"])
            return vx_error("Register a durable searchable model outside a transaction");
        NSMutableDictionary *worker = NSThread.currentThread.threadDictionary;
        NSMutableDictionary *profiles = worker[profilesKey];
        NSArray *key = @[db.database, model];
        if (!*keys && !*vectors) {
            [profiles removeObjectForKey:key];
            return vx_ok("", 0);
        }
        NSSet *documents = *keys ? fieldSet(@(fields)) : [NSSet set];
        NSSet *text = *vectors ? fieldSet(@(inputs)) : [NSSet set];
        NSString *storage = [@(column) lowercaseString];
        if (!documents || !text || (*keys && (!VWMatch(@(keys), @"[0-9a-f]{64}") || ![documents containsObject:@"id"])) ||
            (*vectors && (!VWMatch(@(vectors), @"[0-9a-f]{64}") || !vwWritableColumn(db, vwIdentifier(storage, db.mysql)) ||
                          [documents containsObject:storage] || [text containsObject:storage])))
            return vx_error("Invalid search profile");
        NSDictionary *profile = @{@"keywords":@(keys), @"vectors":@(vectors), @"fields":documents,
                                  @"inputs":text, @"column":storage, @"filtered":@(filtered)};
        if (profiles[key] && ![profiles[key] isEqual:profile])
            return vx_error("A different search profile is already registered for this model");
        if (!profiles[key] && profiles.count >= 64) return vx_error("Too many searchable models");
        if (!profiles) worker[profilesKey] = profiles = [NSMutableDictionary dictionary];
        profiles[key] = profile;
        return vx_ok("", 0);
    }
}

// Use the same key digest, upsert columns and retry policy as
// searchOutbox.stage. A new revision leaves the old worker's lease intact.
static BOOL stage(VWConnection *db, NSString *scope, NSString *key, NSString **error) {
    NSDictionary *row = @{@"scope_key":scope, @"id":fingerprint(key.UTF8String, key.length),
                          @"doc_id":key, @"revision":VWUUID(), @"task_uid":@"", @"failures":@0,
                          @"available_at":@(VWClockNow()), @"defer_until":@0};
    NSData *body = [NSJSONSerialization dataWithJSONObject:@[row] options:0 error:NULL];
    return vwUpsert(db, vwIdentifier(@"_vx_search_outbox", db.mysql),
                    @[VWDecode(body), @"scope_key,id", @"revision,task_uid,failures,available_at,defer_until"],
                    error) != nil;
}

static BOOL needsSync(NSDictionary *profile, NSSet *fields, NSSet *changed) {
    if (!fields.count) return NO;
    if (!changed) return YES;
    // Publishing the embedding must not enqueue itself again.
    if (changed.count == 1 && [changed containsObject:profile[@"column"]]) return NO;
    return [profile[@"filtered"] boolValue] || [changed intersectsSet:fields];
}

// The insert path already handles database-generated primary keys. For
// updates and deletes require an actual canonical key, even when the SQL
// driver considers two different spellings equal (e.g. "01" and "1").
static BOOL canonical(VWConnection *db, NSString *model, NSString *filters, NSString *key, NSString **error) {
    NSArray *rows = vwRunModel(db, model, @"forUpdate", filters, @"", 1, 2, @"id", error);
    if (!rows) return NO;
    if (rows.count != 1 || ![[rows.firstObject[@"id"] description] isEqual:key]) {
        vwDatabaseError(error, @"Expected one canonical search ID");
        return NO;
    }
    return YES;
}

static id capture(VWConnection *db, NSDictionary *profile, NSString *model, NSString *op, NSString *filters,
                  NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error) {
    NSArray *prior = nil;
    if ([op isEqual:@"delete"]) {
        NSArray *pairs = vwParse(filters);
        if ([pairs isKindOfClass:NSArray.class]) {
            for (id pair in pairs) {
                if ([pair isKindOfClass:NSArray.class] && [pair count] == 3 &&
                    [pair[0] isEqual:@"id"] && [pair[1] isEqual:@"="]) {
                    prior = vwRunModel(db, model, @"forUpdate", filters, @"", 1, 2, @"id", error);
                    if (!prior) return nil;
                    break;
                }
            }
        }
    }
    db.searchModel = model;
    db.searchKeys = [NSMutableArray array];
    id value = vwRunModel(db, model, op, filters, order, page, size, fields, error);
    NSString *key = db.searchKeys.firstObject;
    db.searchModel = nil;
    db.searchKeys = nil;
    if (!value || !key) return value;
    if (!VWSearchName(key)) return vwDatabaseError(error, @"Invalid search document ID");
    if ([op isEqual:@"delete"]) {
        if (prior.count != 1 || ![[prior.firstObject[@"id"] description] isEqual:key])
            return vwDatabaseError(error, @"Expected one canonical search ID");
    } else {
        NSString *target = [NSString stringWithFormat:@"[[\"id\",\"=\",\"%@\"]]", key];
        if (!canonical(db, model, target, key, error)) return nil;
    }
    NSSet *changed = nil;
    if ([op isEqual:@"update"]) {
        NSMutableSet *columns = [NSMutableSet set];
        for (NSString *name in vwParse(fields)) [columns addObject:name.lowercaseString];
        changed = columns;
    }
    if ([op isEqual:@"increment"]) changed = [NSSet setWithObject:[vwParse(fields)[0] lowercaseString]];
    if (needsSync(profile, profile[@"fields"], changed) && !stage(db, profile[@"keywords"], key, error)) return nil;
    if (needsSync(profile, profile[@"inputs"], changed) && !stage(db, profile[@"vectors"], key, error)) return nil;
    return value;
}

id vwRegisteredModel(VWConnection *db, NSString *model, NSString *op, NSString *filters,
                     NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error) {
    NSDictionary *profiles = NSThread.currentThread.threadDictionary[profilesKey];
    NSDictionary *profile = profiles.count ? profiles[@[db.database, model]] : nil;
    if (!profile || ![@[@"insert", @"insertRelated", @"update", @"increment", @"delete"] containsObject:op])
        return vwRunModel(db, model, op, filters, order, page, size, fields, error);
    if (db.searchModel) return vwDatabaseError(error, @"Cannot combine automatic and explicit search transactions");
    if (![db transaction:@"begin" error:error]) return nil;
    id result = capture(db, profile, model, op, filters, order, page, size, fields, error);
    if (![db transaction:result ? @"commit" : @"rollback" error:error]) return nil;
    return result;
}
