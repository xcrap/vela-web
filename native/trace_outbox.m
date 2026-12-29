#import "trace_outbox.h"
#include <fcntl.h>
#include <sys/stat.h>

// The listener persists spans here when VELA_TRACES_OUTBOX is set, and
// `vela web traces:forward` delivers them. Names follow ID.ATTEMPTS.STAMP.json.
enum { defaultLimit = 10000, maxLimit = 1000000 };

static void note(const char *event) {
    fprintf(stderr, "{\"event\":\"%s\"}\n", event);
}

NSString *VWTraceOutbox(void) {
    static NSString *root;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        const char *value = getenv("VELA_TRACES_OUTBOX");
        NSString *path = value && *value ? [NSString stringWithUTF8String:value] : nil;
        if (!path) return;
        if (!path.isAbsolutePath || path.length > 900 || [path.pathComponents containsObject:@".."]) {
            note("trace.invalid_outbox");
            return;
        }
        root = path.stringByStandardizingPath;
    });
    return root;
}

// Create a private directory, refusing links and directories of other users.
static BOOL directory(NSString *path) {
    const char *name = path.fileSystemRepresentation;
    if (mkdir(name, 0700) && errno != EEXIST) return NO;
    struct stat info;
    return !lstat(name, &info) && S_ISDIR(info.st_mode) && info.st_uid == geteuid();
}

static NSUInteger limit(void) {
    const char *value = getenv("VELA_TRACES_OUTBOX_LIMIT");
    char *end = NULL;
    unsigned long parsed = value ? strtoul(value, &end, 10) : 0;
    return value && *value && !*end && parsed >= 1 && parsed <= maxLimit ? parsed : defaultLimit;
}

static BOOL syncDirectory(NSString *path) {
    int fd = open(path.fileSystemRepresentation, O_RDONLY | O_CLOEXEC);
    BOOL ok = fd >= 0 && !fsync(fd);
    if (fd >= 0) close(fd);
    return ok;
}

void VWTraceOutboxWrite(NSString *root, NSData *batch) {
    // Pending entries are recounted only at the limit, after a forwarder may have drained them.
    static NSUInteger count = NSUIntegerMax;
    NSString *pending = [root stringByAppendingPathComponent:@"pending"];
    NSString *staging = [root stringByAppendingPathComponent:@"tmp"];
    if (!directory(root) || !directory(pending) || !directory(staging) ||
        !directory([root stringByAppendingPathComponent:@"leased"]) ||
        !directory([root stringByAppendingPathComponent:@"failed"])) {
        note("trace.outbox_unavailable");
        return;
    }
    NSUInteger bound = limit();
    if (count >= bound)
        count = [NSFileManager.defaultManager contentsOfDirectoryAtPath:pending error:NULL].count;
    if (count >= bound) {
        note("trace.outbox_full");
        return;
    }
    NSString *unique = [VWUUID() stringByReplacingOccurrencesOfString:@"-" withString:@""].lowercaseString;
    NSString *name = [NSString stringWithFormat:@"%llu-%@.0.0.json", (unsigned long long)clock_gettime_nsec_np(CLOCK_REALTIME), unique];
    NSString *temp = [staging stringByAppendingPathComponent:name];
    int fd = open(temp.fileSystemRepresentation, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    BOOL ok = fd >= 0 && write(fd, batch.bytes, batch.length) == (ssize_t)batch.length && !fsync(fd);
    if (fd >= 0) close(fd);
    ok = ok && !rename(temp.fileSystemRepresentation,
                       [pending stringByAppendingPathComponent:name].fileSystemRepresentation) && syncDirectory(pending);
    if (!ok) {
        unlink(temp.fileSystemRepresentation);
        note("trace.outbox_write_failed");
        return;
    }
    count++;
}
