#import "transport.h"
#import <curl/curl.h>

enum { maxBody = 512 * 1024, maxReply = 1024 * 1024 };

// The helpers named VWSearch* are shared with orm_search_hosted.m.
BOOL VWSearchOrigin(NSString *origin, BOOL testing) {
    BOOL loopback = testing && VWMatch(origin, @"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}");
    if (!loopback && !VWMatch(origin, @"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[1-9][0-9]{0,4})?"))
        return NO;
    NSURLComponents *url = [NSURLComponents componentsWithString:origin];
    return url.host.length && ![url.host containsString:@".."] && (!url.port || url.port.intValue <= 65535);
}

static size_t appendChunk(char *ptr, size_t unit, size_t count, void *target) {
    NSMutableData *data = (__bridge NSMutableData *)target;
    if (!unit || count > (maxReply - data.length) / unit) return 0;
    [data appendBytes:ptr length:count * unit];
    return count * unit;
}

// A fresh handle per request prevents authentication or cookies from crossing
// origins. Never include request headers or provider error bodies in failures.
long VWSearchTransfer(NSString *url, NSArray<NSString *> *fields, NSString *ca, NSString *method, NSData *body,
                      NSMutableData *data) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready ? curl_easy_init() : NULL;
    if (!curl) return 0;
    long status = 0;
    struct curl_slist *headers = NULL;
    for (NSString *header in [fields arrayByAddingObject:@"Expect:"]) {
        struct curl_slist *next = curl_slist_append(headers, header.UTF8String);
        if (!next) goto done;
        headers = next;
    }
    if (!curl_easy_setopt(curl, CURLOPT_URL, url.UTF8String) &&
        !curl_easy_setopt(curl, CURLOPT_PROXY, "") &&
        !curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L) &&
        !curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 1500L) &&
        !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 4000L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L) &&
        !curl_easy_setopt(curl, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) &&
        (!ca.length || !curl_easy_setopt(curl, CURLOPT_CAINFO, ca.fileSystemRepresentation)) &&
        !curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, appendChunk) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEDATA, (__bridge void *)data) &&
        !curl_easy_setopt(curl, CURLOPT_MAXFILESIZE_LARGE, (curl_off_t)maxReply) &&
        (!body || (!curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)body.length) &&
                   !curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.bytes))) &&
        !curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method.UTF8String) &&
        curl_easy_perform(curl) == CURLE_OK) {
        curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
    }
done:
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
    return status;
}

static BOOL taskId(NSString *text) {
    return VWMatch(text, @"(?:0|[1-9][0-9]{0,9})") && text.longLongValue <= UINT32_MAX;
}

BOOL VWSearchInteger(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value) != CFBooleanGetTypeID() &&
           !CFNumberIsFloatType((__bridge CFNumberRef)value);
}

BOOL VWSearchName(NSString *key) {
    return VWMatch(key, @"[A-Za-z0-9_-]{1,128}");
}

static NSData *documents(NSString *value) {
    id input = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    NSArray *rows = [input isKindOfClass:NSDictionary.class] ? @[input] : input;
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > 100) return nil;
    NSMutableSet *keys = [NSMutableSet set];
    for (NSDictionary *row in rows) {
        if (![row isKindOfClass:NSDictionary.class]) return nil;
        id raw = row[@"id"];
        NSString *key = VWSearchInteger(raw) ? [raw stringValue] : [raw isKindOfClass:NSString.class] ? raw : nil;
        if (!VWSearchName(key) || [keys containsObject:key]) return nil;
        [keys addObject:key];
    }
    return [NSJSONSerialization dataWithJSONObject:rows options:0 error:NULL];
}

// Receipts acknowledge acceptance only. A task query can subsequently report
// failure or cancellation. Omit provider error messages and arbitrary metadata.
static vx_result taskReply(NSDictionary *reply, NSString *index, NSString *requested) {
    NSString *field = requested ? @"uid" : @"taskUid";
    NSNumber *uid = reply[field];
    NSString *status = reply[@"status"];
    id target = reply[@"indexUid"];
    if (!VWSearchInteger(uid) || !taskId(uid.stringValue) || ![status isKindOfClass:NSString.class] ||
        (requested && (![requested isEqual:uid.stringValue] || ![target isEqual:index])) ||
        (!requested && target && target != NSNull.null && ![target isEqual:index]) ||
        ![@[@"enqueued", @"processing", @"succeeded", @"failed", @"canceled"] containsObject:status])
        return vx_error("Invalid search task response");
    NSDictionary *receipt = @{field:uid, @"indexUid":index, @"status":status};
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:receipt options:0 error:NULL];
    return vx_ok(encoded.bytes, encoded.length);
}

// Typed queries are rendered in Vela. Accept only the query text and the
// two bounded string lists. Keep pagination and returned fields host-owned.
static NSData *queryBody(NSString *value, uint64_t offset, uint64_t limit) {
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    if (![input isKindOfClass:NSDictionary.class] || input.count != 3 ||
        ![input[@"q"] isKindOfClass:NSString.class] || VWUTF8(input[@"q"]).length > 4096) return nil;
    NSMutableDictionary *request = [@{@"q":input[@"q"], @"limit":@(limit), @"offset":@(offset),
                                      @"attributesToRetrieve":@[@"id"]} mutableCopy];
    for (NSString *name in @[@"filter", @"sort"]) {
        NSArray *items = input[name];
        if (![items isKindOfClass:NSArray.class] || items.count > ([name isEqual:@"filter"] ? 16 : 8)) return nil;
        for (id item in items) if (![item isKindOfClass:NSString.class] || ![item length]) return nil;
        if (items.count) request[name] = items;
    }
    return [NSJSONSerialization dataWithJSONObject:request options:0 error:NULL];
}

// Settings change only the three field lists represented by a Vela profile.
// No other options, wildcards or nested rules can reach this endpoint.
static NSData *settingsBody(NSString *value) {
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:VWUTF8(value) options:0 error:NULL];
    if (![input isKindOfClass:NSDictionary.class] || input.count != 3) return nil;
    for (NSString *name in @[@"searchableAttributes", @"filterableAttributes", @"sortableAttributes"]) {
        NSArray *items = input[name];
        if (![items isKindOfClass:NSArray.class] || items.count > 64 ||
            ([name isEqual:@"searchableAttributes"] && !items.count) ||
            ([name isEqual:@"filterableAttributes"] && ![items containsObject:@"id"])) return nil;
        NSMutableSet *seen = [NSMutableSet set];
        for (NSString *field in items) {
            if (![field isKindOfClass:NSString.class] || !VWMatch(field, @"[A-Za-z_][A-Za-z0-9_]{0,62}") ||
                [seen containsObject:field]) return nil;
            [seen addObject:field];
        }
    }
    return [NSJSONSerialization dataWithJSONObject:input options:0 error:NULL];
}

static vx_result perform(NSString *op, NSString *index, NSString *value, uint64_t offset, uint64_t limit) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    // Another selected provider never receives or unlocks Meilisearch credentials.
    NSString *provider = env[@"VELA_SEARCH_PROVIDER"];
    if (provider && ![provider isEqual:@"meilisearch"]) return vx_error("Invalid VELA_SEARCH_PROVIDER");
    NSString *origin = env[@"VELA_MEILI_ENDPOINT"];
    NSString *ca = env[@"VELA_MEILI_CA"];
    BOOL query = [op isEqual:@"query"], search = query || [op isEqual:@"search"], task = [op isEqual:@"task"];
    NSString *key = search && env[@"VELA_MEILI_SEARCH_KEY"] ? env[@"VELA_MEILI_SEARCH_KEY"] : env[@"VELA_MEILI_API_KEY"];
    if (!VWSearchOrigin(origin, [env[@"VELA_ENV"] isEqual:@"testing"]) ||
        (ca.length && !ca.isAbsolutePath) || !VWMatch(key, @"[!-~]{1,4096}"))
        return vx_error("Invalid VELA_MEILI configuration");
    if (!VWSearchName(index)) return vx_error("Invalid search index");
    NSString *base = [NSString stringWithFormat:@"%@/indexes/%@", origin, index];
    NSString *url, *method;
    NSData *body = nil;
    if (search) {
        if (!limit || limit > 100 || offset > 1000000 || (!query && VWUTF8(value).length > 4096))
            return vx_error("Invalid search query, limit or offset");
        url = [base stringByAppendingString:@"/search"];
        method = @"POST";
        body = query ? queryBody(value, offset, limit)
                     : [NSJSONSerialization dataWithJSONObject:@{@"q":value, @"limit":@(limit), @"offset":@(offset)}
                                                       options:0 error:NULL];
        if (!body) return vx_error("Invalid search options");
    } else if ([op isEqual:@"settings"]) {
        url = [base stringByAppendingString:@"/settings"];
        method = @"PATCH";
        body = settingsBody(value);
        if (!body) return vx_error("Invalid search index settings");
    } else if (task) {
        if (!taskId(value)) return vx_error("Invalid search task ID");
        url = [NSString stringWithFormat:@"%@/tasks/%@", origin, value];
        method = @"GET";
    } else if ([op isEqual:@"delete"]) {
        if (!VWSearchName(value)) return vx_error("Invalid search document ID");
        url = [NSString stringWithFormat:@"%@/documents/%@", base, value];
        method = @"DELETE";
    } else if ([op isEqual:@"update"] || [op isEqual:@"replace"]) {
        url = [base stringByAppendingString:@"/documents?primaryKey=id"];
        method = [op isEqual:@"update"] ? @"PUT" : @"POST";
        body = documents(value);
        if (!body) return vx_error("Expected 1 to 100 documents with distinct valid IDs");
    } else return vx_error("Invalid search operation");
    if (body.length > maxBody) return vx_error("Search body exceeds 512 KiB");
    NSMutableData *data = [NSMutableData data];
    NSArray *headers = @[[@"Authorization: Bearer " stringByAppendingString:key], @"Content-Type: application/json",
                         @"Accept: application/json"];
    long code = VWSearchTransfer(url, headers, ca, method, body, data);
    if (!code) return vx_error("Search transport failed or response exceeded 1 MiB");
    if (code != (search || task ? 200 : 202))
        return vx_error([NSString stringWithFormat:@"Search service returned HTTP %ld", code].UTF8String);
    if (!VWDecode(data)) return vx_error("Expected UTF-8 search response");
    NSDictionary *reply = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![reply isKindOfClass:NSDictionary.class]) return vx_error("Invalid search response");
    if (!search) return taskReply(reply, index, task ? value : nil);
    NSArray *hits = reply[@"hits"];
    if (![hits isKindOfClass:NSArray.class] || hits.count > limit) return vx_error("Invalid search hits");
    for (id hit in hits) if (![hit isKindOfClass:NSDictionary.class]) return vx_error("Invalid search hit");
    return vx_ok(data.bytes, data.length);
}

vx_result vx_ext_ormSearch(const char *op, const char *index, const char *value, uint64_t offset, uint64_t limit) {
    @autoreleasepool {
        if (vx_len(value) > maxBody) return vx_error("Search body exceeds 512 KiB");
        return perform(@(op), @(index), @(value), offset, limit);
    }
}
