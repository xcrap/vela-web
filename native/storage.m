#import "transport.h"
#include <fcntl.h>
#include <dirent.h>
#include <sys/xattr.h>
#include <sys/stat.h>
#include <unistd.h>

// Multipart bodies stay as bytes. The browser's filename is never a path.
static BOOL part(VWRequest *r, NSMutableDictionary *fields, NSMutableDictionary *seen, NSData *bytes) {
    NSRange split = [bytes rangeOfData:VWUTF8(@"\r\n\r\n") options:0 range:NSMakeRange(0, bytes.length)];
    if (split.location == NSNotFound || split.location > 2048) return NO;
    NSString *head = VWDecode([bytes subdataWithRange:NSMakeRange(0, split.location)]);
    NSString *line = [head componentsSeparatedByString:@"\r\n"].firstObject;
    if (!VWMatch(line, @"(?i)Content-Disposition: *form-data; *name=\"[a-z0-9_.-]+(?:\\[[a-z0-9_.-]+\\]){0,16}(?:\\[\\])?\"(; *filename=\"[^\"\\r\\n]*\")?")) return NO;
    NSArray *parts = [line componentsSeparatedByString:@"\""];
    NSString *name = VWFieldName(parts[1], seen, parts.count > 3);
    if (!name || fields[name] || r.uploads[name]) return NO;
    NSUInteger start = NSMaxRange(split);
    NSData *value = [bytes subdataWithRange:NSMakeRange(start, bytes.length - start)];
    if (parts.count > 3) {
        if (![parts[3] length]) return NO;
        NSString *label = [parts[3] lastPathComponent];
        if (!label.length || VWUTF8(label).length > 255 ||
            [label rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound) return NO;
        r.uploads[name] = @{@"data":value, @"label":label};
    } else {
        NSString *text = VWDecode(value);
        if (!text || value.length > 16384) return NO;
        fields[name] = text;
    }
    return YES;
}

BOOL VWMultipart(VWRequest *r, NSData *data, NSString *type) {
    if (!VWMatch(type, @"(?i)multipart/form-data; *boundary=(\"[a-z0-9_.+-]{1,70}\"|[a-z0-9_.+-]{1,70})")) return NO;
    NSString *boundary = [[type componentsSeparatedByString:@"="].lastObject
                          stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"\""]];
    NSData *opening = VWUTF8([NSString stringWithFormat:@"--%@\r\n", boundary]);
    NSData *marker = VWUTF8([NSString stringWithFormat:@"\r\n--%@", boundary]);
    const uint8_t *b = data.bytes;
    if (data.length < opening.length || memcmp(b, opening.bytes, opening.length)) return NO;
    NSMutableDictionary *fields = [NSMutableDictionary dictionary];
    NSMutableDictionary *seen = [NSMutableDictionary dictionary];
    NSUInteger start = opening.length;
    for (int i = 0; i < 32; ++i) {
        NSUInteger search = start;
        NSRange next;
        for (;;) {
            next = [data rangeOfData:marker options:0 range:NSMakeRange(search, data.length - search)];
            if (next.location == NSNotFound || NSMaxRange(next) + 2 > data.length) return NO;
            const uint8_t *suffix = b + NSMaxRange(next);
            if (!memcmp(suffix, "\r\n", 2) || !memcmp(suffix, "--", 2)) break;
            search = NSMaxRange(next);
        }
        if (!part(r, fields, seen, [data subdataWithRange:NSMakeRange(start, next.location - start)])) return NO;
        start = NSMaxRange(next) + 2;
        if (!memcmp(b + start - 2, "--", 2)) {
            if (start != data.length && (start + 2 != data.length || memcmp(b + start, "\r\n", 2))) return NO;
            NSData *json = [NSJSONSerialization dataWithJSONObject:fields options:0 error:NULL];
            r.body = VWDecode(json);
            return r.body && json.length <= 16384;
        }
        if (memcmp(b + start - 2, "\r\n", 2)) return NO;
    }
    return NO;
}

// Scope each disk operation to a directory descriptor outside the web root.
static int directory(NSString *owner, BOOL create) {
    if (!VWMatch(owner, @"[A-Za-z0-9_-]{1,80}")) return -1;
    int flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
    int base = open(VWDatabase().stringByDeletingLastPathComponent.fileSystemRepresentation, flags);
    for (NSString *name in @[@"uploads", owner]) {
        if (base < 0) break;
        if (create) mkdirat(base, name.fileSystemRepresentation, 0700);
        int next = openat(base, name.fileSystemRepresentation, flags);
        close(base);
        base = next;
    }
    return base;
}

vx_result vx_ext_storeFile(const char *owner, const char *field) {
    NSDictionary *file = VWCurrent().uploads[@(field)];
    NSData *data = file[@"data"];
    if (!data) return vx_error("Missing file");
    int dir = directory(@(owner), YES);
    if (dir < 0) return vx_error("Storage unavailable");
    NSString *key = VWUUID();
    const char *name = key.fileSystemRepresentation;
    int fd = openat(dir, name, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0600);
    BOOL ok = fd >= 0;
    if (ok) {
        NSUInteger offset = 0;
        while (offset < data.length) {
            ssize_t n = write(fd, (const uint8_t *)data.bytes + offset, data.length - offset);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { ok = NO; break; }
            offset += n;
        }
        // Metadata is optional. On filesystems without xattrs, list the ID.
        NSData *label = VWUTF8(file[@"label"]);
#ifdef __linux__
        if (ok) fsetxattr(fd, "user.vela.label", label.bytes, label.length, 0);
#else
        if (ok) fsetxattr(fd, "local.vela.label", label.bytes, label.length, 0, 0);
#endif
        if (close(fd) != 0) ok = NO;
        if (!ok) unlinkat(dir, name, 0);
    }
    close(dir);
    return ok ? vx_ok(name, strlen(name)) : vx_error("Could not save file");
}

// Share the same owner directory and bounded descriptor read for browser
// downloads and outbound attachments. Only downloads set the response body.
NSData *VWReadStoredFile(NSString *owner, NSString *key, NSUInteger limit) {
    if (!VWDatabase() || !VWMatch(key, @"[a-f0-9-]{36}")) return nil;
    int dir = directory(owner, NO);
    if (dir < 0) return nil;
    int fd = openat(dir, key.fileSystemRepresentation, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    close(dir);
    if (fd < 0) return nil;
    struct stat st;
    BOOL ok = !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size >= 0 && (NSUInteger)st.st_size <= limit;
    NSMutableData *data = nil;
    if (ok) {
        data = [NSMutableData dataWithLength:(NSUInteger)st.st_size];
        NSUInteger offset = 0;
        while (offset < data.length) {
            ssize_t n = read(fd, (uint8_t *)data.mutableBytes + offset, data.length - offset);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { ok = NO; break; }
            offset += n;
        }
    }
    close(fd);
    return ok ? data : nil;
}

uint64_t vx_ext_loadFile(const char *owner, const char *key, uint64_t remove) {
    if (!remove) {
        NSData *bytes = VWReadStoredFile(@(owner), @(key), 2 * 1024 * 1024);
        if (bytes) VWCurrent().binary = bytes;
        return bytes != nil;
    }
    if (!VWMatch(@(key), @"[a-f0-9-]{36}")) return 0;
    int dir = directory(@(owner), NO);
    if (dir < 0) return 0;
    BOOL ok = !unlinkat(dir, key, 0);
    close(dir);
    return ok;
}

vx_result vx_ext_storedFiles(const char *owner) {
    int fd = directory(@(owner), NO);
    if (fd < 0) return errno == ENOENT ? vx_ok("[]", 2) : vx_error("Could not open storage");
    DIR *dir = fdopendir(fd);
    if (!dir) { close(fd); return vx_error("Could not read storage"); }
    NSMutableArray *records = [NSMutableArray array];
    struct dirent *entry;
    while ((entry = readdir(dir))) {
        @autoreleasepool {
            NSString *key = [NSString stringWithUTF8String:entry->d_name];
            if (!VWMatch(key, @"[a-f0-9-]{36}")) continue;
            int file = openat(dirfd(dir), entry->d_name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
            if (file < 0) continue;
            struct stat st;
            if (fstat(file, &st) == 0 && S_ISREG(st.st_mode)) {
                char name[256];
#ifdef __linux__
                ssize_t n = fgetxattr(file, "user.vela.label", name, sizeof name);
#else
                ssize_t n = fgetxattr(file, "local.vela.label", name, sizeof name, 0, 0);
#endif
                NSString *label = n > 0 ? [[NSString alloc] initWithBytes:name length:n encoding:NSUTF8StringEncoding] : nil;
                [records addObject:@{@"key":key, @"name":label ?: key, @"size":@(st.st_size)}];
            }
            close(file);
        }
    }
    closedir(dir);
    [records sortUsingDescriptors:@[[NSSortDescriptor sortDescriptorWithKey:@"name" ascending:YES]]];
    NSData *bytes = [NSJSONSerialization dataWithJSONObject:records options:0 error:NULL];
    return bytes ? vx_ok(bytes.bytes, bytes.length) : vx_error("Could not list files");
}
