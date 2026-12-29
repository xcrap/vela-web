#import "transport.h"
#import "services_curl.h"

// OpenAI and Gemini image generation plus OpenAI and ElevenLabs speech synthesis and
// transcription over the shared verified HTTPS client. media.vel checks typed options. This file bounds the
// input, builds the upload and verifies provider output before Vela sees it.
// Errors never include a provider body, which can echo input or account data.

static id parse(NSData *data) {
    return data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
}

static vx_result textResult(NSString *value) {
    NSData *utf8 = [value dataUsingEncoding:NSUTF8StringEncoding];
    if (!utf8 || (utf8.length && memchr(utf8.bytes, 0, utf8.length))) return vx_error("invalid media text");
    return vx_ok(utf8.bytes, utf8.length);
}

// Standard padded base64 without whitespace, up to 16 MiB decoded. Comparing the
// re-encoding rejects alternate spellings, so exactly these bytes are used.
static NSData *decode(NSString *text) {
    if (!text.length || text.length > (VWMediaBytes + 2) / 3 * 4) return nil;
    NSData *bytes = [[NSData alloc] initWithBase64EncodedString:text options:0];
    return bytes.length <= VWMediaBytes && [[bytes base64EncodedStringWithOptions:0] isEqual:text] ? bytes : nil;
}

// media.vel builds one bounded JSON object for images and speech.
static NSString *payloadOf(const char *payload) {
    NSData *data = [NSData dataWithBytes:payload length:vx_len(payload)];
    if (data.length > 262144 || ![parse(data) isKindOfClass:NSDictionary.class]) return nil;
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
}

// Accept a 2xx envelope from the client. Other statuses report only the code.
static vx_result finish(vx_result sent, vx_result (^accept)(NSString *body, NSDictionary *headers)) {
    if (*sent.error) return sent;
    NSDictionary *reply = parse([NSData dataWithBytes:sent.value length:vx_len(sent.value)]);
    vx_release(sent.value);
    if (![reply isKindOfClass:NSDictionary.class] || ![reply[@"body"] isKindOfClass:NSString.class] ||
        ![reply[@"headers"] isKindOfClass:NSDictionary.class]) return vx_error("invalid HTTP response");
    NSInteger status = [reply[@"status"] integerValue];
    if (status < 200 || status > 299)
        return vx_error([NSString stringWithFormat:@"HTTP status %ld", (long)status].UTF8String);
    return accept(reply[@"body"], reply[@"headers"]);
}

static NSString *imageType(NSData *bytes) {
    const unsigned char *b = bytes.bytes;
    NSUInteger n = bytes.length;
    if (n >= 8 && !memcmp(b, "\x89PNG\r\n\x1a\n", 8)) return @"image/png";
    if (n >= 3 && !memcmp(b, "\xff\xd8\xff", 3)) return @"image/jpeg";
    if (n >= 12 && !memcmp(b, "RIFF", 4) && !memcmp(b + 8, "WEBP", 4)) return @"image/webp";
    return nil;
}

// Only inline base64 is accepted, so an image URL is never fetched.
vx_result vx_ext_mediaImage(const char *payload) {
    @autoreleasepool {
        NSString *record = payloadOf(payload);
        if (!record) return vx_error("expected a JSON media request");
        vx_result sent = VWMediaHTTP("/images/generations", @"application/json",
                                     [record dataUsingEncoding:NSUTF8StringEncoding], record, 0);
        return finish(sent, ^vx_result(NSString *body, NSDictionary *headers) {
            NSDictionary *reply = parse([body dataUsingEncoding:NSUTF8StringEncoding]);
            NSArray *items = [reply isKindOfClass:NSDictionary.class] ? reply[@"data"] : nil;
            NSDictionary *item = [items isKindOfClass:NSArray.class] && items.count == 1 ? items[0] : nil;
            if (![item isKindOfClass:NSDictionary.class]) return vx_error("expected one generated image");
            NSString *encoded = item[@"b64_json"], *revised = item[@"revised_prompt"];
            NSString *mime = [encoded isKindOfClass:NSString.class] ? imageType(decode(encoded)) : nil;
            if (!mime) return vx_error("expected a base64 PNG, JPEG or WebP image");
            NSDictionary *image = @{@"base64":encoded, @"mime":mime,
                                    @"revisedPrompt":[revised isKindOfClass:NSString.class] ? revised : @""};
            NSData *json = [NSJSONSerialization dataWithJSONObject:image options:0 error:nil];
            return json ? vx_ok(json.bytes, json.length) : vx_error("invalid image response");
        });
    }
}

vx_result VWGeminiImageHTTP(NSString *model, NSString *record);

// Gemini can return preview images marked as thoughts. Only expose one
// visible, completed, inline image. Never return text, signatures or URLs.
static vx_result geminiImage(NSDictionary *reply) {
    if (![reply isKindOfClass:NSDictionary.class] || reply[@"error"])
        return vx_error("invalid Gemini image response");
    NSDictionary *feedback = reply[@"promptFeedback"];
    if (feedback && (![feedback isKindOfClass:NSDictionary.class] || feedback[@"blockReason"]))
        return vx_error("Gemini image request blocked");
    NSArray *candidates = reply[@"candidates"];
    NSDictionary *candidate = [candidates isKindOfClass:NSArray.class] && candidates.count == 1 ? candidates[0] : nil;
    if (![candidate isKindOfClass:NSDictionary.class] || ![@"STOP" isEqual:candidate[@"finishReason"]])
        return vx_error("expected one complete Gemini image candidate");
    NSDictionary *content = candidate[@"content"];
    NSArray *parts = [content isKindOfClass:NSDictionary.class] ? content[@"parts"] : nil;
    if (![parts isKindOfClass:NSArray.class] || !parts.count || parts.count > 32)
        return vx_error("invalid Gemini image parts");
    NSDictionary *image = nil;
    for (NSDictionary *part in parts) {
        if (![part isKindOfClass:NSDictionary.class]) return vx_error("invalid Gemini image part");
        NSNumber *thought = part[@"thought"];
        if (thought && (![thought isKindOfClass:NSNumber.class] ||
                        CFGetTypeID((__bridge CFTypeRef)thought) != CFBooleanGetTypeID()))
            return vx_error("invalid Gemini thought flag");
        if (thought.boolValue) continue;
        if (part[@"fileData"]) return vx_error("expected an inline Gemini image");
        if (!part[@"inlineData"] && [part[@"text"] isKindOfClass:NSString.class]) continue;
        if (image || part[@"text"] || ![part[@"inlineData"] isKindOfClass:NSDictionary.class])
            return vx_error("expected one inline Gemini image");
        image = part[@"inlineData"];
    }
    if (!image) return vx_error("missing Gemini image");
    NSString *encoded = image[@"data"], *mime = image[@"mimeType"];
    NSString *actual = [encoded isKindOfClass:NSString.class] ? imageType(decode(encoded)) : nil;
    if ([@"image/jpg" isEqual:mime]) mime = @"image/jpeg";
    if (!actual || ![actual isEqual:mime]) return vx_error("expected a matching base64 PNG, JPEG or WebP image");
    NSData *json = [NSJSONSerialization dataWithJSONObject:@{@"base64":encoded, @"mime":actual} options:0 error:nil];
    return json ? vx_ok(json.bytes, json.length) : vx_error("invalid Gemini image");
}

vx_result vx_ext_mediaGeminiImage(const char *model, const char *payload) {
    @autoreleasepool {
        if (!vx_len(model) || vx_len(model) > 128 || vx_len(model) != strlen(model) ||
            !VWMatch(@(model), @"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"))
            return vx_error("invalid Gemini image model");
        NSString *record = payloadOf(payload);
        if (!record) return vx_error("expected a JSON media request");
        return finish(VWGeminiImageHTTP(@(model), record), ^vx_result(NSString *body, NSDictionary *headers) {
            return geminiImage(parse([body dataUsingEncoding:NSUTF8StringEncoding]));
        });
    }
}

static BOOL audioResponse(NSString *type) {
    if (![type isKindOfClass:NSString.class]) return NO;
    NSString *mime = [[type componentsSeparatedByString:@";"].firstObject
                      stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet].lowercaseString;
    if ([mime isEqual:@"application/octet-stream"]) return YES;
    if (![mime hasPrefix:@"audio/"] || mime.length <= 6) return NO;
    NSCharacterSet *valid = [NSCharacterSet characterSetWithCharactersInString:@"abcdefghijklmnopqrstuvwxyz0123456789!#$&^_.+-"];
    return [[mime substringFromIndex:6] rangeOfCharacterFromSet:valid.invertedSet].location == NSNotFound;
}

// The client returns the audio file as base64. A JSON or text reply is an
// error document even with a 2xx status.
vx_result vx_ext_mediaSpeech(const char *payload) {
    @autoreleasepool {
        NSString *record = payloadOf(payload);
        if (!record) return vx_error("expected a JSON media request");
        vx_result sent = VWMediaHTTP("/audio/speech", @"application/json",
                                     [record dataUsingEncoding:NSUTF8StringEncoding], record, VWModeBinary);
        return finish(sent, ^vx_result(NSString *body, NSDictionary *headers) {
            if (!body.length || !audioResponse(headers[@"content-type"]))
                return vx_error("expected an audio response");
            return textResult(body);
        });
    }
}

// Upload formats accepted by the transcription endpoint. The provider sees a
// fixed file name, never an application path or user-supplied name.
static NSString *audioType(NSString *format) {
    return format ? @{@"flac":@"audio/flac", @"m4a":@"audio/mp4", @"mp3":@"audio/mpeg", @"mp4":@"audio/mp4",
                      @"mpeg":@"audio/mpeg", @"mpga":@"audio/mpeg", @"ogg":@"audio/ogg", @"wav":@"audio/wav",
                      @"webm":@"audio/webm"}[format] : nil;
}

static NSString *fieldOf(const char *value) {
    return vx_len(value) == strlen(value) && vx_len(value) <= 4096 ? @(value) : nil;
}

static void part(NSMutableData *body, NSString *boundary, NSString *name, NSString *extra, NSData *value) {
    NSString *head = [NSString stringWithFormat:@"--%@\r\nContent-Disposition: form-data; name=\"%@\"%@\r\n\r\n",
                      boundary, name, extra];
    [body appendData:[head dataUsingEncoding:NSUTF8StringEncoding]];
    [body appendData:value];
    [body appendBytes:"\r\n" length:2];
}

// A random 128-bit boundary cannot be chosen by the caller or the audio. The
// first field is the required model; other empty fields are omitted.
typedef vx_result (*VWSend)(const char *path, NSString *type, NSData *body, NSString *record, int mode);

static vx_result upload(VWSend send, const char *path, const char *format, const char *audio, NSArray *names,
                        const char **values, BOOL json) {
    @autoreleasepool {
        NSString *kind = fieldOf(format), *type = audioType(kind);
        if (!type) return vx_error("unsupported audio format");
        if (vx_len(audio) > (VWMediaBytes + 2) / 3 * 4) return vx_error("audio exceeds 16 MiB");
        NSString *encoded = [[NSString alloc] initWithBytes:audio length:vx_len(audio) encoding:NSASCIIStringEncoding];
        NSData *bytes = decode(encoded);
        if (!bytes) return vx_error("expected base64 audio");
        NSString *boundary = [@"vela-" stringByAppendingString:
                              [VWUUID() stringByReplacingOccurrencesOfString:@"-" withString:@""]];
        NSMutableData *body = [NSMutableData data];
        NSMutableDictionary *summary = [NSMutableDictionary dictionary];
        for (NSUInteger i = 0; i < names.count; ++i) {
            NSString *value = fieldOf(values[i]);
            if (!value || (!i && !value.length)) return vx_error("invalid transcription field");
            if (!value.length) continue;
            summary[names[i]] = value;
            part(body, boundary, names[i], @"", [value dataUsingEncoding:NSUTF8StringEncoding]);
        }
        if (json) part(body, boundary, @"response_format", @"", [@"json" dataUsingEncoding:NSUTF8StringEncoding]);
        NSString *file = [@"audio." stringByAppendingString:kind];
        part(body, boundary, @"file", [NSString stringWithFormat:@"; filename=\"%@\"\r\nContent-Type: %@", file, type], bytes);
        [body appendData:[[NSString stringWithFormat:@"--%@--\r\n", boundary] dataUsingEncoding:NSUTF8StringEncoding]];
        // A fake records the fields and upload size, never the audio itself.
        summary[@"file"] = @{@"name":file, @"type":type, @"bytes":@(bytes.length)};
        NSData *json = [NSJSONSerialization dataWithJSONObject:summary options:0 error:nil];
        NSString *record = json ? [[NSString alloc] initWithData:json encoding:NSUTF8StringEncoding] : nil;
        if (!record) return vx_error("invalid transcription field");
        vx_result sent = send(path, [@"multipart/form-data; boundary=" stringByAppendingString:boundary], body,
                              record, 0);
        return finish(sent, ^vx_result(NSString *reply, NSDictionary *headers) {
            return textResult(reply);
        });
    }
}

vx_result vx_ext_mediaTranscribe(const char *model, const char *format, const char *audio,
                                 const char *language, const char *prompt, const char *temperature) {
    const char *values[] = {model, language, prompt, temperature};
    return upload(VWMediaHTTP, "/audio/transcriptions", format, audio,
                  @[@"model", @"language", @"prompt", @"temperature"], values, YES);
}

// ElevenLabs uses its own profile (services_http.m) with the xi-api-key header.
vx_result VWElevenHTTP(const char *path, NSString *type, NSData *body, NSString *record, int mode);

// POST /v1/text-to-speech/{voice_id}?output_format=FORMAT. The route check in
// services_http.m also matches the complete path against the known formats.
vx_result vx_ext_mediaElevenSpeech(const char *voice, const char *format, const char *payload) {
    @autoreleasepool {
        NSString *name = fieldOf(voice), *kind = fieldOf(format), *record = payloadOf(payload);
        if (!VWMatch(name, @"[A-Za-z0-9]{1,64}")) return vx_error("invalid ElevenLabs voice");
        if (!VWMatch(kind, @"[a-z0-9_]{1,32}")) return vx_error("unsupported speech format");
        if (!record) return vx_error("expected a JSON media request");
        NSString *path = [NSString stringWithFormat:@"/v1/text-to-speech/%@?output_format=%@", name, kind];
        vx_result sent = VWElevenHTTP(path.UTF8String, @"application/json",
                                      [record dataUsingEncoding:NSUTF8StringEncoding], record, VWModeBinary);
        return finish(sent, ^vx_result(NSString *body, NSDictionary *headers) {
            if (!body.length || !audioResponse(headers[@"content-type"]))
                return vx_error("expected an audio response");
            return textResult(body);
        });
    }
}

// POST /v1/speech-to-text with model_id and file. The JSON reply carries text.
vx_result vx_ext_mediaElevenTranscribe(const char *model, const char *format, const char *audio,
                                       const char *language, const char *diarize, const char *events) {
    const char *values[] = {model, language, diarize, events};
    return upload(VWElevenHTTP, "/v1/speech-to-text", format, audio,
                  @[@"model_id", @"language_code", @"diarize", @"tag_audio_events"], values, NO);
}
