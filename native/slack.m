#import "cors.h"
#import "services_fake.h"
#import "slack_signature.h"
#include <curl/curl.h>
#include <stdlib.h>
#include <time.h>

// Accept only a Slack action path bound to this installation. A notification
// webhook, userinfo, escapes, ports, query strings and fragments are invalid.
static NSString *responsePath(NSDictionary *doc) {
    NSString *url = doc[@"response_url"];
    if (![doc[@"type"] isEqual:@"block_actions"] || ![url isKindOfClass:NSString.class] ||
        !VWMatch(url, @"https://hooks[.]slack[.]com/actions/[AT][A-Z0-9]{1,63}/[0-9]{1,32}/[A-Za-z0-9_-]{1,256}"))
        return nil;
    NSString *owner = [url componentsSeparatedByString:@"/"][4];
    NSDictionary *team = doc[@"team"];
    if (![owner isEqual:doc[@"api_app_id"]] &&
        !([team isKindOfClass:NSDictionary.class] && [owner isEqual:team[@"id"]])) return nil;
    return [url substringFromIndex:@"https://hooks.slack.com".length];
}

// Read the active worker's original form, never a caller-provided document,
// normalized input or a query parameter. Keep signing credentials native.
vx_result vx_ext_slackPayload(void) {
    VWRequest *request = VWCurrent();
    NSData *body = request.state[@"rawBody"];
    if (![request.method isEqual:@"POST"] ||
        ![VWHeader(@"content-type").lowercaseString hasPrefix:@"application/x-www-form-urlencoded"] ||
        !VWSlackSigned(getenv("VELA_SLACK_SIGNING_SECRET"), VWHeader(@"x-slack-request-timestamp").UTF8String,
                       VWHeader(@"x-slack-signature").UTF8String, body.bytes, body.length, time(NULL)))
        return vx_error("Invalid Slack signature");
    // The listener has already checked form encoding and rejected duplicate names.
    NSDictionary *form = [NSJSONSerialization JSONObjectWithData:VWUTF8(request.body) options:0 error:NULL];
    if (![form isKindOfClass:NSDictionary.class] || form.count != 1 ||
        ![form[@"payload"] isKindOfClass:NSString.class]) return vx_error("Invalid Slack form");
    NSData *payload = VWUTF8(form[@"payload"]);
    if (!VWValidJSONObject(payload)) return vx_error("Invalid Slack payload");
    NSDictionary *doc = [NSJSONSerialization JSONObjectWithData:payload options:0 error:NULL];
    // Keep the response capability private to this request. A missing or
    // invalid destination must not prevent ordinary queued interactions.
    NSString *path = responsePath(doc);
    if (path) request.state[@"slack.path"] = path;
    NSMutableDictionary *safe = [NSMutableDictionary dictionary];
    for (NSString *key in @[@"type", @"api_app_id", @"team", @"channel", @"user", @"actions"])
        if (doc[key]) safe[key] = doc[key];
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:safe options:0 error:NULL];
    return encoded ? vx_ok(encoded.bytes, encoded.length) : vx_error("Invalid Slack payload");
}

static size_t readReply(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *reply = (__bridge NSMutableData *)target;
    if (!unit || count > (64 - reply.length) / unit) return 0;
    [reply appendBytes:bytes length:unit * count];
    return unit * count;
}

// The signed URL is itself a credential. Never attach a bot token, trace,
// cookie or Authorization header, follow a redirect or expose a provider body.
static BOOL postResponse(NSString *url, NSString *ca, NSData *body) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready ? curl_easy_init() : NULL;
    if (!curl) return NO;
    struct curl_slist *fields = curl_slist_append(NULL, "Content-Type: application/json");
    NSMutableData *reply = [NSMutableData data];
    long status = 0;
    if (!fields) goto done;
#define SET(key, value) do { if (curl_easy_setopt(curl, CURLOPT_##key, value)) goto done; } while (0)
    SET(URL, url.UTF8String);
    SET(PROXY, "");
    SET(FOLLOWLOCATION, 0L);
    SET(NOSIGNAL, 1L);
    SET(SSLVERSION, (long)CURL_SSLVERSION_TLSv1_2);
    SET(SSL_VERIFYPEER, 1L);
    SET(SSL_VERIFYHOST, 2L);
    if (ca.length) {
        SET(CAINFO, ca.fileSystemRepresentation);
        SET(CAPATH, NULL);
    }
    SET(CONNECTTIMEOUT_MS, 1000L);
    SET(TIMEOUT_MS, 2000L);
    SET(HTTPHEADER, fields);
    SET(POSTFIELDSIZE_LARGE, (curl_off_t)body.length);
    SET(POSTFIELDS, body.bytes);
    SET(WRITEFUNCTION, readReply);
    SET(WRITEDATA, (__bridge void *)reply);
#undef SET
    if (curl_easy_perform(curl) == CURLE_OK) curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
done:
    curl_slist_free_all(fields);
    curl_easy_cleanup(curl);
    return status == 200 && [[VWDecode(reply) stringByTrimmingCharactersInSet:
                              NSCharacterSet.newlineCharacterSet] isEqual:@"ok"];
}

vx_result vx_ext_slackRespond(const char *text) {
    NSMutableDictionary *state = VWState();
    NSString *path = state[@"slack.path"];
    if (!path || state[@"slack.sent"]) return vx_error("Slack response unavailable");
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    if (![env[@"VELA_SLACK_RESPONSES"] isEqual:@"1"] || VWIsFake(@"http") || VWIsFake(@"notification"))
        return vx_error("Slack responses disabled");
    NSString *origin = @"https://hooks.slack.com", *ca = nil;
    NSString *port = env[@"VELA_SLACK_RESPONSE_TEST_PORT"];
    if ([env[@"VELA_ENV"] isEqual:@"testing"]) {
        ca = env[@"VELA_SLACK_RESPONSE_TEST_CA"];
        if (!ca.isAbsolutePath || !VWMatch(port, @"[1-9][0-9]{0,4}") || port.integerValue > 65535)
            return vx_error("Slack response fixture unavailable");
        origin = [@"https://127.0.0.1:" stringByAppendingString:port];
    } else if (!VWProduction() || port || env[@"VELA_SLACK_RESPONSE_TEST_CA"]) {
        return vx_error("Slack responses disabled");
    }
    if (vx_len(text) > 262144) return vx_error("Slack response exceeds 256 KiB");
    NSData *body = [NSData dataWithBytes:text length:vx_len(text)];
    if (!VWValidJSONObject(body)) return vx_error("Invalid Slack response");
    state[@"slack.sent"] = @YES;
    if (!postResponse([origin stringByAppendingString:path], ca, body))
        return vx_error("Slack response unconfirmed");
    return vx_ok("", 0);
}
