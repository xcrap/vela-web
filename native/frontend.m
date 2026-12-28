#import "transport.h"
#import "auth_crypto.h"
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

// Serve only explicitly allowed assets in one directory. A bad deployment
// cannot turn a symlink, FIFO or path parameter into a file read.
static NSData *asset(NSString *name) {
    if (!VWMatch(name, @"[A-Za-z0-9_-]+[.](?:js|css)")) return nil;
    int dir = open("public", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (dir < 0) return nil;
    int assets = openat(dir, "assets", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    close(dir);
    if (assets < 0) return nil;
    int fd = openat(assets, name.fileSystemRepresentation, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    close(assets);
    if (fd < 0) return nil;
    NSData *data = nil;
    struct stat s;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode) && s.st_size > 0 && s.st_size <= 4 * 1024 * 1024) {
        size_t size = (size_t)s.st_size, used = 0;
        NSMutableData *buffer = [NSMutableData dataWithLength:size];
        while (used < size) {
            ssize_t n = read(fd, (uint8_t *)buffer.mutableBytes + used, size - used);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) break;
            used += (size_t)n;
        }
        if (used == size) data = buffer;
    }
    close(fd);
    return data;
}

const char *vx_ext_assetVersion(void) {
    NSData *data = asset(@"app.js");
    if (!data) return VWText(@"");
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, hash);
    NSMutableString *digest = [NSMutableString string];
    for (unsigned i = 0; i < sizeof hash; i++) [digest appendFormat:@"%02x", hash[i]];
    return VWText(digest);
}

vx_result vx_ext_assetText(const char *file) {
    NSString *text = VWDecode(asset(@(file)));
    return text ? vx_ok(text.UTF8String, strlen(text.UTF8String)) : vx_error("Asset unavailable");
}

const char *vx_ext_target(void) { return VWText(VWCurrent().target); }

static NSSet *selection(NSString *key) {
    NSMutableSet *names = [NSMutableSet set];
    for (NSString *name in [VWHeader(key) componentsSeparatedByString:@","]) {
        NSString *trimmed = [name stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (trimmed.length) [names addObject:trimmed];
    }
    return names;
}

static BOOL partial(NSString *component) {
    return [VWHeader(@"x-inertia") isEqual:@"true"] &&
           [VWHeader(@"x-inertia-partial-component") isEqual:component];
}

static BOOL requested(NSString *component, NSString *field) {
    if (!partial(component)) return NO;
    NSSet *except = selection(@"x-inertia-partial-except");
    if (except.count) return ![except containsObject:field];
    return [selection(@"x-inertia-partial-data") containsObject:field];
}

uint64_t vx_ext_pageRequested(const char *component, const char *field) {
    return requested(@(component), @(field));
}

static NSMutableDictionary *settings(NSString *key) {
    if (!VWState()[key]) VWState()[key] = [NSMutableDictionary dictionary];
    return VWState()[key];
}

vx_result vx_ext_pageOption(const char *op, const char *field, const char *value) {
    NSString *key = @(field);
    if (!VWState() || !VWMatch(key, @"[A-Za-z0-9._-]{1,100}")) return vx_error("Invalid prop name");
    if (!strcmp(op, "defer")) {
        if (!VWMatch(@(value), @"[A-Za-z0-9._-]{1,100}")) return vx_error("Invalid deferred group");
        settings(@"defer")[key] = @(value);
    } else if (!strcmp(op, "share") || !strcmp(op, "scroll") || !strcmp(op, "flash")) {
        id data = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(value))
            options:NSJSONReadingFragmentsAllowed error:NULL];
        if (!data || (!strcmp(op, "scroll") && ![data isKindOfClass:NSDictionary.class]))
            return vx_error("Invalid prop value");
        settings(@(op))[key] = data;
    } else if (!strcmp(op, "merge") || !strcmp(op, "prepend") || !strcmp(op, "deepMerge")) {
        settings(@"merge")[key] = [@(op) stringByAppendingString:@"Props"];
    } else if (!strcmp(op, "history") && ([key isEqual:@"encryptHistory"] || [key isEqual:@"clearHistory"])) {
        settings(@"history")[key] = @(!strcmp(value, "true"));
    } else return vx_error("Invalid page option");
    return vx_ok("", 0);
}

vx_result vx_ext_pageData(const char *name, const char *json, const char *version) {
    NSString *component = @(name);
    id document = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(json)) options:0 error:NULL];
    if (![document isKindOfClass:NSDictionary.class]) return vx_error("Expected a props object");
    NSMutableDictionary *props = [settings(@"share") mutableCopy];
    [props addEntriesFromDictionary:document];
    BOOL reload = partial(component);
    BOOL selected = selection(@"x-inertia-partial-data").count || selection(@"x-inertia-partial-except").count;
    if (reload && selected) {
        for (NSString *key in props.allKeys)
            if (!requested(component, key)) [props removeObjectForKey:key];
    }
    NSMutableDictionary *page = [@{@"component":component, @"url":VWCurrent().target ?: @"/",
                                   @"version":@(version), @"props":props} mutableCopy];
    [page addEntriesFromDictionary:settings(@"history")];
    if (settings(@"flash").count) page[@"flash"] = settings(@"flash");
    NSMutableDictionary *deferred = [NSMutableDictionary dictionary];
    for (NSString *key in settings(@"defer")) {
        if (requested(component, key)) continue;
        [props removeObjectForKey:key];
        NSString *group = settings(@"defer")[key];
        if (!deferred[group]) deferred[group] = [NSMutableArray array];
        [deferred[group] addObject:key];
    }
    if (!reload && deferred.count) page[@"deferredProps"] = deferred;
    if (!props[@"errors"]) props[@"errors"] = @{};
    NSSet *reset = selection(@"x-inertia-reset");
    for (NSString *key in settings(@"merge")) {
        NSString *root = [key componentsSeparatedByString:@"."].firstObject;
        if (!props[root] || [reset containsObject:root]) continue;
        NSString *label = settings(@"merge")[key];
        if (!page[label]) page[label] = [NSMutableArray array];
        [page[label] addObject:key];
    }
    for (NSString *key in settings(@"scroll")) {
        if (!props[key]) continue;
        if (!page[@"scrollProps"]) page[@"scrollProps"] = [NSMutableDictionary dictionary];
        NSMutableDictionary *pager = [settings(@"scroll")[key] mutableCopy];
        pager[@"reset"] = @([reset containsObject:key]);
        page[@"scrollProps"][key] = pager;
    }
    NSData *data = [NSJSONSerialization dataWithJSONObject:page options:0 error:NULL];
    NSString *script = [VWDecode(data) stringByReplacingOccurrencesOfString:@"<" withString:@"\\u003c"];
    return script ? vx_ok(script.UTF8String, strlen(script.UTF8String)) : vx_error("Invalid page data");
}

// The client and renderer come from the same trusted Vite project. The
// renderer receives only the browser-visible page on stdin, never app secrets.
const char *vx_ext_pageRender(const char *data) {
    if (!getenv("VELA_SSR_NODE")) return VWText(@"");
    NSDictionary *task = @{@"kind":@"inertia", @"name":@"render", @"input":@(data)};
    NSDictionary *result = [VWControlCall(@{@"tasks":@[task], @"ms":@3000})[@"result"] firstObject];
    NSString *html = result[@"stdout"];
    if (![result[@"status"] isEqual:@0] || [result[@"timeout"] boolValue] ||
        ![html hasPrefix:@"<script data-page=\"app\" type=\"application/json\">"] ||
        ![html containsString:@"<div data-server-rendered=\"true\" id=\"app\">"]) {
        VWSetHeader(@"X-Vela-SSR", @"fallback");
        return VWText(@"");
    }
    VWSetHeader(@"X-Vela-SSR", @"rendered");
    return VWText(html);
}
