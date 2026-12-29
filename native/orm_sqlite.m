#import "db_async.h"
#include <math.h>
#include <sqlite3.h>

static id column(sqlite3_stmt *stmt, int index) {
    switch (sqlite3_column_type(stmt, index)) {
        case SQLITE_INTEGER: return @(sqlite3_column_int64(stmt, index));
        case SQLITE_FLOAT: {
            double value = sqlite3_column_double(stmt, index);
            return isfinite(value) ? @(value) : nil;
        }
        case SQLITE_NULL: return NSNull.null;
        case SQLITE_TEXT: return vwText(sqlite3_column_text(stmt, index), sqlite3_column_bytes(stmt, index));
        default: return nil;
    }
}

id vwSQLite(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error) {
    BOOL bounded = getenv("VELA_SQLITE_TASK") || getenv("VELA_MODEL_TASK");
    sqlite3 *db = connection.handle;
    if (db && !connection.depth) {
        int moved = 0;
        sqlite3_file_control(db, "main", SQLITE_FCNTL_HAS_MOVED, &moved);
        if (moved || (!read && sqlite3_db_readonly(db, "main"))) {
            [connection close];
            db = NULL;
        }
    }
    int rc = SQLITE_OK;
    if (!db) {
        int flags = SQLITE_OPEN_READWRITE;
        if ([sql.uppercaseString hasPrefix:@"CREATE TABLE "]) flags |= SQLITE_OPEN_CREATE;
        rc = sqlite3_open_v2(connection.database.fileSystemRepresentation, &db, flags, NULL);
        // A misspelled quoted column must fail, even in an UPDATE or DELETE
        // filter. SQLite's legacy double-quoted strings can match every row.
        if (rc == SQLITE_OK) rc = sqlite3_db_config(db, SQLITE_DBCONFIG_DQS_DML, 0, NULL);
        if (rc == SQLITE_OK) {
            if (bounded) sqlite3_limit(db, SQLITE_LIMIT_LENGTH, VWDBBytes);
            sqlite3_busy_timeout(db, 2000);
            rc = sqlite3_exec(db, "PRAGMA foreign_keys = ON", NULL, NULL, NULL);
        }
        if (rc != SQLITE_OK) {
            sqlite3_close(db);
            return vwDatabaseError(error, @"SQLite connection failed");
        }
        connection.handle = db;
        connection.releaseHandle = ^{ sqlite3_close_v2(db); };
    }
    sqlite3_stmt *stmt = NULL;
    id result = nil;
    const char *tail;
    rc = sqlite3_prepare_v2(db, sql.UTF8String, -1, &stmt, &tail);
    if (rc == SQLITE_OK && (!stmt || tail[strspn(tail, " \t\n\r")] ||
        (NSUInteger)sqlite3_bind_parameter_count(stmt) != values.count ||
        (read && !sqlite3_stmt_readonly(stmt)))) rc = SQLITE_MISUSE;
    for (NSUInteger i = 0; rc == SQLITE_OK && i < values.count; i++) {
        id value = values[i];
        rc = value == NSNull.null ? sqlite3_bind_null(stmt, (int)i+1)
             : sqlite3_bind_text(stmt, (int)i+1, [value UTF8String], -1, SQLITE_TRANSIENT);
    }
    NSMutableArray *rows = [NSMutableArray array];
    size_t volume = 0;
    if (rc == SQLITE_OK) {
        while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
            if (bounded && rows.count >= VWDBRows) { rc = SQLITE_TOOBIG; break; }
            NSMutableDictionary *row = [NSMutableDictionary dictionary];
            for (int i = 0; i < sqlite3_column_count(stmt); i++) {
                id value = column(stmt, i);
                const char *name = sqlite3_column_name(stmt, i);
                if (!value || !name) { rc = SQLITE_MISMATCH; break; }
                if (bounded) {
                    volume += strlen(name) + sqlite3_column_bytes(stmt, i) + 4;
                    if (volume > VWDBBytes) { rc = SQLITE_TOOBIG; break; }
                }
                row[@(name)] = value;
            }
            if (rc != SQLITE_ROW) break;
            [rows addObject:row];
        }
    }
    if (rc == SQLITE_DONE) result = (read || connection.returningIDs) ? rows : @(sqlite3_changes64(db));
    else *error = [NSString stringWithFormat:@"SQLite: %s", sqlite3_errstr(rc)];
    sqlite3_finalize(stmt);
    return result;
}
