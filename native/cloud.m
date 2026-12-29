#import "cloud.h"
#import <curl/curl.h>

static size_t appendChunk(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *buffer = (__bridge NSMutableData *)target;
    if (!unit || count > (VWCloudBufferedLimit - buffer.length) / unit) return 0;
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

// These options describe the destination object. Do not send them on reads,
// part transfers, aborts or completion of an existing multipart upload.
NSDictionary *VWCloudEncryption(NSDictionary *env) {
    NSString *mode = env[@"VELA_S3_SSE"], *key = env[@"VELA_S3_KMS_KEY_ID"];
    NSString *bucket = env[@"VELA_S3_BUCKET_KEY_ENABLED"];
    if (!mode && !key && !bucket) return @{};
    if (![@[@"AES256", @"aws:kms", @"aws:kms:dsse"] containsObject:mode ?: @""]) return nil;
    NSMutableDictionary *headers = [@{@"x-amz-server-side-encryption":mode} mutableCopy];
    if (key) {
        if ([mode isEqual:@"AES256"] || !VWMatch(key, @"[A-Za-z0-9:/_.-]{1,2048}")) return nil;
        headers[@"x-amz-server-side-encryption-aws-kms-key-id"] = key;
    }
    if (bucket) {
        if (![mode isEqual:@"aws:kms"] || ![@[@"true", @"false"] containsObject:bucket]) return nil;
        headers[@"x-amz-server-side-encryption-bucket-key-enabled"] = bucket;
    }
    return headers;
}

BOOL VWCloudConfig(NSDictionary *env) {
    NSString *endpoint = env[@"VELA_S3_ENDPOINT"];
    BOOL loopback = [env[@"VELA_ENV"] isEqual:@"testing"] &&
                    VWMatch(endpoint, @"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}");
    NSString *token = env[@"VELA_S3_SESSION_TOKEN"];
    return (loopback || VWMatch(endpoint, @"https://[a-z0-9][a-z0-9.-]*(?::[1-9][0-9]{0,4})?")) &&
        VWCloudEncryption(env) != nil &&
        (!env[@"VELA_S3_CA"] || [env[@"VELA_S3_CA"] hasPrefix:@"/"]) &&
        VWMatch(env[@"VELA_S3_BUCKET"], @"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]") &&
        VWMatch(env[@"VELA_S3_REGION"], @"[a-z0-9-]{1,63}") &&
        VWMatch(env[@"VELA_S3_ACCESS_KEY"], @"[A-Za-z0-9_-]{1,128}") &&
        VWMatch(env[@"VELA_S3_SECRET_KEY"], @"[!-~]{1,512}") &&
        (!token.length || VWMatch(token, @"[!-~]{1,8192}"));
}

NSArray *VWCloudHeaders(NSDictionary *env, NSString *method, NSString *path, NSString *query, NSData *body,
                        NSDictionary *extra);

static size_t readHeaders(char *bytes, size_t unit, size_t count, void *target) {
    if (!unit || count > 16384 / unit) return 0;
    size_t size = unit * count;
    const char *separator = memchr(bytes, ':', size);
    if (!separator) return size;
    size_t n = separator - bytes;
    NSString *name = [[NSString alloc] initWithBytes:bytes length:n encoding:NSASCIIStringEncoding].lowercaseString;
    if ([name isEqual:@"etag"] || [name isEqual:@"content-length"] || [name isEqual:@"content-range"] ||
        [name isEqual:@"content-type"] || [name isEqual:@"last-modified"]) {
        NSMutableDictionary *headers = (__bridge NSMutableDictionary *)target;
        NSString *line = [[NSString alloc] initWithBytes:bytes+n+1 length:size-n-1 encoding:NSASCIIStringEncoding];
        if (!line || headers[name]) return 0;
        headers[name] = [line stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    }
    return size;
}

// Only the configured origin is eligible for credentials.
// No redirect or proxy may route the request to another service.
static long transfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response, VWCloudFile *file, NSDictionary *extra) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    // An empty key addresses the bucket itself, as ListObjectsV2 requires.
    NSString *path = key.length ? [NSString stringWithFormat:@"/%@/%@", env[@"VELA_S3_BUCKET"], key]
                                : [@"/" stringByAppendingString:env[@"VELA_S3_BUCKET"]];
    NSString *url = [env[@"VELA_S3_ENDPOINT"] stringByAppendingString:path];
    if (query) url = [url stringByAppendingFormat:@"?%@", query];
    NSMutableDictionary *signedExtra = [(extra ?: @{}) mutableCopy];
    if (([method isEqual:@"PUT"] && !query.length) ||
        ([method isEqual:@"POST"] && [query isEqual:@"uploads="]))
        [signedExtra addEntriesFromDictionary:VWCloudEncryption(env)];
    if (file && file->ranged)
        signedExtra[@"range"] = [NSString stringWithFormat:@"bytes=%llu-%llu",
                                 (unsigned long long)file->start, (unsigned long long)file->end];
    NSMutableDictionary *captured = response ?: (file ? [NSMutableDictionary dictionary] : nil);
    // A PUT without a payload, such as CopyObject, still sends Content-Length: 0.
    NSData *wire = body ?: ([method isEqual:@"PUT"] ? [NSData data] : nil);
    NSArray *headers = VWCloudHeaders(env, method, path, query, body, signedExtra);
    if (!body && wire) headers = [headers arrayByAddingObject:@"Content-Type:"];
    CURL *curl = ready && headers ? curl_easy_init() : NULL;
    if (!curl) return 0;
    struct curl_slist *list = NULL;
    long status = 0;
    const char *ca = [env[@"VELA_S3_CA"] fileSystemRepresentation];
    curl_off_t limit = file ? file->limit : VWCloudBufferedLimit;
    // Error documents can exceed a small requested range. Keep their 64 KiB
    // discard budget separate from the strict success limit in VWCloudFramed.
    if (file && file->sink != VWCloudToFile && limit < VWCloudErrorBytes) limit = VWCloudErrorBytes;
    if (file) {
        file->curl = curl;
        file->headers = (__bridge void *)captured;
    }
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
        (!ca || !curl_easy_setopt(curl, CURLOPT_CAINFO, ca)) &&
        !curl_easy_setopt(curl, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) &&
        !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 1500L) &&
        !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, query || file || extra ? 30000L : 4000L) &&
        !curl_easy_setopt(curl, CURLOPT_HTTPHEADER, list) &&
        (!captured || (!curl_easy_setopt(curl, CURLOPT_HEADERFUNCTION, readHeaders) &&
                       !curl_easy_setopt(curl, CURLOPT_HEADERDATA, (__bridge void *)captured))) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, file ? VWCloudWriteFile : appendChunk) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEDATA, file ? (void *)file : (__bridge void *)result) &&
        // HEAD describes the full object size but never reads its bytes.
        ([method isEqual:@"HEAD"] || !curl_easy_setopt(curl, CURLOPT_MAXFILESIZE_LARGE, limit)) &&
        (!wire || (!curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)wire.length) &&
                   !curl_easy_setopt(curl, CURLOPT_POSTFIELDS, wire.bytes ?: ""))) &&
        (![method isEqual:@"HEAD"] || !curl_easy_setopt(curl, CURLOPT_NOBODY, 1L)) &&
        !curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method.UTF8String) &&
        curl_easy_perform(curl) == CURLE_OK) {
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
        if (file && (status == 200 || status == 206) && (!VWCloudFramed(file) || file->written != file->limit))
            status = 0;
        // An origin ignoring Range on an empty object cannot fulfill even
        // the first byte. Treat this as the same miss as a provider's 416.
        if (file && file->ranged && status == 200 && !file->written) status = 416;
    }
done:
    if (file) file->curl = file->headers = NULL;
    curl_easy_cleanup(curl);
    curl_slist_free_all(list);
    return status;
}

// Accept the whole object or exactly the requested first byte. The declared
// length must fit the sink, and the caller compares it with the bytes read.
// Framing narrows file->limit to the declared length.
BOOL VWCloudFramed(VWCloudFile *file) {
    long status = 0;
    curl_off_t length = -1;
    if (curl_easy_getinfo(file->curl, CURLINFO_RESPONSE_CODE, &status) != CURLE_OK ||
        curl_easy_getinfo(file->curl, CURLINFO_CONTENT_LENGTH_DOWNLOAD_T, &length) != CURLE_OK ||
        length < 0 || (uint64_t)length > file->limit) return NO;
    BOOL framed = status == 200 && (!file->ranged || file->start == 0);
    NSString *range = file->headers ? ((__bridge NSDictionary *)file->headers)[@"content-range"] : nil;
    if (file->ranged && status == 206 && VWMatch(range, @"bytes [0-9]{1,19}-[0-9]{1,19}/(?:[0-9]{1,19}|[*])")) {
        NSArray *parts = [[range substringFromIndex:6] componentsSeparatedByCharactersInSet:
                          [NSCharacterSet characterSetWithCharactersInString:@"-/"]];
        unsigned long long first = strtoull([parts[0] UTF8String], NULL, 10);
        unsigned long long last = strtoull([parts[1] UTF8String], NULL, 10);
        // A short read means EOF to the caller. Do not silently drop bytes
        // when an origin sends only part of a satisfiable range.
        BOOL known = ![parts[2] isEqual:@"*"];
        unsigned long long total = known ? strtoull([parts[2] UTF8String], NULL, 10) : 0;
        framed = first == file->start && last >= first && last <= file->end &&
                 (!known || last < total) && (last == file->end || (known && last + 1 == total)) &&
                 last - first + 1 == (uint64_t)length;
    }
    if (framed) file->limit = length;
    return framed;
}

long VWCloudTransfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response) {
    return transfer(env, method, key, body, result, query, response, NULL, nil);
}

// The copy source is a path-style bucket and key. Keys contain only
// unreserved characters and slashes, so the header needs no escaping.
long VWCloudCopy(NSDictionary *env, NSString *from, NSString *to, NSMutableData *result) {
    NSString *source = [NSString stringWithFormat:@"/%@/%@", env[@"VELA_S3_BUCKET"], from];
    return transfer(env, @"PUT", to, nil, result, nil, nil, NULL, @{@"x-amz-copy-source":source});
}

long VWCloudDownload(NSDictionary *env, NSString *key, VWCloudFile *file) {
    return transfer(env, @"GET", key, nil, nil, nil, nil, file, nil);
}

static vx_result object(NSString *op, NSString *key, NSData *body, uint8_t *output, size_t capacity) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    if (!VWCloudKey(key)) return vx_error("Invalid object key");
    if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
    if (body.length > VWCloudBufferedLimit) return vx_error("Object exceeds 2 MiB");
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
            if (vx_len(value) > VWCloudBufferedLimit) return vx_error("Object exceeds 2 MiB");
            body = [NSData dataWithBytes:value length:vx_len(value)];
        }
        if ([op isEqual:@"save"]) body = VWCurrent().uploads[@(value)][@"data"];
        if ([op isEqual:@"fetch"]) return vx_error("Use cloud.fetch with an output buffer");
        return object(op, @(key), body, NULL, 0);
    }
}

vx_result vx_ext_cloudWrite(const char *key, const uint8_t *bytes, uint64_t n) {
    @autoreleasepool {
        if (n > VWCloudBufferedLimit) return vx_error("Object exceeds 2 MiB");
        return object(@"put", @(key), [NSData dataWithBytes:bytes length:n], NULL, 0);
    }
}

vx_result vx_ext_cloudRead(const char *key, uint8_t *bytes, uint64_t n) {
    @autoreleasepool { return object(@"fetch", @(key), nil, bytes, n); }
}

vx_result vx_ext_cloudHead(const char *path) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(path) != strlen(path) || !VWCloudKey(@(path))) return vx_error("Invalid object key");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        NSMutableDictionary *headers = [NSMutableDictionary dictionary];
        long status = VWCloudTransfer(env, @"HEAD", @(path), nil, [NSMutableData data], nil, headers);
        if (status == 404) return vx_error("Object not found");
        NSString *length = headers[@"content-length"];
        if (status != 200 || !VWMatch(length, @"[0-9]{1,19}") ||
            strtoull(length.UTF8String, NULL, 10) > INT64_MAX) return vx_error("Invalid object metadata");
        NSMutableDictionary *meta = [@{@"size":@(length.longLongValue)} mutableCopy];
        if (headers[@"etag"]) meta[@"etag"] = headers[@"etag"];
        if (headers[@"content-type"]) {
            NSString *media = [headers[@"content-type"] componentsSeparatedByString:@";"].firstObject;
            meta[@"content_type"] = [media stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        }
        if (headers[@"last-modified"]) {
            time_t stamp = curl_getdate([headers[@"last-modified"] UTF8String], NULL);
            if (stamp == -1) return vx_error("Invalid object timestamp");
            meta[@"last_modified"] = @(stamp);
        }
        NSData *bytes = [NSJSONSerialization dataWithJSONObject:meta options:0 error:NULL];
        return bytes ? vx_ok(bytes.bytes, bytes.length) : vx_error("Could not encode object metadata");
    }
}

// Every chunk belongs to the version observed by HEAD. Sign both range and
// condition and check the returned ETag, even for compatible object stores
// that ignore request preconditions.
vx_result vx_ext_cloudVersionRange(const char *path, const char *tag, uint64_t offset,
                                    uint64_t total, uint8_t *bytes, uint64_t size) {
    @autoreleasepool {
        if (vx_len(path) != strlen(path) || !VWCloudKey(@(path)) ||
            vx_len(tag) != strlen(tag) || !VWMatch(@(tag), @"\"[A-Za-z0-9._~+/:=-]{1,256}\"") ||
            !size || size > 8 * 1024 * 1024 || total > INT64_MAX || offset >= total || size > total - offset)
            return vx_error("Invalid object, version or range");
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        VWCloudFile file = {.fd = -1, .limit = size, .sink = VWCloudToMemory, .ranged = YES,
                            .start = offset, .end = offset + size - 1, .output = bytes};
        NSMutableDictionary *headers = [NSMutableDictionary dictionary];
        long status = transfer(env, @"GET", @(path), nil, nil, nil, headers, &file, @{@"if-match":@(tag)});
        NSString *range = [NSString stringWithFormat:@"bytes %llu-%llu/%llu", (unsigned long long)offset,
                           (unsigned long long)file.end, (unsigned long long)total];
        BOOL framed = (status == 206 && [headers[@"content-range"] isEqual:range]) ||
                      (status == 200 && !offset && size == total && !headers[@"content-range"]);
        if (!framed || ![headers[@"etag"] isEqual:@(tag)] || file.written != size)
            return vx_error("Object changed or range transfer failed");
        return vx_ok("", 0);
    }
}
