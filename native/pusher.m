#import "pusher.h"
#import "auth_crypto.h"
#import "cors.h"

@interface VWPusherApp ()
@property(copy) NSData *secret;
@end

@implementation VWPusherApp
- (NSString *)sign:(NSString *)message {
    NSData *value = VWUTF8(message);
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CCHmac(kCCHmacAlgSHA256, _secret.bytes, _secret.length, value.bytes, value.length, hash);
    NSMutableString *result = [NSMutableString string];
    for (size_t i = 0; i < sizeof(hash); i++) [result appendFormat:@"%02x", hash[i]];
    return result;
}

- (NSString *)topic:(NSString *)channel excluding:(NSString *)socket {
    NSString *topic = [NSString stringWithFormat:@"pusher:%@:%@", _key, channel];
    return socket.length ? [topic stringByAppendingFormat:@":%@", socket] : topic;
}
@end

BOOL VWPusherChannel(NSString *channel) {
    return [channel isKindOfClass:NSString.class] && VWMatch(channel, @"[A-Za-z0-9._=@,;-]{1,164}") &&
           ![channel isEqual:@"private-encrypted-"];
}

BOOL VWPusherUser(NSString *user) {
    return [user isKindOfClass:NSString.class] && VWMatch(user, @"[A-Za-z0-9._-]{1,100}");
}

BOOL VWPusherRecipient(NSString *name) {
    return [name isKindOfClass:NSString.class] && [name hasPrefix:@"#server-to-user-"] &&
           VWPusherUser([name substringFromIndex:[@"#server-to-user-" length]]);
}

BOOL VWPusherSocket(NSString *socket) {
    return [socket isKindOfClass:NSString.class] && VWMatch(socket, @"[0-9]{1,20}[.][0-9]{1,20}");
}

BOOL VWPusherEvent(NSString *name) {
    return [name isKindOfClass:NSString.class] && VWMatch(name, @"[A-Za-z0-9_.\\\\-]{1,200}") &&
           ![name hasPrefix:@"client-"];
}

static VWPusherApp *primary;
static NSDictionary *apps;

static NSDictionary *readApps(void) {
    const char *key = getenv("VELA_PUSHER_KEY"), *secret = getenv("VELA_PUSHER_SECRET");
    const char *appID = getenv("VELA_PUSHER_APP_ID"), *events = getenv("VELA_PUSHER_CLIENT_EVENTS");
    const char *encrypted = getenv("VELA_PUSHER_ENCRYPTED_CHANNELS");
    const char *extra = getenv("VELA_PUSHER_APPS");
    NSMutableDictionary *config = [NSMutableDictionary dictionary];
    if (extra) {
        NSData *bytes = [NSData dataWithBytes:extra length:strlen(extra)];
        if (bytes.length > 16384 || !VWValidJSONObject(bytes)) return nil;
        [config addEntriesFromDictionary:[NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL]];
    }
    if (key || secret || appID || events || encrypted) {
        if (!key || !secret || config[@(key)] || (appID && !*appID) ||
            (encrypted && strcmp(encrypted, "0") && strcmp(encrypted, "1")) ||
            (events && strcmp(events, "0") && strcmp(events, "1"))) return nil;
        config[@(key)] = @{@"secret":@(secret), @"id":appID ? @(appID) : @"",
                           @"encrypted_channels":encrypted && !strcmp(encrypted, "1") ? @YES : @NO,
                           @"client_events":events && !strcmp(events, "1") ? @YES : @NO};
    }
    if (config.count > 16) return nil;
    NSMutableSet *ids = [NSMutableSet set], *secrets = [NSMutableSet set];
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    for (NSString *name in config) {
        NSDictionary *entry = config[name];
        if (!VWMatch(name, @"[A-Za-z0-9_-]{1,64}") || ![entry isKindOfClass:NSDictionary.class]) return nil;
        for (NSString *option in entry)
            if (![@[@"id", @"secret", @"client_events", @"encrypted_channels"] containsObject:option]) return nil;
        NSString *identifier = entry[@"id"], *token = entry[@"secret"];
        id enabled = entry[@"client_events"];
        id relay = entry[@"encrypted_channels"];
        if (![identifier isKindOfClass:NSString.class] || ![token isKindOfClass:NSString.class] ||
            (enabled && CFGetTypeID((__bridge CFTypeRef)enabled) != CFBooleanGetTypeID()) ||
            (relay && CFGetTypeID((__bridge CFTypeRef)relay) != CFBooleanGetTypeID()) ||
            ((!key || ![name isEqual:@(key)] || identifier.length) &&
             !VWMatch(identifier, @"[A-Za-z0-9_-]{1,64}")) ||
            VWUTF8(token).length < 32 || [ids containsObject:identifier] || [secrets containsObject:token]) return nil;
        [ids addObject:identifier];
        [secrets addObject:token];
        VWPusherApp *app = [VWPusherApp new];
        app.key = name;
        app.secret = VWUTF8(token);
        app.appID = identifier;
        app.clientEvents = [enabled boolValue];
        app.encryptedChannels = [relay boolValue];
        result[name] = app;
    }
    if (key) primary = result[@(key)];
    return result;
}

BOOL VWPusherConfigured(void) {
    static dispatch_once_t once;
    dispatch_once(&once, ^{ apps = readApps(); });
    return apps != nil;
}

VWPusherApp *VWPusherAppForKey(NSString *key) {
    if (!VWPusherConfigured()) return nil;
    return key.length ? apps[key] : primary;
}

VWPusherApp *VWPusherAppForID(NSString *appID) {
    if (!appID.length || !VWPusherConfigured()) return nil;
    for (VWPusherApp *app in apps.allValues) if ([app.appID isEqual:appID]) return app;
    return nil;
}

vx_result vx_ext_channelsTopic(const char *key, const char *channel, const char *event, const char *excluded) {
    VWPusherApp *app = VWPusherAppForKey(@(key));
    if (!app || (!VWPusherAllows(app, @(channel)) && !VWPusherRecipient(@(channel))) || !VWPusherEvent(@(event)) ||
        (*excluded && !VWPusherSocket(@(excluded)))) return vx_error("Invalid Channels event");
    NSString *topic = [app topic:@(channel) excluding:@(excluded)];
    return vx_ok(topic.UTF8String, topic.length);
}
