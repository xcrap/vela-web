#import "pusher.h"
#import "auth_crypto.h"
#import "broker.h"
#include <time.h>

// Channels HTTP API 1.0 specifies body_md5 inside the HMAC-SHA256 signed
// query. Match the original request bytes, including JSON whitespace.
static NSString *bodyDigest(NSData *body) {
    unsigned char hash[16];
#ifdef __linux__
    if (!EVP_Digest(body.bytes, body.length, hash, NULL, EVP_md5(), NULL)) return nil;
#else
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    if (!CC_MD5(body.bytes, (CC_LONG)body.length, hash)) return nil;
#pragma clang diagnostic pop
#endif
    NSMutableString *digest = [NSMutableString string];
    for (size_t i = 0; i < sizeof(hash); i++) [digest appendFormat:@"%02x", hash[i]];
    return digest;
}

static BOOL authorized(VWRequest *r, VWPusherApp *app) {
    NSDictionary *query = r.query;
    if (![query[@"auth_key"] isEqual:app.key] || ![query[@"auth_version"] isEqual:@"1.0"] ||
        !VWMatch(query[@"auth_timestamp"], @"[0-9]{1,12}") ||
        !VWMatch(query[@"auth_signature"], @"[0-9a-f]{64}") ||
        llabs([query[@"auth_timestamp"] longLongValue] - time(NULL)) > 600) return NO;
    if ([r.method isEqual:@"POST"] && [r.headers[@"content-length"] integerValue]) {
        if (![r.headers[@"content-type"].lowercaseString hasPrefix:@"application/json"] ||
            ![query[@"body_md5"] isEqual:bodyDigest(VWUTF8(r.body))]) return NO;
    } else if (query[@"body_md5"]) return NO;
    NSString *path = [r.target componentsSeparatedByString:@"?"].firstObject;
    NSMutableArray *pairs = [NSMutableArray array];
    for (NSString *key in [query.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
        if ([key isEqual:@"auth_signature"]) continue;
        // Never allow decoded separators to introduce a second canonical form.
        if (![@[@"auth_key", @"auth_timestamp", @"auth_version", @"body_md5", @"filter_by_prefix", @"info"]
               containsObject:key] || [query[key] containsString:@"&"]) return NO;
        [pairs addObject:[NSString stringWithFormat:@"%@=%@", key, query[key]]];
    }
    NSString *message = [NSString stringWithFormat:@"%@\n%@\n%@", r.method, path, [pairs componentsJoinedByString:@"&"]];
    NSData *expected = VWUTF8([app sign:message]), *given = VWUTF8(query[@"auth_signature"]);
    return expected.length == 64 && given.length == 64 && !timingsafe_bcmp(expected.bytes, given.bytes, 64);
}

static BOOL reply(VWRequest *r, NSInteger status, NSDictionary *value) {
    r.status = status;
    r.format = @"json";
    r.payload = VWDecode([NSJSONSerialization dataWithJSONObject:value options:0 error:NULL]);
    return YES;
}

static BOOL invalid(VWRequest *r) {
    return reply(r, 400, @{@"error":@"Invalid Channels request"});
}

static NSDictionary *subscriptions(VWPusherApp *app) {
    NSArray *rows = VWSubscriptions();
    if (!rows) return nil;
    NSMutableDictionary *rooms = [NSMutableDictionary dictionary];
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class] || ![row[@"key"] isEqual:app.key] ||
            ![row[@"rooms"] isKindOfClass:NSDictionary.class]) continue;
        for (NSString *name in row[@"rooms"]) {
            NSString *user = row[@"rooms"][name];
            if (![user isKindOfClass:NSString.class] || !VWPusherAllows(app, name)) continue;
            if (!rooms[name]) rooms[name] = [NSMutableArray array];
            [rooms[name] addObject:user];
        }
    }
    return rooms;
}

static BOOL validInfo(NSString *info, NSString *name) {
    if (!info) return YES;
    if (![info isKindOfClass:NSString.class]) return NO;
    for (NSString *item in [info componentsSeparatedByString:@","]) {
        if ([item isEqual:@"subscription_count"]) continue;
        if (![item isEqual:@"user_count"] || ![name hasPrefix:@"presence-"]) return NO;
    }
    return YES;
}

static NSDictionary *attributes(NSArray *members, NSString *info, BOOL single) {
    NSMutableDictionary *value = [NSMutableDictionary dictionary];
    if (single) value[@"occupied"] = members.count ? @YES : @NO;
    if ([info containsString:@"subscription_count"]) value[@"subscription_count"] = @(members.count);
    if ([info containsString:@"user_count"]) value[@"user_count"] = @([NSSet setWithArray:members ?: @[]].count);
    return value;
}

static BOOL inventory(VWRequest *r, VWPusherApp *app, NSArray *parts) {
    NSString *name = parts.count >= 5 ? parts[4] : nil;
    NSString *prefix = r.query[@"filter_by_prefix"] ?: @"";
    NSString *info = r.query[@"info"];
    BOOL users = parts.count == 6;
    if (parts.count > 6 || (name && (prefix.length || !VWPusherAllows(app, name))) ||
        (users && (![parts.lastObject isEqual:@"users"] || ![name hasPrefix:@"presence-"] || info)) ||
        !validInfo(info, name ?: prefix)) return invalid(r);
    NSDictionary *rooms = subscriptions(app);
    if (!rooms) return reply(r, 503, @{@"error":@"Subscription inventory unavailable"});
    if (users) {
        NSMutableArray *records = [NSMutableArray array];
        NSArray *ids = [NSSet setWithArray:rooms[name] ?: @[]].allObjects;
        for (NSString *user in [ids sortedArrayUsingSelector:@selector(compare:)])
            [records addObject:@{@"id":user}];
        return reply(r, 200, @{@"users":records});
    }
    if (name) return reply(r, 200, attributes(rooms[name], info, YES));
    NSMutableDictionary *result = [NSMutableDictionary dictionary];
    for (NSString *room in rooms)
        if (!prefix.length || [room hasPrefix:prefix]) result[room] = attributes(rooms[room], info, NO);
    return reply(r, 200, @{@"channels":result});
}

static BOOL publish(VWRequest *r, VWPusherApp *app, BOOL batch) {
    NSDictionary *body = [NSJSONSerialization JSONObjectWithData:VWUTF8(r.body) options:0 error:NULL];
    NSArray *events = batch ? body[@"batch"] : @[body];
    if (![events isKindOfClass:NSArray.class] || !events.count || events.count > 10 ||
        (batch && body.count != 1) || r.query[@"filter_by_prefix"] || r.query[@"info"]) return invalid(r);

    // Check every element before the first publish, including batched payloads.
    NSMutableArray *pending = [NSMutableArray array];
    BOOL details = NO;
    for (NSDictionary *item in events) {
        if (![item isKindOfClass:NSDictionary.class]) return invalid(r);
        for (NSString *field in item)
            if (![@[@"channel", @"channels", @"name", @"data", @"socket_id", @"info"] containsObject:field])
                return invalid(r);
        NSString *name = item[@"name"], *data = item[@"data"], *socket = item[@"socket_id"];
        if (!VWPusherEvent(name) || ![data isKindOfClass:NSString.class] || (socket && !VWPusherSocket(socket)) ||
            ((batch || item[@"channel"]) && item[@"channels"])) return invalid(r);
        if (VWUTF8(data).length > 10240) return reply(r, 413, @{@"error":@"Event data exceeds 10 KiB"});
        NSArray *targets = item[@"channel"] ? @[item[@"channel"]] : item[@"channels"];
        if (![targets isKindOfClass:NSArray.class] || !targets.count || targets.count > 100) return invalid(r);
        NSMutableSet *seen = [NSMutableSet set];
        for (NSString *room in targets) {
            if ((!VWPusherAllows(app, room) && !VWPusherRecipient(room)) || !validInfo(item[@"info"], room) || [seen containsObject:room])
                return invalid(r);
            if (VWPusherEncrypted(room) && (targets.count != 1 || !VWPusherEnvelope(data))) return invalid(r);
            [seen addObject:room];
            NSDictionary *frame = @{@"event":name, @"channel":room, @"data":data};
            NSString *text = VWDecode([NSJSONSerialization dataWithJSONObject:frame options:0 error:NULL]);
            [pending addObject:@{@"topic":[app topic:room excluding:socket], @"message":text,
                                 @"room":room, @"info":item[@"info"] ?: @""}];
        }
        if (item[@"info"]) details = YES;
    }
    NSDictionary *rooms = details ? subscriptions(app) : @{};
    if (!rooms) return reply(r, 503, @{@"error":@"Subscription inventory unavailable"});
    NSMutableDictionary *channels = [NSMutableDictionary dictionary];
    NSMutableArray *results = [NSMutableArray array];
    uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 3ULL * NSEC_PER_SEC;
    for (NSDictionary *item in pending) {
        if (VWDistribute(item[@"topic"], item[@"message"], deadline) == UINT64_MAX)
            return reply(r, 503, @{@"error":@"Delivery uncertain"});
        if (details) {
            NSString *room = item[@"room"];
            NSDictionary *info = attributes(rooms[room], item[@"info"], NO);
            if (batch) [results addObject:info];
            else channels[room] = info;
        }
    }
    return reply(r, 200, !details ? @{} : batch ? @{@"batch":results} : @{@"channels":channels});
}

BOOL VWPusherRequest(VWRequest *r) {
    if (![r.path hasPrefix:@"/apps/"]) return NO;
    NSArray *parts = [r.path componentsSeparatedByString:@"/"];
    if (parts.count < 4) return NO;
    VWPusherApp *app = VWPusherAppForID(parts[2]);
    if (!app) return NO;
    NSString *operation = parts[3];
    BOOL read = [operation isEqual:@"channels"], batch = [operation isEqual:@"batch_events"];
    BOOL terminate = [operation isEqual:@"users"] && parts.count == 6 &&
                     [parts[5] isEqual:@"terminate_connections"];
    if (!read && !terminate && (!([operation isEqual:@"events"] || batch) || parts.count != 4)) return NO;
    if (r.head || ![r.method isEqual:read ? @"GET" : @"POST"])
        return reply(r, 405, @{@"error":@"Unsupported method"});
    if (!authorized(r, app)) return reply(r, 401, @{@"error":@"Invalid Channels signature"});
    if (terminate) {
        if (!VWPusherUser(parts[4])) return invalid(r);
        NSString *topic = [NSString stringWithFormat:@"terminate:%@:%@", app.key, parts[4]];
        uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 3ULL * NSEC_PER_SEC;
        if (VWDistribute(topic, @"{}", deadline) == UINT64_MAX)
            return reply(r, 503, @{@"error":@"Termination uncertain"});
        return reply(r, 200, @{});
    }
    return read ? inventory(r, app, parts) : publish(r, app, batch);
}
