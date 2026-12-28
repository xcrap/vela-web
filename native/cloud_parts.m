#import "transport.h"

enum { minPart = 5 * 1024 * 1024, maxPart = 8 * 1024 * 1024, maxParts = 10000 };

long VWCloudTransfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response);
NSString *VWCloudResult(NSData *data, NSString *bucket, NSString *key, BOOL initiating);
BOOL VWCloudKey(NSString *key);
BOOL VWCloudConfig(NSDictionary *env);

static NSString *uploadID(NSString *raw) {
    if (raw.length > 1024 || !VWMatch(raw, @"[!-~]+")) return nil;
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    return [raw stringByAddingPercentEncodingWithAllowedCharacters:safe];
}

// Keep the quotes as part of the ETag. Restrict its alphabet before using
// provider data or saved receipts as XML text.
static BOOL validTag(id tag) {
    return [tag isKindOfClass:NSString.class] && VWMatch(tag, @"\"[A-Za-z0-9._~+/:=-]{1,256}\"");
}

static BOOL integer(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID()
        && !CFNumberIsFloatType((__bridge CFNumberRef)value);
}

static NSData *manifest(const char *json) {
    if (vx_len(json) > 4 * 1024 * 1024 || vx_len(json) != strlen(json)) return nil;
    NSArray *receipts = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(json)) options:0 error:NULL];
    if (![receipts isKindOfClass:NSArray.class] || !receipts.count || receipts.count > maxParts) return nil;
    NSMutableString *xml = [NSMutableString stringWithString:
        @"<CompleteMultipartUpload xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"];
    NSUInteger index = 0;
    for (NSDictionary *part in receipts) {
        if (![part isKindOfClass:NSDictionary.class] || part.count != 3 || !validTag(part[@"etag"]) ||
            !integer(part[@"part"]) || !integer(part[@"size"])) return nil;
        index++;
        NSNumber *size = part[@"size"];
        if (![part[@"part"] isEqual:@(index)] || [size compare:@(maxPart)] == NSOrderedDescending ||
            [size compare:@(index == receipts.count ? 1 : minPart)] == NSOrderedAscending) return nil;
        [xml appendFormat:@"<Part><ETag>%@</ETag><PartNumber>%lu</PartNumber></Part>",
                          part[@"etag"], (unsigned long)index];
    }
    [xml appendString:@"</CompleteMultipartUpload>"];
    return VWUTF8(xml);
}

vx_result vx_ext_cloudPart(const char *path, const char *upload, uint64_t number, const uint8_t *bytes, uint64_t n) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(path) > 1024 || vx_len(upload) > 1024 || vx_len(path) != strlen(path) ||
            vx_len(upload) != strlen(upload)) return vx_error("Invalid object key or upload ID");
        NSString *key = @(path), *identifier = uploadID(@(upload));
        if (!VWCloudKey(key) || !identifier) return vx_error("Invalid object key or upload ID");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        if (!number || number > maxParts || !n || n > maxPart) return vx_error("Invalid part number or size");
        NSString *query = [NSString stringWithFormat:@"partNumber=%llu&uploadId=%@", (unsigned long long)number, identifier];
        NSMutableDictionary *headers = [NSMutableDictionary dictionary];
        // The Vela caller keeps this borrowed buffer alive until transfer returns.
        NSData *data = [NSData dataWithBytesNoCopy:(void *)bytes length:n freeWhenDone:NO];
        long status = VWCloudTransfer(env, @"PUT", key, data, [NSMutableData data], query, headers);
        if (status != 200 || !validTag(headers[@"etag"])) return vx_error("Part upload failed or missing ETag");
        NSDictionary *receipt = @{@"part":@(number), @"size":@(n), @"etag":headers[@"etag"]};
        NSData *encoded = [NSJSONSerialization dataWithJSONObject:receipt options:0 error:NULL];
        return encoded ? vx_ok(encoded.bytes, encoded.length) : vx_error("Could not encode part receipt");
    }
}

vx_result vx_ext_cloudMultipart(const char *action, const char *path, const char *upload, const char *receipts) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(path) > 1024 || vx_len(path) != strlen(path)) return vx_error("Invalid object key");
        if (vx_len(upload) > 1024 || vx_len(upload) != strlen(upload)) return vx_error("Invalid upload ID");
        NSString *key = @(path);
        if (!VWCloudKey(key)) return vx_error("Invalid object key");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        BOOL start = !strcmp(action, "initiate"), aborting = !strcmp(action, "abort");
        if (!start && !aborting && strcmp(action, "complete")) return vx_error("Invalid multipart operation");
        NSString *identifier = start ? nil : uploadID(@(upload));
        if (!start && !identifier) return vx_error("Invalid upload ID");
        NSString *query = start ? @"uploads=" : [@"uploadId=" stringByAppendingString:identifier];
        NSData *body = start ? [NSData data] : nil;
        if (!start && !aborting) {
            body = manifest(receipts);
            if (!body) return vx_error("Invalid part receipts, order or sizes");
        }
        NSMutableData *result = [NSMutableData data];
        long status = VWCloudTransfer(env, aborting ? @"DELETE" : @"POST", key, body, result, query, nil);
        if (aborting && status == 204) return vx_ok(path, key.length);
        if (aborting || status != 200) return vx_error("Multipart storage request failed");
        NSString *value = VWCloudResult(result, env[@"VELA_S3_BUCKET"], key, start);
        if (start && uploadID(value)) return vx_ok(value.UTF8String, strlen(value.UTF8String));
        if (!start && validTag(value)) return vx_ok(path, key.length);
        return vx_error("Invalid multipart storage response");
    }
}
