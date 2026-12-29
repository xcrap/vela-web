#import "db_async.h"
#include <time.h>

static NSString *const key = @"vela.orm.connection";

static uint64_t nanoseconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
}

@implementation VWConnection
- (void)close {
    if (_releaseHandle) _releaseHandle();
    _releaseHandle = nil;
    _handle = NULL;
}

- (void)dealloc {
    if (_releaseHandle) _releaseHandle();
}

- (id)send:(NSString *)sql values:(NSArray *)values read:(BOOL)read error:(NSString **)error {
    VWDriver *run = _postgres ? vwPostgres : _mysql ? vwMariaDB : vwSQLite;
    id result = run(self, sql, values, read, error);
    _fresh = NO;
    return result;
}

- (id)query:(NSString *)sql values:(NSArray *)values read:(BOOL)read error:(NSString **)error {
    return [self query:sql values:values read:read lookup:nil error:error];
}

- (id)query:(NSString *)sql values:(NSArray *)values read:(BOOL)read lookup:(NSString *)model error:(NSString **)error {
    if (_failed) return vwDatabaseError(error, @"Roll back the failed transaction first");
    if (values.count > 128) return vwDatabaseError(error, @"Too many bound values");
    _statements++;
    uint64_t start = _typedRows ? 0 : nanoseconds();
    id result = [self send:sql values:values read:read error:error];
    if (!_typedRows) vwRecordQuery(self, read, !result, nanoseconds() - start, model, sql);
    if (!result) {
        // Do not replay a failed write. Probe the session before the next
        // independent statement, preserving SQLite in-memory tables.
        if (_depth) _failed = YES;
        else _fresh = YES;
    }
    return result;
}

- (BOOL)control:(NSString *)sql error:(NSString **)error {
    if ([self send:sql values:@[] read:NO error:error]) return YES;
    // Commit may have reached the server. Discard this session and surface
    // the original error without replaying the transaction.
    [self close];
    if (_depth) [_events removeObjectsInRange:NSMakeRange(_eventStarts[0], _events.count - _eventStarts[0])];
    _searchKeys = nil;
    _searchModel = nil;
    _depth = 0;
    _failed = NO;
    return NO;
}

- (BOOL)transaction:(NSString *)operation error:(NSString **)error {
    if ([operation isEqual:@"begin"]) {
        if (vx_ext_dbPending()) {
            *error = @"Settle independent database tasks before starting a transaction";
            return NO;
        }
        if (_failed || _depth >= 32) {
            *error = @"Cannot nest a failed transaction or exceed 32 levels";
            return NO;
        }
        NSString *sql = _depth ? [NSString stringWithFormat:@"SAVEPOINT vw_%u", _depth]
                               : _mysql ? @"START TRANSACTION" : _postgres ? @"BEGIN" : @"BEGIN IMMEDIATE";
        if (![self control:sql error:error]) return NO;
        _eventStarts[_depth] = _events.count;
        _searchStarts[_depth] = _searchKeys.count;
        _depth++;
        return YES;
    }
    if (!_depth) {
        *error = @"No transaction is active";
        return NO;
    }
    BOOL commit = [operation isEqual:@"commit"];
    if (commit && _failed) {
        *error = @"Cannot commit a failed transaction. Roll it back first";
        return NO;
    }
    if (_depth == 1) {
        if (![self control:commit ? @"COMMIT" : @"ROLLBACK" error:error]) return NO;
    } else {
        NSString *point = [NSString stringWithFormat:@"SAVEPOINT vw_%u", _depth-1];
        if (!commit && ![self control:[@"ROLLBACK TO " stringByAppendingString:point] error:error]) return NO;
        if (![self control:[@"RELEASE " stringByAppendingString:point] error:error]) return NO;
    }
    _failed = NO;
    _depth--;
    NSUInteger start = _eventStarts[_depth];
    if (!commit) [_events removeObjectsInRange:NSMakeRange(start, _events.count - start)];
    if (!_depth) {
        _searchKeys = nil;
        _searchModel = nil;
    } else if (!commit && _searchKeys) {
        NSUInteger first = _searchStarts[_depth];
        [_searchKeys removeObjectsInRange:NSMakeRange(first, _searchKeys.count - first)];
    }
    return YES;
}
@end

VWConnection *vwConnect(NSString *database, NSString **error) {
    NSMutableDictionary *worker = NSThread.currentThread.threadDictionary;
    VWConnection *connection = worker[key];
    if ([connection.database isEqual:database]) return connection;
    if (connection.depth) return vwDatabaseError(error, @"A transaction cannot switch databases");
    if (connection.events.count || connection.reservedEvents)
        return vwDatabaseError(error, @"Drain pending model events before switching databases");
    BOOL postgres = [database hasPrefix:@"postgresql://"] || [database hasPrefix:@"postgres://"];
    BOOL mysql = [database hasPrefix:@"mysql://"] || [database hasPrefix:@"mariadb://"];
    if (!database.length || (!postgres && !mysql && [database containsString:@"://"]))
        return vwDatabaseError(error, @"Expected SQLite path, postgresql:// or mysql://");
    [connection close];
    connection = [VWConnection new];
    connection.database = database;
    connection.postgres = postgres;
    connection.mysql = mysql;
    worker[key] = connection;
    return connection;
}

BOOL VWTransactionActive(void) {
    VWConnection *connection = NSThread.currentThread.threadDictionary[key];
    return connection.depth != 0;
}

void VWDatabaseReset(void) {
    VWDBReset();
    vwResetStats();
    NSMutableDictionary *worker = NSThread.currentThread.threadDictionary;
    VWConnection *connection = worker[key];
    if (connection.depth || connection.failed) {
        // Closing the actual handle rolls back *all* savepoints, even if an
        // earlier statement failed or the client abandoned the request.
        [connection close];
        [worker removeObjectForKey:key];
    } else {
        connection.fresh = YES;
        connection.events = nil;
        connection.observed = nil;
        connection.lookups = nil;
        connection.statements = 0;
    }
}

vx_result vwDatabaseResult(id value, NSString *error) {
    if (!value) return vx_error(error.UTF8String ?: "Database operation failed");
    NSData *bytes = [NSJSONSerialization dataWithJSONObject:value
                                                    options:NSJSONWritingFragmentsAllowed error:NULL];
    if (!bytes) return vx_error("Could not encode database response");
    return vx_ok(bytes.bytes, bytes.length);
}
