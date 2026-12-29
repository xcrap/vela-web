#import "db_async.h"
#include "web_spawn.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/wait.h>

// SQLite has no socket readiness API. Run one statement in the existing
// database console with a private socket, no inherited DSN and a watchdog.
@interface VWFileTask : VWDBTask {
    pid_t pid;
    NSData *request;
    NSMutableData *reply;
    NSUInteger sent;
}
@end

VWDBTask *VWDBFile(void) { return [VWFileTask new]; }

@implementation VWFileTask
- (void)stop {
    if (self.fd >= 0) close(self.fd);
    self.fd = -1;
    if (pid > 0) {
        kill(pid, SIGKILL);
        while (waitpid(pid, NULL, 0) < 0 && errno == EINTR) {}
        pid = 0;
    }
}

- (BOOL)start {
    char path[PATH_MAX];
    if (VWExecutablePath(path, sizeof path)) return NO;
    NSMutableData *data = [[NSJSONSerialization dataWithJSONObject:
        @{@"args":self.values,@"sql":self.sql,@"read":@(self.read)} options:0 error:NULL] mutableCopy];
    if (!data) return NO;
    [data appendBytes:"\n" length:1];
    request = data;
    reply = [NSMutableData data];
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return NO;
    self.fd = pair[0];
    posix_spawn_file_actions_t files;
    posix_spawnattr_t attrs;
    if (posix_spawn_file_actions_init(&files)) { close(pair[1]); return NO; }
    if (posix_spawnattr_init(&attrs)) {
        posix_spawn_file_actions_destroy(&files);
        close(pair[1]);
        return NO;
    }
    int error = fcntl(pair[0], F_SETFL, O_NONBLOCK) ||
        posix_spawnattr_setflags(&attrs, VWSpawnFlags) ||
        posix_spawn_file_actions_adddup2(&files, pair[1], STDIN_FILENO) ||
        posix_spawn_file_actions_adddup2(&files, pair[1], STDOUT_FILENO);
#ifdef __linux__
    if (!error) error = posix_spawn_file_actions_addclosefrom_np(&files, 3);
#else
    int yes = 1;
    if (!error) error = setsockopt(pair[0], SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof yes);
#endif
    char *args[] = {path, "--sqlite-task", (char *)self.database.fileSystemRepresentation, NULL};
    char *env[] = {"PATH=/usr/bin:/bin", "LC_ALL=C", "VELA_SQLITE_TASK=1", NULL};
    if (!error) error = posix_spawn(&pid, path, &files, &attrs, args, env);
    if (error) pid = 0;
    posix_spawn_file_actions_destroy(&files);
    posix_spawnattr_destroy(&attrs);
    close(pair[1]);
    return !error;
}

- (void)advance:(short)events {
    if (!request && ![self start]) { self.error = @"Could not start SQLite task"; return; }
    if (sent < request.length) {
        self.events = POLLOUT;
        ssize_t n = send(self.fd, (const char *)request.bytes + sent, request.length - sent, MSG_NOSIGNAL);
        if (n < 0 && (errno == EAGAIN || errno == EINTR)) return;
        if (n <= 0) { self.error = @"Could not send SQLite task"; return; }
        sent += n;
        if (sent < request.length) return;
        shutdown(self.fd, SHUT_WR);
    }
    self.events = POLLIN;
    char buffer[32768];
    ssize_t n = read(self.fd, buffer, sizeof buffer);
    if (n < 0 && (errno == EAGAIN || errno == EINTR)) return;
    if (n <= 0) { self.error = @"Missing SQLite response"; return; }
    if (reply.length + n > VWDBBytes + 32) { self.error = @"SQLite result too large"; return; }
    [reply appendBytes:buffer length:n];
    if (buffer[n-1] != '\n') return;
    NSDictionary *response = [NSJSONSerialization JSONObjectWithData:reply options:0 error:NULL];
    id value = response[@"value"];
    if (self.read && [value isKindOfClass:NSArray.class] && [value count] <= VWDBRows) {
        self.output = [NSJSONSerialization dataWithJSONObject:value options:0 error:NULL];
    } else if (!self.read && [value isKindOfClass:NSNumber.class]) [self changed:[value unsignedLongLongValue]];
    if (!self.output || self.output.length > VWDBBytes) self.error = @"SQLite query failed or result too large";
}
@end
