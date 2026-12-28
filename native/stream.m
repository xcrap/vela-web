#import "transport.h"

static NSString *contentType(NSString *mode) {
    return @{@"text":@"text/plain; charset=utf-8", @"json":@"application/json; charset=utf-8",
             @"events":@"text/event-stream; charset=utf-8", @"bytes":@"application/octet-stream"}[mode];
}

vx_result vx_ext_streamOpen(const char *mode) {
    VWRequest *r = VWCurrent();
    if (!r || r.state[@"stream"] || !contentType(@(mode))) return vx_error("Invalid stream or already open");
    if (!VWControlCall(@{@"stream":@"begin", @"mode":@(mode), @"headers":r.outgoing}))
        return vx_error("Stream requires a request worker");
    r.state[@"stream"] = @(mode);
    return vx_ok("", 0);
}

// Acknowledge each piece only after the supervisor has written it. A slow
// client cannot build an unbounded queue or bypass the request deadline.
static vx_result emit(NSString *mode, NSData *bytes) {
    if (![VWState()[@"stream"] isEqual:mode]) return vx_error("Stream type mismatch");
    if (!bytes || bytes.length > 65536) return vx_error("A stream piece may contain at most 64 KiB");
    if (bytes.length) VWControlCall(@{@"stream":@"data", @"bytes":bytes});
    return vx_ok("", 0);
}

vx_result vx_ext_streamText(const char *mode, const char *body) {
    @autoreleasepool {
        NSData *bytes = VWUTF8(@(body));
        if (!strcmp(mode, "json")) {
            if (![NSJSONSerialization JSONObjectWithData:bytes options:NSJSONReadingFragmentsAllowed error:NULL])
                return vx_error("Invalid JSON item");
        } else if (strcmp(mode, "text")) return vx_error("Expected text or JSON");
        return emit(@(mode), bytes);
    }
}

vx_result vx_ext_streamBytes(const uint8_t *bytes, uint64_t length) {
    if (length > 65536) return vx_error("Binary piece exceeds 64 KiB");
    @autoreleasepool { return emit(@"bytes", [NSData dataWithBytes:bytes length:length]); }
}

vx_result vx_ext_streamEvent(const char *name, const char *data, const char *identity) {
    @autoreleasepool {
        if (!VWMatch(@(name), @"[A-Za-z0-9._-]{1,100}") ||
            (*identity && !VWMatch(@(identity), @"[A-Za-z0-9._:-]{1,160}")))
            return vx_error("Invalid event name or ID");
        NSMutableString *frame = [NSMutableString stringWithFormat:@"event: %s\n", name];
        if (*identity) [frame appendFormat:@"id: %s\n", identity];
        NSString *text = [@(data) stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"];
        text = [text stringByReplacingOccurrencesOfString:@"\r" withString:@"\n"];
        for (NSString *line in [text componentsSeparatedByString:@"\n"]) [frame appendFormat:@"data: %@\n", line];
        [frame appendString:@"\n"];
        return emit(@"events", VWUTF8(frame));
    }
}

static BOOL piece(VWRequest *r, NSData *bytes, uint64_t deadline) {
    if (r.head) return YES;
    NSString *size = [NSString stringWithFormat:@"%lx\r\n", (unsigned long)bytes.length];
    return VWWriteUntil(r.fd, VWUTF8(size), deadline) && VWWriteUntil(r.fd, bytes, deadline) &&
           VWWriteUntil(r.fd, VWUTF8(@"\r\n"), deadline);
}

BOOL VWStreamFrame(VWRequest *r, NSDictionary *frame, uint64_t deadline) {
    if ([frame[@"stream"] isEqual:@"begin"]) {
        NSString *mode = frame[@"mode"], *mime = contentType(mode);
        if (!mime || r.state[@"committed"]) return NO;
        r.status = 200;
        r.outgoing = [frame[@"headers"] mutableCopy];
        if ([mode isEqual:@"events"]) r.outgoing[@"x-accel-buffering"] = @"no";
        if ([mode isEqual:@"bytes"]) r.outgoing[@"content-disposition"] = @"attachment";
        r.state[@"committed"] = mode;
        if (!VWWriteUntil(r.fd, VWResponseHead(r, mime, -1), deadline)) return NO;
        return ![mode isEqual:@"json"] || piece(r, VWUTF8(@"["), deadline);
    }
    NSData *bytes = frame[@"bytes"];
    if (!r.state[@"committed"] || !bytes.length || bytes.length > 65536) return NO;
    if ([r.state[@"committed"] isEqual:@"json"]) {
        if (r.state[@"items"] && !piece(r, VWUTF8(@","), deadline)) return NO;
        r.state[@"items"] = @YES;
    }
    return piece(r, bytes, deadline);
}

BOOL VWStreamFinish(VWRequest *r, uint64_t deadline) {
    if (r.head) return YES;
    if ([r.state[@"committed"] isEqual:@"json"] && !piece(r, VWUTF8(@"]"), deadline)) return NO;
    return piece(r, [NSData data], deadline);
}
