#import "cloud.h"

// CopyObject copies inside the configured bucket without downloading the
// object. S3 can report a failed copy as an Error document after HTTP 200.
// A move is a verified copy followed by a delete. It is not atomic.
vx_result vx_ext_cloudCopy(const char *action, const char *from, const char *to) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        BOOL moving = !strcmp(action, "move");
        if (!moving && strcmp(action, "copy")) return vx_error("Invalid storage operation");
        if (vx_len(from) != strlen(from) || vx_len(to) != strlen(to) || !VWCloudKey(@(from)) ||
            !VWCloudKey(@(to))) return vx_error("Invalid object key");
        if (!strcmp(from, to)) return vx_error("Source and destination must differ");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        NSMutableData *reply = [NSMutableData data];
        long status = VWCloudCopy(env, @(from), @(to), reply);
        if (status == 404) return vx_error("Object not found");
        NSString *tag = status == 200 ? VWCloudFields(reply, @"CopyObjectResult")[@"ETag"] : nil;
        if (!VWMatch(tag, @"\"?[!#-~]{1,128}\"?")) return vx_error("Object copy failed");
        if (moving) {
            status = VWCloudTransfer(env, @"DELETE", @(from), nil, [NSMutableData data], nil, nil);
            if (status != 204 && status != 200) return vx_error("Copied without deleting the source");
        }
        return vx_ok(to, strlen(to));
    }
}
