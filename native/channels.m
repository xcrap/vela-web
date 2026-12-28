#import "broker.h"
#import "channels.h"
#import "auth_crypto.h"

static NSString *appKey(void) {
    const char *key = getenv("VELA_PUSHER_KEY"), *secret = getenv("VELA_PUSHER_SECRET");
    return key && secret && strlen(secret) >= 32 && VWMatch(@(key), @"[A-Za-z0-9_-]{1,64}") ? @(key) : nil;
}

static NSString *json(id object) {
    return VWDecode([NSJSONSerialization dataWithJSONObject:object options:0 error:NULL]);
}

static NSDictionary *parse(NSData *bytes) {
    id input = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
    return [input isKindOfClass:NSDictionary.class] ? input : nil;
}

static NSString *signature(NSString *socket, NSString *name, NSString *member) {
    NSString *key = appKey();
    if (!key) return nil;
    const char *secret = getenv("VELA_PUSHER_SECRET");
    NSString *value = [NSString stringWithFormat:@"%@:%@", socket, name];
    if (member) value = [value stringByAppendingFormat:@":%@", member];
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CCHmac(kCCHmacAlgSHA256, secret, strlen(secret), value.UTF8String, strlen(value.UTF8String), hash);
    NSMutableString *result = [NSMutableString stringWithFormat:@"%@:", key];
    for (size_t i = 0; i < sizeof(hash); i++) [result appendFormat:@"%02x", hash[i]];
    return result;
}

static BOOL valid(NSString *name) {
    return [name isKindOfClass:NSString.class] && VWMatch(name, @"[A-Za-z0-9._-]{1,100}") &&
           ![name hasPrefix:@"private-encrypted-"];
}

uint64_t vx_ext_channelsEnabled(const char *key) {
    return *key ? [appKey() isEqual:@(key)] : appKey() != nil;
}

vx_result vx_ext_channelsSign(const char *identifier, const char *channel, const char *member) {
    NSString *name = @(channel);
    if (!VWMatch(@(identifier), @"[0-9]{1,20}[.][0-9]{1,20}") || !valid(name) ||
        (![name hasPrefix:@"private-"] && ![name hasPrefix:@"presence-"]) ||
        !VWMatch(@(member), @"[A-Za-z0-9._-]{1,100}")) return vx_error("Invalid subscription");
    NSString *data = [name hasPrefix:@"presence-"] ? json(@{@"user_id":@(member), @"user_info":@{}}) : nil;
    NSString *auth = signature(@(identifier), name, data);
    if (!auth) return vx_error("Channels unavailable");
    NSString *text = json(data ? @{@"auth":auth, @"channel_data":data} : @{@"auth":auth});
    return vx_ok(text.UTF8String, strlen(text.UTF8String));
}

static NSData *event(NSString *name, NSString *channel, id payload) {
    NSMutableDictionary *message = [@{@"event":name, @"data":json(payload)} mutableCopy];
    if (channel) message[@"channel"] = channel;
    return [NSJSONSerialization dataWithJSONObject:message options:0 error:NULL];
}

static NSData *denied(void) {
    return event(@"pusher:error", nil, @{@"code":@4009, @"message":@"Subscription refused"});
}

@implementation VWChannels {
    NSString *_identifier;
    NSMutableDictionary *_subscriptions, *_snapshots;
    uint64_t _window;
    unsigned _requests;
}

- (instancetype)init {
    if ((self = [super init])) {
        uint64_t nonce[2];
        arc4random_buf(nonce, sizeof(nonce));
        _identifier = [NSString stringWithFormat:@"%llu.%llu", (unsigned long long)nonce[0], (unsigned long long)nonce[1]];
        _subscriptions = [NSMutableDictionary dictionary];
        _snapshots = [NSMutableDictionary dictionary];
    }
    return self;
}

- (NSData *)welcome {
    return event(@"pusher:connection_established", nil, @{@"socket_id":_identifier, @"activity_timeout":@30});
}

- (NSData *)receive:(NSData *)frame {
    uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    if (now >= _window) { _window = now + NSEC_PER_SEC; _requests = 0; }
    if (++_requests > 20) return nil;
    NSDictionary *request = parse(frame);
    NSString *action = request[@"event"];
    if ([action isEqual:@"pusher:ping"]) return event(@"pusher:pong", nil, @{});
    if ([action isEqual:@"pusher:pong"]) return [NSData data];
    NSDictionary *data = request[@"data"];
    if (![data isKindOfClass:NSDictionary.class] || !valid(data[@"channel"])) return denied();
    NSString *name = data[@"channel"];
    BOOL presence = [name hasPrefix:@"presence-"];
    if ([action isEqual:@"pusher:unsubscribe"]) {
        [_subscriptions removeObjectForKey:name];
        [_snapshots removeObjectForKey:name];
        if (presence) VWPresenceChanged();
        return [NSData data];
    }
    if (![action isEqual:@"pusher:subscribe"] || _subscriptions.count >= 16) return denied();
    NSString *user = @"";
    if (presence || [name hasPrefix:@"private-"]) {
        NSString *info = presence ? data[@"channel_data"] : nil;
        if (presence) {
            if (![info isKindOfClass:NSString.class]) return denied();
            user = parse(VWUTF8(info))[@"user_id"];
            if (![user isKindOfClass:NSString.class] || !VWMatch(user, @"[A-Za-z0-9._-]{1,100}")) return denied();
        }
        NSData *auth = [data[@"auth"] isKindOfClass:NSString.class] ? VWUTF8(data[@"auth"]) : nil;
        NSData *expected = VWUTF8(signature(_identifier, name, info));
        if (!expected.length || auth.length != expected.length ||
            timingsafe_bcmp(auth.bytes, expected.bytes, auth.length)) return denied();
    }
    _subscriptions[name] = user;
    if (presence) {
        [_snapshots removeObjectForKey:name];
        VWPresenceChanged();
        return [NSData data];
    }
    return event(@"pusher_internal:subscription_succeeded", name, @{});
}

- (NSDictionary *)members {
    NSMutableDictionary *rooms = [NSMutableDictionary dictionary];
    for (NSString *name in _subscriptions)
        if ([name hasPrefix:@"presence-"]) rooms[[@"members:" stringByAppendingString:name]] = _subscriptions[name];
    return rooms;
}

- (NSArray<NSData *> *)delivery:(NSString *)topic message:(NSString *)message {
    if ([topic hasPrefix:@"pusher:"]) {
        NSString *name = [topic substringFromIndex:7];
        if (!_subscriptions[name] || ([name hasPrefix:@"presence-"] && !_snapshots[name])) return @[];
        return @[VWUTF8(message)];
    }
    if (![topic hasPrefix:@"members:presence-"]) return @[];
    NSString *name = [topic substringFromIndex:8];
    if (!_subscriptions[name]) return @[];
    NSArray *ids = parse(VWUTF8(message))[@"members"];
    if (![ids isKindOfClass:NSArray.class] || ![ids containsObject:_subscriptions[name]]) return @[];
    NSArray *old = _snapshots[name];
    _snapshots[name] = ids;
    if (!old) {
        NSMutableDictionary *hash = [NSMutableDictionary dictionary];
        for (NSString *user in ids) hash[user] = @{};
        return @[event(@"pusher_internal:subscription_succeeded", name,
                        @{@"presence":@{@"ids":ids, @"count":@(ids.count), @"hash":hash}})];
    }
    NSMutableArray *changes = [NSMutableArray array];
    for (NSString *user in old)
        if (![ids containsObject:user])
            [changes addObject:event(@"pusher_internal:member_removed", name, @{@"user_id":user})];
    for (NSString *user in ids)
        if (![old containsObject:user])
            [changes addObject:event(@"pusher_internal:member_added", name, @{@"user_id":user, @"user_info":@{}})];
    return changes;
}
@end
