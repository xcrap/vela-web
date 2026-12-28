#import "transport.h"

// Only a registered Vela job may complete an HTTP response. Stderr, invalid
// JSON and partial output from a failed job never reach the client.
int VWDeferred(VWRequest *request, uint64_t deadline) {
    id spec = [NSJSONSerialization JSONObjectWithData:VWUTF8(request.payload) options:0 error:NULL];
    if (![spec isKindOfClass:NSDictionary.class] ||
        ![spec[@"ms"] isKindOfClass:NSNumber.class] ||
        ![spec[@"task"] isKindOfClass:NSDictionary.class] ||
        ![spec[@"task"][@"kind"] isEqual:@"job"]) return 500;
    uint64_t ms = [spec[@"ms"] unsignedLongLongValue];
    if (!ms || ms > 30000) return 500;
    uint64_t start = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    if (start >= deadline) return 504;
    static dispatch_once_t once;
    static dispatch_semaphore_t slots;
    dispatch_once(&once, ^{ slots = dispatch_semaphore_create(16); });
    if (dispatch_semaphore_wait(slots, DISPATCH_TIME_NOW)) return 503;
    @try {
        uint64_t limit = MIN(deadline, start + ms * NSEC_PER_MSEC);
        NSDictionary *receipt = VWRunBatch(@[spec[@"task"]], request.database, limit);
        NSDictionary *result = [receipt[@"result"] firstObject];
        if (!result) return 500;
        if ([result[@"timeout"] boolValue]) return 504;
        if ([result[@"status"] integerValue]) return 500;
        NSString *json = result[@"stdout"];
        if (![NSJSONSerialization JSONObjectWithData:VWUTF8(json)
                                             options:NSJSONReadingFragmentsAllowed error:NULL]) return 500;
        request.format = @"json";
        request.payload = json;
        return 0;
    } @finally {
        dispatch_semaphore_signal(slots);
    }
}
