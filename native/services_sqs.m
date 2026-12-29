// The Vela producer sends only AmazonSQS.SendMessage to one configured queue.
// Each attempt has one connection, no redirects and no implicit credentials.
#import "transport.h"
#import "cors.h"
#import <curl/curl.h>

NSArray *VWSQSHeaders(NSDictionary *env, NSString *origin, NSData *body);

static size_t appendReply(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *reply = (__bridge NSMutableData *)target;
    if (!unit || count > (65536 - reply.length) / unit) return 0;
    [reply appendBytes:bytes length:unit * count];
    return unit * count;
}

static BOOL sendMessage(NSString *origin, NSString *ca, NSArray *headers, NSData *body, NSMutableData *reply) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready && headers ? curl_easy_init() : NULL;
    if (!curl) return NO;
    struct curl_slist *list = NULL;
    long status = 0;
    for (NSString *header in headers) {
        struct curl_slist *next = curl_slist_append(list, header.UTF8String);
        if (!next) goto done;
        list = next;
    }
#define SET(key, value) do { if (curl_easy_setopt(curl, CURLOPT_##key, value)) goto done; } while (0)
    SET(URL, origin.UTF8String);
    SET(PROXY, "");
    SET(FOLLOWLOCATION, 0L);
    SET(SSLVERSION, CURL_SSLVERSION_TLSv1_2);
    SET(SSL_VERIFYPEER, 1L);
    SET(SSL_VERIFYHOST, 2L);
    if (ca.length) {
        SET(CAINFO, ca.fileSystemRepresentation);
        SET(CAPATH, NULL);
    }
    SET(NOSIGNAL, 1L);
    SET(CONNECTTIMEOUT_MS, 2000L);
    SET(TIMEOUT_MS, 5000L);
    SET(POSTFIELDSIZE_LARGE, (curl_off_t)body.length);
    SET(POSTFIELDS, body.bytes);
    SET(HTTPHEADER, list);
    SET(WRITEFUNCTION, appendReply);
    SET(WRITEDATA, (__bridge void *)reply);
#undef SET
    if (curl_easy_perform(curl) == CURLE_OK) curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
done:
    curl_slist_free_all(list);
    curl_easy_cleanup(curl);
    return status == 200;
}

static NSString *endpoint(NSDictionary *env) {
    NSString *region = env[@"VELA_SQS_REGION"], *url = env[@"VELA_SQS_QUEUE_URL"];
    if (!VWMatch(region, @"[a-z][a-z0-9-]{1,61}[a-z0-9]") ||
        !VWMatch(url, @"https://[a-z0-9.:-]+/[0-9]{12}/[A-Za-z0-9_-]{1,80}(?:[.]fifo)?") ||
        url.lastPathComponent.length > 80 || !VWMatch(env[@"VELA_SQS_ACCESS_KEY"], @"[A-Za-z0-9_-]{1,128}") ||
        !VWMatch(env[@"VELA_SQS_SECRET_KEY"], @"[!-~]{1,512}")) return nil;
    NSString *token = env[@"VELA_SQS_SESSION_TOKEN"];
    if (token.length && !VWMatch(token, @"[!-~]{1,8192}")) return nil;
    NSString *domain = [region hasPrefix:@"cn-"] ? @"amazonaws.com.cn" : @"amazonaws.com";
    NSString *origin = [NSString stringWithFormat:@"https://sqs.%@.%@", region, domain];
    if ([url hasPrefix:[origin stringByAppendingString:@"/"]]) return origin;
    if (![env[@"VELA_ENV"] isEqual:@"testing"]) return nil;
    NSString *local = [@"https://" stringByAppendingString:[url componentsSeparatedByString:@"/"][2]];
    return VWMatch(local, @"https://127[.]0[.]0[.]1:[1-9][0-9]{0,4}") ? local : nil;
}

// Long delays are held in the local database. Validate the same target
// here as at send time. Never redirect a Redis or FIFO job to SQLite.
vx_result vx_ext_sqsDelayTarget(const char *name, const char *payload) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    if (![env[@"VELA_QUEUE_DRIVER"] isEqual:@"sqs"]) return vx_ok("", 0);
    NSString *url = env[@"VELA_SQS_QUEUE_URL"];
    if (![env[@"VELA_SQS_LONG_DELAYS"] isEqual:@"1"] || !endpoint(env) || [url hasSuffix:@".fifo"])
        return vx_error("Long delays require an enabled standard SQS queue");
    if (vx_len(name) > 80 || vx_len(payload) > 16384 ||
        vx_len(name) != strlen(name) || vx_len(payload) != strlen(payload) ||
        !VWMatch([NSString stringWithUTF8String:name], @"[A-Za-z0-9._-]{1,80}") ||
        ![NSString stringWithUTF8String:payload]) return vx_error("invalid SQS job");
    return vx_ok(url.UTF8String, strlen(url.UTF8String));
}

vx_result VWSQSPush(const char *name, const char *payload, const char *delay, const char *unique) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *origin = endpoint(env), *url = env[@"VELA_SQS_QUEUE_URL"];
    if (!origin) return vx_error("invalid SQS endpoint or credentials");
    if (vx_len(name) > 80 || vx_len(payload) > 16384 || vx_len(delay) > 3 || vx_len(unique) > 128 ||
        vx_len(name) != strlen(name) || vx_len(payload) != strlen(payload) ||
        vx_len(delay) != strlen(delay) || vx_len(unique) != strlen(unique) ||
        !VWMatch(@(name), @"[A-Za-z0-9._-]{1,80}") || !VWMatch(@(delay), @"[0-9]{1,3}"))
        return vx_error("invalid SQS job or delay");
    NSString *text = [NSString stringWithUTF8String:payload];
    if (!text) return vx_error("invalid SQS payload");
    NSDictionary *job = @{@"v":@1, @"name":@(name), @"payload":text, @"timeout":@30};
    NSString *message = VWDecode([NSJSONSerialization dataWithJSONObject:job options:0 error:NULL]);
    if (!message) return vx_error("invalid SQS payload");
    NSMutableDictionary *fields = [@{@"QueueUrl":url, @"MessageBody":message} mutableCopy];
    unsigned seconds = (unsigned)strtoul(delay, NULL, 10);
    if ([url hasSuffix:@".fifo"]) {
        NSString *group = env[@"VELA_SQS_GROUP_ID"];
        if (seconds || !VWMatch(group, @"[A-Za-z0-9._:-]{1,128}") ||
            (*unique && !VWMatch(@(unique), @"[A-Za-z0-9._:-]{1,128}")))
            return vx_error("invalid SQS FIFO group, deduplication key or delay");
        fields[@"MessageGroupId"] = group;
        fields[@"MessageDeduplicationId"] = *unique ? @(unique) : VWUUID();
    } else if (*unique || seconds > 900) {
        return vx_error("standard SQS requires delay <= 900 seconds and no unique key");
    } else if (seconds) {
        fields[@"DelaySeconds"] = @(seconds);
    }
    NSData *body = [NSJSONSerialization dataWithJSONObject:fields options:0 error:NULL];
    NSMutableData *reply = [NSMutableData data];
    NSString *ca = [origin hasPrefix:@"https://127.0.0.1:"] ? env[@"VELA_SQS_CA"] : nil;
    if (!body || !sendMessage(origin, ca, VWSQSHeaders(env, origin, body), body, reply) ||
        !VWValidJSONObject(reply)) return vx_error("SQS send unconfirmed");
    NSDictionary *response = [NSJSONSerialization JSONObjectWithData:reply options:0 error:NULL];
    NSString *identifier = response[@"MessageId"];
    if (![identifier isKindOfClass:NSString.class] || !VWMatch(identifier, @"[A-Za-z0-9-]{1,128}"))
        return vx_error("SQS message ID unavailable");
    return vx_ok(identifier.UTF8String, identifier.length);
}
