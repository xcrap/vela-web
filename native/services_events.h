#pragma once
#import "web.h"

// A single transfer writes to this mailbox. Only the
// initiating Vela request can look up the handle and read events.
@interface VWEventReader : NSObject
#if !defined(__linux__) && !defined(VW_USE_CURL)
@property(nonatomic, strong) NSURLSession *session;
#endif
- (void)cancel;
- (BOOL)cancelled;
@property(nonatomic, strong) NSDate *deadline;
- (void)append:(NSData *)bytes;
- (void)appendBytes:(const void *)bytes length:(NSUInteger)length;
- (void)finish:(const char *)problem;
- (vx_result)open;
@end
