#import "transport.h"

static BOOL allowedURL(NSString *value) {
    if (!VWMatch(value, @"[A-Za-z0-9._~?&/#%+:=,-]{1,2048}")) return NO;
    if ([value hasPrefix:@"/"]) return ![value hasPrefix:@"//"];
    NSURLComponents *url = [NSURLComponents componentsWithString:value];
    return [url.scheme isEqual:@"https"] && url.host.length && !url.user && !url.password;
}

vx_result vx_ext_headSet(const char *kind, const char *name, const char *value) {
    if (!VWState() || strlen(value) > 16384 || !VWMatch(@(name), @"[a-z][a-z0-9_.:-]{0,80}"))
        return vx_error("Invalid metadata key or size");
    NSString *key = @(name), *text = @(value), *tag = nil;
    if (!strcmp(kind, "meta")) {
        // Vela escapes content before crossing the boundary. Direct calls
        // cannot break the quoted value or override document-level headings.
        if ([text containsString:@"'"] || [text containsString:@"<"] ||
            [@[@"viewport", @"description", @"charset"] containsObject:key])
            return vx_error("Invalid metadata");
        NSString *attribute = [key hasPrefix:@"og:"] ? @"property" : @"name";
        tag = [NSString stringWithFormat:@"<meta %@='%@' content='%@'>", attribute, key, text];
    } else if (!strcmp(kind, "link")) {
        if (![@[@"canonical", @"icon", @"alternate", @"preconnect", @"dns-prefetch"] containsObject:key] ||
            !allowedURL(text)) return vx_error("Invalid link");
        tag = [NSString stringWithFormat:@"<link rel='%@' href='%@'>", key,
               [text stringByReplacingOccurrencesOfString:@"&" withString:@"&amp;"]];
    } else if (!strcmp(kind, "json")) {
        id doc = [NSJSONSerialization JSONObjectWithData:VWUTF8(text) options:0 error:NULL];
        if (![doc isKindOfClass:NSDictionary.class] && ![doc isKindOfClass:NSArray.class])
            return vx_error("Expected a JSON-LD object or array");
        text = [text stringByReplacingOccurrencesOfString:@"<" withString:@"\\u003c"];
        tag = [NSString stringWithFormat:@"<script type='application/ld+json'>%@</script>", text];
    } else return vx_error("Unknown metadata kind");
    NSMutableDictionary *head = VWState()[@"head"];
    if (!head) VWState()[@"head"] = head = [NSMutableDictionary dictionary];
    NSString *index = [NSString stringWithFormat:@"%s:%@", kind, key];
    if (!head[index] && head.count >= 32) return vx_error("Too many metadata entries");
    head[index] = tag;
    return vx_ok("", 0);
}

const char *vx_ext_headTags(void) {
    NSDictionary *head = VWState()[@"head"];
    NSMutableString *result = [NSMutableString string];
    for (NSString *key in [head.allKeys sortedArrayUsingSelector:@selector(compare:)])
        [result appendString:head[key]];
    return VWText(result);
}
