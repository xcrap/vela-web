#import "services_events.h"

static NSMutableDictionary *readers(void) {
    NSMutableDictionary *state = VWState() ?: NSThread.currentThread.threadDictionary;
    if (!state[@"vx-streams"]) state[@"vx-streams"] = [NSMutableDictionary dictionary];
    return state[@"vx-streams"];
}

@implementation VWEventReader {
    NSCondition *_lock;
    NSMutableData *_data;
    NSUInteger _start, _scan;
    BOOL _finished;
    const char *_problem;
}

- (instancetype)init {
    if ((self = [super init])) {
        _lock = [NSCondition new];
        _data = [NSMutableData data];
    }
    return self;
}

- (vx_result)open {
    if (readers().count >= 4) {
        [_session invalidateAndCancel];
        return vx_error("too many event streams");
    }
    NSString *key = NSUUID.UUID.UUIDString;
    readers()[key] = self;
    return vx_ok(key.UTF8String, strlen(key.UTF8String));
}

- (void)append:(NSData *)bytes {
    [_lock lock];
    [_data appendData:bytes];
    [_lock signal];
    [_lock unlock];
}

- (void)finish:(const char *)problem {
    [_lock lock];
    _problem = problem;
    _finished = YES;
    [_lock broadcast];
    [_lock unlock];
    [_session finishTasksAndInvalidate];
}

- (vx_result)next {
    [_lock lock];
    @try {
        NSMutableArray *lines = [NSMutableArray array];
        for (;;) {
            if (_problem) return vx_error(_problem);
            const uint8_t *bytes = _data.bytes;
            while (_scan < _data.length) {
                uint8_t byte = bytes[_scan];
                if (byte != '\n' && byte != '\r') {
                    if (++_scan - _start > 262144) return vx_error("event line too large");
                    continue;
                }
                if (byte == '\r' && _scan + 1 == _data.length && !_finished) break;
                NSString *line = [[NSString alloc] initWithBytes:bytes + _start length:_scan - _start
                                                        encoding:NSUTF8StringEncoding];
                if (!line) return vx_error("invalid event UTF-8");
                ++_scan;
                if (byte == '\r' && _scan < _data.length && bytes[_scan] == '\n') ++_scan;
                _start = _scan;
                if (!line.length && lines.count) {
                    NSString *text = [lines componentsJoinedByString:@"\n"];
                    NSData *body = [text dataUsingEncoding:NSUTF8StringEncoding];
                    return vx_ok(body.bytes, body.length);
                }
                if ([line isEqual:@"data"]) [lines addObject:@""];
                if ([line hasPrefix:@"data:"]) [lines addObject:[line substringFromIndex:[line hasPrefix:@"data: "] ? 6 : 5]];
            }
            if (_finished) return vx_error("event stream ended");
            if (![_lock waitUntilDate:_deadline]) return vx_error("HTTP timeout");
        }
    } @finally {
        [_lock unlock];
    }
}
@end

vx_result vx_ext_closeEvents(const char *token) {
    VWEventReader *reader = readers()[@(token)];
    if (!reader) return vx_error("unknown event stream");
    [reader.session invalidateAndCancel];
    [readers() removeObjectForKey:@(token)];
    return vx_ok("", 0);
}

vx_result vx_ext_nextEvent(const char *token) {
    @autoreleasepool {
        VWEventReader *reader = readers()[@(token)];
        if (!reader) return vx_error("unknown event stream");
        vx_result result = [reader next];
        if (*result.error) {
            [reader.session invalidateAndCancel];
            [readers() removeObjectForKey:@(token)];
        }
        return result;
    }
}
