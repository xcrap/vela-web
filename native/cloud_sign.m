#import "transport.h"
#import "auth_crypto.h"
#include <time.h>

static NSString *hex(const unsigned char *digest) {
    char text[2 * CC_SHA256_DIGEST_LENGTH + 1];
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < CC_SHA256_DIGEST_LENGTH; ++i) {
        text[2 * i] = digits[digest[i] >> 4];
        text[2 * i + 1] = digits[digest[i] & 15];
    }
    text[sizeof(text) - 1] = 0;
    return @(text);
}

static NSString *sha256(NSData *data) {
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, hash);
    return hex(hash);
}

static NSData *mac(NSData *key, NSString *message) {
    NSData *data = VWUTF8(message);
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CCHmac(kCCHmacAlgSHA256, key.bytes, key.length, data.bytes, data.length, hash);
    return [NSData dataWithBytes:hash length:sizeof(hash)];
}

// Sign the exact path and query sent on the wire. The path is restricted
// to unreserved segments and cloud_parts builds sorted, encoded pairs.
// libcurl's SigV4 query escaping differs across supported system versions.
NSArray *VWCloudHeaders(NSDictionary *env, NSString *method, NSString *path, NSString *query, NSData *body) {
    time_t now = time(NULL);
    struct tm utc;
    char date[17];
    if (!gmtime_r(&now, &utc) || strftime(date, sizeof(date), "%Y%m%dT%H%M%SZ", &utc) != 16) return nil;
    NSString *timestamp = @(date), *day = [timestamp substringToIndex:8];
    NSString *region = env[@"VELA_S3_REGION"];
    NSString *host = [env[@"VELA_S3_ENDPOINT"] componentsSeparatedByString:@"://"].lastObject;
    NSString *payload = sha256(body);
    NSMutableDictionary *headers = [@{@"host":host, @"x-amz-date":timestamp,
                                      @"x-amz-content-sha256":payload} mutableCopy];
    if (body) {
        BOOL completion = [method isEqual:@"POST"] && [query hasPrefix:@"uploadId="];
        headers[@"content-type"] = completion ? @"application/xml" : @"application/octet-stream";
    }
    NSString *token = env[@"VELA_S3_SESSION_TOKEN"];
    if (token.length) headers[@"x-amz-security-token"] = token;

    NSArray *names = [headers.allKeys sortedArrayUsingSelector:@selector(compare:)];
    NSString *signedNames = [names componentsJoinedByString:@";"];
    NSMutableArray *fields = [NSMutableArray array];
    NSMutableString *canonical = [NSMutableString stringWithFormat:@"%@\n%@\n%@\n", method, path, query ?: @""];
    for (NSString *name in names) {
        [canonical appendFormat:@"%@:%@\n", name, headers[name]];
        [fields addObject:[NSString stringWithFormat:@"%@: %@", name, headers[name]]];
    }
    [canonical appendFormat:@"\n%@\n%@", signedNames, payload];
    NSString *scope = [NSString stringWithFormat:@"%@/%@/s3/aws4_request", day, region];
    NSString *message = [NSString stringWithFormat:@"AWS4-HMAC-SHA256\n%@\n%@\n%@",
                         timestamp, scope, sha256(VWUTF8(canonical))];
    NSData *key = VWUTF8([@"AWS4" stringByAppendingString:env[@"VELA_S3_SECRET_KEY"]]);
    for (NSString *part in @[day, region, @"s3", @"aws4_request"]) key = mac(key, part);
    NSString *signature = hex(mac(key, message).bytes);
    [fields addObject:[NSString stringWithFormat:
        @"Authorization: AWS4-HMAC-SHA256 Credential=%@/%@, SignedHeaders=%@, Signature=%@",
        env[@"VELA_S3_ACCESS_KEY"], scope, signedNames, signature]];
    [fields addObject:@"Expect:"];
    return fields;
}
