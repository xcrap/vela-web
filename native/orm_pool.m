#import "orm_pool.h"
#import "db_async.h"
#include <stdlib.h>

// A worker runs one synchronous statement at a time. Cache inactive sessions
// locally, never share a handle with a future, a child or another thread.
@interface VWReadRoute : NSObject
@property(copy) NSString *reader;
@property BOOL sticky, pinned;
@end
@implementation VWReadRoute
@end

@interface VWSessionPool : NSObject
@property NSUInteger limit;
@property(strong) NSMutableArray<VWConnection *> *idle;
@property(strong) NSMutableDictionary<NSString *, VWReadRoute *> *routes;
@end
@implementation VWSessionPool
@end

static NSString *const writtenKey = @"vela.orm.written";
static NSString *const poolKey = @"vela.orm.pool";

static VWSessionPool *current(void) {
    return NSThread.currentThread.threadDictionary[poolKey];
}

static void trim(VWSessionPool *pool, NSUInteger reserved) {
    while (pool.idle.count && pool.idle.count + reserved > pool.limit) {
        [pool.idle.firstObject close];
        [pool.idle removeObjectAtIndex:0];
    }
}

void vwResetPool(void) {
    VWSessionPool *pool = current();
    for (VWConnection *session in pool.idle) [session close];
    [NSThread.currentThread.threadDictionary removeObjectForKey:poolKey];
    [NSThread.currentThread.threadDictionary removeObjectForKey:writtenKey];
}

void vwPark(VWConnection *session) {
    if (!session) return;
    VWSessionPool *pool = current();
    if (!pool || pool.limit < 2 || !session.handle || session.failed || session.depth ||
        [session.database isEqual:@":memory:"]) {
        [session close];
        return;
    }
    session.fresh = YES;
    session.statements = 0;
    session.lookups = nil;
    session.observed = nil;
    session.events = nil;
    [pool.idle addObject:session];
    trim(pool, 1);
}

static int driver(NSString *dsn) {
    if (![dsn isKindOfClass:NSString.class] || !dsn.length ||
        [dsn lengthOfBytesUsingEncoding:NSUTF8StringEncoding] > 8192 ||
        strlen(dsn.UTF8String) != [dsn lengthOfBytesUsingEncoding:NSUTF8StringEncoding]) return -1;
    if ([dsn hasPrefix:@"postgresql://"] || [dsn hasPrefix:@"postgres://"]) return 1;
    if ([dsn hasPrefix:@"mysql://"] || [dsn hasPrefix:@"mariadb://"]) return 2;
    return [dsn containsString:@"://"] ? -1 : 0;
}

VWConnection *vwCheckout(NSString *database, VWConnection *previous, NSString **error) {
    int kind = driver(database);
    if (kind < 0) return vwDatabaseError(error, @"Expected SQLite path, postgresql:// or mysql://");
    VWSessionPool *pool = current();
    VWConnection *session = nil;
    for (NSUInteger i = 0; i < pool.idle.count; i++) {
        if ([pool.idle[i].database isEqual:database]) {
            session = pool.idle[i];
            [pool.idle removeObjectAtIndex:i];
            break;
        }
    }
    if (previous) vwPark(previous);
    else trim(pool, 2); // replica plus its writer
    if (!session) {
        session = [VWConnection new];
        session.database = database;
        session.postgres = kind == 1;
        session.mysql = kind == 2;
    }
    return session;
}

NSString *vwEndpoint(NSString *writer, BOOL read) {
    if (!read) NSThread.currentThread.threadDictionary[writtenKey] = @YES;
    VWReadRoute *route = current().routes[writer];
    if (!route) return writer;
    // A failed or cancelled write can have reached the server. Conservatively
    // pin on submission, even when the caller never consumes the result.
    if (!read && route.sticky) route.pinned = YES;
    return read && !route.pinned ? route.reader : writer;
}

static VWSessionPool *openPool(void) {
    VWSessionPool *pool = current();
    if (!pool) {
        pool = [VWSessionPool new];
        pool.limit = 2;
        pool.idle = [NSMutableArray array];
        pool.routes = [NSMutableDictionary dictionary];
        NSThread.currentThread.threadDictionary[poolKey] = pool;
    }
    return pool;
}

vx_result vx_ext_ormPool(uint64_t size) {
    if (!size || size > 16 || VWTransactionActive() || vx_ext_dbPending())
        return vx_error("Choose a pool of 1 to 16 sessions before starting database work");
    VWSessionPool *pool = openPool();
    if (size < 2 && pool.routes.count) return vx_error("Replicas need two sessions");
    pool.limit = size;
    trim(pool, 1);
    return vx_ok("", 0);
}

vx_result vx_ext_ormRoute(const char *dsn, const char *json, uint64_t mode) {
    if (mode > 2 || !*dsn || vx_len(dsn) != strlen(dsn) || vx_len(dsn) > 8192 ||
        vx_len(json) > 131072 || vx_len(json) != strlen(json))
        return vx_error("Invalid read route");
    NSString *writer = @(dsn);
    VWSessionPool *pool = current();
    if (mode == 2) {
        VWReadRoute *route = pool.routes[writer];
        if (!route) return vx_error("No read route for this writer");
        route.pinned = YES;
        return vx_ok("", 0);
    }
    if (VWTransactionActive() || vx_ext_dbPending() || NSThread.currentThread.threadDictionary[writtenKey] ||
        pool.routes.count >= 16 || pool.routes[writer])
        return vx_error("Register each read route once before starting database work");
    int kind = driver(writer);
    NSArray *readers = vwParse(@(json));
    if (kind < 0 || [writer isEqual:@":memory:"] || ![readers isKindOfClass:NSArray.class] ||
        !readers.count || readers.count > 16) return vx_error("Expected 1 to 16 replicas");
    for (NSString *reader in readers) {
        if (driver(reader) != kind || [reader isEqual:@":memory:"] || [reader isEqual:writer])
            return vx_error("Expected another database using the same driver");
    }
    if (!pool) pool = openPool();
    if (pool.limit < 2) return vx_error("Replicas need two sessions");
    VWReadRoute *route = [VWReadRoute new];
    route.sticky = mode == 1;
    // Pin one replica per request so pagination and eager loads share it.
    route.reader = readers[arc4random_uniform((uint32_t)readers.count)];
    pool.routes[writer] = route;
    return vx_ok("", 0);
}

// A page stream can span a later write. Keep its boundary and all pages on
// the same writer, including when a sticky route was registered earlier.
vx_result vx_ext_ormStreamWriter(const char *dsn) {
    if (!*dsn || vx_len(dsn) != strlen(dsn) || vx_len(dsn) > 8192)
        return vx_error("Invalid stream database");
    NSThread.currentThread.threadDictionary[writtenKey] = @YES;
    current().routes[@(dsn)].pinned = YES;
    return vx_ok("", 0);
}
