#import "transport.h"

static BOOL allowedURL(NSString *value) {
    if (!VWMatch(value, @"[A-Za-z0-9._~?&/#%+:=,-]{1,2048}")) return NO;
    if ([value hasPrefix:@"/"]) return ![value hasPrefix:@"//"];
    NSURLComponents *url = [NSURLComponents componentsWithString:value];
    return [url.scheme isEqual:@"https"] && url.host.length && !url.user && !url.password;
}

static NSString *href(NSString *url) {
    return [url stringByReplacingOccurrencesOfString:@"&" withString:@"&amp;"];
}

static NSMutableDictionary *table(NSString *name) {
    if (!VWState()[name]) VWState()[name] = [NSMutableDictionary dictionary];
    return VWState()[name];
}

// Page values stay raw here. head.render escapes the composed text once.
static vx_result pageValue(NSString *key, NSString *text) {
    NSUInteger limit = [key isEqual:@"template"] ? 200 : 1024;
    if (![@[@"template", @"title", @"description"] containsObject:key] || text.length > limit)
        return vx_error("Invalid page metadata");
    if (text.length && [key isEqual:@"template"] && [text componentsSeparatedByString:@"%s"].count != 2)
        return vx_error("A title template needs one %s");
    table(@"headPage")[key] = text.length ? text : nil;
    return vx_ok("", 0);
}

vx_result vx_ext_headSet(const char *kind, const char *name, const char *value) {
    NSString *key = @(name), *text = @(value), *tag = nil, *index = nil;
    if (!VWState() || !text || strlen(value) > 16384 || !VWMatch(key, @"[a-z][a-z0-9_.:-]{0,80}"))
        return vx_error("Invalid metadata key or size");
    if (!strcmp(kind, "page")) return pageValue(key, text);
    NSString *base = [NSString stringWithFormat:@"%s:%@", kind, key];
    NSMutableDictionary *head = table(@"head");
    if (!text.length) {
        // An empty value removes an earlier default, including every link of a repeated kind.
        for (NSString *entry in head.allKeys)
            if ([entry isEqual:base] || [entry hasPrefix:[base stringByAppendingString:@"|"]])
                [head removeObjectForKey:entry];
        return vx_ok("", 0);
    }
    if (!strcmp(kind, "meta")) {
        // Vela escapes content before crossing the boundary. Direct calls
        // cannot break the quoted value or override document-level headings.
        if ([text containsString:@"'"] || [text containsString:@"<"] ||
            [@[@"viewport", @"description", @"charset"] containsObject:key])
            return vx_error("Invalid metadata");
        NSString *attribute = [key hasPrefix:@"og:"] ? @"property" : @"name";
        tag = [NSString stringWithFormat:@"<meta %@='%@' content='%@'>", attribute, key, text];
    } else if (!strcmp(kind, "link")) {
        NSArray *single = @[@"canonical", @"icon", @"apple-touch-icon", @"manifest", @"alternate"];
        NSArray *repeated = @[@"preconnect", @"dns-prefetch", @"prefetch", @"modulepreload"];
        BOOL many = [repeated containsObject:key];
        if ((![single containsObject:key] && !many) || !allowedURL(text)) return vx_error("Invalid link");
        if (many) index = [NSString stringWithFormat:@"%@|%@", base, text];
        tag = [NSString stringWithFormat:@"<link rel='%@' href='%@'>", key, href(text)];
    } else if (!strcmp(kind, "preload")) {
        if (![@[@"script", @"style", @"font", @"image", @"fetch"] containsObject:key] || !allowedURL(text))
            return vx_error("Invalid preload");
        // Fonts and fetches are always loaded in CORS mode, so the hint must match.
        BOOL cors = [key isEqual:@"font"] || [key isEqual:@"fetch"];
        index = [NSString stringWithFormat:@"%@|%@", base, text];
        tag = [NSString stringWithFormat:@"<link rel='preload' href='%@' as='%@'%@>", href(text), key,
               cors ? @" crossorigin" : @""];
    } else if (!strcmp(kind, "alternate")) {
        if (!VWMatch(key, @"x-default|[a-z]{2,3}(-[a-z0-9]{2,8}){0,3}") || !allowedURL(text))
            return vx_error("Invalid alternate link");
        tag = [NSString stringWithFormat:@"<link rel='alternate' hreflang='%@' href='%@'>", key, href(text)];
    } else if (!strcmp(kind, "json")) {
        id doc = [NSJSONSerialization JSONObjectWithData:VWUTF8(text) options:0 error:NULL];
        if (![doc isKindOfClass:NSDictionary.class] && ![doc isKindOfClass:NSArray.class])
            return vx_error("Expected a JSON-LD object or array");
        text = [text stringByReplacingOccurrencesOfString:@"<" withString:@"\\u003c"];
        tag = [NSString stringWithFormat:@"<script type='application/ld+json'>%@</script>", text];
    } else return vx_error("Unknown metadata kind");
    index = index ?: base;
    if (!head[index] && head.count >= 32) return vx_error("Too many metadata entries");
    head[index] = tag;
    return vx_ok("", 0);
}

// An empty title or description falls back to the stored default. The
// template wraps every non-empty title.
const char *vx_ext_headText(const char *field, const char *value) {
    NSDictionary *page = VWState()[@"headPage"];
    NSString *text = @(value) ?: @"";
    if (!text.length) text = page[@(field)] ?: @"";
    NSString *template = page[@"template"];
    if (!strcmp(field, "title") && text.length && template)
        text = [template stringByReplacingOccurrencesOfString:@"%s" withString:text];
    return VWText(text);
}

const char *vx_ext_headTags(void) {
    NSDictionary *head = VWState()[@"head"];
    NSMutableString *result = [NSMutableString string];
    for (NSString *key in [head.allKeys sortedArrayUsingSelector:@selector(compare:)])
        [result appendString:head[key]];
    return VWText(result);
}
