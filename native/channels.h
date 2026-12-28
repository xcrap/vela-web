#pragma once
#import "transport.h"

// One Channels protocol connection can subscribe to multiple names.
@interface VWChannels : NSObject
- (NSData *)welcome;
- (NSData *)receive:(NSData *)frame;
- (NSDictionary *)members;
- (NSArray<NSData *> *)delivery:(NSString *)topic message:(NSString *)message;
@end
