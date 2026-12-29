#import "db_async.h"
#include <dlfcn.h>

#if defined(__linux__) && __has_include(<postgresql/libpq-fe.h>)
#include <postgresql/libpq-fe.h>
#define VW_PG_ASYNC "libpq.so.5"
#elif defined(__APPLE__) && __has_include("/opt/homebrew/opt/libpq/include/libpq-fe.h")
#include "/opt/homebrew/opt/libpq/include/libpq-fe.h"
#define VW_PG_ASYNC "/opt/homebrew/opt/libpq/lib/libpq.dylib"
#endif

#ifdef VW_PG_ASYNC
#define PG_FUNCTIONS(F) F(PQconnectStartParams) F(PQconnectPoll) F(PQsocket) F(PQsetnonblocking) \
    F(PQsendQueryParams) F(PQsetSingleRowMode) F(PQflush) F(PQconsumeInput) F(PQisBusy) \
    F(PQgetResult) F(PQresultStatus) F(PQclear) F(PQfinish) F(PQgetisnull) F(PQftype) \
    F(PQnfields) F(PQfname) F(PQgetvalue) F(PQgetlength) F(PQcmdTuples) F(PQstatus)
#define DECLARE(f) static __typeof__(&f) vw##f;
PG_FUNCTIONS(DECLARE)

@interface VWPostgresTask : VWDBTask {
    PGconn *db;
    BOOL sent, flushed, complete;
    uint64_t changed;
}
@end

VWDBTask *VWDBPostgres(void) {
    static BOOL available;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        void *lib = dlopen(VW_PG_ASYNC, RTLD_LOCAL | RTLD_NOW);
        if (!lib) return;
#define LOAD(f) if (!(vw##f = dlsym(lib, #f))) return;
        PG_FUNCTIONS(LOAD)
        available = YES;
    });
    return available ? [VWPostgresTask new] : nil;
}

@implementation VWPostgresTask
- (void)stop {
    if (db) vwPQfinish(db);
    db = NULL;
    self.fd = -1;
}

- (BOOL)row:(PGresult *)result {
    NSMutableDictionary *row = [NSMutableDictionary dictionary];
    for (int i = 0; i < vwPQnfields(result); i++) {
        id value = NSNull.null;
        if (!vwPQgetisnull(result, 0, i)) {
            int length = vwPQgetlength(result, 0, i);
            if (length > VWDBBytes) return NO;
            NSString *str = vwText(vwPQgetvalue(result, 0, i), length);
            if (!str) return NO;
            Oid oid = vwPQftype(result, i);
            value = oid == 16 ? @([str isEqual:@"t"]) :
                vwScalar(str, oid == 20 || oid == 21 || oid == 23, oid == 700 || oid == 701);
        }
        if (!value) return NO;
        row[@(vwPQfname(result, i))] = value;
    }
    return [self append:row];
}

- (void)advance:(short)events {
    self.wake = 0;
    if (!db) {
        const char *keys[] = {"dbname","client_encoding","options","sslmode",NULL};
        NSString *settings = [NSString stringWithFormat:@"-c statement_timeout=%llu%@",
            (unsigned long long)MAX((int64_t)self.deadline - (int64_t)VWDBNow(), 1),
            self.read ? @" -c default_transaction_read_only=on" : @""];
        const char *args[] = {self.database.UTF8String,"UTF8",settings.UTF8String,
                              VWProduction() ? "verify-full" : NULL,NULL};
        db = vwPQconnectStartParams(keys, args, 1);
        if (!db) { self.error = @"PostgreSQL connection failed"; return; }
    }
    if (!sent) {
        PostgresPollingStatusType state = vwPQconnectPoll(db);
        self.fd = vwPQsocket(db);
        if (state == PGRES_POLLING_FAILED || self.fd < 0) {
            self.error = @"PostgreSQL connection failed"; return;
        }
        if (state != PGRES_POLLING_OK) {
            self.events = state == PGRES_POLLING_READING ? POLLIN : POLLOUT;
            return;
        }
        const char *args[128] = {0};
        unsigned i = 0;
        for (id value in self.values) args[i++] = value == NSNull.null ? NULL : [value UTF8String];
        if (vwPQsetnonblocking(db, 1) ||
            !vwPQsendQueryParams(db, self.sql.UTF8String, i, NULL, args, NULL, NULL, 0) ||
            !vwPQsetSingleRowMode(db)) { self.error = @"PostgreSQL submission failed"; return; }
        sent = YES;
    }
    if ((events & (POLLIN|POLLERR|POLLHUP)) && !vwPQconsumeInput(db)) {
        self.error = @"PostgreSQL connection lost"; return;
    }
    self.events = POLLIN;
    if (!flushed) {
        int status = vwPQflush(db);
        if (status < 0) { self.error = @"PostgreSQL send failed"; return; }
        if (status == 1) { self.events |= POLLOUT; return; }
        flushed = YES;
    }
    // Yield between chunks even when libpq already buffered the next rows.
    for (int i = 0; i < 64; i++) {
        if (vwPQisBusy(db)) return;
        PGresult *reply = vwPQgetResult(db);
        if (!reply) {
            if (!complete || vwPQstatus(db) != CONNECTION_OK) self.error = @"PostgreSQL query failed";
            else if (self.read) [self finish];
            else [self changed:changed];
            return;
        }
        ExecStatusType state = vwPQresultStatus(reply);
        if (self.read && state == PGRES_SINGLE_TUPLE) {
            if (![self row:reply] && !self.error) self.error = @"Invalid PostgreSQL row";
        } else if (self.read && state == PGRES_TUPLES_OK) complete = YES;
        else if (!self.read && state == PGRES_COMMAND_OK) {
            changed = strtoull(vwPQcmdTuples(reply), NULL, 10);
            complete = YES;
        } else self.error = @"PostgreSQL query failed";
        vwPQclear(reply);
        if (self.error) return;
    }
    self.wake = VWDBNow();
}
@end
#else
VWDBTask *VWDBPostgres(void) { return nil; }
#endif
