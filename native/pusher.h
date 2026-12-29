#pragma once
#import "transport.h"

@interface VWPusherApp : NSObject
@property(copy) NSString *key, *appID;
@property BOOL clientEvents;
@property BOOL encryptedChannels;
- (NSString *)sign:(NSString *)message;
- (NSString *)topic:(NSString *)channel excluding:(NSString *)socket;
@end

BOOL VWPusherConfigured(void);
VWPusherApp *VWPusherAppForKey(NSString *key);
VWPusherApp *VWPusherAppForID(NSString *appID);
BOOL VWPusherChannel(NSString *channel);
BOOL VWPusherEncrypted(NSString *channel);
BOOL VWPusherAllows(VWPusherApp *app, NSString *channel);
BOOL VWPusherEnvelope(NSString *data);
BOOL VWPusherRelay(NSString *topic, NSString *message);
BOOL VWPusherUser(NSString *user);
BOOL VWPusherRecipient(NSString *name);
BOOL VWPusherSocket(NSString *socket);
BOOL VWPusherEvent(NSString *name);
BOOL VWPusherRequest(VWRequest *request);
