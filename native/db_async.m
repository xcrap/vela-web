#import "orm_pool.h"
#import "db_async.h"
#include <errno.h>
#include <time.h>
#include <unistd.h>

uint64_t VWDBNow(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

@implementation VWDBTask
- (void)advance:(short)events { self.error = @"Missing asynchronous driver"; }
- (void)stop {}
- (BOOL)done { return self.error || self.output; }
- (BOOL)append:(NSDictionary *)row {
    if (!_rows) _rows = [NSMutableData data];
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:row options:0 error:NULL];
    if (!encoded || _count >= VWDBRows || _rows.length + encoded.length + 2 > VWDBBytes) {
        self.error = @"Database result too large or invalid";
        return NO;
    }
    [_rows appendBytes:_count++ ? "," : "[" length:1];
    [_rows appendData:encoded];
    return YES;
}
- (void)finish {
    if (!_rows) _rows = [NSMutableData dataWithBytes:"[" length:1];
    [_rows appendBytes:"]" length:1];
    _output = _rows;
}
- (void)changed:(uint64_t)count {
    _output = [@(count).stringValue dataUsingEncoding:NSUTF8StringEncoding];
}
@end

static NSString *const context = @"vela.db.tasks";
// Keep reactor keys for database operations separate from small job IDs.
static _Thread_local uint64_t serial = UINT64_C(1) << 48;
static _Thread_local pid_t owner;
static NSMutableArray<VWDBTask *> *tasks(void) {
    // A provider fork must never reap or signal its parent's SQLite children.
    if (owner != getpid()) {
        [NSThread.currentThread.threadDictionary removeObjectForKey:context];
        owner = getpid();
    }
    return NSThread.currentThread.threadDictionary[context];
}

void VWDBReset(void) {
    for (VWDBTask *task in tasks()) [task stop];
    [NSThread.currentThread.threadDictionary removeObjectForKey:context];
}

static vx_result number(uint64_t n) {
    const char *value = @(n).stringValue.UTF8String;
    return vx_ok(value, strlen(value));
}

static BOOL plain(id s) {
    return [s isKindOfClass:NSString.class] &&
        strlen([s UTF8String]) == [s lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
}

static VWDBTask *lookup(uint64_t key) {
    for (VWDBTask *t in tasks()) if (t.ticket == key) return t;
    return nil;
}

uint64_t vx_ext_dbPending(void) { return tasks().count; }
uint64_t vx_ext_dbClock(void) { return VWDBNow(); }

uint64_t vx_ext_dbLive(uint64_t key) {
    VWDBTask *t = lookup(key);
    return !t ? 0 : t.reactor ? 2 : 1;
}

// A single advance can decode a whole SQLite response or several server rows.
// Check the deadline again after decoding, before publishing a result.
static void advance(VWDBTask *task, short events) {
    if (VWDBNow() < task.deadline) {
        @autoreleasepool { [task advance:events]; }
    }
    if (VWDBNow() >= task.deadline) task.error = @"Database deadline expired";
    if (task.done) [task stop];
}

vx_result vx_ext_dbSubmit(const char *dsn, const char *sql, const char *values, uint64_t read, uint64_t ms) {
    if (!ms || ms > 30000 || !*dsn || !*sql || read > 1 || vx_len(dsn) > 8192 ||
        vx_len(sql) > 65536 || vx_len(values) > 262144 || vx_len(dsn) != strlen(dsn) ||
        vx_len(sql) != strlen(sql) || vx_len(values) != strlen(values))
        return vx_error("Invalid database task");
    NSArray *bindings = vwParse(@(values));
    NSString *error = nil;
    VWDBTask *task = VWDBStatement(vwEndpoint(@(dsn), read), @(sql), bindings, read, &error);
    if (!task) return vx_error(error.UTF8String);
    return VWDBSubmit(task, ms);
}

VWDBTask *VWDBStatement(NSString *name, NSString *sql, NSArray *bindings, BOOL read, NSString **error) {
    if (!name.length || !sql.length || !plain(name) || !plain(sql) ||
        [name lengthOfBytesUsingEncoding:NSUTF8StringEncoding] > 8192 ||
        [sql lengthOfBytesUsingEncoding:NSUTF8StringEncoding] > 65536)
        return vwDatabaseError(error, @"Invalid database statement");
    if (![bindings isKindOfClass:NSArray.class] || bindings.count > 128)
        return vwDatabaseError(error, @"Expected at most 128 text or null bindings");
    NSUInteger bytes = 0;
    for (id v in bindings) {
        if (v == NSNull.null) continue;
        if (!plain(v)) return vwDatabaseError(error, @"Expected a text or null binding");
        bytes += [v lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
        if (bytes > 262144) return vwDatabaseError(error, @"Database bindings too large");
    }
    VWDBTask *task = nil;
    if ([name hasPrefix:@"postgresql://"] || [name hasPrefix:@"postgres://"]) task = VWDBPostgres();
    else if ([name hasPrefix:@"mysql://"] || [name hasPrefix:@"mariadb://"]) task = VWDBMySQL();
    else if (![name containsString:@"://"] && ![name isEqual:@":memory:"]) task = VWDBFile();
    if (!task) return vwDatabaseError(error, @"Unsupported database or missing asynchronous driver");
    task.database = name;
    task.sql = sql;
    task.values = bindings;
    task.read = read;
    task.fd = -1;
    return task;
}

vx_result VWDBSubmit(VWDBTask *task, uint64_t ms) {
    if (!ms || ms > 30000) return vx_error("Invalid database deadline");
    if (tasks().count >= VWDBSlots) return vx_error("Too many outstanding database tasks");
    if (VWTransactionActive()) return vx_error("Database futures require an independent session");
    task.ticket = ++serial;
    task.deadline = VWDBNow() + ms;
    if (!tasks()) NSThread.currentThread.threadDictionary[context] = [NSMutableArray array];
    [tasks() addObject:task];
    advance(task, 0);
    return number(task.ticket);
}

// The selected task may finish last. Always drive sibling connections, even
// when awaiting one ticket, so a slow query cannot starve the others.
static uint64_t drive(uint64_t selected, uint64_t until) {
    NSArray<VWDBTask *> *all = tasks();
    if (!all.count) return 0;
    for (;;) {
        struct pollfd fds[VWDBSlots];
        uint64_t now = VWDBNow(), wake = until;
        for (NSUInteger i = 0; i < all.count; i++) {
            VWDBTask *t = all[i];
            if (t.reactor) { fds[i] = (struct pollfd){-1, 0, 0}; continue; }
            if (t.done && (!selected || selected == t.ticket)) return t.ticket;
            fds[i] = (struct pollfd){t.done ? -1 : t.fd, t.events, 0};
            if (t.done) continue;
            wake = MIN(wake, t.deadline);
            if (t.wake) wake = MIN(wake, t.wake);
        }
        int rc = poll(fds, all.count, wake > now ? (int)(wake - now) : 0);
        if (rc < 0 && errno == EINTR) continue;
        uint64_t ready = 0;
        for (NSUInteger i = 0; i < all.count; i++) {
            VWDBTask *t = all[i];
            if (t.done || t.reactor) continue;
            now = VWDBNow();
            if (rc < 0 || (fds[i].revents & POLLNVAL)) {
                t.error = @"Database poll failed";
                [t stop];
            } else if (t.deadline <= now || fds[i].revents || (t.wake && t.wake <= now)) {
                advance(t, fds[i].revents);
            }
            if (t.done && !ready && (!selected || selected == t.ticket)) ready = t.ticket;
        }
        // A sibling may have spent the remainder of this step decoding rows.
        // An await must still expire and stop its target before consuming it.
        if (ready || !until || (!selected && now >= until)) return ready;
    }
}

// A targeted zero-time poll must not get stuck behind a completed sibling.
uint64_t vx_ext_dbReady(uint64_t key) {
    VWDBTask *task = lookup(key);
    if (!task || task.reactor) return 0;
    return drive(key, 0) == key;
}

vx_result vx_ext_dbStep(uint64_t ms) {
    if (ms > 30000) return vx_error("Invalid database step");
    for (VWDBTask *t in tasks())
        if (t.reactor) return vx_error("Advance watched tasks with their reactor");
    return number(drive(0, VWDBNow() + ms));
}

vx_result vx_ext_dbTake(uint64_t key) {
    VWDBTask *t = lookup(key);
    if (!t) return vx_error("Unknown database ticket");
    if (t.reactor) return vx_error("Await or cancel through the registered reactor");
    drive(key, t.deadline);
    [tasks() removeObjectIdenticalTo:t];
    if (t.error) return vx_error(t.error.UTF8String);
    if (!t.output) return vx_error("Missing database result");
    return vx_ok(t.output.bytes, t.output.length);
}

vx_result vx_ext_dbDrop(uint64_t key) {
    VWDBTask *t = lookup(key);
    if (!t) return vx_error("Unknown database ticket");
    if (t.reactor) return vx_error("Await or cancel through the registered reactor");
    [t stop];
    [tasks() removeObjectIdenticalTo:t];
    return vx_ok("", 0);
}

#ifdef VX_NET_WATCH_FD
// A compiler with this ABI can suspend on a duplicate of the driver socket.
// The reactor never performs I/O on the duplicate. Recheck readiness after
// every wake, including timer expiration and transport errors.
#if defined(__APPLE__)
// The Web host links all adapters, even when the application contains no
// extern calls. The actual reactor runtime supplies the strong definition.
__attribute__((weak, noinline))
vx_count vx_net_watch_fd(vx_socket *slot, int fd) {
    (void)slot;
    (void)fd;
    return (vx_count){0, vx_error("Socket runtime unavailable").error};
}
#else
#pragma weak vx_net_watch_fd
#endif
vx_count vx_ext_dbWatch(vx_socket *slot, uint64_t id) {
    VWDBTask *task = lookup(id);
#ifdef __APPLE__
    if (!task || task.done || task.fd < 0)
#else
    if (!vx_net_watch_fd || !task || task.done || task.fd < 0)
#endif
        return (vx_count){0, vx_error("Missing database descriptor").error};
    return vx_net_watch_fd(slot, task.fd);
}

uint64_t vx_ext_dbInterest(uint64_t id) {
    VWDBTask *task = lookup(id);
    if (!task || task.reactor) return 0;
    if (task.done) return 1;
    if (task.fd < 0 || !task.events) return 2;
    return (task.events & POLLOUT) ? 4 : 3;
}

uint64_t vx_ext_dbWait(uint64_t id) {
    VWDBTask *task = lookup(id);
    if (!task || task.done) return 0;
    uint64_t now = VWDBNow(), until = task.deadline;
    if (task.wake) until = MIN(until, task.wake);
    return until <= now ? 0 : until - now;
}

void vx_ext_dbArm(uint64_t id, uint64_t reactor) {
    lookup(id).reactor = reactor;
}

uint64_t vx_ext_dbOwner(uint64_t id) {
    return lookup(id).reactor;
}

void vx_ext_dbAdvance(uint64_t id) {
    VWDBTask *task = lookup(id);
    if (!task || !task.reactor) return;
    task.reactor = 0;
    if (task.done) return;
    uint64_t now = VWDBNow();
    struct pollfd fd = {task.fd, task.events, 0};
    int status = poll(&fd, 1, 0);
    if ((status < 0 && errno != EINTR) || (fd.revents & POLLNVAL)) {
        task.error = @"Database poll failed";
        [task stop];
    } else if (task.deadline <= now || status > 0 || (task.wake && task.wake <= now)) {
        advance(task, fd.revents);
    }
}
#endif
