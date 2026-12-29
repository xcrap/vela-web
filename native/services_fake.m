#import "services_fake.h"

// Test doubles belong to one request or one non-server invocation. No global
// mutable registry can leak a fake from one worker request to the next.
static NSMutableDictionary *registry(void) {
    const char *env = getenv("VELA_ENV");
    if (!env || strcmp(env, "testing")) return nil;
    NSMutableDictionary *state = VWState() ?: NSThread.currentThread.threadDictionary;
    if (!state[@"vx-fakes"]) state[@"vx-fakes"] = [NSMutableDictionary dictionary];
    return state[@"vx-fakes"];
}

static BOOL known(NSString *kind) {
    return [@[@"queue", @"workflow", @"event", @"mail", @"notification", @"http", @"ai"] containsObject:kind];
}

BOOL VWIsFake(NSString *kind) { return registry()[kind] != nil; }
uint64_t vx_ext_serviceFake(const char *kind) { return VWIsFake(@(kind)); }

vx_result vx_ext_serviceReset(const char *kind, uint64_t enabled) {
    NSMutableDictionary *state = registry();
    if (!state) return vx_error("fakes require VELA_ENV=testing");
    if (!known(@(kind))) return vx_error("unknown fake service");
    if (enabled) {
        state[@(kind)] = @{@"calls":[NSMutableArray array], @"responses":[NSMutableArray array]};
    } else {
        [state removeObjectForKey:@(kind)];
    }
    return vx_ok("", 0);
}

static vx_result record(NSString *kind, NSString *name, NSString *target, NSString *data) {
    NSMutableArray *calls = registry()[kind][@"calls"];
    if (!calls || calls.count >= 256 || data.length > 262144) return vx_error("missing or full fake service");
    [calls addObject:@{@"name":name, @"target":target, @"payload":data}];
    return vx_ok("", 0);
}

vx_result vx_ext_serviceRecord(const char *kind, const char *name, const char *target, const char *data) {
    return record(@(kind), @(name), @(target), @(data));
}

vx_result vx_ext_serviceCalls(const char *kind, const char *name) {
    NSArray *calls = registry()[@(kind)][@"calls"];
    if (!calls) return vx_error("service is not faked");
    NSMutableArray *matches = [NSMutableArray array];
    for (NSDictionary *call in calls) {
        if (!*name || [call[@"name"] isEqual:@(name)]) [matches addObject:call];
    }
    NSData *json = [NSJSONSerialization dataWithJSONObject:matches options:0 error:nil];
    return json ? vx_ok(json.bytes, json.length) : vx_error("cannot encode fake calls");
}

vx_result vx_ext_serviceReply(const char *profile, const char *method, const char *path, uint64_t status, const char *body) {
    if (strcmp(profile, "ai") && strcmp(profile, "http")) return vx_error("expected an HTTP or AI fake");
    NSMutableArray *replies = registry()[@(profile)][@"responses"];
    if (!replies || replies.count >= 256 || status < 100 || status > 599 || vx_len(body) > 262144)
        return vx_error("missing fake or invalid response");
    NSDictionary *response = @{@"status":@(status), @"headers":@{}, @"body":@(body)};
    [replies addObject:@{@"method":@(method), @"path":@(path), @"response":response}];
    return vx_ok("", 0);
}

vx_result VWFakeHTTP(NSString *profile, NSString *method, NSString *path, NSString *body) {
    vx_result logged = record(profile, method, path, body);
    if (*logged.error) return logged;
    vx_release(logged.value);
    NSMutableArray *replies = registry()[profile][@"responses"];
    for (NSUInteger i = 0; i < replies.count; ++i) {
        NSDictionary *candidate = replies[i];
        if ([candidate[@"method"] isEqual:method] && [candidate[@"path"] isEqual:path]) {
            NSData *json = [NSJSONSerialization dataWithJSONObject:candidate[@"response"] options:0 error:nil];
            [replies removeObjectAtIndex:i];
            return vx_ok(json.bytes, json.length);
        }
    }
    return vx_error("unexpected HTTP request in test");
}

// A nested test can replace one fake without losing its parent's calls or
// consuming the replies prepared by the surrounding test.
vx_result vx_ext_serviceScope(const char *kind, uint64_t enter) {
    NSMutableDictionary *state = registry();
    if (!state || vx_len(kind) != strlen(kind) || !known(@(kind)))
        return vx_error("expected a known fake service in testing");
    NSMutableArray *stack = state[@"scopes"];
    if (enter) {
        if (stack.count >= 16) return vx_error("too many nested fake scopes");
        if (!stack) state[@"scopes"] = stack = [NSMutableArray array];
        [stack addObject:@[@(kind), state[@(kind)] ?: NSNull.null]];
        return vx_ext_serviceReset(kind, 1);
    }
    NSArray *prior = stack.lastObject;
    if (![prior.firstObject isEqual:@(kind)]) return vx_error("mismatched fake scope");
    if (prior[1] == NSNull.null) [state removeObjectForKey:@(kind)];
    else state[@(kind)] = prior[1];
    [stack removeLastObject];
    return vx_ok("", 0);
}

vx_result vx_ext_serviceConsumed(const char *kind) {
    if (vx_len(kind) != strlen(kind) || (strcmp(kind, "ai") && strcmp(kind, "http")))
        return vx_error("expected an HTTP or AI fake");
    NSArray *pending = registry()[@(kind)][@"responses"];
    if (!pending) return vx_error("service is not faked");
    return pending.count ? vx_error("unused fake responses") : vx_ok("", 0);
}
