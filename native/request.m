#import "transport.h"
#include <sqlite3.h>
#include <sys/socket.h>
#include <poll.h>
#include <time.h>

NSData *VWUTF8(NSString *text) { return [text dataUsingEncoding:NSUTF8StringEncoding]; }
NSString *VWDecode(NSData *data) {
    if (!data || (data.length && memchr(data.bytes, 0, data.length))) return nil;
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
}

static NSString *unquote(NSString *input) {
    NSString *s = [[input stringByReplacingOccurrencesOfString:@"+" withString:@" "]
                   stringByRemovingPercentEncoding];
    if (!s || [s lengthOfBytesUsingEncoding:NSUTF8StringEncoding] != strlen(s.UTF8String)) return nil;
    return s;
}

static NSDictionary *fields(NSString *source, BOOL query) {
    if (!source) return nil;
    if (!source.length) return @{};
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    for (NSString *pair in [source componentsSeparatedByString:@"&"]) {
        NSRange eq = [pair rangeOfString:@"="];
        if (eq.location == NSNotFound && !query) return nil;
        NSString *name = unquote(eq.location == NSNotFound ? pair : [pair substringToIndex:eq.location]);
        NSString *value = eq.location == NSNotFound ? @"" : unquote([pair substringFromIndex:NSMaxRange(eq)]);
        if (!name.length || !value || result[name] || result.count >= 100) return nil;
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
        NSString *part = raw.stringByRemovingPercentEncoding;
        if (!part || [part isEqual:@"."] || [part isEqual:@".."] ||
            [part containsString:@"/"] || [part containsString:@"\\"] ||
            [part rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound) return NO;
        [parts addObject:part];
    }
    r.path = [parts componentsJoinedByString:@"/"];
    return YES;
}

// Keep the original JSON text, including integer and decimal spellings.
// json_tree sees duplicate keys before a dictionary decoder could collapse them.
static BOOL validObject(NSData *data) {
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
    if ([request[1] length] > 2048) return 414;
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
        if (!VWMatch(name, @"[a-z0-9._-]+") || headers[name] ||
            (value.length && !VWMatch(value, @"[\\t -~]+"))) return 400;
        headers[name] = value;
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
    if (headers[@"origin"] && ![headers[@"origin"] isEqual:origin]) return 403;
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
    if (data.length > size || (size && [r.method isEqual:@"GET"])) return 400;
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
    if ([type.lowercaseString hasPrefix:@"application/json"]) {
        if (!validObject(data)) return 400;
        r.body = text;
    } else {
        NSDictionary *form = fields(text, NO);
        if (!form) return 400;
        r.body = VWDecode([NSJSONSerialization dataWithJSONObject:form options:0 error:NULL]);
    }
    return 0;
}
