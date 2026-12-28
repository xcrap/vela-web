#pragma once
#import "pusher.h"

// Mutate a connection only under its subscriber lock. The socket releases
// that lock before publishing to other connections.
@interface VWChannels : NSObject
- (instancetype)initWithApp:(VWPusherApp *)app;
- (NSData *)welcome;
- (NSData *)receive:(NSData *)frame broadcast:(NSDictionary **)broadcast;
- (BOOL)terminate:(NSString *)topic;
- (NSDictionary *)members;
- (NSDictionary *)subscriptions;
- (NSArray<NSData *> *)delivery:(NSString *)topic message:(NSString *)message;
@end
