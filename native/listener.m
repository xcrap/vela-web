#import "broker.h"
#import "db_async.h"
#include <arpa/inet.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

extern int VARewrapCommand(int argc, char **argv);
extern vx_result vx_ext_ormConsole(const char *database);
#include "entry.h"
static int stopPipe[2];
static int owner = -1;
static ino_t boundInode;

// The private listener and its worker processes inherit the same exact
// origins. No user-supplied string becomes a URL base without a match.
static NSArray *otherOrigins(void) {
    static NSArray *origins;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        const char *list = getenv("VELA_WEB_ORIGINS");
        if (list && *list) origins = [@(list) componentsSeparatedByString:@","];
    });
    return origins;
}

NSString *VWOrigin(void) {
    const char *primary = getenv("VELA_ORIGIN");
    if (!primary) return nil;
    if (otherOrigins().count) {
        NSString *host = VWHeader(@"host").lowercaseString;
        for (NSString *origin in otherOrigins())
            if ([origin hasPrefix:@"https://"] && [host isEqual:[origin substringFromIndex:8]]) return origin;
    }
    return @(primary);
}

static BOOL validOrigin(NSString *origin) {
    return VWMatch(origin, @"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[1-9][0-9]{0,4})?") &&
        ![origin containsString:@".."] && [NSURL URLWithString:origin].port.integerValue <= 65535;
}

static void stop(int unused) {
    (void)unused;
    int saved = errno;
    (void)write(stopPipe[1], "x", 1);
    errno = saved;
}

static BOOL privatePath(NSString *path, BOOL directory) {
    struct stat s;
    return path.isAbsolutePath && !lstat(path.fileSystemRepresentation, &s) &&
        (directory ? S_ISDIR(s.st_mode) : S_ISREG(s.st_mode)) &&
        s.st_uid == geteuid() && !(s.st_mode & 0077);
}

static BOOL production(NSString *path, NSString *database, NSString *origin) {
    if (!validOrigin(origin)) {
        fputs("Expected a lowercase HTTPS origin without a trailing slash\n", stderr);
        return NO;
    }
    NSMutableSet *seen = [NSMutableSet setWithObject:origin];
    for (NSString *other in otherOrigins()) {
        if (seen.count > 32 || !validOrigin(other) || [seen containsObject:other]) {
            fputs("Expected at most 32 distinct extra HTTPS origins in VELA_WEB_ORIGINS\n", stderr);
            return NO;
        }
        [seen addObject:other];
    }
    const char *key = getenv("VELA_APP_KEY");
    if (!key || [[NSData alloc] initWithBase64EncodedString:@(key) options:0].length != 32) {
        fputs("Expected VELA_APP_KEY with 32 base64-encoded random bytes\n", stderr);
        return NO;
    }
    if (!privatePath(path.stringByDeletingLastPathComponent, YES) ||
        !privatePath(database.stringByDeletingLastPathComponent, YES) || !privatePath(database, NO)) {
        fputs("Expected absolute paths, private directories (0700) and database (0600) owned by this user\n", stderr);
        return NO;
    }
    umask(0077);
    return !setenv("VELA_ENV", "production", 1) && !setenv("VELA_ORIGIN", origin.UTF8String, 1);
}

static void removeOwnedSocket(NSString *path) {
    struct stat s;
    if (boundInode && !lstat(path.fileSystemRepresentation, &s) && S_ISSOCK(s.st_mode) &&
        s.st_uid == geteuid() && s.st_ino == boundInode) unlink(path.fileSystemRepresentation);
}

static int privateSocket(NSString *path) {
    const char *name = path.fileSystemRepresentation;
    struct sockaddr_un address = {.sun_family = AF_UNIX};
#ifdef __APPLE__
    address.sun_len = sizeof address;
#endif
    if (strlcpy(address.sun_path, name, sizeof address.sun_path) >= sizeof address.sun_path) {
        errno = ENAMETOOLONG;
        return -1;
    }
    // A restart may remove only the inode recorded by our previous supervisor.
    NSString *lock = [path stringByAppendingString:@".owner"];
    owner = open(lock.fileSystemRepresentation, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    BOOL fresh = owner >= 0;
    if (!fresh && errno == EEXIST)
        owner = open(lock.fileSystemRepresentation, O_RDWR | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    struct stat s;
    if (owner < 0 || fstat(owner, &s) || !S_ISREG(s.st_mode) || s.st_uid != geteuid() ||
        s.st_nlink != 1 || (s.st_mode & 0077) || flock(owner, LOCK_EX | LOCK_NB)) return -1;
    static const char signature[8] = "vela01";
    struct { char tag[sizeof signature]; ino_t inode; } record = {0};
    memcpy(record.tag, signature, sizeof signature);
    if (!fresh) {
        if (s.st_size != sizeof record || pread(owner, &record, sizeof record, 0) != sizeof record ||
            memcmp(record.tag, signature, sizeof signature)) { errno = EEXIST; return -1; }
        boundInode = record.inode;
        removeOwnedSocket(path);
        boundInode = 0;
    }
    if (fresh && pwrite(owner, &record, sizeof record, 0) != sizeof record) return -1;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0 || bind(fd, (struct sockaddr *)&address, sizeof address) || lstat(name, &s)) return -1;
    boundInode = s.st_ino;
    record.inode = boundInode;
    if (pwrite(owner, &record, sizeof record, 0) != sizeof record ||
        chmod(name, 0600)) return -1;
    return fd;
}

static int loopback(int *port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0), reuse = 1;
    struct sockaddr_in address = {.sin_family = AF_INET,
        .sin_port = htons(*port), .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
#ifdef __APPLE__
    address.sin_len = sizeof address;
#endif
    socklen_t length = sizeof address;
    if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof reuse) ||
        bind(fd, (struct sockaddr *)&address, length) ||
        getsockname(fd, (struct sockaddr *)&address, &length)) return -1;
    *port = ntohs(address.sin_port);
    return fd;
}

static int serve(NSString *database, int port, NSString *path) {
    int listener = path ? privateSocket(path) : loopback(&port);
    if (listener < 0 || listen(listener, 64) || pipe(stopPipe) ||
        fcntl(listener, F_SETFL, O_NONBLOCK) || fcntl(stopPipe[1], F_SETFL, O_NONBLOCK)) {
        perror("vela web");
        return 1;
    }
    signal(SIGPIPE, SIG_IGN);
    signal(SIGTERM, stop);
    signal(SIGINT, stop);
    if (!VWStartBroker()) return 1;
    if (!VWStartPool()) return 1;
    if (path) printf("Serving %s over a private Unix socket\n", VWOrigin().UTF8String);
    else printf("Serving http://127.0.0.1:%d/\n", port);
    fflush(stdout);
    dispatch_semaphore_t slots = dispatch_semaphore_create(32);
    dispatch_group_t live = dispatch_group_create();
    dispatch_queue_t workers = dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0);
    struct pollfd events[] = {{listener, POLLIN, 0}, {stopPipe[0], POLLIN, 0}};
    int result = 0;
    for (;;) {
        int ready = poll(events, 2, -1);
        if (ready < 0 && errno == EINTR) continue;
        if (events[1].revents) break;
        int fd = ready < 0 ? -1 : accept(listener, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED || errno == EAGAIN) continue;
            perror("vela web accept");
            result = 1;
            break;
        }
        if (fcntl(fd, F_SETFL, 0) || dispatch_semaphore_wait(slots, DISPATCH_TIME_NOW)) {
            const char busy[] = "HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n";
            send(fd, busy, sizeof busy - 1, MSG_DONTWAIT);
            close(fd);
            continue;
        }
        dispatch_group_async(live, workers, ^{
            @autoreleasepool { VWClient(fd, port, database); }
            dispatch_semaphore_signal(slots);
        });
    }
    close(listener);
    if (path) removeOwnedSocket(path);
    VWCloseSockets();
    VWDrainDeferred();
    if (dispatch_group_wait(live, dispatch_time(DISPATCH_TIME_NOW, 15 * NSEC_PER_SEC))) _exit(1);
    VWStopBroker();
    VWStopPool();
    return result;
}

static int runApplication(void) {
    @try { return VelaMain(); }
    @finally { VWDBReset(); }
}

int vw_server_main(int argc, char **argv) {
    @autoreleasepool {
        if (argc == 2 && !strcmp(argv[1], "--model-task") && getenv("VELA_MODEL_TASK")) {
            signal(SIGALRM, SIG_DFL);
            alarm(31);
            return VWRunModelBatch();
        }
        if (argc == 3 && (!strcmp(argv[1], "--database-console") || !strcmp(argv[1], "--sqlite-task"))) {
            if (!strcmp(argv[1], "--sqlite-task")) {
                if (strstr(argv[2], "://")) return 2;
                signal(SIGALRM, SIG_DFL);
                alarm(31);
            }
            const char *url = !strcmp(argv[1], "--sqlite-task") ? NULL : getenv("VELA_DATABASE_URL");
            vx_result result = vx_ext_ormConsole(url && *url ? url : argv[2]);
            BOOL failed = vx_len(result.error) != 0;
            vx_release(result.value);
            vx_release(result.error);
            return failed ? 1 : 0;
        }
        if (argc > 1 && !strcmp(argv[1], "--auth-rewrap")) return VARewrapCommand(argc, argv);
        if (argc == 5 && !strcmp(argv[1], "--handler-stdin")) {
            if (!VWMatch(@(argv[3]), @"[0-9]{1,2}") || atoi(argv[3]) < 1 || atoi(argv[3]) > 32) return 2;
            VWEnterResponseHandler((unsigned int)atoi(argv[3]));
            return runApplication();
        }
        if (argc == 2 && !strcmp(argv[1], "--web-worker")) return VWWorkerMain();
        if (argc > 1 && !strcmp(argv[1], "--production")) {
            if (argc != 5 || !production(@(argv[2]), @(argv[3]), @(argv[4]))) return 2;
            return serve(@(argv[3]), 0, @(argv[2]));
        }
        if (argc < 2 || strcmp(argv[1], "--serve")) return runApplication();
        if (argc != 4 || !VWMatch(@(argv[2]), @"[0-9]{1,5}") || atoi(argv[2]) > 65535) {
            fputs("usage: app --serve PORT DATABASE\n", stderr);
            return 2;
        }
        unsetenv("VELA_ORIGIN");
        return serve(@(argv[3]), atoi(argv[2]), nil);
    }
}
