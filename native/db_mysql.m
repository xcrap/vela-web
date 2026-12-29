#import "db_async.h"
#include <dlfcn.h>
#include <sys/socket.h>

#if defined(__linux__) && __has_include(<mariadb/mysql.h>)
#include <mariadb/mysql.h>
#define VW_MY_ASYNC "libmariadb.so.3"
#elif defined(__APPLE__) && __has_include("/opt/homebrew/opt/mariadb/include/mysql/mysql.h")
#include "/opt/homebrew/opt/mariadb/include/mysql/mysql.h"
#define VW_MY_ASYNC "/opt/homebrew/opt/mariadb/lib/libmariadb.dylib"
#endif

#ifdef VW_MY_ASYNC
#define MY_API(F) F(mysql_init) F(mysql_options) F(mysql_get_socket) F(mysql_get_timeout_value_ms) \
    F(mysql_real_connect_start) F(mysql_real_connect_cont) F(mysql_get_ssl_cipher) F(mysql_close) \
    F(mysql_stmt_init) F(mysql_stmt_prepare_start) F(mysql_stmt_prepare_cont) F(mysql_stmt_param_count) \
    F(mysql_stmt_bind_param) F(mysql_stmt_execute_start) F(mysql_stmt_execute_cont) F(mysql_stmt_affected_rows) \
    F(mysql_stmt_result_metadata) F(mysql_num_fields) F(mysql_fetch_fields) F(mysql_stmt_bind_result) \
    F(mysql_stmt_fetch_start) F(mysql_stmt_fetch_cont) F(mysql_stmt_fetch_column) F(mysql_free_result) F(mysql_stmt_close)
#define DECLARE(f) static __typeof__(&f) vw##f;
MY_API(DECLARE)

@interface VWMySQLTask : VWDBTask {
    MYSQL *db, *connection;
    MYSQL_STMT *stmt;
    MYSQL_RES *meta;
    MYSQL_FIELD *fields;
    MYSQL_BIND args[128], *columns;
    NSMutableData *bindings, *cells;
    unsigned width;
    int wait, result;
    BOOL remote;
    NSURLComponents *url;
    NSData *socketPath, *schema, *host, *user, *password, *statement;
    NSMutableArray<NSData *> *parameters;
    enum { Connecting, Preparing, Executing, Fetching } phase;
}
@end

VWDBTask *VWDBMySQL(void) {
    static BOOL available;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        void *lib = dlopen(VW_MY_ASYNC, RTLD_LOCAL | RTLD_NOW);
        if (!lib) return;
#define LOAD(f) if (!(vw##f = dlsym(lib, #f))) return;
        MY_API(LOAD)
        available = YES;
    });
    return available ? [VWMySQLTask new] : nil;
}

@implementation VWMySQLTask
- (void)stop {
    if (!db) return;
    // No unread result or failed write is ever reused. Wake any outstanding
    // fetch before the connector frees its statement and connection.
    int fd = vwmysql_get_socket(db);
    if (fd >= 0 && (!self.output || self.error)) shutdown(fd, SHUT_RDWR);
    if (meta) vwmysql_free_result(meta);
    if (stmt) vwmysql_stmt_close(stmt);
    vwmysql_close(db);
    db = NULL;
    self.fd = -1;
}

// A start/continue call may resume after an autorelease pool has drained.
// Retain the actual byte storage until the connector releases its statement.
static NSData *cstring(NSString *value) {
    if (!value) return nil;
    const char *s = value.UTF8String;
    return [NSData dataWithBytes:s length:strlen(s) + 1];
}

- (BOOL)open {
    url = [NSURLComponents componentsWithString:self.database];
    if (!url.host.length || !url.user.length || url.path.length < 2 ||
        (url.port && (url.port.intValue < 1 || url.port.intValue > 65535))) return NO;
    // Connector/C may retain these arguments across start/continue calls.
    host = cstring(url.host);
    user = cstring(url.user);
    password = cstring(url.password);
    schema = cstring([url.path substringFromIndex:1]);
    statement = cstring(self.sql);
    for (NSURLQueryItem *item in url.queryItems) {
        if (![item.name isEqual:@"socket"] || ![item.value hasPrefix:@"/"] ||
            ![url.host isEqual:@"localhost"] || socketPath) return NO;
        socketPath = cstring(item.value);
    }
    remote = ![@[@"localhost", @"127.0.0.1", @"::1"] containsObject:url.host];
    unsigned timeout = 4;
    my_bool verify = 1;
    db = vwmysql_init(NULL);
    return db && !vwmysql_options(db, MYSQL_OPT_NONBLOCK, NULL) &&
        !vwmysql_options(db, MYSQL_OPT_CONNECT_TIMEOUT, &timeout) &&
        !vwmysql_options(db, MYSQL_SET_CHARSET_NAME, "utf8mb4") &&
        (!self.read || !vwmysql_options(db, MYSQL_INIT_COMMAND, "SET SESSION TRANSACTION READ ONLY")) &&
        (!remote || (!vwmysql_options(db, MYSQL_OPT_SSL_ENFORCE, &verify) &&
                     !vwmysql_options(db, MYSQL_OPT_SSL_VERIFY_SERVER_CERT, &verify)));
}

- (BOOL)bindInput {
    if (vwmysql_stmt_param_count(stmt) != self.values.count) return NO;
    parameters = [NSMutableArray array];
    NSUInteger i = 0;
    for (id value in self.values) {
        MYSQL_BIND *b = &args[i++];
        if (value == NSNull.null) { b->buffer_type = MYSQL_TYPE_NULL; continue; }
        b->buffer_type = MYSQL_TYPE_STRING;
        NSData *bytes = cstring(value);
        [parameters addObject:bytes];
        b->buffer = (void *)bytes.bytes;
        b->buffer_length = bytes.length - 1;
        b->length = &b->buffer_length;
    }
    return !i || !vwmysql_stmt_bind_param(stmt, args);
}

- (BOOL)bindOutput {
    meta = vwmysql_stmt_result_metadata(stmt);
    if (!meta || !(fields = vwmysql_fetch_fields(meta))) return NO;
    width = vwmysql_num_fields(meta);
    if (!width || width > 4096) return NO;
    bindings = [NSMutableData dataWithLength:width * sizeof(MYSQL_BIND)];
    cells = [NSMutableData dataWithLength:width * 256];
    columns = bindings.mutableBytes;
    for (unsigned i = 0; i < width; ++i) {
        MYSQL_BIND *b = columns + i;
        b->buffer_type = MYSQL_TYPE_STRING;
        b->buffer = (char *)cells.mutableBytes + i * 256;
        b->buffer_length = 256;
        b->length = &b->length_value;
        b->is_null = &b->is_null_value;
        b->error = &b->error_value;
    }
    return !vwmysql_stmt_bind_result(stmt, columns);
}

- (BOOL)row {
    NSMutableDictionary *row = [NSMutableDictionary dictionary];
    for (unsigned i = 0; i < width; ++i) {
        NSString *name = @(fields[i].name);
        MYSQL_BIND b = columns[i];
        if (b.is_null_value) { row[name] = NSNull.null; continue; }
        unsigned long n = b.length_value;
        if (n > VWDBBytes) return NO;
        NSMutableData *longCell = nil;
        if (n >= b.buffer_length) {
            longCell = [NSMutableData dataWithLength:n+1];
            b.buffer = longCell.mutableBytes;
            b.buffer_length = n+1;
            if (vwmysql_stmt_fetch_column(stmt, &b, i, 0)) return NO;
        }
        enum enum_field_types type = fields[i].type;
        BOOL integer = type == MYSQL_TYPE_TINY || type == MYSQL_TYPE_SHORT || type == MYSQL_TYPE_INT24 ||
                       type == MYSQL_TYPE_LONG || type == MYSQL_TYPE_LONGLONG;
        id value = vwScalar(vwText(longCell ? longCell.bytes : b.buffer, n), integer,
                            type == MYSQL_TYPE_FLOAT || type == MYSQL_TYPE_DOUBLE);
        if (!value) return NO;
        row[name] = value;
    }
    return [self append:row];
}

- (void)advance:(short)events {
    int ready = 0;
    if (events & (POLLIN|POLLHUP|POLLERR)) ready |= MYSQL_WAIT_READ;
    if (events & (POLLOUT|POLLERR)) ready |= MYSQL_WAIT_WRITE;
    if (events & POLLPRI) ready |= MYSQL_WAIT_EXCEPT;
    if (self.wake && self.wake <= VWDBNow()) ready |= MYSQL_WAIT_TIMEOUT;
    self.wake = 0;
    if (!db && ![self open]) { self.error = @"MySQL connection unavailable"; return; }
    for (int i = 0; i < 64; i++) {
        switch (phase) {
            case Connecting:
                wait = wait ? vwmysql_real_connect_cont(&connection, db, ready) :
                    vwmysql_real_connect_start(&connection, db, host.bytes, user.bytes,
                        password.bytes, schema.bytes, url.port.unsignedIntValue,
                        socketPath.bytes, CLIENT_FOUND_ROWS);
                break;
            case Preparing:
                wait = wait ? vwmysql_stmt_prepare_cont(&result, stmt, ready) :
                    vwmysql_stmt_prepare_start(&result, stmt, statement.bytes, statement.length - 1);
                break;
            case Executing:
                wait = wait ? vwmysql_stmt_execute_cont(&result, stmt, ready) :
                    vwmysql_stmt_execute_start(&result, stmt);
                break;
            case Fetching:
                wait = wait ? vwmysql_stmt_fetch_cont(&result, stmt, ready) :
                    vwmysql_stmt_fetch_start(&result, stmt);
                break;
        }
        if (wait) {
            self.fd = vwmysql_get_socket(db);
            self.events = ((wait & MYSQL_WAIT_READ) ? POLLIN : 0) | ((wait & MYSQL_WAIT_WRITE) ? POLLOUT : 0) |
                          ((wait & MYSQL_WAIT_EXCEPT) ? POLLPRI : 0);
            if (wait & MYSQL_WAIT_TIMEOUT) self.wake = VWDBNow() + vwmysql_get_timeout_value_ms(db);
            if (self.fd < 0 && !self.wake) self.error = @"Invalid MySQL descriptor";
            return;
        }
        if (phase == Connecting) {
            if (!connection || (remote && !vwmysql_get_ssl_cipher(db)) || !(stmt = vwmysql_stmt_init(db))) {
                self.error = @"MySQL connection failed"; return;
            }
            phase = Preparing;
        } else if (phase == Preparing) {
            if (result || ![self bindInput]) { self.error = @"MySQL preparation failed"; return; }
            phase = Executing;
        } else if (phase == Executing) {
            if (result) { self.error = @"MySQL query failed"; return; }
            if (!self.read) {
                uint64_t count = vwmysql_stmt_affected_rows(stmt);
                if (count == UINT64_MAX) self.error = @"Expected a MySQL write";
                else [self changed:count];
                return;
            }
            if (![self bindOutput]) { self.error = @"Invalid MySQL result"; return; }
            phase = Fetching;
        } else if (result == MYSQL_NO_DATA) {
            [self finish]; return;
        } else if ((result && result != MYSQL_DATA_TRUNCATED) || ![self row]) {
            if (!self.error) self.error = @"Invalid MySQL row";
            return;
        }
    }
    self.wake = VWDBNow();
}
@end
#else
VWDBTask *VWDBMySQL(void) { return nil; }
#endif
