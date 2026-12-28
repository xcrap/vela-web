#import "transport.h"
#import <CommonCrypto/CommonDigest.h>
#import <curl/curl.h>

enum { maxObject = 2 * 1024 * 1024 };

static size_t appendChunk(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *buffer = (__bridge NSMutableData *)target;
    if (!unit || count > (maxObject - buffer.length) / unit) return 0;
    [buffer appendBytes:bytes length:unit * count];
    return unit * count;
}

BOOL VWCloudKey(NSString *key) {
    if (!key.length || key.length > 1024) return NO;
    for (NSString *part in [key componentsSeparatedByString:@"/"]) {
        if ([part isEqual:@"."] || [part isEqual:@".."] || !VWMatch(part, @"[A-Za-z0-9._~-]+")) return NO;
    }
    return YES;
}

BOOL VWCloudConfig(NSDictionary *env) {
    NSString *endpoint = env[@"VELA_S3_ENDPOINT"];
    BOOL loopback = [env[@"VELA_ENV"] isEqual:@"testing"] &&
                    VWMatch(endpoint, @"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}");
    NSString *token = env[@"VELA_S3_SESSION_TOKEN"];
    return (loopback || VWMatch(endpoint, @"https://[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?")) &&
        VWMatch(env[@"VELA_S3_BUCKET"], @"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]") &&
        VWMatch(env[@"VELA_S3_REGION"], @"[a-z0-9-]{1,63}") &&
        VWMatch(env[@"VELA_S3_ACCESS_KEY"], @"[A-Za-z0-9_-]{1,128}") &&
        VWMatch(env[@"VELA_S3_SECRET_KEY"], @"[!-~]{1,512}") &&
        (!token.length || VWMatch(token, @"[!-~]{1,8192}"));
}

static NSString *contentHash(NSData *data) {
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, hash);
    NSMutableString *header = [NSMutableString stringWithString:@"x-amz-content-sha256: "];
    for (size_t i = 0; i < sizeof(hash); i++) [header appendFormat:@"%02x", hash[i]];
    return header;
}

static size_t readTag(char *bytes, size_t unit, size_t count, void *target) {
    if (!unit || count > 16384 / unit) return 0;
    size_t size = unit * count;
    if (size >= 5 && !strncasecmp(bytes, "ETag:", 5)) {
        NSMutableDictionary *headers = (__bridge NSMutableDictionary *)target;
        NSString *line = [[NSString alloc] initWithBytes:bytes + 5 length:size - 5 encoding:NSASCIIStringEncoding];
        if (!line || headers[@"etag"]) return 0;
        headers[@"etag"] = [line stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    }
    return size;
}

// libcurl owns signing. Only the configured origin is eligible for credentials.
// No redirect or proxy may route the request to another service.
long VWCloudTransfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready ? curl_easy_init() : NULL;
    if (!curl) return 0;
    NSString *url = [NSString stringWithFormat:@"%@/%@/%@", env[@"VELA_S3_ENDPOINT"], env[@"VELA_S3_BUCKET"], key];
    if (query) url = [url stringByAppendingFormat:@"?%@", query];
    NSString *provider = [NSString stringWithFormat:@"aws:amz:%@:s3", env[@"VELA_S3_REGION"]];
    NSMutableArray *headers = [NSMutableArray arrayWithObjects:contentHash(body), @"Expect:", nil];
    if (body) {
        BOOL completion = [method isEqual:@"POST"] && [query hasPrefix:@"uploadId="];
        [headers addObject:completion ? @"Content-Type: application/xml" : @"Content-Type: application/octet-stream"];
    }
    NSString *token = env[@"VELA_S3_SESSION_TOKEN"];
    if (token.length) [headers addObject:[@"x-amz-security-token: " stringByAppendingString:token]];
    struct curl_slist *list = NULL;
    long status = 0;
    for (NSString *header in headers) {
        struct curl_slist *next = curl_slist_append(list, header.UTF8String);
        if (!next) goto done;
        list = next;
    }
    if (!curl_easy_setopt(curl, CURLOPT_URL, url.UTF8String) &&
        !curl_easy_setopt(curl, CURLOPT_PROXY, "") &&
        !curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L) &&
        !curl_easy_setopt(curl, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) &&
        !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 1500L) &&
        !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, query ? 30000L : 4000L) &&
        !curl_easy_setopt(curl, CURLOPT_AWS_SIGV4, provider.UTF8String) &&
        !curl_easy_setopt(curl, CURLOPT_USERNAME, [env[@"VELA_S3_ACCESS_KEY"] UTF8String]) &&
        !curl_easy_setopt(curl, CURLOPT_PASSWORD, [env[@"VELA_S3_SECRET_KEY"] UTF8String]) &&
        !curl_easy_setopt(curl, CURLOPT_HTTPHEADER, list) &&
        (!response || (!curl_easy_setopt(curl, CURLOPT_HEADERFUNCTION, readTag) &&
                       !curl_easy_setopt(curl, CURLOPT_HEADERDATA, (__bridge void *)response))) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, appendChunk) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEDATA, (__bridge void *)result) &&
        // HEAD describes the full object size but never reads its bytes.
        ([method isEqual:@"HEAD"] || !curl_easy_setopt(curl, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)maxObject)) &&
        (!body || (!curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)body.length) &&
                   !curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.bytes ?: ""))) &&
        (![method isEqual:@"HEAD"] || !curl_easy_setopt(curl, CURLOPT_NOBODY, 1L)) &&
        !curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method.UTF8String) &&
        curl_easy_perform(curl) == CURLE_OK) {
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
    }
done:
    curl_easy_cleanup(curl);
    curl_slist_free_all(list);
    return status;
}

static vx_result object(NSString *op, NSString *key, NSData *body, uint8_t *output, size_t capacity) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    if (!VWCloudKey(key)) return vx_error("Invalid object key");
    if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
    if (body.length > maxObject) return vx_error("Object exceeds 2 MiB");
    NSString *method = @{@"put":@"PUT", @"save":@"PUT", @"get":@"GET", @"fetch":@"GET",
                         @"download":@"GET", @"delete":@"DELETE", @"exists":@"HEAD"}[op];
    if (!method || ([method isEqual:@"PUT"] && !body)) return vx_error("Missing upload or invalid operation");
    NSMutableData *data = [NSMutableData data];
    long status = VWCloudTransfer(env, method, key, body, data, nil, nil);
    if (status == 404) return [op isEqual:@"exists"] ? vx_ok("false", 5) : vx_error("Object not found");
    if (status != 200 && !(status == 204 && [method isEqual:@"DELETE"]))
        return vx_error("Object storage request failed");
    if ([op isEqual:@"exists"]) return vx_ok("true", 4);
    if ([op isEqual:@"get"]) {
        if (!VWDecode(data)) return vx_error("Expected UTF-8 text without NUL");
        return vx_ok(data.bytes ?: "", data.length);
    }
    if ([op isEqual:@"fetch"]) {
        if (data.length > capacity) return vx_error("Output buffer is too small");
        if (data.length) memcpy(output, data.bytes, data.length);
        const char *length = @(data.length).stringValue.UTF8String;
        return vx_ok(length, strlen(length));
    }
    if ([op isEqual:@"download"]) VWCurrent().binary = data;
    return vx_ok(key.UTF8String, key.length);
}

vx_result vx_ext_cloudRequest(const char *action, const char *key, const char *value) {
    @autoreleasepool {
        NSString *op = @(action);
        NSData *body = nil;
        if ([op isEqual:@"put"]) {
            if (vx_len(value) > maxObject) return vx_error("Object exceeds 2 MiB");
            body = [NSData dataWithBytes:value length:vx_len(value)];
        }
        if ([op isEqual:@"save"]) body = VWCurrent().uploads[@(value)][@"data"];
        if ([op isEqual:@"fetch"]) return vx_error("Use cloud.fetch with an output buffer");
        return object(op, @(key), body, NULL, 0);
    }
}

vx_result vx_ext_cloudWrite(const char *key, const uint8_t *bytes, uint64_t n) {
    @autoreleasepool {
        if (n > maxObject) return vx_error("Object exceeds 2 MiB");
        return object(@"put", @(key), [NSData dataWithBytes:bytes length:n], NULL, 0);
    }
}

vx_result vx_ext_cloudRead(const char *key, uint8_t *bytes, uint64_t n) {
    @autoreleasepool { return object(@"fetch", @(key), nil, bytes, n); }
}
