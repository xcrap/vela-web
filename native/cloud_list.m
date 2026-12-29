#import "cloud.h"
#include <time.h>

// One ListObjectsV2 page. Contents and CommonPrefixes hold one level of
// scalar children. Owner and restore details are a further level we skip.
@interface VWListing : NSObject <NSXMLParserDelegate>
@property(strong) NSMutableDictionary<NSString *, NSString *> *fields;
@property(strong) NSMutableArray<NSDictionary *> *files, *directories;
@property(strong) NSMutableDictionary<NSString *, NSString *> *entry;
@property(strong) NSMutableString *text;
@property NSUInteger depth;
@property BOOL failed;
@end

@implementation VWListing
- (void)fail:(NSXMLParser *)parser {
    self.failed = YES;
    [parser abortParsing];
}

- (void)parser:(NSXMLParser *)parser didStartElement:(NSString *)name
  namespaceURI:(NSString *)uri qualifiedName:(NSString *)qualifiedName attributes:(NSDictionary *)attributes {
    (void)uri; (void)qualifiedName; (void)attributes;
    NSUInteger depth = ++self.depth;
    BOOL group = [name isEqual:@"Contents"] || [name isEqual:@"CommonPrefixes"];
    // Checksum algorithms may repeat. The fields Vela reads may not.
    BOOL used = [@[@"Key", @"Size", @"ETag", @"LastModified", @"Prefix"] containsObject:name];
    if ((depth == 1 && ![name isEqual:@"ListBucketResult"]) || depth > 4 ||
        (depth == 2 && (self.fields[name] || [name isEqual:@"Error"])) ||
        (depth == 3 && (!self.entry || (used && self.entry[name])))) {
        [self fail:parser];
        return;
    }
    if (depth == 2) self.entry = group ? [NSMutableDictionary dictionary] : nil;
    if (depth == 2 || depth == 3) self.text = group ? nil : [NSMutableString string];
}

- (void)parser:(NSXMLParser *)parser foundCharacters:(NSString *)string {
    if (self.depth <= 3 && self.text) {
        [self.text appendString:string];
    } else if (self.depth == 1 &&
               [string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].length) {
        [self fail:parser];
    }
}

- (void)parser:(NSXMLParser *)parser didEndElement:(NSString *)name
  namespaceURI:(NSString *)uri qualifiedName:(NSString *)qualifiedName {
    (void)parser; (void)uri; (void)qualifiedName;
    if (self.depth == 3) self.entry[name] = [self.text copy] ?: @"";
    if (self.depth == 2 && self.entry) {
        [([name isEqual:@"Contents"] ? self.files : self.directories) addObject:self.entry];
        self.entry = nil;
    } else if (self.depth == 2) {
        self.fields[name] = [self.text copy];
    }
    if (self.depth <= 3) self.text = nil;
    self.depth--;
}
@end

static BOOL before(NSString *a, NSString *b) {
    NSData *x = VWUTF8(a), *y = VWUTF8(b);
    int order = memcmp(x.bytes, y.bytes, MIN(x.length, y.length));
    return order < 0 || (!order && x.length < y.length);
}

static BOOL validPrefix(NSString *prefix) {
    NSString *base = [prefix hasSuffix:@"/"] ? [prefix substringToIndex:prefix.length - 1] : prefix;
    return !prefix.length || VWCloudKey(base);
}

static NSNumber *timestamp(NSString *value) {
    if (!VWMatch(value, @"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?Z")) return nil;
    struct tm utc = {0};
    if (sscanf(value.UTF8String, "%4d-%2d-%2dT%2d:%2d:%2d", &utc.tm_year, &utc.tm_mon, &utc.tm_mday,
               &utc.tm_hour, &utc.tm_min, &utc.tm_sec) != 6) return nil;
    utc.tm_year -= 1900;
    utc.tm_mon -= 1;
    time_t stamp = timegm(&utc);
    return stamp == -1 ? nil : @(stamp);
}

// Each name must sit under the requested prefix, in strictly ascending
// UTF-8 order, and below the delimiter level when one was requested.
static NSArray *names(NSArray<NSDictionary *> *entries, NSString *field, NSString *prefix, NSString *delimiter,
                      BOOL directories) {
    NSMutableArray *out = [NSMutableArray array];
    NSString *last = nil;
    for (NSDictionary *entry in entries) {
        NSString *name = entry[field];
        if (!name.length || (prefix.length && ![name hasPrefix:prefix]) || (last && !before(last, name))) return nil;
        NSString *rest = [name substringFromIndex:prefix.length];
        NSRange slash = [rest rangeOfString:@"/"];
        if (directories ? (!delimiter.length || slash.location != rest.length - 1)
                        : (delimiter.length && slash.location != NSNotFound)) return nil;
        last = name;
        if (directories) {
            [out addObject:name];
            continue;
        }
        NSString *size = entry[@"Size"];
        if (!VWMatch(size, @"[0-9]{1,19}") || strtoull(size.UTF8String, NULL, 10) > INT64_MAX) return nil;
        NSMutableDictionary *file = [@{@"key":name, @"size":@(strtoll(size.UTF8String, NULL, 10))} mutableCopy];
        if (entry[@"LastModified"]) {
            NSNumber *stamp = timestamp(entry[@"LastModified"]);
            if (!stamp) return nil;
            file[@"last_modified"] = stamp;
        }
        if (entry[@"ETag"]) file[@"etag"] = entry[@"ETag"];
        [out addObject:file];
    }
    return out;
}

vx_result vx_ext_cloudList(const char *rawPrefix, const char *rawDelimiter, const char *rawToken, uint64_t limit) {
    @autoreleasepool {
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        if (vx_len(rawPrefix) != strlen(rawPrefix) || vx_len(rawDelimiter) != strlen(rawDelimiter) ||
            vx_len(rawToken) != strlen(rawToken)) return vx_error("Invalid listing request");
        NSString *prefix = @(rawPrefix), *delimiter = @(rawDelimiter), *token = @(rawToken);
        if (!validPrefix(prefix)) return vx_error("Invalid object prefix");
        if (delimiter.length && ![delimiter isEqual:@"/"]) return vx_error("Invalid listing delimiter");
        if (token.length && !VWMatch(token, @"[!-~]{1,4096}")) return vx_error("Invalid continuation token");
        if (!limit || limit > 1000) return vx_error("Expected 1 to 1000 keys per page");
        if (!VWCloudConfig(env)) return vx_error("Invalid VELA_S3 configuration");
        // Signed queries list encoded pairs in name order.
        NSMutableString *query = [NSMutableString string];
        if (token.length) [query appendFormat:@"continuation-token=%@&", VWCloudEscape(token)];
        if (delimiter.length) [query appendFormat:@"delimiter=%@&", VWCloudEscape(delimiter)];
        [query appendFormat:@"list-type=2&max-keys=%llu&prefix=%@", (unsigned long long)limit, VWCloudEscape(prefix)];
        NSMutableData *reply = [NSMutableData data];
        long status = VWCloudTransfer(env, @"GET", @"", nil, reply, query, nil);
        if (status != 200) return vx_error("Object listing failed");
        NSData *xml = VWCloudXML(reply, 2 * 1024 * 1024);
        NSXMLParser *parser = xml ? [[NSXMLParser alloc] initWithData:xml] : nil;
        parser.shouldResolveExternalEntities = NO;
#ifdef __APPLE__
        parser.externalEntityResolvingPolicy = NSXMLParserResolveExternalEntitiesNever;
#endif
        VWListing *page = [VWListing new];
        page.fields = [NSMutableDictionary dictionary];
        page.files = [NSMutableArray array];
        page.directories = [NSMutableArray array];
        parser.delegate = page;
        if (!parser || ![parser parse] || parser.parserError || page.failed || page.depth)
            return vx_error("Invalid object listing");
        NSDictionary *fields = page.fields;
        NSString *truncated = fields[@"IsTruncated"], *next = fields[@"NextContinuationToken"];
        BOOL more = [truncated isEqual:@"true"];
        // Each rolled-up common prefix counts as one result.
        NSUInteger count = page.files.count + page.directories.count;
        NSString *reported = fields[@"KeyCount"];
        if (count > limit || (reported && ![reported isEqual:@(count).stringValue]) ||
            ![fields[@"Name"] isEqual:env[@"VELA_S3_BUCKET"]] || ![(fields[@"Prefix"] ?: @"") isEqual:prefix] ||
            (fields[@"Delimiter"] && ![fields[@"Delimiter"] isEqual:delimiter]) ||
            (fields[@"ContinuationToken"] && ![fields[@"ContinuationToken"] isEqual:token]) ||
            (!more && ![truncated isEqual:@"false"]) ||
            // A repeated or missing token would loop forever or skip keys.
            (more && (!VWMatch(next, @"[!-~]{1,4096}") || [next isEqual:token])))
            return vx_error("Inconsistent object listing");
        NSArray *files = names(page.files, @"Key", prefix, delimiter, NO);
        NSArray *directories = names(page.directories, @"Prefix", prefix, delimiter, YES);
        if (!files || !directories) return vx_error("Inconsistent object listing");
        NSDictionary *result = @{@"files":files, @"directories":directories, @"next":more ? next : @""};
        NSData *bytes = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
        return bytes ? vx_ok(bytes.bytes, bytes.length) : vx_error("Could not encode object listing");
    }
}
