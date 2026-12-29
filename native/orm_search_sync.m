#import "orm_relations.h"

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
        if (!strcmp(action, "begin") || !strcmp(action, "check")) {
            if (db.depth) return vx_error("Search sync requires an outermost transaction");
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
        BOOL commit = !strcmp(action, "commit");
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
