#if defined(__linux__) || defined(VW_USE_CURL)
#import "services_curl.h"
#import <curl/curl.h>

enum { maxHeaders = 64 * 1024 };

// The worker running curl owns this transfer. Only the event reader crosses
// threads. Never borrow a Vela string or the initiating request's state.
@interface VWCurlTransfer : NSObject
@property(nonatomic, strong) NSMutableDictionary *headers;
@property(nonatomic, strong) NSMutableData *data;
@property(nonatomic, strong) VWEventReader *reader;
@property(nonatomic) size_t received, headerBytes;
@property(nonatomic) const char *problem;
@property(nonatomic) long status;
@property(nonatomic) BOOL validStream;
@property(nonatomic) int mode;
@end
@implementation VWCurlTransfer
@end

static const char *badStream = "expected a successful event stream";

static size_t readField(char *bytes, size_t unit, size_t count, void *target) {
    VWCurlTransfer *client = (__bridge VWCurlTransfer *)target;
    if (!unit || count > (maxHeaders - client.headerBytes) / unit) return 0;
    size_t n = count * unit;
    client.headerBytes += n;
    if (n >= 5 && !memcmp(bytes, "HTTP/", 5)) {
        [client.headers removeAllObjects];
        char *space = memchr(bytes, ' ', n);
        if (!space || bytes + n - space < 5 ||
            space[1] < '1' || space[1] > '5' || space[2] < '0' || space[2] > '9' ||
            space[3] < '0' || space[3] > '9') return 0;
        client.validStream = NO;
        client.status = (space[1] - '0') * 100 + (space[2] - '0') * 10 + space[3] - '0';
    } else if ((n == 2 && !memcmp(bytes, "\r\n", 2)) || (n == 1 && bytes[0] == '\n')) {
        if (client.reader && client.status >= 200) {
            NSString *field = client.headers[@"content-type"];
            NSString *mime = [[field componentsSeparatedByString:@";"].firstObject
                stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
            if (client.status >= 300 || ![mime.lowercaseString isEqual:@"text/event-stream"]) {
                client.problem = badStream;
                return 0;
            }
            client.validStream = YES;
        }
    } else {
        const char *colon = memchr(bytes, ':', n);
        if (!colon || colon == bytes || memchr(bytes, 0, n)) return 0;
        NSString *name = [[NSString alloc] initWithBytes:bytes length:colon - bytes encoding:NSASCIIStringEncoding];
        NSString *value = [[NSString alloc] initWithBytes:colon + 1 length:(bytes + n) - (colon + 1)
                                                 encoding:NSISOLatin1StringEncoding];
        if (!name || !value) return 0;
        name = name.lowercaseString;
        if (client.reader && [name isEqual:@"content-type"] && client.headers[name]) {
            client.problem = badStream;
            return 0;
        }
        client.headers[name] =
            [value stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    }
    return n;
}

static size_t readBody(char *bytes, size_t unit, size_t count, void *target) {
    VWCurlTransfer *client = (__bridge VWCurlTransfer *)target;
    if (!unit || count > (VWBodyLimit(client.mode) - client.received) / unit) {
        client.problem = VWOversize(client.mode);
        return 0;
    }
    size_t n = unit * count;
    client.received += n;
    if (client.reader) {
        if (client.reader.cancelled) return 0;
        if (!client.validStream) {
            client.problem = badStream;
            return 0;
        }
        [client.reader appendBytes:bytes length:n];
    } else {
        [client.data appendBytes:bytes length:n];
    }
    return n;
}

static int cancelled(void *target, curl_off_t total, curl_off_t got, curl_off_t length, curl_off_t sent) {
    (void)total; (void)got; (void)length; (void)sent;
    return [(__bridge VWEventReader *)target cancelled] ? 1 : 0;
}

static BOOL addField(struct curl_slist **list, NSString *field) {
    struct curl_slist *next = curl_slist_append(*list, field.UTF8String);
    if (!next) return NO;
    *list = next;
    return YES;
}

static const char *transfer(VWCurlTransfer *client, NSURLRequest *request, NSString *ca, uint64_t timeout) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready ? curl_easy_init() : NULL;
    if (!curl) return "could not initialize HTTP client";
    client.headers = [NSMutableDictionary dictionary];
    client.data = [NSMutableData data];
    struct curl_slist *list = NULL;
    NSData *body = request.HTTPBody;
    NSDictionary *fields = request.allHTTPHeaderFields;
    CURLcode outcome = CURLE_FAILED_INIT;
    if (!addField(&list, @"Expect:")) goto done;
    for (NSString *name in fields) {
        NSString *value = fields[name];
        NSString *line = value.length ? [NSString stringWithFormat:@"%@: %@", name, value]
                                      : [name stringByAppendingString:@";"];
        if (!addField(&list, line)) goto done;
    }
#define SET(option, value) do { if (curl_easy_setopt(curl, CURLOPT_##option, value)) goto done; } while (0)
    SET(URL, request.URL.absoluteString.UTF8String);
    SET(PROTOCOLS_STR, "https");
    SET(DISALLOW_USERNAME_IN_URL, 1L);
    SET(FOLLOWLOCATION, 0L);
    SET(PROXY, "");
    SET(NOSIGNAL, 1L);
    SET(SSLVERSION, CURL_SSLVERSION_TLSv1_2);
    SET(SSL_VERIFYPEER, 1L);
    SET(SSL_VERIFYHOST, 2L);
    if (ca.length) {
        SET(CAINFO, ca.fileSystemRepresentation);
        SET(CAPATH, NULL);
    }
    SET(TIMEOUT_MS, (long)(timeout * 1000));
    SET(HTTPHEADER, list);
    SET(ACCEPT_ENCODING, "");
    SET(MAXFILESIZE_LARGE, (curl_off_t)VWBodyLimit(client.mode));
    SET(HEADERFUNCTION, readField);
    SET(HEADERDATA, (__bridge void *)client);
    SET(WRITEFUNCTION, readBody);
    SET(WRITEDATA, (__bridge void *)client);
    if (body.length) {
        SET(POSTFIELDSIZE_LARGE, (curl_off_t)body.length);
        SET(POSTFIELDS, body.bytes);
    }
    if ([request.HTTPMethod isEqual:@"HEAD"]) SET(NOBODY, 1L);
    SET(CUSTOMREQUEST, request.HTTPMethod.UTF8String);
    if (client.reader) {
        SET(NOPROGRESS, 0L);
        SET(XFERINFOFUNCTION, cancelled);
        SET(XFERINFODATA, (__bridge void *)client.reader);
    }
#undef SET
    outcome = curl_easy_perform(curl);
done:
    curl_easy_cleanup(curl);
    curl_slist_free_all(list);
    if (client.problem) return client.problem;
    if (outcome == CURLE_FILESIZE_EXCEEDED) return VWOversize(client.mode);
    if (outcome == CURLE_OPERATION_TIMEDOUT) return "HTTP timeout";
    if (outcome == CURLE_SSL_CACERT_BADFILE) return "invalid HTTP CA file";
    if (outcome != CURLE_OK || !client.status) return "HTTP request failed";
    if (client.reader && !client.validStream) return badStream;
    return NULL;
}

vx_result VWSendHTTP(NSURLRequest *request, NSString *ca, uint64_t timeout, int mode) {
    if (ca.length) {
        NSString *pem = [NSString stringWithContentsOfFile:ca encoding:NSASCIIStringEncoding error:NULL];
        if ([pem componentsSeparatedByString:@"-----BEGIN CERTIFICATE-----"].count != 2 ||
            [pem componentsSeparatedByString:@"-----END CERTIFICATE-----"].count != 2)
            return vx_error("invalid HTTP CA file");
    }
    VWCurlTransfer *client = [VWCurlTransfer new];
    client.mode = mode;
    if (mode & VWModeStream) {
        client.reader = [VWEventReader new];
        client.reader.deadline = [NSDate dateWithTimeIntervalSinceNow:timeout];
        vx_result handle = [client.reader open];
        if (!*handle.error) {
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
                @autoreleasepool {
                    if (!client.reader.cancelled)
                        [client.reader finish:transfer(client, request, ca, timeout)];
                }
            });
        }
        return handle;
    }
    const char *problem = transfer(client, request, ca, timeout);
    if (problem) return vx_error(problem);
    // Binary bodies, such as synthesized audio, cross into Vela as base64.
    NSString *body = mode & VWModeBinary ? [client.data base64EncodedStringWithOptions:0]
        : [[NSString alloc] initWithData:client.data encoding:NSUTF8StringEncoding];
    if (!body) return vx_error("HTTP response is not UTF-8");
    NSDictionary *result = @{@"body":body, @"headers":client.headers, @"status":@(client.status)};
    NSData *json = [NSJSONSerialization dataWithJSONObject:result options:0 error:NULL];
    return json ? vx_ok(json.bytes, json.length) : vx_error("invalid HTTP response");
}
#endif
