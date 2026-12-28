#import "cors.h"
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

// Read a complete bounded snapshot once. A missing, ambiguous or malformed
// policy cannot turn on CORS, even for an otherwise valid entry.
static NSDictionary *configuration(const char *path, size_t limit) {
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return nil;
    @try {
        struct stat st;
        if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size <= 0 || (uint64_t)st.st_size > limit)
            return nil;
        NSMutableData *data = [NSMutableData dataWithLength:(NSUInteger)st.st_size];
        size_t used = 0;
        while (used < data.length) {
            ssize_t n = read(fd, (uint8_t *)data.mutableBytes + used, data.length - used);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) return nil;
            used += (size_t)n;
        }
        if (!VWValidJSONObject(data)) return nil;
        return [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    } @finally {
        close(fd);
    }
}

static BOOL allowedField(NSString *name) {
    if (![name isKindOfClass:NSString.class]) return NO;
    if ([@[@"authorization", @"content-type", @"traceparent", @"if-match", @"if-none-match"] containsObject:name])
        return YES;
    return VWMatch(name, @"x-[a-z0-9][a-z0-9-]{0,62}") &&
        ![name hasPrefix:@"x-forwarded-"] && ![name hasPrefix:@"x-csrf-"] &&
        ![@[@"x-real-ip", @"x-request-id", @"x-http-method-override"] containsObject:name];
}

static NSDictionary *loadRules(void) {
    NSDictionary *rules = configuration("config/cors.json", 65536);
    if (!rules.count || rules.count > 128) return nil;
    NSDictionary *operations = configuration("config/openapi.json", 1024 * 1024)[@"operations"];
    if (![operations isKindOfClass:NSDictionary.class]) return nil;
    for (NSString *key in rules) {
        if (!VWMatch(key, @"(GET|HEAD|POST|PUT|PATCH|DELETE) /api/[a-zA-Z0-9_.~-]+(/[a-zA-Z0-9_.~-]+)*") ||
            ![operations[key] isKindOfClass:NSDictionary.class]) return nil;
        NSDictionary *rule = rules[key];
        if (![rule isKindOfClass:NSDictionary.class] || rule.count != 2) return nil;
        NSArray *origins = rule[@"origins"], *headers = rule[@"headers"];
        if (![origins isKindOfClass:NSArray.class] || !origins.count || origins.count > 32 ||
            ![headers isKindOfClass:NSArray.class] || headers.count > 32) return nil;
        for (NSString *origin in origins) {
            if (![origin isKindOfClass:NSString.class] || origin.length > 269 ||
                !VWMatch(origin, @"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                                  "(?:[.][a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::[1-9][0-9]{0,4})?") ||
                ([origin componentsSeparatedByString:@":"].count == 3 &&
                 [origin componentsSeparatedByString:@":"].lastObject.integerValue > 65535)) return nil;
        }
        for (NSString *name in headers) if (!allowedField(name)) return nil;
    }
    return rules;
}

// Browser and reverse-proxy metadata are independent of application headers.
static BOOL metadata(NSString *name) {
    return [name hasPrefix:@"sec-fetch-"] || [name hasPrefix:@"sec-ch-"] ||
        [@[@"host", @"origin", @"referer", @"accept", @"accept-language", @"accept-encoding",
           @"user-agent", @"connection", @"content-length", @"cache-control", @"pragma", @"priority",
           @"x-request-id", @"x-forwarded-proto", @"x-forwarded-host", @"x-forwarded-for",
           @"x-real-ip", @"via", @"dnt", @"te"] containsObject:name];
}

int VWCORSCheck(VWRequest *r, NSString *own) {
    NSDictionary *fields = r.headers;
    NSString *origin = fields[@"origin"];
    BOOL foreign = origin && ![origin isEqual:own];
    BOOL options = [r.method isEqual:@"OPTIONS"];
    NSString *asked = fields[@"access-control-request-method"];
    NSString *names = fields[@"access-control-request-headers"];
    if (foreign || asked || names) r.state[@"varyOrigin"] = @YES;
    if (![r.path hasPrefix:@"/api/"]) return foreign ? 403 : 0;
    static dispatch_once_t once;
    static NSDictionary *rules;
    dispatch_once(&once, ^{ rules = loadRules(); });
    if (rules) r.state[@"varyOrigin"] = @YES;
    if (!foreign) return (!origin && (asked || names)) ? 400 : 0;
    if (!rules || (options && !asked.length) || (!options && (asked || names))) return 403;
    NSString *method = options ? asked : r.head ? @"HEAD" : r.method;
    NSDictionary *rule = rules[[NSString stringWithFormat:@"%@ %@", method, r.path]];
    if (![rule[@"origins"] containsObject:origin]) return 403;

    NSArray *allowed = rule[@"headers"];
    NSMutableArray *requested = [NSMutableArray array];
    for (NSString *key in fields) {
        if (metadata(key)) continue;
        if (options) {
            if (![key isEqual:@"access-control-request-method"] && ![key isEqual:@"access-control-request-headers"])
                return 403;
        } else if (![allowed containsObject:key]) return 403;
    }
    if (options && names) {
        for (NSString *part in [names componentsSeparatedByString:@","]) {
            NSString *key = [part.lowercaseString stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
            if (![allowed containsObject:key] || [requested containsObject:key]) return 403;
            [requested addObject:key];
        }
    }
    BOOL writes = ![method isEqual:@"GET"] && ![method isEqual:@"HEAD"];
    BOOL bearer = options ? [requested containsObject:@"authorization"] : fields[@"authorization"] != nil;
    if (writes && !bearer) return 403;
    if (bearer && (!VWProduction() || !VWOrigin() ||
        (!options && !VWMatch(fields[@"authorization"], @"(?i:Bearer) [A-Za-z0-9._~+/-]+=*")))) return 403;
    if (options) {
        r.state[@"preflight"] = method;
        if (requested.count) r.state[@"requested"] = [requested componentsJoinedByString:@", "];
    } else if (fields[@"content-type"] && !VWMatch([fields[@"content-type"] lowercaseString],
                                                 @"application/json(; *charset=\"?utf-8\"?)?")) return 403;
    r.state[@"cors"] = origin;
    return 0;
}

// Worker responses, framework errors and streams all pass through this hook.
void VWCORSHeaders(VWRequest *r) {
    if (!r.state[@"varyOrigin"]) return;
    NSMutableDictionary *out = r.outgoing;
    NSString *vary = out[@"vary"];
    if (![vary isEqual:@"*"]) {
        NSMutableArray *names = [NSMutableArray array];
        for (NSString *field in [vary componentsSeparatedByString:@","]) {
            NSString *name = [field stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
            if (name.length) [names addObject:name];
        }
        NSArray *extra = [r.method isEqual:@"OPTIONS"] ?
            @[@"Origin", @"Access-Control-Request-Method", @"Access-Control-Request-Headers"] : @[@"Origin"];
        for (NSString *name in extra) {
            if (![[names valueForKey:@"lowercaseString"] containsObject:name.lowercaseString]) [names addObject:name];
        }
        out[@"vary"] = [names componentsJoinedByString:@", "];
    }
    if (!r.state[@"cors"]) return;
    [out removeObjectForKey:@"set-cookie"];
    if (r.state[@"preflight"]) {
        if (r.status != 204) return;
        out[@"access-control-allow-methods"] = r.state[@"preflight"];
        if (r.state[@"requested"]) out[@"access-control-allow-headers"] = r.state[@"requested"];
    }
    out[@"access-control-allow-origin"] = r.state[@"cors"];
}
