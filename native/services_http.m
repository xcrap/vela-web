#import "transport.h"
#import "services_fake.h"
#import "services_events.h"
#import "services_curl.h"
#if !defined(__linux__) && !defined(VW_USE_CURL)
#import <Security/Security.h>

// One short-lived session per request. A serial delegate queue bounds decoded
// bytes as they arrive, including when a peer streams or compresses a response.
@interface VWHTTPDelegate : NSObject <NSURLSessionDataDelegate>
@property(nonatomic, strong) NSMutableData *data;
@property(nonatomic, strong) VWEventReader *reader;
@property(nonatomic) NSUInteger received;
@property(nonatomic) int mode;
@property(nonatomic, strong) dispatch_semaphore_t finished;
@property(nonatomic, strong) NSHTTPURLResponse *response;
@property(nonatomic, strong) NSArray *roots;
@property(nonatomic) const char *problem;
@end

@implementation VWHTTPDelegate

- (void)URLSession:(NSURLSession *)session didReceiveChallenge:(NSURLAuthenticationChallenge *)challenge
   completionHandler:(void (^)(NSURLSessionAuthChallengeDisposition, NSURLCredential *))reply {
    NSURLProtectionSpace *space = challenge.protectionSpace;
    if (![space.authenticationMethod isEqual:NSURLAuthenticationMethodServerTrust]) {
        reply(NSURLSessionAuthChallengeCancelAuthenticationChallenge, nil);
        return;
    }
    if (!self.roots) {
        reply(NSURLSessionAuthChallengePerformDefaultHandling, nil);
        return;
    }
    // Preserve the hostname policy from the URL session when using a private CA.
    SecTrustRef trust = space.serverTrust;
    if (trust && SecTrustSetAnchorCertificates(trust, (__bridge CFArrayRef)self.roots) == errSecSuccess &&
        SecTrustSetAnchorCertificatesOnly(trust, true) == errSecSuccess &&
        SecTrustSetNetworkFetchAllowed(trust, false) == errSecSuccess && SecTrustEvaluateWithError(trust, NULL)) {
        reply(NSURLSessionAuthChallengeUseCredential, [NSURLCredential credentialForTrust:trust]);
    } else {
        reply(NSURLSessionAuthChallengeCancelAuthenticationChallenge, nil);
    }
}

- (void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task
    willPerformHTTPRedirection:(NSHTTPURLResponse *)response newRequest:(NSURLRequest *)request
    completionHandler:(void (^)(NSURLRequest *))reply {
    reply(nil);
}

- (void)URLSession:(NSURLSession *)session dataTask:(NSURLSessionDataTask *)task
    didReceiveResponse:(NSURLResponse *)response completionHandler:(void (^)(NSURLSessionResponseDisposition))reply {
    if (response.expectedContentLength > (int64_t)VWBodyLimit(self.mode)) {
        self.problem = VWOversize(self.mode);
        reply(NSURLSessionResponseCancel);
        return;
    }
    self.response = (NSHTTPURLResponse *)response;
    if (self.reader && (self.response.statusCode < 200 || self.response.statusCode >= 300 ||
                        ![self.response.MIMEType.lowercaseString isEqual:@"text/event-stream"])) {
        self.problem = "expected a successful event stream";
        reply(NSURLSessionResponseCancel);
        return;
    }
    reply(NSURLSessionResponseAllow);
}

- (void)URLSession:(NSURLSession *)session dataTask:(NSURLSessionDataTask *)task didReceiveData:(NSData *)data {
    if (data.length > VWBodyLimit(self.mode) - self.received) {
        self.problem = VWOversize(self.mode);
        [task cancel];
        return;
    }
    self.received += data.length;
    if (self.reader) [self.reader append:data];
    else [self.data appendData:data];
}

- (void)URLSession:(NSURLSession *)session task:(NSURLSessionTask *)task didCompleteWithError:(NSError *)error {
    if (!self.problem && error) self.problem = error.code == NSURLErrorTimedOut ? "HTTP timeout" : "HTTP request failed";
    if (self.reader) [self.reader finish:self.problem];
    else dispatch_semaphore_signal(self.finished);
}

@end

static NSArray *anchor(NSString *file) {
    NSString *pem = [NSString stringWithContentsOfFile:file encoding:NSASCIIStringEncoding error:nil];
    if (!pem) return nil;
    NSString *begin = @"-----BEGIN CERTIFICATE-----", *end = @"-----END CERTIFICATE-----";
    NSArray *parts = [pem componentsSeparatedByString:begin];
    if (parts.count != 2) return nil;
    parts = [parts.lastObject componentsSeparatedByString:end];
    if (parts.count != 2) return nil;
    NSData *der = [[NSData alloc] initWithBase64EncodedString:parts.firstObject options:NSDataBase64DecodingIgnoreUnknownCharacters];
    if (!der.length) return nil;
    id certificate = CFBridgingRelease(SecCertificateCreateWithData(NULL, (__bridge CFDataRef)der));
    return certificate ? @[certificate] : nil;
}

#endif

static NSURL *endpoint(NSString *root, NSString *path) {
    NSURLComponents *base = [NSURLComponents componentsWithString:root ?: @""];
    if (![base.scheme.lowercaseString isEqual:@"https"] || !base.host.length || base.user || base.password ||
        base.query || base.fragment || ![path hasPrefix:@"/"] || [path hasPrefix:@"//"] ||
        [path containsString:@"#"] || [path containsString:@"\\"]) return nil;
    NSString *decoded = [[path componentsSeparatedByString:@"?"].firstObject stringByRemovingPercentEncoding];
    if (!decoded || [decoded containsString:@"\\"] || [decoded containsString:@"%"] ||
        [[decoded componentsSeparatedByString:@"/"] containsObject:@".."]) return nil;
    if ([root hasSuffix:@"/"]) root = [root substringToIndex:root.length - 1];
    NSURL *url = [NSURL URLWithString:[root stringByAppendingString:path]];
    if (![url.host isEqual:base.host] || ![url.scheme.lowercaseString isEqual:@"https"]) return nil;
    return url;
}

// AI profiles accept only a Content-Type field, so application code cannot add
// another provider's credential header to a request.
static BOOL headers(NSMutableURLRequest *request, const char *text, BOOL ai) {
    NSData *bytes = [NSData dataWithBytes:text length:vx_len(text)];
    NSDictionary *fields = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:nil];
    if (![fields isKindOfClass:NSDictionary.class] || fields.count > 32) return NO;
    NSArray *reserved = @[@"authorization",@"host",@"proxy-authorization",@"cookie",@"content-length",
                          @"connection",@"transfer-encoding",@"upgrade",@"expect"];
    for (NSString *key in fields) {
        NSString *value = fields[key];
        if (![value isKindOfClass:NSString.class] || !key.length || [reserved containsObject:key.lowercaseString] ||
            (ai && ![key.lowercaseString isEqual:@"content-type"]) ||
            [key rangeOfString:@"[^a-zA-Z0-9-]" options:NSRegularExpressionSearch].location != NSNotFound ||
            [value rangeOfString:@"[^ -~]" options:NSRegularExpressionSearch].location != NSNotFound) return NO;
        [request setValue:value forHTTPHeaderField:key];
    }
    return YES;
}

#if !defined(__linux__) && !defined(VW_USE_CURL)
static vx_result VWSendHTTP(NSURLRequest *request, NSString *ca, uint64_t timeout, int mode) {
    VWHTTPDelegate *client = [VWHTTPDelegate new];
    if (ca.length && !(client.roots = anchor(ca))) return vx_error("invalid HTTP CA file");
    client.mode = mode;
    client.finished = dispatch_semaphore_create(0);
    client.data = [NSMutableData data];
    NSURLSessionConfiguration *config = NSURLSessionConfiguration.ephemeralSessionConfiguration;
    config.timeoutIntervalForRequest = timeout;
    config.timeoutIntervalForResource = timeout;
    config.URLCredentialStorage = nil;
    config.URLCache = nil;
    config.HTTPCookieStorage = nil;
    config.connectionProxyDictionary = @{};
    config.TLSMinimumSupportedProtocolVersion = tls_protocol_version_TLSv12;
    NSURLSession *session = [NSURLSession sessionWithConfiguration:config delegate:client delegateQueue:nil];
    if (mode & VWModeStream) {
        client.reader = [VWEventReader new];
        client.reader.session = session;
        client.reader.deadline = [NSDate dateWithTimeIntervalSinceNow:timeout];
        vx_result handle = [client.reader open];
        if (!*handle.error) [[session dataTaskWithRequest:request] resume];
        return handle;
    }
    [[session dataTaskWithRequest:request] resume];
    if (dispatch_semaphore_wait(client.finished, dispatch_time(DISPATCH_TIME_NOW, timeout * NSEC_PER_SEC))) {
        [session invalidateAndCancel];
        return vx_error("HTTP timeout");
    }
    [session finishTasksAndInvalidate];
    if (client.problem) return vx_error(client.problem);
    if (!client.response) return vx_error("missing HTTP response");
    // Binary bodies, such as synthesized audio, cross into Vela as base64.
    NSString *body = mode & VWModeBinary ? [client.data base64EncodedStringWithOptions:0]
        : [[NSString alloc] initWithData:client.data encoding:NSUTF8StringEncoding];
    if (!body) return vx_error("HTTP response is not UTF-8");
    NSMutableDictionary *headers = [NSMutableDictionary dictionary];
    for (NSString *key in client.response.allHeaderFields) headers[key.lowercaseString] = client.response.allHeaderFields[key];
    NSDictionary *result = @{@"body":body, @"headers":headers, @"status":@(client.response.statusCode)};
    NSData *json = [NSJSONSerialization dataWithJSONObject:result options:0 error:nil];
    return json ? vx_ok(json.bytes, json.length) : vx_error("invalid HTTP response");
}

#endif

// Each profile has its own base, credential and CA variables. Groq, Mistral,
// DeepSeek, xAI and Ollama use the OpenAI-compatible protocol but never read
// VELA_AI_* settings. ElevenLabs serves only the media routes below.
static NSString *settings(const char *profile) {
    NSString *name = @(profile);
    return name ? @{@"http":@"VELA_HTTP", @"ai":@"VELA_AI", @"anthropic":@"VELA_ANTHROPIC",
                    @"gemini":@"VELA_GEMINI", @"groq":@"VELA_GROQ", @"mistral":@"VELA_MISTRAL",
                    @"deepseek":@"VELA_DEEPSEEK", @"xai":@"VELA_XAI", @"ollama":@"VELA_OLLAMA",
                    @"elevenlabs":@"VELA_ELEVENLABS"}[name] : nil;
}

// Fixed operation paths per provider. Embeddings use VELA_AI or Gemini only.
static BOOL aiRoute(NSString *prefix, const char *path, BOOL stream) {
    if ([prefix isEqual:@"VELA_ELEVENLABS"]) return NO;
    if ([prefix isEqual:@"VELA_ANTHROPIC"]) return !strcmp(path, "/messages");
    if ([prefix isEqual:@"VELA_GEMINI"])
        return VWMatch(@(path), [@"/models/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}:" stringByAppendingString:
                       stream ? @"streamGenerateContent[?]alt=sse" : @"(?:generateContent|embedContent|batchEmbedContents)"]);
    if (!stream && [prefix isEqual:@"VELA_AI"] &&
        (!strcmp(path, "/embeddings") || !strcmp(path, "/responses"))) return YES;
    return !strcmp(path, "/chat/completions");
}

// ElevenLabs output formats with a known container, matched against the whole query.
#define VWElevenFormats @"(?:mp3_(?:22050_32|44100_(?:32|64|96|128|192))|pcm_(?:8000|16000|22050|24000|44100|48000)|ulaw_8000)"

// Only services_media.m, which builds and checks each body, reaches these.
static BOOL mediaRoute(NSString *prefix, const char *path) {
    if ([prefix isEqual:@"VELA_GEMINI"])
        return VWMatch(@(path), @"/models/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}:generateContent");
    if ([prefix isEqual:@"VELA_ELEVENLABS"])
        return !strcmp(path, "/v1/speech-to-text") ||
            VWMatch(@(path), [@"/v1/text-to-speech/[A-Za-z0-9]{1,64}[?]output_format=" stringByAppendingString:
                              VWElevenFormats]);
    return [prefix isEqual:@"VELA_AI"] && (!strcmp(path, "/images/generations") ||
                                           !strcmp(path, "/audio/speech") || !strcmp(path, "/audio/transcriptions"));
}

static NSDictionary *envelope(vx_result result) {
    NSDictionary *reply = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:result.value
        length:vx_len(result.value)] options:0 error:nil];
    vx_release(result.value);
    return reply;
}

// A nil record logs the UTF-8 body in a fake. The body may borrow Vela text,
// so the request copies it only after validation.
static vx_result perform(const char *profile, const char *method, const char *path, const char *fields,
                         NSData *body, NSString *record, uint64_t seconds, int mode, NSString *traceparent) {
    @autoreleasepool {
        BOOL stream = (mode & VWModeStream) != 0, media = (mode & VWModeMedia) != 0;
        NSString *prefix = settings(profile);
        if (!prefix) return vx_error("unknown HTTP client");
        BOOL ai = ![prefix isEqual:@"VELA_HTTP"];
        BOOL anthropic = [prefix isEqual:@"VELA_ANTHROPIC"], gemini = [prefix isEqual:@"VELA_GEMINI"],
             eleven = [prefix isEqual:@"VELA_ELEVENLABS"];
        if (!seconds || seconds > 120 || vx_len(path) > 8192 || vx_len(fields) > 16384 ||
            body.length > (media ? VWMediaBytes + 65536 : 1048576)) return vx_error("invalid HTTP size or timeout");
        NSDictionary *env = NSProcessInfo.processInfo.environment;
        NSString *kind = ai ? @"ai" : @"http";
        BOOL fake = VWIsFake(kind);
        NSString *base = fake ? @"https://fixture.invalid" : env[[prefix stringByAppendingString:@"_BASE"]];
        if (!base.length) return vx_error([NSString stringWithFormat:@"set %@_BASE", prefix].UTF8String);
        NSURL *url = endpoint(base, @(path));
        if (!url || vx_len(path) != strlen(path))
            return vx_error("expected an HTTPS base URL and a safe relative path");
        NSString *verb = @(method);
        if (![@[@"GET",@"POST",@"PUT",@"PATCH",@"DELETE",@"HEAD"] containsObject:verb] ||
            (([verb isEqual:@"GET"] || [verb isEqual:@"HEAD"]) && body.length)) return vx_error("invalid HTTP method or body");
        if ((ai || media) && (![verb isEqual:@"POST"] ||
                              !(media ? mediaRoute(prefix, path) : aiRoute(prefix, path, stream))))
            return vx_error("invalid AI route");
        NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:url];
        request.HTTPMethod = verb;
        request.timeoutInterval = seconds;
        if (body.length) request.HTTPBody = [NSData dataWithBytes:body.bytes length:body.length];
        if (!headers(request, fields, ai)) return vx_error("invalid or reserved HTTP header");
        if (traceparent.length && ![request valueForHTTPHeaderField:@"traceparent"])
            [request setValue:traceparent forHTTPHeaderField:@"traceparent"];
        if (stream) [request setValue:@"text/event-stream" forHTTPHeaderField:@"Accept"];
        if (fake) {
            NSString *logged = record ?: [[NSString alloc] initWithData:body encoding:NSUTF8StringEncoding];
            vx_result result = VWFakeHTTP(kind, verb, @(path), logged ?: @"");
            if (*result.error || !(mode & (VWModeStream | VWModeBinary))) return result;
            NSMutableDictionary *reply = [envelope(result) mutableCopy];
            if (!reply) return vx_error("invalid HTTP response");
            if (mode & VWModeBinary) {
                // The fake reply's UTF-8 text stands in for the binary body.
                reply[@"headers"] = @{@"content-type":@"application/octet-stream"};
                reply[@"body"] = [[reply[@"body"] dataUsingEncoding:NSUTF8StringEncoding] base64EncodedStringWithOptions:0];
                NSData *json = [NSJSONSerialization dataWithJSONObject:reply options:0 error:nil];
                return json ? vx_ok(json.bytes, json.length) : vx_error("invalid HTTP response");
            }
            if ([reply[@"status"] integerValue] != 200) return vx_error("expected a successful event stream");
            VWEventReader *reader = [VWEventReader new];
            [reader append:[reply[@"body"] dataUsingEncoding:NSUTF8StringEncoding]];
            [reader finish:NULL];
            return [reader open];
        }
        NSString *key = env[ai ? [prefix stringByAppendingString:@"_KEY"] : @"VELA_HTTP_TOKEN"];
        // Ollama has no credential of its own. Its optional key is for an
        // authenticating TLS proxy or a hosted endpoint.
        if (ai && !key.length && ![prefix isEqual:@"VELA_OLLAMA"])
            return vx_error([NSString stringWithFormat:@"set %@_KEY", prefix].UTF8String);
        // Production resolves a private root independently of the working directory.
        NSString *ca = env[[prefix stringByAppendingString:@"_CA"]];
        if (ca.length && VWProduction() && !ca.isAbsolutePath) return vx_error("expected an absolute HTTP CA path");
        if (key.length) {
            if ([key rangeOfString:@"[^!-~]" options:NSRegularExpressionSearch].location != NSNotFound)
                return vx_error("invalid HTTP credential");
            if (anthropic) {
                [request setValue:key forHTTPHeaderField:@"x-api-key"];
                [request setValue:@"2023-06-01" forHTTPHeaderField:@"anthropic-version"];
            } else if (gemini) {
                [request setValue:key forHTTPHeaderField:@"x-goog-api-key"];
            } else if (eleven) {
                [request setValue:key forHTTPHeaderField:@"xi-api-key"];
            } else {
                [request setValue:[@"Bearer " stringByAppendingString:key] forHTTPHeaderField:@"Authorization"];
            }
        }
        return VWSendHTTP(request, ca, seconds, mode);
    }
}

static vx_result text(const char *profile, const char *method, const char *path, const char *fields,
                      const char *body, uint64_t seconds, int mode) {
    @autoreleasepool {
        NSData *view = [NSData dataWithBytesNoCopy:(void *)body length:vx_len(body) freeWhenDone:NO];
        return perform(profile, method, path, fields, view, nil, seconds, mode, VWHeader(@"traceparent"));
    }
}

vx_result vx_ext_clientRequest(const char *profile, const char *method, const char *path, const char *fields,
                               const char *body, uint64_t seconds) {
    return text(profile, method, path, fields, body, seconds, 0);
}

// services_attachment.m supplies a binary body and a metadata-only fake.
vx_result VWAttachmentHTTP(const char *path, NSString *type, NSData *body, NSString *record) {
    NSData *json = [NSJSONSerialization dataWithJSONObject:@{@"Content-Type":type} options:0 error:NULL];
    vx_result fields = vx_ok(json.bytes, json.length);
    vx_result reply = perform("http", "POST", path, fields.value, body, record, 10, 0, VWHeader(@"traceparent"));
    vx_release(fields.value);
    return reply;
}

vx_result vx_ext_clientEvents(const char *profile, const char *method, const char *path, const char *fields,
                              const char *body, uint64_t seconds) {
    return text(profile, method, path, fields, body, seconds, VWModeStream);
}

// services_media.m supplies a complete body and a fake record without the
// uploaded bytes. The named profile supplies the base, key and trust root.
static vx_result media(const char *profile, const char *path, NSString *type, NSData *body, NSString *record,
                       int mode) {
    @autoreleasepool {
        NSData *json = [NSJSONSerialization dataWithJSONObject:@{@"Content-Type":type} options:0 error:nil];
        vx_result route = vx_ok(path, strlen(path)), fields = vx_ok(json.bytes, json.length);
        vx_result reply = perform(profile, "POST", route.value, fields.value, body, record, 120,
                                  VWModeMedia | mode, VWHeader(@"traceparent"));
        vx_release(route.value);
        vx_release(fields.value);
        return reply;
    }
}

vx_result VWMediaHTTP(const char *path, NSString *type, NSData *body, NSString *record, int mode) {
    return media("ai", path, type, body, record, mode);
}

vx_result VWGeminiImageHTTP(NSString *model, NSString *record) {
    NSString *path = [NSString stringWithFormat:@"/models/%@:generateContent", model];
    return media("gemini", path.UTF8String, @"application/json",
                 [record dataUsingEncoding:NSUTF8StringEncoding], record, 0);
}

// VELA_ELEVENLABS_BASE, _KEY and _CA, never the openai settings.
vx_result VWElevenHTTP(const char *path, NSString *type, NSData *body, NSString *record, int mode) {
    return media("elevenlabs", path, type, body, record, mode);
}

// GETs share the same configured origin but never share cookies or credentials
// with another profile. Preserve input order even if responses complete out of order.
vx_result vx_ext_clientPool(const char *paths, uint64_t seconds) {
    @autoreleasepool {
        if (vx_len(paths) > 65536) return vx_error("too many path bytes");
        NSArray *items = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:paths length:vx_len(paths)]
                                                        options:0 error:nil];
        if (![items isKindOfClass:NSArray.class] || !items.count || items.count > 8)
            return vx_error("expected 1 to 8 paths");
        for (id path in items) {
            if (![path isKindOfClass:NSString.class] || [path lengthOfBytesUsingEncoding:NSUTF8StringEncoding] != strlen([path UTF8String]))
                return vx_error("expected text paths");
        }
        NSMutableArray *rows = [NSMutableArray array];
        for (id ignored in items) { (void)ignored; [rows addObject:NSNull.null]; }
        // The worker's request context does not cross dispatch queue boundaries.
        NSString *traceparent = VWHeader(@"traceparent");
        void (^fetch)(size_t) = ^(size_t i) {
            @autoreleasepool {
                const char *path = [items[i] UTF8String];
                vx_result input = vx_ok(path, strlen(path)), fields = vx_ok("{}", 2);
                vx_result reply = perform("http", "GET", input.value, fields.value, nil, @"", seconds, 0, traceparent);
                vx_release(input.value);
                vx_release(fields.value);
                if (!*reply.error) {
                    NSData *bytes = [NSData dataWithBytes:reply.value length:vx_len(reply.value)];
                    @synchronized (rows) { rows[i] = bytes; }
                }
                vx_release(reply.value);
                vx_release(reply.error);
            }
        };
        if (VWIsFake(@"http")) {
            for (NSUInteger i = 0; i < items.count; ++i) fetch(i);
        } else {
            dispatch_apply(items.count, dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), fetch);
        }
        NSMutableData *out = [NSMutableData dataWithBytes:"[" length:1];
        for (NSData *row in rows) {
            if ((id)row == NSNull.null) return vx_error("HTTP pool request failed");
            if (out.length + row.length > 8388608) return vx_error("HTTP pool result too large");
            if (out.length > 1) [out appendBytes:"," length:1];
            [out appendData:row];
        }
        [out appendBytes:"]" length:1];
        return vx_ok(out.bytes, out.length);
    }
}

void vx_ext_httpDelay(uint64_t ms) {
    if (ms && ms <= 5000 && !VWIsFake(@"http")) [NSThread sleepForTimeInterval:ms / 1000.0];
}
