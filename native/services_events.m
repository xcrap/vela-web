#import "services_events.h"

// Retain the reader through an owner distinct from the transfer. When a
// request forgets to close its stream, releasing request state cancels it
// even while a delegate or curl task still retains the reader.
@interface VWEventHandle : NSObject
@property(nonatomic, strong) VWEventReader *reader;
@end

@implementation VWEventHandle
- (void)dealloc { [_reader cancel]; }
@end

static NSMutableDictionary<NSString *, VWEventHandle *> *readers(void) {
    NSMutableDictionary *state = VWState() ?: NSThread.currentThread.threadDictionary;
    if (!state[@"vx-streams"]) state[@"vx-streams"] = [NSMutableDictionary dictionary];
    return state[@"vx-streams"];
}

@implementation VWEventReader {
    NSCondition *_lock;
    NSMutableData *_data;
    NSUInteger _start, _scan;
    BOOL _finished, _cancelled;
    const char *_problem;
}

- (instancetype)init {
    if ((self = [super init])) {
        _lock = [NSCondition new];
        _data = [NSMutableData data];
    }
    return self;
}

- (BOOL)cancelled {
    [_lock lock];
    BOOL closed = _cancelled;
    [_lock unlock];
    return closed;
}

- (void)cancel {
    [_lock lock];
    if (_cancelled) {
        [_lock unlock];
        return;
    }
    _cancelled = YES;
    [_lock broadcast];
    [_lock unlock];
#if !defined(__linux__) && !defined(VW_USE_CURL)
    [_session invalidateAndCancel];
#endif
}

- (vx_result)open {
    if (readers().count >= 4) {
        [self cancel];
        return vx_error("too many event streams");
    }
    NSString *key = VWUUID();
    VWEventHandle *handle = [VWEventHandle new];
    handle.reader = self;
    readers()[key] = handle;
    return vx_ok(key.UTF8String, strlen(key.UTF8String));
}

- (void)append:(NSData *)bytes {
    [self appendBytes:bytes.bytes length:bytes.length];
}

- (void)appendBytes:(const void *)bytes length:(NSUInteger)length {
    [_lock lock];
    if (!_cancelled) [_data appendBytes:bytes length:length];
    [_lock signal];
    [_lock unlock];
}

- (void)finish:(const char *)problem {
    [_lock lock];
    _problem = problem;
    _finished = YES;
    [_lock broadcast];
    [_lock unlock];
#if !defined(__linux__) && !defined(VW_USE_CURL)
    [_session finishTasksAndInvalidate];
#endif
}

- (vx_result)next {
    [_lock lock];
    @try {
        NSMutableArray *lines = [NSMutableArray array];
        for (;;) {
            if (_cancelled) return vx_error("event stream cancelled");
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
    VWEventReader *reader = readers()[@(token)].reader;
    if (!reader) return vx_error("unknown event stream");
    [reader cancel];
    [readers() removeObjectForKey:@(token)];
    return vx_ok("", 0);
}

vx_result vx_ext_nextEvent(const char *token) {
    @autoreleasepool {
        VWEventReader *reader = readers()[@(token)].reader;
        if (!reader) return vx_error("unknown event stream");
        vx_result result = [reader next];
        if (*result.error) {
            [reader cancel];
            [readers() removeObjectForKey:@(token)];
        }
        return result;
    }
}
