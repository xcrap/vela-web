#import "transport.h"
#import "cors.h"
#include <poll.h>

// Only the supervisor keeps tickets. Issued capabilities expire after a
// minute. A claim moves one into the running state until its child is reaped.
@interface VWResponseTicketState : NSObject
@property uint64_t expires;
@property BOOL running, cancelled;
@end
@implementation VWResponseTicketState
@end

static NSMutableDictionary<NSString *, VWResponseTicketState *> *tickets;
static uint64_t drainDeadline;

void VWDrainDeferred(void) {
    @synchronized (VWResponseTicketState.class) {
        // Leave the last second of the listener's drain window for reaping.
        drainDeadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 14ULL * NSEC_PER_SEC;
    }
}

NSDictionary *VWResponseTicket(NSDictionary *message) {
    NSString *action = message[@"responseTicket"], *token = message[@"token"];
    @synchronized (VWResponseTicketState.class) {
        uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
        if ([action isEqual:@"issue"]) {
            if (!tickets) tickets = [NSMutableDictionary dictionary];
            for (NSString *key in tickets.allKeys) {
                VWResponseTicketState *item = tickets[key];
                if (!item.running && item.expires <= now) [tickets removeObjectForKey:key];
            }
            if (drainDeadline || tickets.count >= 256) return @{@"error":@"Ticket capacity reached"};
            NSString *key = VWUUID();
            if (tickets[key]) return @{@"error":@"Ticket unavailable"};
            VWResponseTicketState *item = [VWResponseTicketState new];
            item.expires = now + 60ULL * NSEC_PER_SEC;
            tickets[key] = item;
            return @{@"value":key};
        }
        if (![action isEqual:@"cancel"] || ![token isKindOfClass:NSString.class] || token.length != 36)
            return @{@"error":@"Invalid cancellation ticket"};
        VWResponseTicketState *item = tickets[token];
        if (!item || item.cancelled || (!item.running && item.expires <= now)) return @{@"value":@"false"};
        item.cancelled = YES;
        if (!item.running) [tickets removeObjectForKey:token];
        return @{@"value":@"true"};
    }
}

vx_result vx_ext_responseTicket(const char *action, const char *token) {
    if (vx_len(token) > 36) return vx_error("Invalid cancellation ticket");
    NSDictionary *result = VWControlCall(@{@"responseTicket":@(action), @"token":@(token)});
    if (!result) return vx_error("Response tickets require a request worker");
    if (result[@"error"]) return vx_error([result[@"error"] UTF8String]);
    NSData *value = VWUTF8(result[@"value"]);
    return vx_ok(value.bytes, value.length);
}

static BOOL interrupted(int fd, VWResponseTicketState *item) {
    @synchronized (VWResponseTicketState.class) {
        if (item.cancelled || (drainDeadline && clock_gettime_nsec_np(CLOCK_MONOTONIC) >= drainDeadline))
            return YES;
    }
    // Darwin reports HUP on the read half of a socket when the caller
    // finishes sending. Watch the write side so a half-close can still reply.
    struct pollfd peer = {.fd = fd, .events = POLLOUT};
    return poll(&peer, 1, 0) > 0 && (peer.revents & (POLLERR | POLLHUP | POLLNVAL));
}

static int complete(VWRequest *request, NSDictionary *result, BOOL handler) {
    if (!result) return 500;
    if ([result[@"timeout"] boolValue]) return 504;
    if ([result[@"status"] integerValue]) return 500;
    NSString *output = result[@"stdout"];
    if (!handler) {
        if (![NSJSONSerialization JSONObjectWithData:VWUTF8(output)
                                             options:NSJSONReadingFragmentsAllowed error:NULL]) return 500;
        request.format = @"json";
        request.payload = output;
        return 0;
    }
    NSData *data = VWUTF8(output);
    if (!VWValidJSONObject(data)) return 500;
    NSDictionary *frame = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    NSString *format = frame[@"format"], *body = frame[@"body"], *allow = frame[@"allow"];
    NSNumber *status = frame[@"status"];
    if (![body isKindOfClass:NSString.class] || ![allow isKindOfClass:NSString.class] ||
        ![status isKindOfClass:NSNumber.class] || status.integerValue < 200 || status.integerValue > 599 ||
        status.doubleValue != status.integerValue ||
        ![@[@"json", @"html", @"redirect", @"empty"] containsObject:format]) return 500;
    if (allow.length) VWSetHeader(@"allow", allow);
    request.status = status.integerValue;
    request.format = format;
    request.payload = body;
    return 0;
}

// Stderr, malformed frames and partial output from a failed handler are private.
int VWDeferred(VWRequest *request, uint64_t deadline) {
    id spec = [NSJSONSerialization JSONObjectWithData:VWUTF8(request.payload) options:0 error:NULL];
    if (![spec isKindOfClass:NSDictionary.class] || ![spec[@"ms"] isKindOfClass:NSNumber.class] ||
        ![spec[@"task"] isKindOfClass:NSDictionary.class]) return 500;
    BOOL handler = [spec[@"task"][@"kind"] isEqual:@"handler"];
    if (!handler && ![spec[@"task"][@"kind"] isEqual:@"job"]) return 500;
    NSString *token = handler ? spec[@"ticket"] : @"";
    if (![token isKindOfClass:NSString.class]) return 500;
    uint64_t ms = [spec[@"ms"] unsignedLongLongValue];
    if (!ms || ms > 30000) return 500;
    uint64_t start = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    if (start >= deadline) return 504;
    static dispatch_once_t once;
    static dispatch_semaphore_t slots;
    dispatch_once(&once, ^{ slots = dispatch_semaphore_create(16); });
    if (dispatch_semaphore_wait(slots, DISPATCH_TIME_NOW)) return 503;
    VWResponseTicketState *claimed = nil;
    int status = 500;
    @try {
        if (token.length) {
            @synchronized (VWResponseTicketState.class) {
                VWResponseTicketState *item = tickets[token];
                if (!item || item.running || item.expires <= start) return 409;
                item.running = YES;
                claimed = item;
            }
        }
        uint64_t limit = MIN(deadline, start + ms * NSEC_PER_MSEC);
        NSDictionary *result = VWRunDeferredTask(spec[@"task"], request.database, limit, ^BOOL{
            return interrupted(request.fd, claimed);
        });
        status = complete(request, result, handler);
    } @finally {
        if (claimed) {
            @synchronized (VWResponseTicketState.class) {
                if (claimed.cancelled) status = 409;
                [tickets removeObjectForKey:token];
            }
        }
        dispatch_semaphore_signal(slots);
    }
    return status;
}
