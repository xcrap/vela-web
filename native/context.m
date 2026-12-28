#import "transport.h"
#import <sqlite3.h>
#include <arpa/inet.h>

static NSString *serviceKey(const char *name) {
    return VWMatch(@(name), @"[a-zA-Z0-9._-]{1,100}") ? [@"service." stringByAppendingString:@(name)] : nil;
}

vx_result vx_ext_service(const char *name, const char *value, uint64_t set) {
    NSString *key = serviceKey(name);
    if (!VWState() || !key) return vx_error("Invalid service or no active request");
    if (set) VWState()[key] = @(value);
    NSString *bound = VWState()[key];
    return bound ? vx_ok(bound.UTF8String, strlen(bound.UTF8String)) : vx_error("Service not bound");
}

const char *vx_ext_configValue(const char *name, const char *fallback) {
    if (!VWMatch(@(name), @"[A-Z_][A-Z_0-9]{0,80}")) return VWText(@(fallback));
    const char *value = getenv([@"VELA_CONFIG_" stringByAppendingString:@(name)].UTF8String);
    return VWText(value ? @(value) : @(fallback));
}

void vx_ext_recordEvent(const char *event) {
    // Events contain a fixed label and duration only. Request data stays out.
    if (!VWState() || !VWMatch(@(event), @"[a-z][a-z._-]{0,63}")) return;
    NSMutableArray *trace = VWState()[@"events"];
    if (!trace) VWState()[@"events"] = trace = [NSMutableArray array];
    if (trace.count < 32) [trace addObject:@{@"event":@(event),
        @"at_ns":@(clock_gettime_nsec_np(CLOCK_MONOTONIC))}];
}

const char *vx_ext_clientAddress(void) {
    if (!VWOrigin()) return VWText(@"127.0.0.1");
    // A single trusted proxy must overwrite this header with the transport peer.
    const char *remote = VWHeader(@"x-forwarded-for").UTF8String;
    struct in6_addr address;
    char buffer[INET6_ADDRSTRLEN];
    int family = strchr(remote, ':') ? AF_INET6 : AF_INET;
    if (inet_pton(family, remote, &address) != 1 || !inet_ntop(family, &address, buffer, sizeof buffer))
        return VWText(@"unknown");
    return VWText(@(buffer));
}

// One atomic upsert per attempt, shared by every worker using this database.
vx_result vx_ext_rateWindow(const char *key, uint64_t count, uint64_t seconds) {
    if (!VWDatabase() || !*key || strlen(key) > 256 || !count || count > 1000000 ||
        !seconds || seconds > 86400) return vx_error("Invalid rate limit");
    sqlite3 *db = NULL;
    sqlite3_stmt *stmt = NULL;
    const char *sql = "INSERT INTO _vx_limits(bucket,hits,expires) VALUES(?,1,unixepoch()+?) "
        "ON CONFLICT(bucket) DO UPDATE SET hits=CASE WHEN expires<=unixepoch() THEN 1 ELSE hits+1 END,"
        "expires=CASE WHEN expires<=unixepoch() THEN excluded.expires ELSE expires END "
        "RETURNING hits, expires-unixepoch()";
    BOOL ok = sqlite3_open_v2(VWDatabase().fileSystemRepresentation, &db, SQLITE_OPEN_READWRITE, NULL) == SQLITE_OK &&
        sqlite3_busy_timeout(db, 1000) == SQLITE_OK &&
        sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) == SQLITE_OK &&
        sqlite3_bind_text(stmt, 1, key, -1, SQLITE_STATIC) == SQLITE_OK &&
        sqlite3_bind_int64(stmt, 2, seconds) == SQLITE_OK && sqlite3_step(stmt) == SQLITE_ROW;
    long long hits = ok ? sqlite3_column_int64(stmt, 0) : 0;
    int wait = ok ? sqlite3_column_int(stmt, 1) : 0;
    ok = ok && sqlite3_step(stmt) == SQLITE_DONE;
    sqlite3_finalize(stmt);
    if (ok && !arc4random_uniform(64))
        sqlite3_exec(db, "DELETE FROM _vx_limits WHERE expires<=unixepoch()", NULL, NULL, NULL);
    sqlite3_close(db);
    if (!ok) return vx_error("Rate limit unavailable");
    BOOL blocked = hits > (long long)count;
    VWSetHeader(@"X-RateLimit-Limit", @(count).stringValue);
    VWSetHeader(@"X-RateLimit-Remaining", @(blocked ? 0 : count-hits).stringValue);
    if (blocked) VWSetHeader(@"Retry-After", @(MAX(1, wait)).stringValue);
    return vx_ok(blocked ? "wait" : "ok", blocked ? 4 : 2);
}

vx_result vx_ext_webPath(const char *pattern, const char *parameters) {
    id values = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(parameters)) options:0 error:NULL];
    if (![values isKindOfClass:NSDictionary.class] || ![@(pattern) hasPrefix:@"/"])
        return vx_error("Expected a route and parameter object");
    NSMutableArray *parts = [NSMutableArray array];
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"];
    for (NSString *part in [[@(pattern) substringFromIndex:1] componentsSeparatedByString:@"/"]) {
        NSString *value = part;
        if (VWMatch(part, @"[{][a-zA-Z_][a-zA-Z_0-9]*[}]"))
            value = values[[part substringWithRange:NSMakeRange(1, part.length-2)]];
        if (![value isKindOfClass:NSString.class] || (!value.length && strcmp(pattern, "/")) ||
            [value isEqual:@"."] || [value isEqual:@".."] || [value containsString:@"/"] ||
            [value containsString:@"\\"] || [value rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound)
            return vx_error("Missing or invalid route parameter");
        [parts addObject:[value stringByAddingPercentEncodingWithAllowedCharacters:safe]];
    }
    NSString *path = [@"/" stringByAppendingString:[parts componentsJoinedByString:@"/"]];
    return vx_ok(path.UTF8String, strlen(path.UTF8String));
}

extern uint64_t VWClockNow(void);
uint64_t vx_ext_unixTime(void) { return VWClockNow(); }

vx_result vx_ext_dateText(uint64_t timestamp, const char *zone, const char *pattern) {
    NSTimeZone *tz = [NSTimeZone timeZoneWithName:@(zone)];
    if (!tz || timestamp > 253402300799ULL || !*pattern || strlen(pattern) > 128)
        return vx_error("Invalid date, time zone or format");
    NSDateFormatter *formatter = [NSDateFormatter new];
    formatter.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    formatter.timeZone = tz;
    formatter.dateFormat = @(pattern);
    NSString *date = [formatter stringFromDate:[NSDate dateWithTimeIntervalSince1970:timestamp]];
    return date.length ? vx_ok(date.UTF8String, strlen(date.UTF8String)) : vx_error("Invalid date format");
}

uint64_t vx_ext_lottery(uint64_t wins, uint64_t total) {
    return total && total <= UINT32_MAX && wins <= total && arc4random_uniform((uint32_t)total) < wins;
}

const char *vx_ext_slug(const char *input) {
    NSMutableString *s = [@(input).lowercaseString mutableCopy];
    CFStringTransform((__bridge CFMutableStringRef)s, NULL, kCFStringTransformToLatin, false);
    CFStringTransform((__bridge CFMutableStringRef)s, NULL, kCFStringTransformStripCombiningMarks, false);
    NSString *slug = [s.lowercaseString stringByReplacingOccurrencesOfString:@"[^a-z0-9]+" withString:@"-"
        options:NSRegularExpressionSearch range:NSMakeRange(0, s.lowercaseString.length)];
    return VWText([slug stringByTrimmingCharactersInSet:[NSCharacterSet characterSetWithCharactersInString:@"-"]]);
}
