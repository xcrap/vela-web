#import "transport.h"
#import "cors.h"
#include <sqlite3.h>
#include <sys/socket.h>
#include <poll.h>
#include <time.h>

NSData *VWUTF8(NSString *text) { return [text dataUsingEncoding:NSUTF8StringEncoding]; }
NSString *VWDecode(NSData *data) {
    if (!data || (data.length && memchr(data.bytes, 0, data.length))) return nil;
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
}

static int hexDigit(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

// Reject incomplete escapes, NUL and malformed UTF-8 identically on both
// hosts. Form decoding treats + as space, but a path segment keeps it.
static NSString *decodePart(NSString *input, BOOL form) {
    NSMutableData *data = [VWUTF8(input) mutableCopy];
    uint8_t *bytes = data.mutableBytes;
    NSUInteger out = 0;
    for (NSUInteger i = 0; i < data.length; i++) {
        uint8_t c = bytes[i];
        if (c == '%') {
            if (data.length - i < 3) return nil;
            int hi = hexDigit(bytes[i+1]), lo = hexDigit(bytes[i+2]);
            if (hi < 0 || lo < 0) return nil;
            c = (uint8_t)(hi * 16 + lo);
            i += 2;
        } else if (form && c == '+') c = ' ';
        bytes[out++] = c;
    }
    data.length = out;
    return VWDecode(data);
}

NSString *VWUnescape(NSString *raw) { return decodePart(raw, NO); }

// Query fields stay separate from the submitted body, including in workers.
const char *vx_ext_webQueryDocument(void) {
    NSDictionary *query = VWCurrent().query ?: @{};
    return VWText(VWDecode([NSJSONSerialization dataWithJSONObject:query options:0 error:NULL]));
}

vx_result vx_ext_rawBody(void) {
    if (!VWCurrent()) return vx_error("No current request");
    if ([VWHeader(@"content-type").lowercaseString hasPrefix:@"multipart/form-data"])
        return vx_error("Use the upload API for multipart bodies");
    NSData *body = VWState()[@"rawBody"];
    return body.length ? vx_ok(body.bytes, body.length) : vx_ok("", 0);
}

void vx_ext_webVaryAccept(void) {
    NSString *vary = VWCurrent().outgoing[@"vary"];
    for (NSString *field in [vary componentsSeparatedByString:@","]) {
        NSString *name = [field stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if ([name isEqual:@"*"] || [name.lowercaseString isEqual:@"accept"]) return;
    }
    VWSetHeader(@"Vary", vary.length ? [vary stringByAppendingString:@", Accept"] : @"Accept");
}

// Expand only terminal [] notation, before a dictionary can lose wire order.
// The signed count keeps files and text in separate lists. Never mix explicit
// and implicit indices at the same level, even when their keys would differ.
NSString *VWFieldName(NSString *name, NSMutableDictionary *seen, BOOL file) {
    if (!name.length) return nil;
    BOOL append = [name hasSuffix:@"[]"];
    NSInteger previous = [seen[name] integerValue];
    if (previous && (!append || (previous < 0) != file)) return nil;
    NSString *base = append ? [name substringToIndex:name.length - 2] : name;
    if (!base.length) return nil;
    if (!previous) {
        for (NSString *other in seen) {
            BOOL list = [other hasSuffix:@"[]"];
            if (!list && !append) continue;
            NSString *key = list ? [other substringToIndex:other.length - 2] : other;
            if ([key isEqual:base] || (list && [base hasPrefix:[key stringByAppendingString:@"["]]) ||
                (append && [key hasPrefix:[base stringByAppendingString:@"["]])) return nil;
        }
    }
    seen[name] = @(previous + (file ? -1 : 1));
    if (!append) return name;
    return [NSString stringWithFormat:@"%@[%ld]", base, (long)(file ? -previous : previous)];
}

static NSDictionary *fields(NSString *source, BOOL query) {
    if (!source) return nil;
    if (!source.length) return @{};
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    NSMutableDictionary *seen = [NSMutableDictionary dictionary];
    for (NSString *pair in [source componentsSeparatedByString:@"&"]) {
        NSRange eq = [pair rangeOfString:@"="];
        if (eq.location == NSNotFound && !query) return nil;
        NSString *name = decodePart(eq.location == NSNotFound ? pair : [pair substringToIndex:eq.location], YES);
        NSString *value = eq.location == NSNotFound ? @"" : decodePart([pair substringFromIndex:NSMaxRange(eq)], YES);
        name = VWFieldName(name, seen, NO);
        if (!name || !value || result[name] || result.count >= 100) return nil;
        result[name] = value;
    }
    return result;
}

static BOOL target(VWRequest *r, NSString *uri) {
    if (![uri hasPrefix:@"/"] || [uri hasPrefix:@"//"] || [uri containsString:@"#"] || !VWMatch(uri, @"[!-~]+")) return NO;
    NSRange sep = [uri rangeOfString:@"?"];
    r.query = @{};
    if (sep.location != NSNotFound) {
        r.query = fields([uri substringFromIndex:NSMaxRange(sep)], YES);
        if (!r.query) return NO;
        uri = [uri substringToIndex:sep.location];
    }
    NSMutableArray *parts = [NSMutableArray array];
    for (NSString *raw in [uri componentsSeparatedByString:@"/"]) {
        NSString *part = VWUnescape(raw);
        if (!part || [part isEqual:@"."] || [part isEqual:@".."] ||
            [part containsString:@"/"] || [part containsString:@"\\"] ||
            [part rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound) return NO;
        [parts addObject:part];
    }
    r.path = [parts componentsJoinedByString:@"/"];
    return YES;
}

BOOL VWLocalLocation(NSString *path) {
    // Use the same decoded segment checks as the next request.
    return path.length <= VWTargetLimit && VWMatch(path, @"/[A-Za-z0-9_./~%-]*") &&
        target([VWRequest new], path);
}

// Keep the original JSON text, including integer and decimal spellings.
// json_tree sees duplicate keys before a dictionary decoder could collapse them.
BOOL VWValidJSONObject(NSData *data) {
    // Match the native JSON module's nesting bound before decoding.
    int depth = 0;
    BOOL quoted = NO;
    const uint8_t *bytes = data.bytes;
    for (NSUInteger i = 0; i < data.length; i++) {
        uint8_t c = bytes[i];
        if (quoted && c == '\\') { i++; continue; }
        if (c == '"') quoted = !quoted;
        if (quoted) continue;
        if ((c == '[' || c == '{') && ++depth > 128) return NO;
        if (c == ']' || c == '}') --depth;
    }
    if (![[NSJSONSerialization JSONObjectWithData:data options:0 error:NULL]
          isKindOfClass:NSDictionary.class]) return NO;
    sqlite3 *db = NULL;
    sqlite3_stmt *stmt = NULL;
    const char *sql = "SELECT json_valid(?1) AND NOT EXISTS ("
        "SELECT 1 FROM json_tree(?1) GROUP BY parent,key HAVING count(*)>1 "
        "OR instr(key,char(0)) OR instr(atom,char(0)))";
    BOOL ok = sqlite3_open(":memory:", &db) == SQLITE_OK &&
        sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 1, data.bytes, (int)data.length, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_step(stmt) == SQLITE_ROW && sqlite3_column_int(stmt, 0);
    sqlite3_finalize(stmt);
    sqlite3_close(db);
    return ok;
}

// One shared deadline for headers and the full body.
static ssize_t readUntil(int fd, void *target, size_t count, uint64_t deadline) {
    struct pollfd input = {.fd = fd, .events = POLLIN};
    for (;;) {
        uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
        if (now >= deadline) return -1;
        int ms = (int)((deadline - now + 999999) / 1000000);
        int ready = poll(&input, 1, ms);
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0) return -1;
        ssize_t n = recv(fd, target, count, MSG_DONTWAIT);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        return n;
    }
}

// A proxy can write the headers and body separately. Closing a Unix socket
// with an outstanding write may discard the 403 and give the proxy EPIPE.
// Only discard a small, unambiguous body. Never decode it or extend the
// request deadline to wait for a rejected client.
static void discardRejectedBody(VWRequest *r, NSUInteger received, uint64_t deadline) {
    NSString *length = r.headers[@"content-length"];
    if (!length || r.headers[@"expect"] || r.headers[@"transfer-encoding"] ||
        !VWMatch(length, @"[0-9]{1,8}")) return;
    NSUInteger size = length.integerValue;
    if (size > 16384 || received >= size) return;
    uint64_t limit = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 250000000ULL;
    uint8_t bytes[4096];
    while (received < size) {
        ssize_t n = readUntil(r.fd, bytes, MIN(sizeof bytes, size - received), MIN(deadline, limit));
        if (n <= 0) break;
        received += (NSUInteger)n;
    }
}

static int readHead(VWRequest *r, NSMutableData *buffer, int port, uint64_t deadline) {
    NSData *delimiter = VWUTF8(@"\r\n\r\n");
    NSRange end;
    uint8_t bytes[4096];
    for (;;) {
        NSUInteger start = buffer.length > 3 ? buffer.length - 3 : 0;
        ssize_t n = readUntil(r.fd, bytes, sizeof bytes, deadline);
        if (n <= 0) return 408;
        [buffer appendBytes:bytes length:n];
        end = [buffer rangeOfData:delimiter options:0 range:NSMakeRange(start, buffer.length - start)];
        if (end.location != NSNotFound) break;
        if (buffer.length > 16384) return 431;
    }
    if (end.location > 16384) return 431;
    NSString *head = VWDecode([buffer subdataWithRange:NSMakeRange(0, end.location)]);
    [buffer replaceBytesInRange:NSMakeRange(0, NSMaxRange(end)) withBytes:NULL length:0];
    NSArray *lines = [head componentsSeparatedByString:@"\r\n"];
    NSArray *request = [lines.firstObject componentsSeparatedByString:@" "];
    if (request.count != 3 || ![@[@"HTTP/1.1", @"HTTP/1.0"] containsObject:request[2]]) return 400;
    if (![@[@"GET", @"POST", @"PUT", @"PATCH", @"DELETE", @"HEAD", @"OPTIONS"] containsObject:request[0]]) return 501;
    r.head = [request[0] isEqual:@"HEAD"];
    r.method = r.head ? @"GET" : request[0];
    if ([request[1] length] > VWTargetLimit) return 414;
    r.target = request[1];
    if (!target(r, r.target)) return 400;
    NSMutableDictionary *headers = [NSMutableDictionary dictionary];
    for (NSUInteger i = 1; i < lines.count; ++i) {
        NSString *line = lines[i];
        NSRange colon = [line rangeOfString:@":"];
        if (colon.location == NSNotFound) return 400;
        NSString *name = [line substringToIndex:colon.location].lowercaseString;
        NSString *value = [[line substringFromIndex:NSMaxRange(colon)]
                           stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (!VWMatch(name, @"[a-z0-9._-]+") ||
            (value.length && !VWMatch(value, @"[\\t -~]+"))) return 400;
        // Accept is a list field. Keep wire order across repeated lines.
        if (headers[name]) {
            if (![name isEqual:@"accept"]) return 400;
            [headers[name] appendFormat:@", %@", value];
        } else {
            headers[name] = [name isEqual:@"accept"] ? [value mutableCopy] : value;
        }
    }
    headers[@"x-request-id"] = r.state[@"id"];
    r.headers = headers;
    NSString *host = VWHeader(@"host").lowercaseString;
    NSString *origin = VWOrigin();
    if (origin) {
        if (![host isEqual:[origin substringFromIndex:8]] ||
            ![headers[@"x-forwarded-proto"] isEqual:@"https"]) return 400;
    } else {
        if (![@[@"localhost", @"127.0.0.1", [NSString stringWithFormat:@"localhost:%d", port],
                [NSString stringWithFormat:@"127.0.0.1:%d", port]] containsObject:host]) return 400;
        origin = [@"http://" stringByAppendingString:host];
    }
    int cors = VWCORSCheck(r, origin);
    if (cors == 403) discardRejectedBody(r, buffer.length, deadline);
    if (cors) return cors;
    if (headers[@"transfer-encoding"]) return 400;
    if (headers[@"content-encoding"]) return 415;
    if (headers[@"expect"]) return 417;
    return 0;
}

int VWReadRequest(VWRequest *r, int port) {
    NSMutableData *data = [NSMutableData data];
    uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 5ULL * NSEC_PER_SEC;
    int status = readHead(r, data, port, deadline);
    if (status) return status;
    NSString *length = r.headers[@"content-length"];
    if (!length && [@[@"POST", @"PUT", @"PATCH"] containsObject:r.method]) return 411;
    if (length && !VWMatch(length, @"[0-9]+")) return 400;
    NSString *type = VWHeader(@"content-type");
    BOOL multipart = [type.lowercaseString hasPrefix:@"multipart/form-data;"];
    if (length.length > 8 || length.integerValue > (multipart ? 2 * 1024 * 1024 : 16384)) return 413;
    NSUInteger size = length.integerValue;
    if (data.length > size || (size && ([r.method isEqual:@"GET"] || r.state[@"preflight"]))) return 400;
    if (!size) return 0;
    uint8_t chunk[8192];
    while (data.length < size) {
        ssize_t n = readUntil(r.fd, chunk, MIN(sizeof chunk, size - data.length), deadline);
        if (n <= 0) return 400;
        [data appendBytes:chunk length:n];
    }
    if (multipart) return VWMultipart(r, data, type) ? 0 : 400;
    if (!VWMatch(type.lowercaseString, @"application/(json|x-www-form-urlencoded)(; *charset=\"?utf-8\"?)?")) return 415;
    NSString *text = VWDecode(data);
    if (!text) return 400;
    r.state[@"rawBody"] = data;
    if ([type.lowercaseString hasPrefix:@"application/json"]) {
        if (!VWValidJSONObject(data)) return 400;
        r.body = text;
    } else {
        NSDictionary *form = fields(text, NO);
        if (!form) return 400;
        r.body = VWDecode([NSJSONSerialization dataWithJSONObject:form options:0 error:NULL]);
    }
    return 0;
}
