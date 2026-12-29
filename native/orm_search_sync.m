#import "orm_relations.h"
#import "auth_crypto.h"

// Persist a fixed-size identifier for the exact application-defined scope.
// Neither the visibility filters nor a database URL belongs in an outbox.
vx_result vx_ext_ormSearchFingerprint(const char *scope) {
    if (vx_len(scope) > 1024 * 1024) return vx_error("Search scope exceeds 1 MiB");
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(scope, (CC_LONG)vx_len(scope), hash);
    static const char digits[] = "0123456789abcdef";
    char text[sizeof(hash) * 2];
    for (size_t i = 0; i < sizeof(hash); ++i) {
        text[i*2] = digits[hash[i] >> 4];
        text[i*2+1] = digits[hash[i] & 15];
    }
    return vx_ok(text, sizeof(text));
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
