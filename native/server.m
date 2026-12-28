#import "trace.h"
#import "cors.h"
#import "inspect.h"
#import "pusher.h"
#import "orm.h"
#import "transport.h"
#include <arpa/inet.h>
#include <sys/socket.h>
#include <unistd.h>

#include "entry.h"
extern void VAFlashBegin(void);
extern const char *vx_arg(uint64_t index);

@implementation VWRequest
- (instancetype)init {
    if ((self = [super init])) {
        _uploads = [NSMutableDictionary dictionary];
        _state = [NSMutableDictionary dictionary];
        _outgoing = [NSMutableDictionary dictionary];
        _body = @"{}";
    }
    return self;
}
@end

// Vela handlers are synchronous. Each worker owns its request through return.
static _Thread_local void *active;
VWRequest *VWCurrent(void) { return (__bridge VWRequest *)active; }
NSMutableDictionary *VWState(void) { return VWCurrent().state; }
NSString *VWDatabase(void) { return VWCurrent().database; }
BOOL VWProduction(void) { return getenv("VELA_ENV") && !strcmp(getenv("VELA_ENV"), "production"); }
NSString *VWHeader(NSString *name) { return VWCurrent().headers[name.lowercaseString] ?: @""; }

int VWCallHandler(VWRequest *request) {
    active = (__bridge void *)request;
    @try {
        VAFlashBegin();
        return VelaMain();
    } @finally {
        if (VWInspect()) request.state[@"sql"] = VWDatabaseStats();
        VWDatabaseReset();
        active = NULL;
    }
}

uint64_t vx_ext_isProduction(void) { return VWProduction(); }

BOOL VWMatch(NSString *text, NSString *pattern) {
    if (!text.length) return NO;
    NSRange found = [text rangeOfString:pattern options:NSRegularExpressionSearch];
    return found.location == 0 && found.length == text.length;
}

void VWSetHeader(NSString *name, NSString *value) {
    NSString *key = name.lowercaseString;
    if ([key hasPrefix:@"access-control-"] || !VWMatch(key, @"[a-z0-9-]+") || !VWMatch(value, @"[ -~]+") ||
        [@[@"connection", @"transfer-encoding", @"upgrade", @"content-length", @"content-type",
           @"x-request-id", @"cache-control", @"strict-transport-security", @"content-security-policy", @"x-content-type-options", @"location"] containsObject:key]) return;
    if ([key isEqual:@"set-cookie"]) {
        NSMutableArray *cookies = VWCurrent().outgoing[key];
        if (!cookies) VWCurrent().outgoing[key] = cookies = [NSMutableArray array];
        [cookies addObject:value];
    } else {
        VWCurrent().outgoing[key] = value;
    }
}

const char *vx_ext_webArg(uint64_t index) {
    VWRequest *r = VWCurrent();
    if (!r) return vx_arg(index);
    switch (index) {
        case 1: return VWText(r.method);
        case 2: return VWText(r.path);
        case 3: return VWText(r.body);
        case 4: return VWText(r.database);
        default: return VWText(@"");
    }
}
const char *vx_ext_header(const char *name) { return VWText(VWHeader(@(name))); }
const char *vx_ext_query(const char *name) { return VWText(VWCurrent().query[@(name)]); }
void vx_ext_setHeader(const char *name, const char *value) { VWSetHeader(@(name), @(value)); }

void vx_ext_webRespond(uint64_t status, const char *kind, const char *allow, const char *body) {
    VWRequest *r = VWCurrent();
    if (!r) {
        printf("%llu\n%s\n%s\n%s\n", (unsigned long long)status, kind, allow, body);
        return;
    }
    if (*allow) VWSetHeader(@"Allow", @(allow));
    r.status = status;
    r.format = @(kind);
    r.payload = @(body);
}

BOOL VWWrite(int fd, NSData *data) {
    const uint8_t *p = data.bytes;
    NSUInteger left = data.length;
    while (left) {
        ssize_t n = send(fd, p, left, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return NO;
        left -= n;
        p += n;
    }
    return YES;
}

static void respond(VWRequest *r, NSInteger error) {
    // Committed streams cannot acquire a second status line after failure.
    if (r.state[@"committed"]) {
        if (error) r.status = error;
        return;
    }
    NSString *mime = @"application/json; charset=utf-8";
    NSData *body = VWUTF8(r.payload);
    if (!error) {
        if ([r.format isEqual:@"socket"] || [r.format isEqual:@"presence"] || [r.format isEqual:@"channels"]) {
            if (VWUpgrade(r)) return;
            error = 400;
        } else if (r.status < 200 || r.status > 599) {
            error = 500;
        } else if (r.status == 204 || r.status == 304) {
            body = nil;
        } else if ([r.format isEqual:@"js"]) {
            mime = @"text/javascript; charset=utf-8";
        } else if ([r.format isEqual:@"css"]) {
            mime = @"text/css; charset=utf-8";
        } else if ([r.format isEqual:@"html"]) {
            mime = @"text/html; charset=utf-8";
        } else if ([r.format isEqual:@"redirect"] &&
                   (r.status == 301 || r.status == 302 || r.status == 303) && VWLocalLocation(r.payload)) {
            r.outgoing[@"location"] = r.payload;
            body = nil;
        } else if ([r.format isEqual:@"file"] && r.binary) {
            mime = @"application/octet-stream";
            r.outgoing[@"content-disposition"] = @"attachment";
            body = r.binary;
        } else if (![r.format isEqual:@"json"] ||
                   ![NSJSONSerialization JSONObjectWithData:body options:NSJSONReadingFragmentsAllowed error:NULL]) {
            error = 500;
        }
    }
    if (error || (VWProduction() && r.status >= 500)) {
        if (!error) error = (int)r.status;
        mime = @"application/json; charset=utf-8";
        [r.outgoing removeAllObjects];
        r.status = error;
        body = [NSJSONSerialization dataWithJSONObject:@{@"error":[NSHTTPURLResponse localizedStringForStatusCode:error]}
                                              options:0 error:NULL];
    }
    if (VWWrite(r.fd, VWResponseHead(r, mime, body.length)) && !r.head) VWWrite(r.fd, body);
}

NSData *VWResponseHead(VWRequest *r, NSString *mime, NSInteger length) {
    VWCORSHeaders(r);
    NSMutableString *head = [NSMutableString stringWithFormat:
        @"HTTP/1.1 %ld %@\r\nConnection: close\r\nContent-Type: %@\r\n"
         "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
         "Content-Security-Policy: default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; connect-src 'self'; "
         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'\r\n",
         (long)r.status, [NSHTTPURLResponse localizedStringForStatusCode:r.status], mime];
    [head appendFormat:@"X-Request-ID: %@\r\n", r.state[@"id"]];
    if (VWProduction()) [head appendString:@"Strict-Transport-Security: max-age=31536000\r\n"];
    if (length < 0) [head appendString:@"Transfer-Encoding: chunked\r\n"];
    else if (r.status != 204 && r.status != 304) [head appendFormat:@"Content-Length: %lu\r\n", (unsigned long)length];
    for (NSString *key in r.outgoing) {
        id field = r.outgoing[key];
        NSArray *values = [field isKindOfClass:NSArray.class] ? field : @[field];
        for (NSString *value in values) [head appendFormat:@"%@: %@\r\n", key, value];
    }
    [head appendString:@"\r\n"];
    return VWUTF8(head);
}

void VWClient(int fd, int port, NSString *database) {
    struct timeval limit = {5, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof limit);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, sizeof limit);
    VWRequest *r = [VWRequest new];
    r.fd = fd;
    r.state[@"id"] = VWUUID();
    uint64_t start = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    r.database = database;
    active = (__bridge void *)r;
    @try {
        int error = VWReadRequest(r, port);
        if (!error) VWTraceBegin(r);
        if (!error && r.state[@"preflight"]) {
            r.status = 204;
        } else if (!error && [r.method isEqual:@"GET"] && [r.path isEqual:@"/up"]) {
            r.status = 200;
            r.format = @"json";
            r.payload = @"{\"status\":\"ok\"}";
        } else if (!error && !VWPusherRequest(r)) error = VWDispatch(r);
        respond(r, error);
    } @catch (NSException *exception) {
        fprintf(stderr, "web request failed: %s\n", exception.name.UTF8String);
        respond(r, 500);
    } @finally {
        VWTraceEnd(r, start);
        VWRemember(r, start);
        if (VWProduction() || getenv("VELA_ACCESS_LOG")) {
            for (NSDictionary *event in r.state[@"events"]) {
                uint64_t tick = [event[@"at_ns"] unsignedLongLongValue];
                fprintf(stderr, "{\"event\":\"%s\",\"id\":\"%s\",\"elapsed_ms\":%llu}\n",
                    [event[@"event"] UTF8String], [r.state[@"id"] UTF8String], (tick-start) / NSEC_PER_MSEC);
            }
            uint64_t elapsed = (clock_gettime_nsec_np(CLOCK_MONOTONIC) - start) / NSEC_PER_MSEC;
            fprintf(stderr, "{\"event\":\"request\",\"id\":\"%s\",\"method\":\"%s\","
                "\"trace_id\":\"%s\",\"status\":%ld,\"duration_ms\":%llu}\n", [r.state[@"id"] UTF8String],
                r.method.UTF8String ?: "-", [r.state[@"trace"] UTF8String] ?: "-", (long)r.status, (unsigned long long)elapsed);
        }
        active = NULL;
        close(fd);
    }
}

uint64_t vx_ext_registrationEnabled(void) {
    const char *enabled = getenv("VELA_REGISTRATION");
    return enabled ? !strcmp(enabled, "1") : !VWProduction();
}
