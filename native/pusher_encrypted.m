#import "pusher.h"
#import "cors.h"

BOOL VWPusherEncrypted(NSString *channel) {
    return [channel isKindOfClass:NSString.class] && [channel hasPrefix:@"private-encrypted-"];
}

BOOL VWPusherAllows(VWPusherApp *app, NSString *channel) {
    return app && VWPusherChannel(channel) && (app.encryptedChannels || !VWPusherEncrypted(channel));
}

static NSDictionary *object(NSString *text, NSUInteger limit) {
    if (![text isKindOfClass:NSString.class] || text.length > limit) return nil;
    NSData *bytes = VWUTF8(text);
    if (!bytes || bytes.length > limit || !VWValidJSONObject(bytes)) return nil;
    return [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
}

static NSUInteger decodedLength(NSString *value) {
    if (![value isKindOfClass:NSString.class]) return 0;
    NSData *bytes = [[NSData alloc] initWithBase64EncodedString:value options:0];
    return [[bytes base64EncodedStringWithOptions:0] isEqual:value] ? bytes.length : 0;
}

// Pusher's SecretBox envelope. The application and subscribed clients hold
// the keys. The relay can check only shape and size, never authenticity.
BOOL VWPusherEnvelope(NSString *data) {
    NSDictionary *box = object(data, 10240);
    return box.count == 2 && decodedLength(box[@"nonce"]) == 24 && decodedLength(box[@"ciphertext"]) >= 16;
}

// Enforce the same policy for REST, Vela's publish API and remote brokers.
// Validate the whole frame so extra fields cannot carry key material.
BOOL VWPusherRelay(NSString *topic, NSString *message) {
    if (![topic hasPrefix:@"pusher:"] || ![topic containsString:@"private-encrypted-"]) return YES;
    NSArray *parts = [topic componentsSeparatedByString:@":"];
    if (parts.count < 3) return NO;
    NSString *room = parts[2];
    if (!VWPusherEncrypted(room)) return YES;
    if (parts.count > 4 || (parts.count == 4 && !VWPusherSocket(parts[3])) || ![parts[1] length] ||
        !VWPusherAllows(VWPusherAppForKey(parts[1]), room)) return NO;
    NSDictionary *frame = object(message, 65535);
    return frame.count == 3 && [room isEqual:frame[@"channel"]] &&
           VWPusherEvent(frame[@"event"]) && VWPusherEnvelope(frame[@"data"]);
}
