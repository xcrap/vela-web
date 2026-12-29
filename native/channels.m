#import "broker.h"
#import "channels.h"
#import "auth_crypto.h"

#import "cors.h"

static NSString *json(id object) {
    return VWDecode([NSJSONSerialization dataWithJSONObject:object options:0 error:NULL]);
}

static NSDictionary *parse(NSData *bytes) {
    id input = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
    return [input isKindOfClass:NSDictionary.class] ? input : nil;
}

static NSString *signature(VWPusherApp *app, NSString *socket, NSString *name, NSString *member) {
    if (!app) return nil;
    NSString *value = [NSString stringWithFormat:@"%@:%@", socket, name];
    if (member) value = [value stringByAppendingFormat:@":%@", member];
    return [NSString stringWithFormat:@"%@:%@", app.key, [app sign:value]];
}

uint64_t vx_ext_channelsEnabled(const char *key) {
    return VWPusherAppForKey(@(key)) != nil;
}

static BOOL authorized(id supplied, NSString *signature) {
    NSData *given = [supplied isKindOfClass:NSString.class] ? VWUTF8(supplied) : nil;
    NSData *expected = VWUTF8(signature);
    return expected.length && given.length == expected.length &&
           !timingsafe_bcmp(given.bytes, expected.bytes, given.length);
}

vx_result vx_ext_channelsUser(const char *key, const char *identifier, const char *member) {
    VWPusherApp *app = VWPusherAppForKey(@(key));
    if (!app || !VWPusherSocket(@(identifier)) || !VWPusherUser(@(member))) return vx_error("Invalid user");
    NSString *data = json(@{@"id":@(member)});
    NSString *auth = signature(app, @(identifier), @":user:", data);
    NSString *text = json(@{@"auth":auth, @"user_data":data});
    return vx_ok(text.UTF8String, strlen(text.UTF8String));
}

vx_result vx_ext_channelsSignFor(const char *key, const char *identifier, const char *channel, const char *member) {
    NSString *name = @(channel);
    VWPusherApp *app = VWPusherAppForKey(@(key));
    if (!VWPusherSocket(@(identifier)) || !VWPusherAllows(app, name) ||
        (![name hasPrefix:@"private-"] && ![name hasPrefix:@"presence-"]) ||
        !VWPusherUser(@(member))) return vx_error("Invalid subscription");
    NSString *data = [name hasPrefix:@"presence-"] ? json(@{@"user_id":@(member), @"user_info":@{}}) : nil;
    NSString *auth = signature(app, @(identifier), name, data);
    if (!auth) return vx_error("Channels unavailable");
    NSString *text = json(data ? @{@"auth":auth, @"channel_data":data} : @{@"auth":auth});
    return vx_ok(text.UTF8String, strlen(text.UTF8String));
}

vx_result vx_ext_channelsSign(const char *identifier, const char *channel, const char *member) {
    return vx_ext_channelsSignFor("", identifier, channel, member);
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
    VWPusherApp *_app;
    NSString *_identifier, *_identity, *_destination;
    uint64_t _sent[10];
    unsigned _next;
    NSMutableDictionary *_subscriptions, *_snapshots;
    uint64_t _window;
    unsigned _requests;
}

- (instancetype)initWithApp:(VWPusherApp *)app {
    if ((self = [super init])) {
        _app = app;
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

- (BOOL)terminate:(NSString *)topic {
    return _identity && [topic isEqual:[NSString stringWithFormat:@"terminate:%@:%@", _app.key, _identity]];
}

- (NSData *)signin:(NSDictionary *)data {
    NSString *text = data[@"user_data"];
    if (_identity || ![text isKindOfClass:NSString.class] || !VWValidJSONObject(VWUTF8(text)) ||
        !authorized(data[@"auth"], signature(_app, _identifier, @":user:", text))) return denied();
    NSString *user = parse(VWUTF8(text))[@"id"];
    if (!VWPusherUser(user)) return denied();
    _identity = user;
    _destination = [@"#server-to-user-" stringByAppendingString:user];
    return event(@"pusher:signin_success", nil, @{@"user_data":text});
}

- (NSData *)clientEvent:(NSDictionary *)request at:(uint64_t)now broadcast:(NSDictionary **)broadcast {
    NSString *name = request[@"channel"], *action = request[@"event"];
    if (!_app.clientEvents || !VWPusherChannel(name) || VWPusherEncrypted(name) || !_subscriptions[name] ||
        (![name hasPrefix:@"private-"] && !_snapshots[name]) ||
        !VWMatch(action, @"client-[A-Za-z0-9_.-]{1,193}") || !request[@"data"] ||
        (_sent[_next] && now - _sent[_next] < NSEC_PER_SEC)) return denied();
    // Wrap and unwrap scalar values too. The wire protocol carries a JSON string.
    NSString *array = json(@[request[@"data"]]);
    if (array.length < 2 || VWUTF8(array).length > 10242) return denied();
    NSString *payload = [array substringWithRange:NSMakeRange(1, array.length - 2)];
    NSMutableDictionary *event = [@{@"event":action, @"channel":name, @"data":payload} mutableCopy];
    if (_snapshots[name]) event[@"user_id"] = _subscriptions[name];
    _sent[_next] = now;
    _next = (_next + 1) % 10;
    *broadcast = @{@"topic":[_app topic:name excluding:_identifier], @"message":json(event)};
    return [NSData data];
}

- (NSData *)receive:(NSData *)frame broadcast:(NSDictionary **)broadcast {
    uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    if (now >= _window) { _window = now + NSEC_PER_SEC; _requests = 0; }
    if (++_requests > 20) return nil;
    if (!VWValidJSONObject(frame)) return denied();
    NSDictionary *request = parse(frame);
    NSString *action = request[@"event"];
    if (![action isKindOfClass:NSString.class]) return denied();
    if ([action hasPrefix:@"client-"]) return [self clientEvent:request at:now broadcast:broadcast];
    if ([action isEqual:@"pusher:ping"]) return event(@"pusher:pong", nil, @{});
    if ([action isEqual:@"pusher:pong"]) return [NSData data];
    NSDictionary *data = request[@"data"];
    if (![data isKindOfClass:NSDictionary.class]) return denied();
    if ([action isEqual:@"pusher:signin"]) return [self signin:data];
    if (!VWPusherAllows(_app, data[@"channel"]) && ![_destination isEqual:data[@"channel"]]) return denied();
    NSString *name = data[@"channel"];
    BOOL presence = [name hasPrefix:@"presence-"];
    if ([action isEqual:@"pusher:unsubscribe"]) {
        [_subscriptions removeObjectForKey:name];
        [_snapshots removeObjectForKey:name];
        VWPresenceChanged();
        return [NSData data];
    }
    if (![action isEqual:@"pusher:subscribe"] || _subscriptions.count >= 16 || _subscriptions[name]) return denied();
    // The client must consume shared_secret at the application auth endpoint.
    // The relay needs exactly the channel name and the ordinary auth signature.
    if (VWPusherEncrypted(name) && data.count != 2) return denied();
    NSString *user = @"";
    if (presence || [name hasPrefix:@"private-"]) {
        NSString *info = presence ? data[@"channel_data"] : nil;
        if (presence) {
            if (![info isKindOfClass:NSString.class] || !VWValidJSONObject(VWUTF8(info))) return denied();
            user = parse(VWUTF8(info))[@"user_id"];
            if (!VWPusherUser(user)) return denied();
        }
        if (!authorized(data[@"auth"], signature(_app, _identifier, name, info))) return denied();
    }
    if ([_destination isEqual:name]) return event(@"pusher_internal:subscription_succeeded", name, @{});
    _subscriptions[name] = user;
    VWPresenceChanged();
    if (presence) {
        [_snapshots removeObjectForKey:name];
        return [NSData data];
    }
    return event(@"pusher_internal:subscription_succeeded", name, @{});
}

- (NSDictionary *)subscriptions {
    return @{@"key":_app.key, @"rooms":[_subscriptions copy]};
}

- (NSDictionary *)members {
    NSMutableDictionary *rooms = [NSMutableDictionary dictionary];
    for (NSString *name in _subscriptions)
        if ([name hasPrefix:@"presence-"])
            rooms[[NSString stringWithFormat:@"members:%@:%@", _app.key, name]] = _subscriptions[name];
    return rooms;
}

- (NSArray<NSData *> *)delivery:(NSString *)topic message:(NSString *)message {
    NSArray *parts = [topic componentsSeparatedByString:@":"];
    if (parts.count < 3 || parts.count > 4 || ![parts[1] isEqual:_app.key]) return @[];
    NSString *name = parts[2];
    if ([parts[0] isEqual:@"pusher"]) {
        if (parts.count == 4 && [parts[3] isEqual:_identifier]) return @[];
        if (![_destination isEqual:name] && (!_subscriptions[name] ||
            ([name hasPrefix:@"presence-"] && !_snapshots[name]))) return @[];
        return @[VWUTF8(message)];
    }
    if (![parts[0] isEqual:@"members"] || ![name hasPrefix:@"presence-"] || !_subscriptions[name]) return @[];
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
