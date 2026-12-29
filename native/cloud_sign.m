#import "cloud.h"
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
static NSArray *sign(NSDictionary *env, NSString *endpoint, NSString *method, NSString *path,
                     NSString *query, NSData *body, NSDictionary *extra, BOOL sqs) {
    time_t now = time(NULL);
    struct tm utc;
    char date[17];
    if (!gmtime_r(&now, &utc) || strftime(date, sizeof(date), "%Y%m%dT%H%M%SZ", &utc) != 16) return nil;
    NSString *timestamp = @(date), *day = [timestamp substringToIndex:8];
    NSString *service = sqs ? @"sqs" : @"s3";
    NSString *region = env[sqs ? @"VELA_SQS_REGION" : @"VELA_S3_REGION"];
    NSString *host = [endpoint componentsSeparatedByString:@"://"].lastObject;
    NSString *payload = sha256(body);
    NSMutableDictionary *headers = [@{@"host":host, @"x-amz-date":timestamp,
                                      @"x-amz-content-sha256":payload} mutableCopy];
    if (sqs) {
        headers[@"content-type"] = @"application/x-amz-json-1.0";
        headers[@"x-amz-target"] = @"AmazonSQS.SendMessage";
    } else if (body) {
        BOOL completion = [method isEqual:@"POST"] && [query hasPrefix:@"uploadId="];
        headers[@"content-type"] = completion ? @"application/xml" : @"application/octet-stream";
    }
    NSString *token = env[sqs ? @"VELA_SQS_SESSION_TOKEN" : @"VELA_S3_SESSION_TOKEN"];
    if (token.length) headers[@"x-amz-security-token"] = token;
    // Range and copy source change the response, so they are always signed.
    [headers addEntriesFromDictionary:extra ?: @{}];

    NSArray *names = [headers.allKeys sortedArrayUsingSelector:@selector(compare:)];
    NSString *signedNames = [names componentsJoinedByString:@";"];
    NSMutableArray *fields = [NSMutableArray array];
    NSMutableString *canonical = [NSMutableString stringWithFormat:@"%@\n%@\n%@\n", method, path, query ?: @""];
    for (NSString *name in names) {
        [canonical appendFormat:@"%@:%@\n", name, headers[name]];
        [fields addObject:[NSString stringWithFormat:@"%@: %@", name, headers[name]]];
    }
    [canonical appendFormat:@"\n%@\n%@", signedNames, payload];
    NSString *scope = [NSString stringWithFormat:@"%@/%@/%@/aws4_request", day, region, service];
    NSString *message = [NSString stringWithFormat:@"AWS4-HMAC-SHA256\n%@\n%@\n%@",
                         timestamp, scope, sha256(VWUTF8(canonical))];
    NSData *key = VWUTF8([@"AWS4" stringByAppendingString:env[sqs ? @"VELA_SQS_SECRET_KEY" : @"VELA_S3_SECRET_KEY"]]);
    for (NSString *part in @[day, region, service, @"aws4_request"]) key = mac(key, part);
    NSString *signature = hex(mac(key, message).bytes);
    [fields addObject:[NSString stringWithFormat:
        @"Authorization: AWS4-HMAC-SHA256 Credential=%@/%@, SignedHeaders=%@, Signature=%@",
        env[sqs ? @"VELA_SQS_ACCESS_KEY" : @"VELA_S3_ACCESS_KEY"], scope, signedNames, signature]];
    [fields addObject:@"Expect:"];
    return fields;
}

NSArray *VWCloudHeaders(NSDictionary *env, NSString *method, NSString *path, NSString *query, NSData *body,
                        NSDictionary *extra) {
    return sign(env, env[@"VELA_S3_ENDPOINT"], method, path, query, body, extra, NO);
}

NSArray *VWSQSHeaders(NSDictionary *env, NSString *origin, NSData *body) {
    return sign(env, origin, @"POST", @"/", @"", body, nil, YES);
}

// S3 presigned URLs use a different credential scope from SQS. Sign every
// query parameter except the final signature and use an unsigned payload.
static NSString *escaped(NSString *value) {
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    return [value stringByAddingPercentEncodingWithAllowedCharacters:safe];
}

NSString *VWCloudEscape(NSString *value) {
    return escaped(value);
}

static NSString *temporary(NSDictionary *env, NSString *method, NSString *key, uint64_t seconds,
                           NSString *filename, NSString *media, NSDictionary *required) {
    time_t now = time(NULL);
    struct tm utc;
    char date[17];
    if (!gmtime_r(&now, &utc) || strftime(date, sizeof(date), "%Y%m%dT%H%M%SZ", &utc) != 16) return nil;
    NSString *timestamp = @(date), *day = [timestamp substringToIndex:8];
    NSString *region = env[@"VELA_S3_REGION"], *origin = env[@"VELA_S3_ENDPOINT"];
    NSString *host = [origin componentsSeparatedByString:@"://"].lastObject;
    NSString *path = [NSString stringWithFormat:@"/%@/%@", env[@"VELA_S3_BUCKET"], key];
    NSString *scope = [NSString stringWithFormat:@"%@/%@/s3/aws4_request", day, region];
    NSString *credential = [NSString stringWithFormat:@"%@/%@", env[@"VELA_S3_ACCESS_KEY"], scope];
    NSString *token = env[@"VELA_S3_SESSION_TOKEN"];
    NSMutableDictionary *headers = [@{@"host":host} mutableCopy];
    for (NSString *field in required) headers[field.lowercaseString] = required[field];
    NSArray *sorted = [headers.allKeys sortedArrayUsingSelector:@selector(compare:)];
    NSString *names = [sorted componentsJoinedByString:@";"];
    NSMutableString *lines = [NSMutableString string];
    for (NSString *field in sorted) [lines appendFormat:@"%@:%@\n", field, headers[field]];
    NSMutableString *query = [NSMutableString stringWithFormat:
        @"X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=%@&X-Amz-Date=%@&X-Amz-Expires=%llu",
        escaped(credential), timestamp, (unsigned long long)seconds];
    if (token.length) [query appendFormat:@"&X-Amz-Security-Token=%@", escaped(token)];
    [query appendFormat:@"&X-Amz-SignedHeaders=%@", escaped(names)];
    if (filename.length) {
        NSString *disposition = [NSString stringWithFormat:@"attachment; filename=\"%@\"", filename];
        [query appendFormat:@"&response-content-disposition=%@&response-content-type=%@",
               escaped(disposition), escaped(media)];
    }
    NSString *canonical = [NSString stringWithFormat:@"%@\n%@\n%@\n%@\n%@\nUNSIGNED-PAYLOAD",
                           method, path, query, lines, names];
    NSString *message = [NSString stringWithFormat:@"AWS4-HMAC-SHA256\n%@\n%@\n%@",
                         timestamp, scope, sha256(VWUTF8(canonical))];
    NSData *signer = VWUTF8([@"AWS4" stringByAppendingString:env[@"VELA_S3_SECRET_KEY"]]);
    for (NSString *part in @[day, region, @"s3", @"aws4_request"]) signer = mac(signer, part);
    return [NSString stringWithFormat:@"%@%@?%@&X-Amz-Signature=%@", origin, path, query, hex(mac(signer, message).bytes)];
}

vx_result vx_ext_cloudTemporary(const char *method, const char *key, uint64_t seconds,
                                const char *filename, const char *media) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        BOOL upload = !strcmp(method, "UPLOAD");
        if (vx_len(method) != strlen(method) || vx_len(key) != strlen(key) ||
            vx_len(filename) != strlen(filename) || vx_len(media) != strlen(media) ||
            (!upload && strcmp(method, "GET") && strcmp(method, "PUT")) || !VWCloudKey(@(key)) ||
            !seconds || seconds > 604800) return vx_error("Invalid object, method or expiration");
        if (*filename && (strcmp(method, "GET") || !*media ||
            !VWMatch(@(filename), @"[A-Za-z0-9_-][A-Za-z0-9_. -]{0,199}"))) return vx_error("Invalid filename");
        if (*media && !VWMatch(@(media), @"[A-Za-z0-9!#$&^_.+-]{1,127}/[A-Za-z0-9!#$&^_.+-]{1,127}"))
            return vx_error("Invalid media type");
        NSString *verb = upload ? @"PUT" : @(method);
        NSMutableDictionary *required = [NSMutableDictionary dictionary];
        if ([verb isEqual:@"PUT"]) {
            [required addEntriesFromDictionary:VWCloudEncryption(env)];
            if (*media) required[@"Content-Type"] = @(media);
        }
        NSString *url = temporary(env, verb, @(key), seconds, @(filename), @(media), required);
        if (upload && url) {
            NSData *data = [NSJSONSerialization dataWithJSONObject:@{@"url":url, @"headers":required}
                                                           options:0 error:NULL];
            return data ? vx_ok(data.bytes, data.length) : vx_error("Could not encode upload headers");
        }
        return url ? vx_ok(url.UTF8String, url.length) : vx_error("Could not sign temporary URL");
    }
}
