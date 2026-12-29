#import "broker.h"
#import "pusher.h"
#import "inspect.h"
#include <arpa/inet.h>
#include <fcntl.h>
#include <poll.h>
#include "web_spawn.h"
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

// No fork after Foundation has initialized. Workers get a private control socket
// and null standard streams. They never inherit a listener or a client socket.
enum { control = 3, maxWorkers = 32, maxPacket = 16 * 1024 * 1024 };
typedef struct { pid_t pid; int fd, served; BOOL busy; } Worker;
static Worker pool[maxWorkers];
static int size, timeout, lifetime;
static dispatch_semaphore_t available;
static NSObject *lock;
static char executable[PATH_MAX];
static BOOL insideWorker;

static uint64_t now(void) { return clock_gettime_nsec_np(CLOCK_MONOTONIC); }

// One absolute deadline includes both directions and any nested broadcasts.
static BOOL transfer(int fd, void *data, size_t count, BOOL sending, uint64_t deadline) {
    struct pollfd p = {.fd = fd, .events = sending ? POLLOUT : POLLIN};
    while (count) {
        uint64_t start = now();
        if (deadline && start >= deadline) return NO;
        int ms = deadline ? (int)((deadline - start + 999999) / 1000000) : -1;
        int ready = poll(&p, 1, ms);
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0) return NO;
        ssize_t n = sending ? send(fd, data, count, MSG_DONTWAIT) : recv(fd, data, count, MSG_DONTWAIT);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) continue;
        if (n <= 0) return NO;
        count -= n;
        data = (uint8_t *)data + n;
    }
    return YES;
}

static BOOL put(int fd, NSDictionary *message, uint64_t deadline) {
    NSData *payload = [NSPropertyListSerialization dataWithPropertyList:message
        format:NSPropertyListBinaryFormat_v1_0 options:0 error:NULL];
    if (!payload.length || payload.length > maxPacket) return NO;
    uint32_t length = htonl((uint32_t)payload.length);
    return transfer(fd, &length, sizeof length, YES, deadline) &&
           transfer(fd, (void *)payload.bytes, payload.length, YES, deadline);
}

static NSDictionary *get(int fd, uint64_t deadline) {
    uint32_t length;
    if (!transfer(fd, &length, sizeof length, NO, deadline)) return nil;
    length = ntohl(length);
    if (!length || length > maxPacket) return nil;
    NSMutableData *payload = [NSMutableData dataWithLength:length];
    if (!transfer(fd, payload.mutableBytes, length, NO, deadline)) return nil;
    id result = [NSPropertyListSerialization propertyListWithData:payload options:0 format:NULL error:NULL];
    return [result isKindOfClass:NSDictionary.class] ? result : nil;
}

BOOL VWWriteUntil(int fd, NSData *bytes, uint64_t deadline) {
    return transfer(fd, (void *)bytes.bytes, bytes.length, YES, deadline);
}

NSDictionary *VWControlCall(NSDictionary *message) {
    if (!insideWorker) return nil;
    if (!put(control, message, 0)) _exit(1);
    NSDictionary *receipt = get(control, 0);
    if (!receipt) _exit(1);
    return receipt;
}

uint64_t VWBroadcast(NSString *channel, NSString *message) {
    if (!insideWorker) return VWPusherRelay(channel, message) ? VWPublish(channel, message) : UINT64_MAX;
    NSDictionary *receipt = VWControlCall(@{@"publish":channel, @"text":message});
    if (!receipt[@"count"]) _exit(1);
    return [receipt[@"count"] unsignedLongLongValue];
}

int VWWorkerMain(void) {
    insideWorker = YES;
    signal(SIGPIPE, SIG_IGN);
    if (fcntl(control, F_SETFD, FD_CLOEXEC)) return 1;
    for (;;) @autoreleasepool {
        NSDictionary *data = get(control, 0);
        if (!data) return 0;
        // A runaway worker must also exit if the supervisor itself is killed.
        alarm([data[@"alarm"] unsignedIntValue]);
        VWRequest *r = [VWRequest new];
        r.fd = -1;
        r.method = data[@"method"];
        r.head = [data[@"head"] boolValue];
        r.target = data[@"target"];
        r.path = data[@"path"];
        r.body = data[@"body"];
        r.state[@"rawBody"] = data[@"rawBody"];
        r.database = data[@"database"];
        r.headers = data[@"headers"];
        r.query = data[@"query"];
        r.uploads = [data[@"uploads"] mutableCopy];
        @try {
            if (VWCallHandler(r) || !r.format || !r.payload) return 1;
            NSMutableDictionary *reply = [@{@"status":@(r.status), @"format":r.format,
                @"body":r.payload, @"headers":r.outgoing} mutableCopy];
            if (r.state[@"events"]) reply[@"events"] = r.state[@"events"];
            if (r.state[@"sql"]) reply[@"sql"] = r.state[@"sql"];
            if (r.binary) reply[@"binary"] = r.binary;
            if (!put(control, reply, 0)) return 1;
        } @catch (NSException *exception) {
            return 1;
        }
        alarm(0);
    }
}

static void retire(Worker *w) {
    if (w->pid <= 0) return;
    close(w->fd);
    kill(w->pid, SIGKILL);
    while (waitpid(w->pid, NULL, 0) < 0 && errno == EINTR) {}
    w->pid = 0;
    w->served = 0;
}

static BOOL launch(Worker *w) {
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return NO;
    posix_spawn_file_actions_t files;
    posix_spawnattr_t attrs;
    if (posix_spawn_file_actions_init(&files)) goto failure;
    if (posix_spawnattr_init(&attrs)) {
        posix_spawn_file_actions_destroy(&files);
        goto failure;
    }
    char *args[] = {executable, "--web-worker", NULL};
    pid_t pid;
    sigset_t defaults;
    sigemptyset(&defaults);
    sigaddset(&defaults, SIGTERM);
    sigaddset(&defaults, SIGINT);
    sigaddset(&defaults, SIGALRM);
    int error = posix_spawnattr_setflags(&attrs, VWSpawnFlags | POSIX_SPAWN_SETSIGDEF) ||
        posix_spawnattr_setsigdefault(&attrs, &defaults) ||
        posix_spawn_file_actions_adddup2(&files, pair[1], control);
    for (int i = 0; i < 3 && !error; i++)
        error = posix_spawn_file_actions_addopen(&files, i, "/dev/null", O_RDWR, 0);
#ifdef __linux__
    if (!error) error = posix_spawn_file_actions_addclosefrom_np(&files, control + 1);
#endif
    if (!error) error = posix_spawn(&pid, executable, &files, &attrs, args, VWEnvironment);
    posix_spawnattr_destroy(&attrs);
    posix_spawn_file_actions_destroy(&files);
    if (error) goto failure;
    close(pair[1]);
    w->pid = pid;
    w->fd = pair[0];
    return YES;
failure:
    close(pair[0]);
    close(pair[1]);
    return NO;
}

static int setting(const char *name, int fallback, int min, int max) {
    const char *s = getenv(name);
    if (!s) return fallback;
    if (VWMatch(@(s), @"[0-9]{1,8}") && atoi(s) >= min && atoi(s) <= max) return atoi(s);
    fprintf(stderr, "%s must be between %d and %d\n", name, min, max);
    return 0;
}

BOOL VWStartPool(void) {
    size = setting("VELA_WORKERS", 4, 1, maxWorkers);
    timeout = setting("VELA_REQUEST_TIMEOUT_MS", 10000, 100, 120000);
    lifetime = setting("VELA_WORKER_REQUESTS", 1000, 1, 1000000);
    if (!size || !timeout || !lifetime) return NO;
    char path[PATH_MAX];
    uint32_t capacity = sizeof path;
    if (VWExecutablePath(path, capacity) || !realpath(path, executable)) return NO;
    lock = [NSObject new];
    available = dispatch_semaphore_create(size);
    for (int i = 0; i < size; i++) {
        if (!launch(&pool[i])) { VWStopPool(); return NO; }
    }
    return YES;
}

void VWStopPool(void) {
    for (int i = 0; i < size; i++) retire(&pool[i]);
}

static int exchange(Worker *w, VWRequest *r, uint64_t deadline) {
    // A worker killed while idle has no in-flight request. Replace it now.
    if (w->pid && waitpid(w->pid, NULL, WNOHANG) == w->pid) {
        close(w->fd);
        w->pid = 0;
        w->served = 0;
    }
    if (!w->pid && !launch(w)) return 503;
    if (!put(w->fd, @{@"method":r.method, @"head":@(r.head), @"target":r.target, @"path":r.path, @"body":r.body, @"database":r.database,
                      @"headers":r.headers, @"query":r.query, @"uploads":r.uploads,
                      @"rawBody":r.state[@"rawBody"] ?: [NSData data],
                      @"alarm":@(timeout / 1000 + 2)}, deadline)) return 500;
    for (;;) @autoreleasepool {
        NSDictionary *reply = get(w->fd, deadline);
        if (!reply) return 500;
        if (reply[@"history"] || reply[@"route"]) {
            if (!VWInspect()) return 500;
            if (reply[@"route"]) r.state[@"route"] = reply[@"route"];
            NSDictionary *snapshot = reply[@"history"] ? @{@"items":VWRecentRequests()} : @{};
            if (!put(w->fd, snapshot, deadline)) return 500;
            continue;
        }
        if (reply[@"log"]) {
            NSString *line = reply[@"log"];
            BOOL valid = [line isKindOfClass:NSString.class] && VWUTF8(line).length <= 4096 &&
                [line rangeOfCharacterFromSet:NSCharacterSet.newlineCharacterSet].location == NSNotFound &&
                [[NSJSONSerialization JSONObjectWithData:VWUTF8(line) options:0 error:NULL]
                    isKindOfClass:NSDictionary.class];
            if (valid && VWInspect()) {
                NSDictionary *log = [NSJSONSerialization JSONObjectWithData:VWUTF8(line) options:0 error:NULL];
                r.state[@"lastLog"] = [NSString stringWithFormat:@"%@ · %@", log[@"level"], log[@"event"]];
            }
            BOOL sent = valid && fprintf(stderr, "%s\n", line.UTF8String) >= 0;
            if (!put(w->fd, @{@"ok":@(sent)}, deadline)) return 500;
            continue;
        }
        if (reply[@"stream"]) {
            if (!VWStreamFrame(r, reply, deadline) || !put(w->fd, @{@"ok":@YES}, deadline)) return 500;
            continue;
        }
        if (reply[@"responseTicket"]) {
            if (!put(w->fd, VWResponseTicket(reply), deadline)) return 500;
            continue;
        }
        if (reply[@"tasks"]) {
            uint64_t end = now() + [reply[@"ms"] unsignedLongLongValue] * NSEC_PER_MSEC;
            NSDictionary *results = VWRunBatch(reply[@"tasks"], r.database, MIN(end, deadline));
            if (!put(w->fd, results, deadline)) return 500;
            continue;
        }
        if (reply[@"publish"]) {
            uint64_t count = VWDistribute(reply[@"publish"], reply[@"text"], deadline);
            if (!put(w->fd, @{@"count":@(count)}, deadline)) return 500;
            continue;
        }
        if (reply[@"sql"]) r.state[@"sql"] = reply[@"sql"];
        if (r.state[@"committed"]) {
            if (![reply[@"format"] isEqual:@"stream"] || !VWStreamFinish(r, deadline)) return 500;
            if (reply[@"events"]) r.state[@"events"] = reply[@"events"];
            return 0;
        }
        r.status = [reply[@"status"] integerValue];
        r.format = reply[@"format"];
        r.payload = reply[@"body"];
        r.binary = reply[@"binary"];
        if (reply[@"events"]) r.state[@"events"] = reply[@"events"];
        r.outgoing = [reply[@"headers"] mutableCopy];
        return 0;
    }
}

int VWDispatch(VWRequest *request) {
    if (dispatch_semaphore_wait(available, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC))) return 503;
    Worker *w = pool;
    @synchronized (lock) {
        while (w->busy) w++;
        w->busy = YES;
    }
    uint64_t deadline = now() + timeout * (uint64_t)NSEC_PER_MSEC;
    int error = 500;
    @try {
        error = exchange(w, request, deadline);
        if (error && now() >= deadline) error = 504;
        if (error && VWInspect()) {
            request.state[@"outcome"] = error == 504 ? @"Timed out" :
                error == 503 ? @"Unavailable" : @"Worker failure";
        }
    } @finally {
        // Never replay a failed request. A write might already have committed.
        if (error || ++w->served >= lifetime) retire(w);
        @synchronized (lock) { w->busy = NO; }
        dispatch_semaphore_signal(available);
    }
    if (!error && [request.format isEqual:@"defer"]) {
        error = VWDeferred(request, deadline);
        if (error && VWInspect()) request.state[@"outcome"] = error == 504 ? @"Job timed out" :
            error == 503 ? @"Job slots full" : error == 409 ? @"Cancelled or invalid ticket" : @"Job failed";
    }
    return error;
}

vx_result vx_ext_taskBatch(const char *text, uint64_t ms) {
    if (!ms || ms > 30000) return vx_error("Task deadline must be between 1 and 30000 ms");
    id tasks = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(text)) options:0 error:NULL];
    if (![tasks isKindOfClass:NSArray.class]) return vx_error("Expected a task list");
    NSDictionary *reply;
    if (insideWorker) {
        reply = VWControlCall(@{@"tasks":tasks, @"ms":@(ms)});
    } else {
        signal(SIGPIPE, SIG_IGN);
        reply = VWRunBatch(tasks, nil, now() + ms * NSEC_PER_MSEC);
    }
    if (!reply[@"result"]) return vx_error([reply[@"error"] UTF8String]);
    NSData *result = [NSJSONSerialization dataWithJSONObject:reply[@"result"] options:0 error:NULL];
    return vx_ok(result.bytes, result.length);
}
