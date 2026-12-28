#import "orm.h"

#if defined(__linux__) && __has_include(<mariadb/mysql.h>)
#include <mariadb/mysql.h>
#define VW_LIBMARIADB "libmariadb.so.3"
#elif defined(__APPLE__) && __has_include("/opt/homebrew/opt/mariadb/include/mysql/mysql.h")
#include "/opt/homebrew/opt/mariadb/include/mysql/mysql.h"
#define VW_LIBMARIADB "/opt/homebrew/opt/mariadb/lib/libmariadb.dylib"
#endif

#ifdef VW_LIBMARIADB
#include <dlfcn.h>

#define LOAD(name) __typeof__(&name) name = dlsym(lib, #name); \
    if (!name) return vwDatabaseError(error, @"Incompatible MariaDB Connector/C")

static id fetchRows(void *lib, MYSQL_STMT *stmt, MYSQL_RES *metadata, NSString **error) {
    LOAD(mysql_num_fields); LOAD(mysql_fetch_fields); LOAD(mysql_stmt_bind_result);
    LOAD(mysql_stmt_fetch); LOAD(mysql_stmt_fetch_column);
    unsigned count = mysql_num_fields(metadata);
    MYSQL_FIELD *fields = mysql_fetch_fields(metadata);
    if (!count || count > 4096 || !fields) return vwDatabaseError(error, @"Invalid MySQL metadata");
    NSMutableData *bindings = [NSMutableData dataWithLength:count * sizeof(MYSQL_BIND)];
    NSMutableData *storage = [NSMutableData dataWithLength:count * 256];
    MYSQL_BIND *out = bindings.mutableBytes;
    for (unsigned i = 0; i < count; i++) {
        out[i].buffer_type = MYSQL_TYPE_STRING;
        out[i].buffer = (char *)storage.mutableBytes + 256*i;
        out[i].buffer_length = 256;
        out[i].length = &out[i].length_value;
        out[i].is_null = &out[i].is_null_value;
        out[i].error = &out[i].error_value;
    }
    if (mysql_stmt_bind_result(stmt, out)) return vwDatabaseError(error, @"Could not bind MySQL columns");
    NSMutableArray *rows = [NSMutableArray array];
    int status;
    while ((status = mysql_stmt_fetch(stmt)) == 0 || status == MYSQL_DATA_TRUNCATED) {
        NSMutableDictionary *row = [NSMutableDictionary dictionary];
        for (unsigned i = 0; i < count; i++) {
            NSString *key = @(fields[i].name);
            MYSQL_BIND cell = out[i];
            if (cell.is_null_value) { row[key] = NSNull.null; continue; }
            unsigned long n = cell.length_value;
            if (n > 16*1024*1024) return vwDatabaseError(error, @"MySQL field too large");
            NSMutableData *longValue = nil;
            if (n >= cell.buffer_length) {
                longValue = [NSMutableData dataWithLength:n+1];
                cell.buffer = longValue.mutableBytes;
                cell.buffer_length = n+1;
                if (mysql_stmt_fetch_column(stmt, &cell, i, 0))
                    return vwDatabaseError(error, @"Could not read MySQL field");
            }
            NSString *s = vwText(longValue ? longValue.bytes : cell.buffer, n);
            enum enum_field_types t = fields[i].type;
            BOOL integer = t == MYSQL_TYPE_TINY || t == MYSQL_TYPE_SHORT || t == MYSQL_TYPE_INT24 ||
                           t == MYSQL_TYPE_LONG || t == MYSQL_TYPE_LONGLONG;
            id value = vwScalar(s, integer, t == MYSQL_TYPE_FLOAT || t == MYSQL_TYPE_DOUBLE);
            if (!value) return vwDatabaseError(error, @"Unsupported MySQL column value");
            row[key] = value;
        }
        [rows addObject:row];
    }
    return status == MYSQL_NO_DATA ? rows : vwDatabaseError(error, @"Could not fetch MySQL rows");
}

static id statement(void *lib, MYSQL_STMT *stmt, NSString *sql, NSArray *values, BOOL read, NSString **error) {
    LOAD(mysql_stmt_prepare); LOAD(mysql_stmt_param_count); LOAD(mysql_stmt_bind_param);
    LOAD(mysql_stmt_execute); LOAD(mysql_stmt_result_metadata); LOAD(mysql_free_result);
    LOAD(mysql_stmt_affected_rows); LOAD(mysql_stmt_errno);
    MYSQL_BIND args[128] = {0};
    for (NSUInteger i = 0; i < values.count; i++) {
        id value = values[i];
        if (value == NSNull.null) { args[i].buffer_type = MYSQL_TYPE_NULL; continue; }
        args[i].buffer_type = MYSQL_TYPE_STRING;
        args[i].buffer = (void *)[value UTF8String];
        args[i].buffer_length = [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
        args[i].length = &args[i].buffer_length;
    }
    if (mysql_stmt_prepare(stmt, sql.UTF8String, [sql lengthOfBytesUsingEncoding:NSUTF8StringEncoding]) ||
        mysql_stmt_param_count(stmt) != values.count ||
        (values.count && mysql_stmt_bind_param(stmt, args)) || mysql_stmt_execute(stmt))
        return vwDatabaseError(error, [NSString stringWithFormat:@"MySQL query failed (%u)", mysql_stmt_errno(stmt)]);
    if (!read) return @(mysql_stmt_affected_rows(stmt));
    MYSQL_RES *metadata = mysql_stmt_result_metadata(stmt);
    if (!metadata) return vwDatabaseError(error, @"Missing MySQL metadata");
    id result = fetchRows(lib, stmt, metadata, error);
    mysql_free_result(metadata);
    return result;
}

id vwMariaDB(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error) {
    static void *lib;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        lib = dlopen(VW_LIBMARIADB, RTLD_LOCAL | RTLD_NOW);
    });
    if (!lib) return vwDatabaseError(error, @"Could not open MariaDB Connector/C");
    LOAD(mysql_init); LOAD(mysql_options); LOAD(mysql_real_connect); LOAD(mysql_close);
    LOAD(mysql_stmt_init); LOAD(mysql_stmt_close);
    LOAD(mysql_ping); LOAD(mysql_get_ssl_cipher);
    MYSQL *db = connection.handle;
    if (db && connection.fresh && mysql_ping(db)) {
        [connection close];
        db = NULL;
    }
    if (!db) {
        NSURLComponents *url = [NSURLComponents componentsWithString:connection.database];
        if (!url.host.length || !url.user.length || url.path.length < 2 ||
            (url.port && (url.port.intValue < 1 || url.port.intValue > 65535)))
            return vwDatabaseError(error, @"Expected mysql://user@host/database");
        NSString *socket = nil;
        for (NSURLQueryItem *item in url.queryItems) {
            if (![item.name isEqual:@"socket"] || ![item.value hasPrefix:@"/"] || ![url.host isEqual:@"localhost"])
                return vwDatabaseError(error, @"Invalid MySQL socket option");
            socket = item.value;
        }
        db = mysql_init(NULL);
        if (!db) return vwDatabaseError(error, @"Could not initialize MySQL client");
        unsigned int timeout = 4;
        my_bool verify = 1;
        BOOL remote = ![@[@"localhost", @"127.0.0.1", @"::1"] containsObject:url.host];
        if (mysql_options(db, MYSQL_OPT_CONNECT_TIMEOUT, &timeout) ||
            mysql_options(db, MYSQL_OPT_READ_TIMEOUT, &timeout) ||
            mysql_options(db, MYSQL_OPT_WRITE_TIMEOUT, &timeout) ||
            mysql_options(db, MYSQL_SET_CHARSET_NAME, "utf8mb4") ||
            (remote && (mysql_options(db, MYSQL_OPT_SSL_ENFORCE, &verify) ||
                        mysql_options(db, MYSQL_OPT_SSL_VERIFY_SERVER_CERT, &verify))) ||
            !mysql_real_connect(db, url.host.UTF8String, url.user.UTF8String, url.password.UTF8String,
                               [url.path substringFromIndex:1].UTF8String, url.port.unsignedIntValue,
                               socket.fileSystemRepresentation, CLIENT_FOUND_ROWS) ||
            (remote && !mysql_get_ssl_cipher(db))) {
            mysql_close(db);
            return vwDatabaseError(error, @"MySQL connection failed");
        }
        connection.handle = db;
        connection.releaseHandle = ^{ mysql_close(db); };
    }
    // Oracle MySQL rejects savepoints in the prepared statement protocol.
    // These are framework-generated control strings with no user bindings.
    if (!values.count && ([sql isEqual:@"START TRANSACTION"] || [sql isEqual:@"COMMIT"] ||
        [sql isEqual:@"ROLLBACK"] || [sql hasPrefix:@"SAVEPOINT vw_"] ||
        [sql hasPrefix:@"ROLLBACK TO SAVEPOINT vw_"] || [sql hasPrefix:@"RELEASE SAVEPOINT vw_"])) {
        LOAD(mysql_real_query);
        if (mysql_real_query(db, sql.UTF8String, strlen(sql.UTF8String)))
            return vwDatabaseError(error, @"MySQL transaction command failed");
        return @0;
    }
    MYSQL_STMT *stmt = mysql_stmt_init(db);
    if (!stmt) return vwDatabaseError(error, @"Could not initialize MySQL statement");
    id result = statement(lib, stmt, sql, values, read, error);
    mysql_stmt_close(stmt);
    return result;
}
#else
id vwMariaDB(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error) {
#ifdef __linux__
    return vwDatabaseError(error, @"Install libmariadb-dev and rebuild to enable MySQL");
#else
    return vwDatabaseError(error, @"Install Homebrew mariadb and rebuild to enable MySQL");
#endif
}
#endif
