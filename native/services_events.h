#pragma once
#import "web.h"

// The URL delegate writes to this mailbox on a serial queue. Only the
// initiating Vela request can look up the handle and read events.
@interface VWEventReader : NSObject
@property(nonatomic, strong) NSURLSession *session;
@property(nonatomic, strong) NSDate *deadline;
- (void)append:(NSData *)bytes;
- (void)finish:(const char *)problem;
- (vx_result)open;
@end
