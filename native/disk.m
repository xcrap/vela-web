#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#import "web.h"
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#ifndef __APPLE__
#include <sys/syscall.h>
#endif

// Named private disks. Every operation reopens the configured root and walks
// one component at a time with O_NOFOLLOW, so no symlink is ever followed.
enum { VDLimit = 8388608, VDEncoded = 11184812, VDEntries = 10000, VDPath = 1024, VDDepth = 32, VDSegment = 255 };
static const int VDDirFlags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
static const char *const VDMissing = "Not found";
static const char *const VDLink = "Symbolic links are not followed";
static const char *const VDInvalid = "Invalid disk path";

typedef struct { int root, dir; char leaf[VDSegment + 1]; } VDPlace;

static BOOL plain(const char *s) { return vx_len(s) == strlen(s); }

// Dot-prefixed names are reserved, which also excludes `.` and `..`.
static BOOL segment(const char *s, size_t n) {
    if (!n || n > VDSegment || s[0] == '.') return NO;
    for (size_t i = 0; i < n; i++) {
        char c = s[i];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
              c == '.' || c == '_' || c == '-' || c == '~')) return NO;
    }
    return YES;
}

// VELA_DISK_<NAME> must be a canonical absolute path to a directory owned by
// this user with no group or other permissions.
static int diskRoot(const char *name, const char **why) {
    size_t n = strlen(name);
    BOOL valid = n > 0 && n <= 32 && name[0] >= 'a' && name[0] <= 'z';
    char key[48] = "VELA_DISK_";
    for (size_t i = 0; valid && i < n; i++) {
        char c = name[i];
        valid = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_';
        key[10 + i] = c >= 'a' && c <= 'z' ? c - 32 : c;
    }
    if (!valid) { *why = "Invalid disk name"; return -1; }
    key[10 + n] = 0;
    const char *root = getenv(key);
    if (!root || !*root) { *why = "Disk is not configured"; return -1; }
    char real[PATH_MAX];
    *why = "Invalid disk root";
    if (root[0] != '/' || strlen(root) > VDPath || !strcmp(root, "/") || !realpath(root, real) || strcmp(real, root))
        return -1;
    int fd = open(root, VDDirFlags);
    struct stat st;
    if (fd >= 0 && !fstat(fd, &st) && S_ISDIR(st.st_mode) && st.st_uid == geteuid() && !(st.st_mode & 077)) {
        *why = NULL;
        return fd;
    }
    if (fd >= 0) close(fd);
    return -1;
}

static const char *classify(int dir, const char *name, int error) {
    if (error == ENOENT) return VDMissing;
    struct stat st;
    if (!fstatat(dir, name, &st, AT_SYMLINK_NOFOLLOW) && S_ISLNK(st.st_mode)) return VDLink;
    return error == ENOTDIR || error == ELOOP ? "Not a directory" : "Disk unavailable";
}

// Validates the whole path, then opens its parent directory.
static const char *locate(const char *name, const char *path, BOOL create, BOOL root, VDPlace *p) {
    if (!plain(name) || !plain(path)) return VDInvalid;
    size_t n = strlen(path), depth = 0;
    if (n > VDPath || (!n && !root)) return VDInvalid;
    for (size_t at = 0; at < n;) {
        const char *slash = memchr(path + at, '/', n - at);
        size_t end = slash ? (size_t)(slash - path) : n;
        if (!segment(path + at, end - at) || ++depth > VDDepth || (slash && end + 1 == n)) return VDInvalid;
        at = end + 1;
    }
    const char *why = NULL;
    p->root = diskRoot(name, &why);
    if (p->root < 0) return why;
    p->dir = p->root;
    for (size_t at = 0; at < n;) {
        const char *slash = memchr(path + at, '/', n - at);
        size_t end = slash ? (size_t)(slash - path) : n;
        char part[VDSegment + 1];
        memcpy(part, path + at, end - at);
        part[end - at] = 0;
        if (!slash) {
            memcpy(p->leaf, part, end - at + 1);
            break;
        }
        if (create) mkdirat(p->dir, part, 0700);
        int next = openat(p->dir, part, VDDirFlags);
        if (next < 0) return classify(p->dir, part, errno);
        if (p->dir != p->root) close(p->dir);
        p->dir = next;
        at = end + 1;
    }
    return NULL;
}

static void release(VDPlace *p) {
    if (p->dir >= 0 && p->dir != p->root) close(p->dir);
    if (p->root >= 0) close(p->root);
}

// Stages privately, flushes, then publishes all bytes at once. An exclusive
// hard link never clobbers; replace uses an atomic rename.
static const char *publish(VDPlace *p, NSData *data, BOOL replace) {
    char temp[80];
    snprintf(temp, sizeof temp, ".vela-disk-%s.part", NSUUID.UUID.UUIDString.UTF8String);
    int fd = openat(p->dir, temp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return "Disk unavailable";
    const uint8_t *bytes = data.bytes;
    size_t size = data.length, offset = 0;
    BOOL ok = YES;
    while (ok && offset < size) {
        ssize_t n = write(fd, bytes + offset, size - offset);
        if (n < 0 && errno == EINTR) continue;
        ok = n > 0;
        if (ok) offset += n;
    }
    ok = !fsync(fd) && ok;
    close(fd);
    const char *why = ok ? NULL : "Write failed";
    if (ok && replace) {
        if (!renameat(p->dir, temp, p->dir, p->leaf)) {
            fsync(p->dir);
            return NULL;
        }
        why = errno == EISDIR || errno == ENOTEMPTY || errno == EEXIST ? "Not a file" : "Write failed";
    } else if (ok) {
        if (linkat(p->dir, temp, p->dir, p->leaf, 0)) why = errno == EEXIST ? "Already exists" : "Write failed";
        else fsync(p->dir);
    }
    unlinkat(p->dir, temp, 0);
    return why;
}

static NSData *readLeaf(VDPlace *p, const char **why) {
    int fd = openat(p->dir, p->leaf, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        *why = classify(p->dir, p->leaf, errno);
        return nil;
    }
    struct stat st;
    NSMutableData *data = nil;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode)) *why = "Not a file";
    else if (st.st_size > VDLimit) *why = "File exceeds 8 MiB";
    else {
        size_t total = 0, cap = (size_t)st.st_size + 1;
        data = [NSMutableData dataWithLength:cap];
        while (total < cap) {
            ssize_t n = read(fd, (uint8_t *)data.mutableBytes + total, cap - total);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) { *why = "Read failed"; data = nil; break; }
            if (!n) break;
            total += n;
        }
        if (data && total == cap) { *why = "File changed during read"; data = nil; }
        if (data) data.length = total;
    }
    close(fd);
    return data;
}

static NSData *decode(const char *value, const char **why) {
    if (strlen(value) > VDEncoded) { *why = "File exceeds 8 MiB"; return nil; }
    if (!*value) return [NSData data];
    NSString *text = [NSString stringWithUTF8String:value];
    NSData *data = text ? [[NSData alloc] initWithBase64EncodedString:text options:0] : nil;
    // Only canonical padded Base64 is accepted, without whitespace.
    if (!data || ![[data base64EncodedStringWithOptions:0] isEqual:text]) { *why = "Invalid Base64"; return nil; }
    if (data.length > VDLimit) { *why = "File exceeds 8 MiB"; return nil; }
    return data;
}

static const char *entry(VDPlace *p, struct stat *st) {
    if (!fstatat(p->dir, p->leaf, st, AT_SYMLINK_NOFOLLOW))
        return S_ISREG(st->st_mode) || S_ISDIR(st->st_mode) ? NULL : S_ISLNK(st->st_mode) ? VDLink : "Unsupported entry";
    return classify(p->dir, p->leaf, errno);
}

static const char *list(VDPlace *p, NSString **result) {
    int fd = p->leaf[0] ? openat(p->dir, p->leaf, VDDirFlags) : openat(p->dir, ".", VDDirFlags);
    if (fd < 0) return classify(p->dir, p->leaf, errno);
    DIR *dir = fdopendir(fd);
    if (!dir) { close(fd); return "Disk unavailable"; }
    NSMutableArray *names = [NSMutableArray array];
    const char *why = NULL;
    struct dirent *item;
    while (!why && (item = readdir(dir))) @autoreleasepool {
        struct stat st;
        if (!segment(item->d_name, strlen(item->d_name)) || fstatat(dirfd(dir), item->d_name, &st, AT_SYMLINK_NOFOLLOW))
            continue;
        if (!S_ISREG(st.st_mode) && !S_ISDIR(st.st_mode)) continue;
        if (names.count == VDEntries) why = "Directory exceeds 10000 entries";
        else [names addObject:[@(item->d_name) stringByAppendingString:S_ISDIR(st.st_mode) ? @"/" : @""]];
    }
    closedir(dir);
    [names sortUsingSelector:@selector(compare:)];
    *result = [names componentsJoinedByString:@"\n"];
    return why;
}

static int renameExclusive(VDPlace *a, VDPlace *b) {
#ifdef __APPLE__
    int r = renameatx_np(a->dir, a->leaf, b->dir, b->leaf, RENAME_EXCL);
#else
    int r = (int)syscall(SYS_renameat2, a->dir, a->leaf, b->dir, b->leaf, 1 /* RENAME_NOREPLACE */);
#endif
    if (!r || (errno != EINVAL && errno != ENOSYS && errno != ENOTSUP)) return r;
    // Filesystems without an exclusive rename still refuse to clobber.
    if (linkat(a->dir, a->leaf, b->dir, b->leaf, 0)) return -1;
    return unlinkat(a->dir, a->leaf, 0);
}

static const char *perform(const char *action, const char *name, const char *path, const char *value,
                           VDPlace *a, VDPlace *b, NSString **result) {
    const char *why = NULL;
    struct stat st;
    *result = @(path);
    BOOL replace = !strcmp(action, "replace");
    if (replace || !strcmp(action, "put")) {
        NSData *data = decode(value, &why);
        return why ?: locate(name, path, YES, NO, a) ?: publish(a, data, replace);
    }
    if (!strcmp(action, "list")) return locate(name, path, NO, YES, a) ?: list(a, result);
    if ((why = locate(name, path, !strcmp(action, "mkdir"), NO, a))) {
        if (why == VDMissing && !strcmp(action, "exists")) { *result = @"false"; return NULL; }
        return why;
    }
    if (!strcmp(action, "get")) {
        NSData *data = readLeaf(a, &why);
        if (data) *result = [data base64EncodedStringWithOptions:0];
        return why;
    }
    if (!strcmp(action, "exists")) {
        why = entry(a, &st);
        *result = why ? @"false" : @"true";
        return why == VDMissing ? NULL : why;
    }
    if (!strcmp(action, "metadata")) {
        if ((why = entry(a, &st))) return why;
        BOOL folder = S_ISDIR(st.st_mode);
        *result = [NSString stringWithFormat:@"{\"type\":\"%s\",\"size\":%lld,\"modified\":%lld}",
                   folder ? "directory" : "file", folder ? 0LL : (long long)st.st_size, (long long)st.st_mtime];
        return NULL;
    }
    if (!strcmp(action, "delete")) {
        if ((why = entry(a, &st))) return why;
        if (!S_ISREG(st.st_mode)) return "Not a file";
        return unlinkat(a->dir, a->leaf, 0) ? classify(a->dir, a->leaf, errno) : NULL;
    }
    if (!strcmp(action, "mkdir")) {
        if (mkdirat(a->dir, a->leaf, 0700) && errno != EEXIST) return "Disk unavailable";
        if ((why = entry(a, &st))) return why;
        return S_ISDIR(st.st_mode) ? NULL : "Already exists";
    }
    if (!strcmp(action, "rmdir")) {
        if (!unlinkat(a->dir, a->leaf, AT_REMOVEDIR)) return NULL;
        return errno == ENOTEMPTY || errno == EEXIST ? "Directory not empty" : classify(a->dir, a->leaf, errno);
    }
    BOOL copy = !strcmp(action, "copy");
    if (!copy && strcmp(action, "move")) return "Unknown disk operation";
    *result = @(value);
    if (copy) {
        NSData *data = readLeaf(a, &why);
        return why ?: locate(name, value, YES, NO, b) ?: publish(b, data, NO);
    }
    if ((why = entry(a, &st))) return why;
    if (!S_ISREG(st.st_mode)) return "Not a file";
    if ((why = locate(name, value, YES, NO, b))) return why;
    // Darwin accepts a no-op rename even with RENAME_EXCL. Check the
    // destination first and still use an exclusive rename to close the race.
    struct stat dest;
    if (!fstatat(b->dir, b->leaf, &dest, AT_SYMLINK_NOFOLLOW)) return "Already exists";
    if (errno != ENOENT) return "Move failed";
    if (renameExclusive(a, b)) return errno == EEXIST ? "Already exists" : errno == ENOENT ? VDMissing : "Move failed";
    fsync(a->dir);
    fsync(b->dir);
    return NULL;
}

vx_result vx_ext_diskRequest(const char *action, const char *name, const char *path, const char *value) {
    @autoreleasepool {
        if (!plain(action) || !plain(value)) return vx_error("Invalid disk request");
        VDPlace a = {-1, -1, ""}, b = {-1, -1, ""};
        NSString *result = nil;
        const char *why = perform(action, name, path, value, &a, &b, &result);
        release(&a);
        release(&b);
        if (why) return vx_error(why);
        const char *text = result.UTF8String ?: "";
        return vx_ok(text, strlen(text));
    }
}
