#import "inspect.h"

// This ring lives in the supervisor, never in the browser or a shared database.
static NSMutableArray *history;

BOOL VWInspect(void) {
    const char *enabled = getenv("VELA_WEB_INSPECT");
    return enabled && !strcmp(enabled, "1") && !VWProduction();
}

const char *vx_ext_currentPattern(void) {
    return VWText(VWState()[@"matchedPattern"]);
}

void vx_ext_routeMatched(const char *method, const char *pattern) {
    if (!VWCurrent() || strlen(pattern) > VWTargetLimit) return;
    VWState()[@"matchedPattern"] = @(pattern);
    // Coverage uses the final route chosen by the actual Vela router. Encode
    // the declared pattern to keep UTF-8 bytes out of HTTP header syntax.
    const char *env = getenv("VELA_ENV");
    if (env && !strcmp(env, "testing")) {
        NSString *route = [NSString stringWithFormat:@"%@ %@", @(method), @(pattern)];
        NSData *bytes = [route dataUsingEncoding:NSUTF8StringEncoding];
        VWSetHeader(@"X-Vela-Test-Route", [bytes base64EncodedStringWithOptions:0]);
    }
    if (VWInspect() && VWCurrent() && strlen(pattern) <= 160)
        VWControlCall(@{@"route":@(pattern)});
}

// Retain the original hook for custom routers and older applications.
void vx_ext_inspectRoute(const char *pattern) {
    if (VWCurrent()) vx_ext_routeMatched(VWCurrent().method.UTF8String, pattern);
}

const char *vx_ext_inspectHistory(void) {
    if (!VWInspect() || !VWCurrent()) return VWText(nil);
    NSDictionary *receipt = VWControlCall(@{@"history":@YES});
    NSArray *requests = receipt[@"items"];
    if (!requests) return VWText(nil);
    return VWText(VWDecode([NSJSONSerialization dataWithJSONObject:requests options:0 error:NULL]));
}

NSArray *VWRecentRequests(void) {
    @synchronized (VWRequest.class) {
        return [history copy] ?: @[];
    }
}

void VWRemember(VWRequest *r, uint64_t start) {
    if (!VWInspect() || !r.method || !r.path || [r.path isEqual:@"/__vela"]) return;
    NSDictionary *db = r.state[@"sql"];
    NSDictionary *warning = [db[@"warnings"] firstObject];
    uint64_t elapsed = (clock_gettime_nsec_np(CLOCK_MONOTONIC) - start) / NSEC_PER_MSEC;
    NSDictionary *entry = @{
        @"id":r.state[@"id"], @"method":r.head ? @"HEAD" : r.method,
        @"route":r.state[@"route"] ?: ([r.path isEqual:@"/up"] ? @"/up" : @"—"),
        @"status":@(r.status), @"error":@(r.status >= 500), @"ms":@(elapsed),
        @"log":r.state[@"lastLog"] ?: @"", @"outcome":r.state[@"outcome"] ?: @"",
        @"queries":db[@"count"] ?: @0, @"db_us":db[@"elapsed_us"] ?: @0,
        @"warnings":db[@"n_plus_one"] ?: @0, @"shape":warning[@"shape"] ?: @""
    };
    @synchronized (VWRequest.class) {
        if (!history) history = [NSMutableArray array];
        [history insertObject:entry atIndex:0];
        if (history.count > 50) [history removeLastObject];
    }
}
