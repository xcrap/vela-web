#import "transport.h"
#include <math.h>

enum { maxFields = 16, maxInput = 4096, maxContext = 1536, maxEntry = 4095 };

static BOOL sensitive(NSString *name) {
    NSString *key = [[name.lowercaseString componentsSeparatedByCharactersInSet:
                      [NSCharacterSet characterSetWithCharactersInString:@"_.-"]] componentsJoinedByString:@""];
    for (NSString *label in @[@"token", @"secret", @"password", @"passwd", @"passphrase", @"authorization",
                              @"credential", @"cookie", @"session", @"csrf", @"recovery", @"apikey", @"authkey",
                              @"privatekey", @"accesskey", @"signingkey", @"signature", @"otp", @"authcode"])
        if ([key containsString:label]) return YES;
    return [@[@"auth", @"key", @"code", @"pwd", @"pin", @"pass", @"headers", @"body", @"sid"] containsObject:key];
}

// Backstop for common credential formats placed under an unrelated key.
// Avoid logging free-form request data even with this filter.
static BOOL credential(NSString *value) {
    NSString *pattern = @"(?i)(?:bearer|basic)\\s+|vxt_|eyJ[A-Za-z0-9_-]+[.][A-Za-z0-9_-]+[.]|"
                         "[a-f0-9]{32}|://[^/\\s]+@|(?:token|secret|password|api[_-]?key)\\s*[:=]";
    return [value rangeOfString:pattern options:NSRegularExpressionSearch].location != NSNotFound;
}

static NSDictionary *fields(const char *json) {
    if (vx_len(json) > maxInput || vx_len(json) != strlen(json)) return nil;
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(json)) options:0 error:NULL];
    if (![input isKindOfClass:NSDictionary.class] || input.count > maxFields) return nil;
    NSMutableDictionary *safe = [NSMutableDictionary dictionary];
    for (NSString *key in input) {
        if (!VWMatch(key, @"[A-Za-z_][A-Za-z0-9_.-]{0,47}") || credential(key)) return nil;
        id value = input[key];
        BOOL hidden = sensitive(key);
        if ([value isKindOfClass:NSString.class]) {
            if (!hidden && VWUTF8(value).length > 512) return nil;
            hidden = hidden || credential(value);
        } else if ([value isKindOfClass:NSNumber.class]) {
            if (!isfinite([value doubleValue])) return nil;
        } else if (value != NSNull.null) return nil;
        safe[key] = hidden ? @"[REDACTED]" : value;
    }
    return safe;
}

static NSData *encode(NSDictionary *record) {
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:record options:NSJSONWritingSortedKeys error:NULL];
    // Keep one physical record even in readers that recognize Unicode
    // separators. JSON serialization has already escaped CR and LF.
    NSString *line = VWDecode(encoded);
    line = [line stringByReplacingOccurrencesOfString:@"\xc2\x85" withString:@"\\u0085"];
    line = [line stringByReplacingOccurrencesOfString:@"\u2028" withString:@"\\u2028"];
    line = [line stringByReplacingOccurrencesOfString:@"\u2029" withString:@"\\u2029"];
    return VWUTF8(line);
}

vx_result vx_ext_logContext(const char *json) {
    NSMutableDictionary *state = VWState();
    if (!state) return vx_error("Log context requires an HTTP request");
    if (!*json) {
        [state removeObjectForKey:@"log.context"];
        return vx_ok("", 0);
    }
    NSDictionary *updates = fields(json);
    if (!updates) return vx_error("Expected bounded scalar log fields");
    NSMutableDictionary *merged = [state[@"log.context"] mutableCopy] ?: [NSMutableDictionary dictionary];
    [merged addEntriesFromDictionary:updates];
    if (merged.count > maxFields || encode(merged).length > maxContext)
        return vx_error("Log context exceeds limit");
    state[@"log.context"] = merged;
    return vx_ok("", 0);
}

vx_result vx_ext_applicationLog(const char *severity, const char *event, const char *json) {
    NSArray *levels = @[@"debug", @"info", @"notice", @"warning", @"error", @"critical", @"alert", @"emergency"];
    const char *setting = getenv("VELA_LOG_LEVEL");
    NSString *minimum = setting ? @(setting).lowercaseString : @"off";
    NSUInteger rank = [levels indexOfObject:@(severity)];
    if (rank == NSNotFound) return vx_error("Invalid application log level");
    if ([minimum isEqual:@"off"]) return vx_ok("", 0);
    NSUInteger threshold = [levels indexOfObject:minimum];
    if (threshold == NSNotFound) return vx_error("Invalid VELA_LOG_LEVEL");
    if (rank < threshold) return vx_ok("", 0);
    if (vx_len(event) > 80 || vx_len(event) != strlen(event) || !VWMatch(@(event), @"[A-Za-z][A-Za-z0-9_.-]{0,79}") || credential(@(event)))
        return vx_error("Expected a short application event label");
    NSDictionary *values = fields(json);
    if (!values) return vx_error("Expected bounded scalar log fields");
    NSMutableDictionary *entry = [@{@"event":@(event), @"level":@(severity), @"fields":values,
        @"time_ms":@((uint64_t)(NSDate.date.timeIntervalSince1970 * 1000))} mutableCopy];
    if (VWCurrent()) {
        entry[@"request_id"] = VWHeader(@"x-request-id");
        NSString *parent = VWHeader(@"traceparent");
        if (VWMatch(parent, @"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}"))
            entry[@"trace_id"] = [parent substringWithRange:NSMakeRange(3, 32)];
        if (VWState()[@"log.context"]) entry[@"context"] = VWState()[@"log.context"];
    }
    NSData *encoded = encode(entry);
    if (!encoded || encoded.length > maxEntry) return vx_error("Application log entry exceeds limit");
    if (VWCurrent()) {
        NSDictionary *reply = VWControlCall(@{@"log":VWDecode(encoded)});
        if (![reply[@"ok"] boolValue]) return vx_error("Could not forward application log");
    } else {
        NSMutableData *line = [encoded mutableCopy];
        [line appendBytes:"\n" length:1];
        if (fwrite(line.bytes, 1, line.length, stderr) != line.length || fflush(stderr))
            return vx_error("Could not write application log");
    }
    return vx_ok("", 0);
}
