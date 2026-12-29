#import "cloud.h"
#include <errno.h>
#include <sys/stat.h>
#include <unistd.h>

enum { minPart = 5 * 1024 * 1024, maxPart = 8 * 1024 * 1024, maxParts = 10000 };

NSString *VWCloudResult(NSData *data, NSString *bucket, NSString *key, BOOL initiating);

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

static NSData *manifest(NSArray *receipts) {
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

static NSDictionary *putPart(NSDictionary *env, NSString *key, NSString *identifier,
                             uint64_t number, NSData *data) {
    NSString *query = [NSString stringWithFormat:@"partNumber=%llu&uploadId=%@", (unsigned long long)number, identifier];
    NSMutableDictionary *headers = [NSMutableDictionary dictionary];
    long status = VWCloudTransfer(env, @"PUT", key, data, [NSMutableData data], query, headers);
    if (status != 200 || !validTag(headers[@"etag"])) return nil;
    return @{@"part":@(number), @"size":@(data.length), @"etag":headers[@"etag"]};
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
        // The Vela caller keeps this borrowed buffer alive until transfer returns.
        NSData *data = [NSData dataWithBytesNoCopy:(void *)bytes length:n freeWhenDone:NO];
        NSDictionary *receipt = putPart(env, key, identifier, number, data);
        if (!receipt) return vx_error("Part upload failed or missing ETag");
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
            if (vx_len(receipts) > 4 * 1024 * 1024 || vx_len(receipts) != strlen(receipts))
                return vx_error("Invalid part receipts, order or sizes");
            body = manifest([NSJSONSerialization JSONObjectWithData:VWUTF8(@(receipts)) options:0 error:NULL]);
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

// Read exactly one part. A short source file must never produce a shorter
// successful upload. The caller pins a private regular file for every read.
static NSData *readPart(int fd, NSUInteger size) {
    NSMutableData *data = [NSMutableData dataWithLength:size];
    uint8_t *bytes = data.mutableBytes;
    for (size_t at = 0; at < size;) {
        ssize_t got = read(fd, bytes + at, size - at);
        if (got < 0 && errno == EINTR) continue;
        if (got <= 0) return nil;
        at += got;
    }
    return data;
}

static BOOL sameSize(int fd, uint64_t length) {
    struct stat current;
    return !fstat(fd, &current) && current.st_size >= 0 && (uint64_t)current.st_size == length;
}

BOOL VWCloudUploadFile(NSDictionary *env, NSString *key, int fd, uint64_t length) {
    if (length > (uint64_t)maxParts * maxPart) return NO;
    NSMutableData *result = [NSMutableData data];
    if (length <= VWCloudBufferedLimit) {
        NSData *data = readPart(fd, length);
        return data && sameSize(fd, length) && VWCloudTransfer(env, @"PUT", key, data, result, nil, nil) == 200;
    }
    if (VWCloudTransfer(env, @"POST", key, [NSData data], result, @"uploads=", nil) != 200) return NO;
    NSString *identifier = uploadID(VWCloudResult(result, env[@"VELA_S3_BUCKET"], key, YES));
    if (!identifier) return NO;
    NSString *query = [@"uploadId=" stringByAppendingString:identifier];
    NSMutableArray *receipts = [NSMutableArray array];
    uint64_t left = length;
    while (left) @autoreleasepool {
        NSData *data = readPart(fd, MIN(left, (uint64_t)maxPart));
        NSDictionary *part = data ? putPart(env, key, identifier, receipts.count + 1, data) : nil;
        if (!part) break;
        [receipts addObject:part];
        left -= data.length;
    }
    NSData *body = !left && sameSize(fd, length) ? manifest(receipts) : nil;
    if (body) {
        [result setLength:0];
        if (VWCloudTransfer(env, @"POST", key, body, result, query, nil) == 200 &&
            validTag(VWCloudResult(result, env[@"VELA_S3_BUCKET"], key, NO))) return YES;
    }
    // A lost completion reply can mean the object already exists. Abort
    // only this upload ID and never delete the destination or replay a PUT.
    VWCloudTransfer(env, @"DELETE", key, nil, [NSMutableData data], query, nil);
    return NO;
}
