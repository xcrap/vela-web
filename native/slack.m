#import "cors.h"
#import "slack_signature.h"
#include <stdlib.h>
#include <time.h>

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
    return vx_ok(payload.bytes, payload.length);
}
