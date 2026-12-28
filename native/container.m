#import "transport.h"

// One handler runs at a time in each worker process. Cache immutable text
// snapshots only. No pointers into the Vela stack survive a handler.
enum { Scoped = 1, Singleton, Replacement };

static NSMutableDictionary *cache(uint64_t scope) {
    static NSMutableDictionary *worker;
    NSMutableDictionary *state = VWState();
    if (scope == Singleton && !state[@"container.replacements"]) {
        if (!worker) worker = [NSMutableDictionary dictionary];
        return worker;
    }
    if (!state) return nil;
    NSString *key = scope == Replacement ? @"container.replacements" : @"container.values";
    if (!state[key]) state[key] = [NSMutableDictionary dictionary];
    return state[key];
}

vx_result vx_ext_containerRead(const char *name, uint64_t scope) {
    if ((scope != Scoped && scope != Singleton) || !VWMatch(@(name), @"[a-z][a-z_0-9]{0,47}"))
        return vx_error("Invalid service");
    NSMutableDictionary *values = cache(scope);
    if (!values) return vx_error("No active service scope");
    NSData *entry = VWState()[@"container.replacements"][@(name)] ?: values[@(name)];
    // A hit has a one-byte prefix so an empty snapshot is still a hit.
    if (!entry) return vx_ok("", 0);
    return vx_ok(entry.bytes, entry.length);
}

vx_result vx_ext_containerWrite(const char *name, uint64_t scope, const char *snapshot) {
    if (scope < Scoped || scope > Replacement || !VWMatch(@(name), @"[a-z][a-z_0-9]{0,47}"))
        return vx_error("Invalid service");
    if (vx_len(snapshot) > 16384) return vx_error("Service snapshot exceeds 16 KiB");
    NSMutableDictionary *values = cache(scope);
    if (!values) return vx_error("No active service scope");
    if (values.count >= 128 && !values[@(name)]) return vx_error("Too many services");
    // Discard previously constructed dependents. While overrides exist even
    // newly built singleton dependents live only for this request.
    if (scope == Replacement) [VWState() removeObjectForKey:@"container.values"];
    NSMutableData *entry = [NSMutableData dataWithBytes:"+" length:1];
    [entry appendBytes:snapshot length:vx_len(snapshot)];
    values[@(name)] = entry;
    return vx_ok("", 0);
}
