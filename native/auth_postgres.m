#import "auth_store.h"
#import "orm.h"

// Private framework statements use a question mark only for a bound value.
// Neither SQL fragments nor identifiers come from the request.
NSArray *VASharedQuery(VAStore *db, const char *sql, NSArray *args) {
    NSArray *parts = [@(sql) componentsSeparatedByString:@"?"];
    if (parts.count != args.count + 1) return nil;
    NSMutableString *statement = [parts[0] mutableCopy];
    NSMutableArray *values = [NSMutableArray arrayWithCapacity:args.count];
    for (NSUInteger i = 0; i < args.count; ++i) {
        [statement appendFormat:@"$%lu%@", (unsigned long)i + 1, parts[i+1]];
        id value = args[i];
        [values addObject:[value isKindOfClass:NSNumber.class] ? [value stringValue] : value];
    }
    BOOL rows = [statement hasPrefix:@"SELECT "] || [statement containsString:@" RETURNING "];
    NSString *error = nil;
    id result = [db->postgres query:statement values:values read:rows error:&error];
    if (!result || (rows && [result count] > 1)) {
        VWState()[@"auth.unavailable"] = @YES;
        return nil;
    }
    db->changes = rows ? [result count] : [result longLongValue];
    return rows ? [result firstObject] ?: @[] : @[];
}

// A worker can hold an application transaction open while checking a session.
// Keep auth on a separate handle. Never replay a possibly committed write.
static VWConnection *connection(NSString *url) {
    if (![url hasPrefix:@"postgresql://"] && ![url hasPrefix:@"postgres://"]) return nil;
    NSURLComponents *destination = [NSURLComponents componentsWithString:url];
    if (destination.path.length < 2 || destination.fragment) return nil;
    NSMutableDictionary *worker = NSThread.currentThread.threadDictionary;
    VWConnection *pg = worker[@"vela.auth.connection"];
    if (![pg.database isEqual:url] || pg.depth || pg.failed) {
        [pg close];
        worker[@"vela.auth.connection"] = pg = [VWConnection new];
        pg.database = url;
        pg.postgres = YES;
        pg.typedRows = YES;
    }
    return pg;
}

id VASharedTransaction(NSString *url, id (^body)(VAStore *db)) {
    VWConnection *pg = connection(url);
    NSString *error = nil;
    if (![pg transaction:@"begin" error:&error]) {
        VWState()[@"auth.unavailable"] = @YES;
        return nil;
    }
    VAStore db = {.postgres = pg};
    // Compare expiries against one clock across all hosts. The UUID belongs
    // to the database, so changing a host's data directory or password does
    // not rename its cookie. Only owner-managed objects are on our path.
    NSArray *config = VAQuery(&db,
        "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint,scope::text,"
        "pg_catalog.set_config('search_path','pg_catalog,vela_auth,pg_temp',true),"
        "pg_catalog.set_config('lock_timeout','2000',true) "
        "FROM vela_auth.auth_schema WHERE version=1", @[]);
    id result = nil;
    if (config.count) {
        db.now = [config[0] longLongValue];
        VWState()[@"auth.scope"] = config[1];
        result = body(&db);
    } else {
        VWState()[@"auth.unavailable"] = @YES;
    }
    if (pg.failed || VWState()[@"auth.unavailable"]) result = nil;
    if (![pg transaction:result ? @"commit" : @"rollback" error:&error]) {
        VWState()[@"auth.unavailable"] = @YES;
        result = nil;
    }
    // Only mail uses the host's outbox. Closing an uncommitted connection
    // rolls it back if the account action failed.
    if (db.local) {
        if (result && sqlite3_exec(db.local, "COMMIT", NULL, NULL, NULL) != SQLITE_OK) {
            VWState()[@"auth.unavailable"] = @YES;
            result = nil;
        }
        sqlite3_close(db.local);
    }
    return result;
}
