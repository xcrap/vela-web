#import "transport.h"
#include <fcntl.h>
#include <poll.h>
#include "web_spawn.h"
#include <sys/wait.h>
#include <unistd.h>

// A batch belongs to the supervisor. If a handler crashes, no task can
// outlive its deadline. No shell, inherited client descriptors or temp files.
static BOOL validText(id text) {
    return [text isKindOfClass:NSString.class] &&
        strlen([text UTF8String]) == [text lengthOfBytesUsingEncoding:NSUTF8StringEncoding];
}

static NSDictionary *plan(id item, NSString *database, NSDictionary *programs) {
    if (![item isKindOfClass:NSDictionary.class]) return nil;
    NSString *name = item[@"name"], *input = item[@"input"] ?: @"";
    if (!validText(name) || !VWMatch(name, @"[A-Za-z0-9._-]{1,80}") ||
        !validText(input) || VWUTF8(input).length > 16384) return nil;
    if ([item[@"kind"] isEqual:@"inertia"]) {
        const char *node = getenv("VELA_SSR_NODE");
        if (!node || *node != '/' || access(node, X_OK) || access("ssr/render.mjs", R_OK)) return nil;
        return @{@"args":@[@(node), @"ssr/render.mjs"], @"input":input};
    }
    if ([item[@"kind"] isEqual:@"job"] && database.length) {
        char path[PATH_MAX];
        uint32_t size = sizeof path;
        if (VWExecutablePath(path, size)) return nil;
        return @{@"args":@[@(path), @"--job-stdin", name, @"", database], @"input":input, @"job":@YES};
    }
    if (![item[@"kind"] isEqual:@"process"]) return nil;
    NSArray *args = programs[name];
    if (![args isKindOfClass:NSArray.class] || !args.count || args.count > 32) return nil;
    for (id part in args) if (!validText(part)) return nil;
    if (![args.firstObject hasPrefix:@"/"]) return nil;
    return @{@"args":args, @"input":input};
}

static pid_t startProcess(NSDictionary *item, int pipes[3][2]) {
    NSArray *args = item[@"args"];
    char *argv[33] = {0};
    for (NSUInteger i = 0; i < args.count; i++) argv[i] = (char *)[args[i] UTF8String];
    char *env[] = {"PATH=/usr/bin:/bin", "LC_ALL=C", NULL};
    posix_spawn_file_actions_t files;
    posix_spawnattr_t attrs;
    if (posix_spawn_file_actions_init(&files)) return -1;
    if (posix_spawnattr_init(&attrs)) {
        posix_spawn_file_actions_destroy(&files);
        return -1;
    }
    int error = posix_spawnattr_setflags(&attrs, VWSpawnFlags | POSIX_SPAWN_SETPGROUP) ||
        posix_spawnattr_setpgroup(&attrs, 0);
    for (int i = 0; i < 3 && !error; i++)
        error = posix_spawn_file_actions_adddup2(&files, pipes[i][i != 0], i);
    pid_t pid = -1;
#ifdef __linux__
    if (!error) error = posix_spawn_file_actions_addclosefrom_np(&files, 3);
#endif
    if (!error) error = posix_spawn(&pid, argv[0], &files, &attrs, argv, item[@"job"] ? VWEnvironment : env);
    posix_spawnattr_destroy(&attrs);
    posix_spawn_file_actions_destroy(&files);
    return error ? -1 : pid;
}

static void finishPipe(struct pollfd *p) {
    if (p->fd >= 0) close(p->fd);
    p->fd = -1;
}

static NSDictionary *runProcess(NSDictionary *item, uint64_t deadline) {
    int pipes[3][2];
    for (int i = 0; i < 3; i++) {
        if (pipe(pipes[i])) {
            for (int j = 0; j < i; j++) { close(pipes[j][0]); close(pipes[j][1]); }
            return nil;
        }
    }
    pid_t pid = startProcess(item, pipes);
    struct pollfd p[3];
    for (int i = 0; i < 3; i++) {
        close(pipes[i][i != 0]);
        p[i] = (struct pollfd){pipes[i][i == 0], i ? POLLIN : POLLOUT, 0};
        fcntl(p[i].fd, F_SETFL, O_NONBLOCK);
    }
    NSData *input = VWUTF8(item[@"input"]);
    NSMutableData *out = [NSMutableData data], *err = [NSMutableData data];
    NSUInteger offset = 0;
    int status = 0;
    BOOL timedOut = NO, failed = pid < 0;
    while (!failed) {
        if (offset == input.length) finishPipe(p);
        uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
        if (now >= deadline) { timedOut = YES; break; }
        if (p[1].fd < 0 && p[2].fd < 0) {
            pid_t done = waitpid(pid, &status, WNOHANG);
            if (done == pid) { pid = -1; break; }
            if (done < 0 && errno != EINTR) { failed = YES; break; }
        }
        int ms = (int)MIN(20ULL, 1 + (deadline - now) / NSEC_PER_MSEC);
        if (poll(p, 3, ms) < 0) {
            if (errno == EINTR) continue;
            failed = YES;
            break;
        }
        if (p[0].revents && p[0].fd >= 0) {
            ssize_t n = write(p[0].fd, (const uint8_t *)input.bytes + offset, input.length - offset);
            if (n > 0) offset += n;
            else if (errno != EAGAIN && errno != EINTR) finishPipe(p);
        }
        for (int i = 1; i < 3; i++) {
            if (p[i].fd < 0 || !p[i].revents) continue;
            char chunk[8192];
            ssize_t n = read(p[i].fd, chunk, sizeof chunk);
            if (n > 0) {
                [(i == 1 ? out : err) appendBytes:chunk length:n];
                if (out.length + err.length > 65536) failed = YES;
            } else if (!n || (errno != EAGAIN && errno != EINTR)) finishPipe(&p[i]);
        }
    }
    for (int i = 0; i < 3; i++) finishPipe(&p[i]);
    if (pid > 0) {
        kill(-pid, SIGKILL);
        while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    }
    NSString *output = VWDecode(out), *error = VWDecode(err);
    if (failed || !output || !error) return nil;
    int code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    if (item[@"job"] && VWProduction()) error = @"";
    return @{@"status":@(code), @"stdout":output, @"stderr":error, @"timeout":@(timedOut)};
}

NSDictionary *VWRunBatch(NSArray *items, NSString *database, uint64_t deadline) {
    NSDictionary *bad = @{@"error":@"Invalid task or unavailable command"};
    if (![items isKindOfClass:NSArray.class] || !items.count || items.count > 4) return bad;
    NSData *data = [NSData dataWithContentsOfFile:@"config/processes.json"];
    id programs = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
    if (programs && ![programs isKindOfClass:NSDictionary.class]) return bad;
    NSMutableArray *plans = [NSMutableArray array], *results = [NSMutableArray array];
    for (id value in items) {
        NSDictionary *item = plan(value, database, programs);
        if (!item) return bad;
        [plans addObject:item];
        [results addObject:NSNull.null];
    }
    dispatch_apply(plans.count, dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^(size_t i) {
        @autoreleasepool {
            NSDictionary *result = runProcess(plans[i], deadline);
            if (result) @synchronized (results) { results[i] = result; }
        }
    });
    if ([results containsObject:NSNull.null]) return @{@"error":@"Process unavailable or output exceeded 64 KiB of UTF-8"};
    return @{@"result":results};
}
