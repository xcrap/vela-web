#import "channels.h"
#import "broker.h"
#import "auth_crypto.h"
#include <arpa/inet.h>
#include <sys/socket.h>

// A subscriber is registered only after its route has authorized the upgrade.
@interface VWSubscriber : NSObject
@property int fd;
@property(strong) VWChannels *channels;
@property(copy) NSString *channel, *member;
@end
@implementation VWSubscriber
@end

static NSMutableSet<VWSubscriber *> *subscribers(void) {
    static NSMutableSet *clients;
    static dispatch_once_t once;
    dispatch_once(&once, ^{ clients = [NSMutableSet set]; });
    return clients;
}

static BOOL sendFrame(VWSubscriber *client, uint8_t opcode, NSData *bytes) {
    if (bytes.length > 65535) return NO;
    uint8_t head[4] = {0x80 | opcode, bytes.length < 126 ? (uint8_t)bytes.length : 126,
                       (uint8_t)(bytes.length >> 8), (uint8_t)bytes.length};
    @synchronized (client) {
        if (client.fd < 0) return NO;
        uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 50 * NSEC_PER_MSEC;
        NSData *header = [NSData dataWithBytes:head length:bytes.length < 126 ? 2 : 4];
        BOOL ok = VWWriteUntil(client.fd, header, deadline) && VWWriteUntil(client.fd, bytes, deadline);
        if (!ok) shutdown(client.fd, SHUT_RDWR);
        if (!ok || opcode == 8) client.fd = -1;
        return ok;
    }
}

uint64_t vx_ext_broadcast(const char *channel, const char *message) {
    uint64_t count = VWBroadcast(@(channel), @(message));
    return count == UINT64_MAX ? 0 : count;
}

vx_result vx_ext_publish(const char *channel, const char *message) {
    if (!VWCurrent()) return vx_error("Publishing requires a request");
    NSString *topic = @(channel);
    // Translate the default application topic used by pre-registry scaffolds.
    if ([topic hasPrefix:@"pusher:"] && VWPusherChannel([topic substringFromIndex:7])) {
        VWPusherApp *app = VWPusherAppForKey(@"");
        if (!app) return vx_error("Channels unavailable");
        topic = [app topic:[topic substringFromIndex:7] excluding:nil];
    }
    uint64_t count = VWBroadcast(topic, @(message));
    if (count == UINT64_MAX) return vx_error("Broadcast unavailable");
    NSString *delivered = @(count).stringValue;
    return vx_ok(delivered.UTF8String, delivered.length);
}

NSDictionary *VWLocalMembers(void) {
    NSMutableDictionary *rooms = [NSMutableDictionary dictionary];
    NSArray *clients;
    @synchronized (subscribers()) { clients = subscribers().allObjects; }
    for (VWSubscriber *client in clients) {
        @synchronized (client) {
            NSDictionary *members = client.member ? @{client.channel:client.member} : client.channels.members;
            for (NSString *channel in members) {
                if (!rooms[channel]) rooms[channel] = [NSMutableSet set];
                [rooms[channel] addObject:members[channel]];
            }
        }
    }
    for (NSString *channel in rooms.allKeys) {
        rooms[channel] = [[rooms[channel] allObjects] sortedArrayUsingSelector:@selector(compare:)];
    }
    return rooms;
}

NSArray *VWLocalSubscriptions(void) {
    NSMutableArray *rows = [NSMutableArray array];
    NSArray *clients;
    @synchronized (subscribers()) { clients = subscribers().allObjects; }
    for (VWSubscriber *client in clients) {
        if (!client.channels) continue;
        @synchronized (client) {
            if (client.fd >= 0) [rows addObject:client.channels.subscriptions];
        }
    }
    return rows;
}

void VWCloseSockets(void) {
    @synchronized (subscribers()) {
        for (VWSubscriber *c in subscribers()) {
            @synchronized (c) { if (c.fd >= 0) shutdown(c.fd, SHUT_RDWR); }
        }
    }
}

uint64_t VWPublish(NSString *channel, NSString *message) {
    NSArray *clients;
    @synchronized (subscribers()) { clients = subscribers().allObjects; }
    uint64_t count = 0;
    NSData *bytes = VWUTF8(message);
    for (VWSubscriber *client in clients) {
        if (client.channels) {
            @synchronized (client) {
                if ([client.channels terminate:channel]) {
                    int fd = client.fd;
                    uint16_t code = htons(4009);
                    if (sendFrame(client, 8, [NSData dataWithBytes:&code length:2])) {
                        shutdown(fd, SHUT_RDWR);
                        count++;
                    }
                    continue;
                }
                for (NSData *frame in [client.channels delivery:channel message:message])
                    if (sendFrame(client, 1, frame)) count++;
            }
        } else if ([client.channel isEqual:channel] && sendFrame(client, 1, bytes)) count++;
    }
    return count;
}

static BOOL receive(int fd, void *target, size_t count) {
    return !count || recv(fd, target, count, MSG_WAITALL) == (ssize_t)count;
}

static uint16_t listenFrames(VWSubscriber *client, int fd) {
    uint8_t head[2], mask[4];
    NSMutableData *message = nil;
    while (receive(fd, head, 2)) {
        @autoreleasepool {
            unsigned opcode = head[0] & 15, len = head[1] & 127;
            BOOL last = (head[0] & 0x80) != 0;
            if ((head[0] & 0x70) || !(head[1] & 128) || (opcode >= 8 && (!last || len > 125))) return 1002;
            if (len == 127) return 1009;
            if (len == 126) {
                uint16_t n;
                if (!receive(fd, &n, 2)) return 0;
                len = ntohs(n);
                if (len < 126) return 1002;
            }
            if (len > 16384) return 1009;
            NSMutableData *part = [NSMutableData dataWithLength:len];
            uint8_t *p = part.mutableBytes;
            if (!receive(fd, mask, 4) || !receive(fd, p, len)) return 0;
            for (unsigned i = 0; i < len; ++i) p[i] ^= mask[i % 4];
            if (opcode == 8) {
                if (len == 1) return 1002;
                if (len >= 2) {
                    unsigned code = p[0] * 256 + p[1];
                    if (code < 1000 || code > 4999 || (code >= 1015 && code < 3000) ||
                        code == 1004 || code == 1005 || code == 1006) return 1002;
                    if (![[NSString alloc] initWithBytes:p+2 length:len-2 encoding:NSUTF8StringEncoding]) return 1007;
                }
                sendFrame(client, 8, part);
                return 0;
            }
            if (opcode == 9) { if (!sendFrame(client, 10, part)) return 0; continue; }
            if (opcode == 10) continue;
            if (opcode == 2) return 1003;
            if (opcode > 1 || (opcode == 0) != (message != nil)) return 1002;
            if (opcode == 1) message = [NSMutableData data];
            if (len + message.length > 16384) return 1009;
            [message appendData:part];
            if (last) {
                if (![[NSString alloc] initWithData:message encoding:NSUTF8StringEncoding]) return 1007;
                if (client.channels) {
                    NSDictionary *broadcast = nil;
                    @synchronized (client) {
                        NSData *reply = [client.channels receive:message broadcast:&broadcast];
                        if (!reply) return 1008;
                        if (reply.length && !sendFrame(client, 1, reply)) return 0;
                    }
                    // Never hold the sender's lock while locking a peer.
                    if (broadcast) {
                        uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) + 3ULL * NSEC_PER_SEC;
                        if (VWDistribute(broadcast[@"topic"], broadcast[@"message"], deadline) == UINT64_MAX)
                            return 1011;
                    }
                } else if (!sendFrame(client, 1, message)) return 0;
                message = nil;
            }
        }
    }
    return 1001;
}

BOOL VWUpgrade(VWRequest *r) {
    NSString *key = VWHeader(@"sec-websocket-key");
    if (r.head || ![r.method isEqual:@"GET"] || !r.payload.length ||
        ![VWHeader(@"upgrade").lowercaseString isEqual:@"websocket"] ||
        !VWMatch(VWHeader(@"connection").lowercaseString, @"(?:[a-z-]+, *)*upgrade(?: *, *[a-z-]+)*") ||
        ![VWHeader(@"sec-websocket-version") isEqual:@"13"] ||
        [[NSData alloc] initWithBase64EncodedString:key options:0].length != 16) return NO;
    // RFC 6455 section 4.2.2 handshake, independent of application authentication.
    NSData *input = VWUTF8([key stringByAppendingString:@"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"]);
    uint8_t digest[CC_SHA1_DIGEST_LENGTH];
    CC_SHA1(input.bytes, (CC_LONG)input.length, digest);
    NSString *accept = [[NSData dataWithBytes:digest length:sizeof digest] base64EncodedStringWithOptions:0];
    NSString *response = [NSString stringWithFormat:@"HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %@\r\n\r\n", accept];
    VWSubscriber *client = [VWSubscriber new];
    if ([r.format isEqual:@"channels"]) {
        // Old scaffolds passed a constant payload for the primary app.
        NSString *key = [r.payload isEqual:@"connected"] ? r.path.lastPathComponent : r.payload;
        VWPusherApp *app = VWPusherAppForKey(key);
        if (!app) return NO;
        client.channels = [[VWChannels alloc] initWithApp:app];
    } else if ([r.format isEqual:@"presence"]) {
        id data = [NSJSONSerialization JSONObjectWithData:VWUTF8(r.payload) options:0 error:NULL];
        if (![data isKindOfClass:NSDictionary.class] || ![data[@"channel"] isKindOfClass:NSString.class] ||
            ![data[@"id"] isKindOfClass:NSString.class] || !VWMatch(data[@"channel"], @"[A-Za-z0-9._-]{1,100}") ||
            !VWMatch(data[@"id"], @"[A-Za-z0-9._-]{1,100}")) return NO;
        client.channel = [@"presence:" stringByAppendingString:data[@"channel"]];
        client.member = data[@"id"];
    } else {
        if ([r.payload hasPrefix:@"presence:"] || [r.payload hasPrefix:@"pusher:"] ||
            [r.payload hasPrefix:@"members:"] || [r.payload hasPrefix:@"terminate:"]) return NO;
        client.channel = r.payload;
    }
    client.fd = r.fd;
    struct timeval limit = {60, 0};
    setsockopt(r.fd, SOL_SOCKET, SO_RCVTIMEO, &limit, sizeof limit);
    @synchronized (subscribers()) {
        if (subscribers().count >= 16) return NO;
        if (!VWWrite(r.fd, VWUTF8(response))) return YES;
        [subscribers() addObject:client];
    }
    if (client.member) VWPresenceChanged();
    @try {
        if (client.channels && !sendFrame(client, 1, client.channels.welcome)) return YES;
        uint16_t code = htons(listenFrames(client, r.fd));
        if (code) sendFrame(client, 8, [NSData dataWithBytes:&code length:2]);
    } @finally {
        @synchronized (subscribers()) { [subscribers() removeObject:client]; }
        @synchronized (client) { client.fd = -1; }
        if (client.member || client.channels) VWPresenceChanged();
    }
    return YES;
}
