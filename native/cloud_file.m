#import "cloud.h"
#import <curl/curl.h>
#include <dirent.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

extern vx_result vx_ext_streamOpen(const char *mode);
extern vx_result vx_ext_streamBytes(const uint8_t *bytes, uint64_t length);

static BOOL success(vx_result result);

// Memory and response sinks see only a framed 200 or 206 body. Up to 64 KiB
// of an error document is dropped so the caller can still read the status.
static size_t deliver(VWCloudFile *file, char *bytes, size_t size) {
    long status = 0;
    curl_easy_getinfo(file->curl, CURLINFO_RESPONSE_CODE, &status);
    if (status != 200 && status != 206) {
        if (size > VWCloudErrorBytes - file->discarded) return 0;
        file->discarded += size;
        return size;
    }
    if (!file->checked) {
        if (!VWCloudFramed(file)) return 0;
        if (file->sink == VWCloudToStream && !success(vx_ext_streamOpen("bytes"))) return 0;
        file->checked = YES;
    }
    if (size > file->limit - file->written) return 0;
    if (file->sink == VWCloudToMemory) memcpy(file->output + file->written, bytes, size);
    for (size_t at = 0; file->sink == VWCloudToStream && at < size; at += 65536) {
        if (!success(vx_ext_streamBytes((const uint8_t *)bytes + at, MIN(65536, size - at)))) return 0;
    }
    file->written += size;
    return size;
}

size_t VWCloudWriteFile(char *bytes, size_t unit, size_t count, void *target) {
    VWCloudFile *file = target;
    if (!unit || count > SIZE_MAX / unit) return 0;
    if (file->sink != VWCloudToFile) return deliver(file, bytes, unit * count);
    if (count > (file->limit - file->written) / unit) return 0;
    size_t size = unit * count, offset = 0;
    while (offset < size) {
        ssize_t n = write(file->fd, bytes + offset, size - offset);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return 0;
        offset += n;
    }
    file->written += size;
    return size;
}

static const int directoryFlags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;

static int privateDirectory(NSString *database, NSString *owner, BOOL create) {
    if (!database.length || !VWMatch(owner, @"[A-Za-z0-9_-]{1,80}") ||
        (VWCurrent() && ![database isEqual:VWDatabase()])) return -1;
    NSString *base = database.stringByDeletingLastPathComponent;
    int dir = open(base.fileSystemRepresentation, directoryFlags);
    for (NSString *part in @[@"uploads", owner]) {
        if (dir < 0) break;
        const char *name = part.fileSystemRepresentation;
        if (create) mkdirat(dir, name, 0700);
        int next = openat(dir, name, directoryFlags);
        close(dir);
        dir = next;
    }
    return dir;
}

// A killed process leaves an unlocked, unpublished file. Clean only our
// own names, holding the directory lock across creation and the first lock
// on each new file. Parallel downloads release the directory before GET.
static int stageFile(int staging, const char *name) {
    if (flock(staging, LOCK_EX)) return -1;
    int fd = -1;
    int copy = openat(staging, ".", directoryFlags);
    DIR *dir = copy >= 0 ? fdopendir(copy) : NULL;
    if (dir) {
        struct dirent *entry;
        while ((entry = readdir(dir))) @autoreleasepool {
            NSString *file = [NSString stringWithUTF8String:entry->d_name];
            if (!VWMatch(file, @"[a-f0-9-]{36}[.]part")) continue;
            int prior = openat(staging, entry->d_name, O_RDWR | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
            if (prior < 0) continue;
            struct stat st;
            if (!fstat(prior, &st) && S_ISREG(st.st_mode) && !flock(prior, LOCK_EX | LOCK_NB))
                unlinkat(staging, entry->d_name, 0);
            close(prior);
        }
        closedir(dir);
        fd = openat(staging, name, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
        if (fd >= 0 && flock(fd, LOCK_EX | LOCK_NB)) {
            unlinkat(staging, name, 0);
            close(fd);
            fd = -1;
        }
    } else if (copy >= 0) close(copy);
    flock(staging, LOCK_UN);
    return fd;
}

vx_result vx_ext_cloudDownloadTo(const char *database, const char *owner, const char *key, uint64_t limit) {
    @autoreleasepool {
        if (vx_len(database) != strlen(database) || vx_len(owner) != strlen(owner) || vx_len(key) != strlen(key) ||
            !VWCloudKey(@(key)) || !limit || limit > INT64_MAX) return vx_error("Invalid object or byte limit");
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        int dir = privateDirectory(@(database), @(owner), YES);
        if (dir < 0) return vx_error("Private storage unavailable");
        mkdirat(dir, ".incoming", 0700);
        int staging = openat(dir, ".incoming", directoryFlags);
        NSString *identifier = VWUUID();
        const char *name = [identifier stringByAppendingString:@".part"].fileSystemRepresentation;
        int fd = staging >= 0 ? stageFile(staging, name) : -1;
        BOOL saved = NO;
        long status = 0;
        if (fd >= 0) {
            VWCloudFile file = {.fd = fd, .limit = limit, .sink = VWCloudToFile};
            status = VWCloudDownload(env, @(key), &file);
            // An exclusive hard link publishes all bytes at once. It cannot
            // replace an existing upload, even if a generated ID collides.
            saved = status == 200 && !fsync(fd) && !linkat(staging, name, dir, identifier.UTF8String, 0);
            unlinkat(staging, name, 0);
            close(fd);
        }
        if (staging >= 0) close(staging);
        close(dir);
        if (status == 404) return vx_error("Object not found");
        return saved ? vx_ok(identifier.UTF8String, identifier.length) : vx_error("Object transfer failed");
    }
}

static BOOL success(vx_result result) {
    BOOL ok = !*result.error;
    vx_release(result.value);
    vx_release(result.error);
    return ok;
}

// Reuse the acknowledged response stream. A late read failure must leave
// the response unfinalized rather than sending the terminal chunk.
vx_result vx_ext_cloudStreamFile(const char *owner, const char *name) {
    if (vx_len(owner) != strlen(owner) || vx_len(name) != strlen(name) || !VWMatch(@(name), @"[a-f0-9-]{36}"))
        return vx_error("Invalid private file");
    int dir = privateDirectory(VWDatabase(), @(owner), NO);
    if (dir < 0) return vx_error("Private storage unavailable");
    int fd = openat(dir, name, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    close(dir);
    if (fd < 0) return vx_error("File not found");
    struct stat st;
    BOOL ok = !fstat(fd, &st) && S_ISREG(st.st_mode) && success(vx_ext_streamOpen("bytes"));
    if (ok && !VWCurrent().head) {
        uint8_t buffer[65536];
        off_t left = st.st_size;
        while (left > 0) {
            ssize_t n = read(fd, buffer, MIN(sizeof buffer, (size_t)left));
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0 || !success(vx_ext_streamBytes(buffer, n))) { ok = NO; break; }
            left -= n;
        }
    }
    close(fd);
    return ok ? vx_ok("", 0) : vx_error("Could not stream file");
}

enum { maxRange = 8 * 1024 * 1024 };

static vx_result outcome(long status, VWCloudFile *file) {
    if (status == 404) return vx_error("Object not found");
    if (status == 416) return vx_error("Range not satisfiable");
    if (status != 200 && status != 206) return vx_error("Object transfer failed");
    const char *count = @(file->written).stringValue.UTF8String;
    return vx_ok(count, strlen(count));
}

// Read bytes offset through offset + capacity - 1 into the caller's buffer.
// A shorter 206 is the object's end. A failed read may leave partial bytes.
vx_result vx_ext_cloudReadRange(const char *key, uint64_t offset, uint8_t *bytes, uint64_t n) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(key) != strlen(key) || !VWCloudKey(@(key))) return vx_error("Invalid object key");
        if (!n || n > maxRange || offset > INT64_MAX - (n - 1)) return vx_error("Invalid byte range");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        VWCloudFile file = {.fd = -1, .limit = n, .sink = VWCloudToMemory, .ranged = YES,
                            .start = offset, .end = offset + n - 1, .output = bytes};
        return outcome(VWCloudDownload(env, @(key), &file), &file);
    }
}

// Relay a signed GET to the acknowledged response stream without buffering
// the object. Length zero sends the whole object from offset zero. Nothing is
// sent before S3 answers with a framed body, so a missing object stays a 404.
vx_result vx_ext_cloudStream(const char *key, uint64_t offset, uint64_t length) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(key) != strlen(key) || !VWCloudKey(@(key))) return vx_error("Invalid object key");
        if ((!length && offset) || (length && offset > INT64_MAX - (length - 1))) return vx_error("Invalid byte range");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        if (!VWCurrent()) return vx_error("Stream requires a request worker");
        if (VWCurrent().head) {
            NSMutableDictionary *headers = [NSMutableDictionary dictionary];
            long status = VWCloudTransfer(env, @"HEAD", @(key), nil, [NSMutableData data], nil, headers);
            if (status == 404) return vx_error("Object not found");
            if (status == 200 && length) {
                NSString *size = headers[@"content-length"];
                if (!VWMatch(size, @"[0-9]{1,19}")) return vx_error("Object transfer failed");
                if (offset >= strtoull(size.UTF8String, NULL, 10)) return vx_error("Range not satisfiable");
            }
            return status == 200 && success(vx_ext_streamOpen("bytes")) ? vx_ok("", 0)
                                                                         : vx_error("Object transfer failed");
        }
        VWCloudFile file = {.fd = -1, .limit = length ?: INT64_MAX, .sink = VWCloudToStream, .ranged = length > 0,
                            .start = offset, .end = offset + length - 1};
        long status = VWCloudDownload(env, @(key), &file);
        // An empty body never reaches the writer.
        if ((status == 200 || status == 206) && !file.checked && !success(vx_ext_streamOpen("bytes")))
            return vx_error("Object transfer failed");
        return outcome(status, &file);
    }
}

// One descriptor spans all parts. Neither the object key nor a client's
// original upload name becomes a path on the local filesystem.
vx_result vx_ext_cloudUploadFrom(const char *database, const char *owner, const char *name,
                                  const char *key, uint64_t limit) {
    @autoreleasepool {
        if (vx_len(database) != strlen(database) || vx_len(owner) != strlen(owner) ||
            vx_len(name) != strlen(name) || !VWMatch(@(name), @"[a-f0-9-]{36}") ||
            vx_len(key) != strlen(key) || !VWCloudKey(@(key)) || !limit || limit > INT64_MAX)
            return vx_error("Invalid private file, object or byte limit");
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        int dir = privateDirectory(@(database), @(owner), NO);
        if (dir < 0) return vx_error("Private storage unavailable");
        int fd = openat(dir, name, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
        close(dir);
        if (fd < 0) return vx_error("File not found");
        struct stat st;
        BOOL ok = !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_nlink == 1 && st.st_size >= 0 &&
                  (uint64_t)st.st_size <= limit && VWCloudUploadFile(env, @(key), fd, st.st_size);
        close(fd);
        return ok ? vx_ok(key, strlen(key)) : vx_error("Private file upload failed");
    }
}
