#import "trace.h"
#import "trace_outbox.h"
#import <curl/curl.h>
#include <stdlib.h>
#include <string.h>

// The listener owns spans. A worker crash cannot prevent an error span.
static NSString *identifier(BOOL span) {
    NSString *value = [VWUUID() stringByReplacingOccurrencesOfString:@"-" withString:@""];
    return span ? [value substringToIndex:16] : value;
}

void VWTraceBegin(VWRequest *r) {
    NSString *incoming = r.headers[@"traceparent"];
    BOOL valid = VWMatch(incoming, @"00-(?!0{32}-)[0-9a-f]{32}-(?!0{16}-)[0-9a-f]{16}-[0-9a-f]{2}");
    NSString *trace = valid ? [incoming substringWithRange:NSMakeRange(3, 32)] : identifier(NO);
    NSString *span = identifier(YES);
    BOOL sampled = !valid || [@"13579bdf" containsString:[incoming substringFromIndex:54]];
    if (valid) r.state[@"parent"] = [incoming substringWithRange:NSMakeRange(36, 16)];
    r.state[@"trace"] = trace;
    r.state[@"span"] = span;
    r.state[@"sampled"] = @(sampled);
    NSMutableDictionary *headers = r.headers.mutableCopy;
    headers[@"traceparent"] = [NSString stringWithFormat:@"00-%@-%@-%@", trace, span, sampled ? @"01" : @"00"];
    [headers removeObjectForKey:@"tracestate"];
    r.headers = headers;
}

static size_t discard(char *data, size_t size, size_t count, void *target) {
    (void)data;
    (void)target;
    return size * count;
}

static void submit(NSString *url, NSData *data) {
    CURL *curl = curl_easy_init();
    if (!curl) return;
    struct curl_slist *headers = curl_slist_append(NULL, "Content-Type: application/json");
    curl_easy_setopt(curl, CURLOPT_URL, url.UTF8String);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L);
    curl_easy_setopt(curl, CURLOPT_PROXY, "");
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 500L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 1500L);
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, data.bytes);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE, (long)data.length);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, discard);
    long code = 0;
    CURLcode outcome = curl_easy_perform(curl);
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &code);
    if (outcome != CURLE_OK || code != 200)
        fprintf(stderr, "{\"event\":\"trace.delivery_failed\",\"status\":%ld}\n", code);
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
}

void VWTraceEnd(VWRequest *r, uint64_t start) {
    const char *path = getenv("VELA_TRACES_OUTBOX");
    const char *target = getenv("VELA_TRACES_ENDPOINT");
    BOOL durable = path && *path;
    if ((!durable && (!target || !*target)) || ![r.state[@"sampled"] boolValue]) return;
    static dispatch_once_t once;
    static dispatch_queue_t queue;
    static dispatch_semaphore_t slots;
    static NSString *url, *outbox;
    dispatch_once(&once, ^{
        // An outbox replaces direct export. The forwarder owns delivery.
        if (durable) {
            if (!(outbox = VWTraceOutbox())) return;
            queue = dispatch_queue_create("vela.web.otlp", DISPATCH_QUEUE_SERIAL);
            slots = dispatch_semaphore_create(64);
            return;
        }
        NSString *endpoint = @(target);
        const char *port = strrchr(target, ':');
        unsigned long number = port && port[1] != '/' ? strtoul(port + 1, NULL, 10) : 443;
        if ((!VWMatch(endpoint, @"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?/[a-zA-Z0-9._/-]+") &&
             !VWMatch(endpoint, @"http://127[.]0[.]0[.]1:[0-9]{1,5}/[a-zA-Z0-9._/-]+")) ||
            !number || number > 65535) {
            fprintf(stderr, "{\"event\":\"trace.invalid_endpoint\"}\n");
            return;
        }
        url = endpoint;
        queue = dispatch_queue_create("vela.web.otlp", DISPATCH_QUEUE_SERIAL);
        slots = dispatch_semaphore_create(64);
    });
    if (!queue) return;
    if (dispatch_semaphore_wait(slots, DISPATCH_TIME_NOW)) {
        fprintf(stderr, "{\"event\":\"trace.queue_full\"}\n");
        return;
    }
    uint64_t end = clock_gettime_nsec_np(CLOCK_REALTIME);
    uint64_t begin = end - (clock_gettime_nsec_np(CLOCK_MONOTONIC) - start);
    NSString *method = r.head ? @"HEAD" : r.method;
    NSMutableArray *events = [NSMutableArray array];
    for (NSDictionary *event in r.state[@"events"]) {
        uint64_t tick = [event[@"at_ns"] unsignedLongLongValue];
        if (tick >= start && tick - start <= end - begin)
            [events addObject:@{@"name":event[@"event"], @"timeUnixNano":@(begin + (tick - start)).stringValue}];
    }
    NSMutableDictionary *span = [@{
        @"traceId":r.state[@"trace"], @"spanId":r.state[@"span"], @"name":method, @"kind":@2,
        @"startTimeUnixNano":@(begin).stringValue, @"endTimeUnixNano":@(end).stringValue,
        @"events":events, @"status":@{@"code":r.status >= 500 ? @2 : @0},
        @"attributes":@[
            @{@"key":@"http.request.method", @"value":@{@"stringValue":method}},
            @{@"key":@"http.response.status_code", @"value":@{@"intValue":@(r.status).stringValue}},
            @{@"key":@"vela.request.id", @"value":@{@"stringValue":r.state[@"id"]}}
        ]} mutableCopy];
    if (r.state[@"parent"]) span[@"parentSpanId"] = r.state[@"parent"];
    NSDictionary *batch = @{@"resourceSpans":@[@{
        @"resource":@{@"attributes":@[@{@"key":@"service.name", @"value":@{@"stringValue":@"vela-web"}}]},
        @"scopeSpans":@[@{@"scope":@{@"name":@"vela.web.http"}, @"spans":@[span]}]
    }]};
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:batch options:0 error:NULL];
    dispatch_async(queue, ^{
        @autoreleasepool {
            if (encoded && outbox) VWTraceOutboxWrite(outbox, encoded);
            else if (encoded) submit(url, encoded);
            dispatch_semaphore_signal(slots);
        }
    });
}
