#import "orm.h"
#import "web.h"

#if __has_include("/opt/homebrew/opt/libpq/include/libpq-fe.h")
#include "/opt/homebrew/opt/libpq/include/libpq-fe.h"
#include <dlfcn.h>

#define LOAD(name) __typeof__(&name) name = dlsym(lib, #name); \
    if (!name) return vwDatabaseError(error, @"Incompatible libpq")

id vwPostgres(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error) {
    static void *lib;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        lib = dlopen("/opt/homebrew/opt/libpq/lib/libpq.dylib", RTLD_LOCAL | RTLD_NOW);
    });
    if (!lib) return vwDatabaseError(error, @"Could not open libpq");
    LOAD(PQconnectdbParams); LOAD(PQstatus); LOAD(PQfinish);
    LOAD(PQexecParams); LOAD(PQresultStatus); LOAD(PQresultErrorField);
    LOAD(PQcmdTuples); LOAD(PQntuples); LOAD(PQnfields); LOAD(PQfname);
    LOAD(PQgetisnull); LOAD(PQgetvalue); LOAD(PQgetlength); LOAD(PQftype); LOAD(PQclear);

    PGconn *db = connection.handle;
    if (db && connection.fresh) {
        PGresult *probe = PQexecParams(db, "SELECT 1", 0, NULL, NULL, NULL, NULL, 0);
        if (!probe || PQresultStatus(probe) != PGRES_TUPLES_OK) {
            [connection close];
            db = NULL;
        }
        if (probe) PQclear(probe);
    }
    if (!db) {
        // libpq processes options in order. A production TCP connection must
        // verify the server even if the configured URI requests weaker TLS.
        const char *keys[] = {"dbname", "connect_timeout", "client_encoding", "options", "sslmode", NULL};
        const char *options[] = {connection.database.UTF8String, "3", "UTF8", "-c statement_timeout=5000",
                                 VWProduction() ? "verify-full" : NULL, NULL};
        db = PQconnectdbParams(keys, options, 1);
        if (!db || PQstatus(db) != CONNECTION_OK) {
            if (db) PQfinish(db);
            return vwDatabaseError(error, @"PostgreSQL connection failed");
        }
        connection.handle = db;
        connection.releaseHandle = ^{ PQfinish(db); };
    }
    const char *args[128];
    for (NSUInteger i = 0; i < values.count; i++)
        args[i] = values[i] == NSNull.null ? NULL : [values[i] UTF8String];
    PGresult *reply = PQexecParams(db, sql.UTF8String, (int)values.count, NULL, args, NULL, NULL, 0);
    id result = nil;
    if (!reply || PQresultStatus(reply) != (read ? PGRES_TUPLES_OK : PGRES_COMMAND_OK)) {
        const char *code = reply ? PQresultErrorField(reply, PG_DIAG_SQLSTATE) : NULL;
        *error = [NSString stringWithFormat:@"PostgreSQL query failed (%s)", code ?: "no response"];
    } else if (!read) {
        result = @(strtoull(PQcmdTuples(reply), NULL, 10));
    } else {
        NSMutableArray *rows = [NSMutableArray array];
        for (int r = 0; r < PQntuples(reply) && !*error; r++) {
            NSMutableDictionary *row = [NSMutableDictionary dictionary];
            for (int c = 0; c < PQnfields(reply); c++) {
                id value = NSNull.null;
                if (!PQgetisnull(reply, r, c)) {
                    NSString *s = vwText(PQgetvalue(reply, r, c), PQgetlength(reply, r, c));
                    // Built-in PostgreSQL OIDs for bool, int8/int2/int4, float4/float8.
                    Oid oid = PQftype(reply, c);
                    value = oid == 16 ? @([s isEqual:@"t"]) :
                        vwScalar(s, oid == 20 || oid == 21 || oid == 23, oid == 700 || oid == 701);
                }
                if (!value) { *error = @"Unsupported PostgreSQL column value"; break; }
                row[@(PQfname(reply, c))] = value;
            }
            [rows addObject:row];
        }
        if (!*error) result = rows;
    }
    if (reply) PQclear(reply);
    return result;
}
#else
id vwPostgres(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error) {
    return vwDatabaseError(error, @"Install Homebrew libpq and rebuild to enable PostgreSQL");
}
#endif
