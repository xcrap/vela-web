#import "auth_store.h"

// The app's convenience cookies are always host-only. Session cookies are
// managed separately so a preference cannot replace an authentication token.
static BOOL cookieName(NSString *key) {
    if (!key.length || key.length > 64 || [key hasPrefix:@"vela_session_"] ||
        [key hasPrefix:@"__Host-"] || [key hasPrefix:@"__Secure-"]) return NO;
    return strspn(key.UTF8String, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
        == strlen(key.UTF8String);
}

static vx_result readCookie(const char *name) {
    NSString *key = @(name);
    if (!cookieName(key)) return vx_error("Invalid cookie name");
    NSString *start = [key stringByAppendingString:@"="];
    NSString *value = nil;
    for (NSString *pair in [VWHeader(@"cookie") componentsSeparatedByString:@";"]) {
        NSString *entry = [pair stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (![entry hasPrefix:start]) continue;
        if (value) return vx_error("Duplicate cookie");
        value = [entry substringFromIndex:start.length].stringByRemovingPercentEncoding;
        if (!value || [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding] != strlen(value.UTF8String))
            return vx_error("Invalid cookie");
    }
    if (!value) return vx_error("Missing cookie");
    return vx_ok(value.UTF8String, [value lengthOfBytesUsingEncoding:NSUTF8StringEncoding]);
}

static vx_result writeCookie(const char *name, const char *input, uint64_t seconds) {
    NSString *key = @(name);
    if (!cookieName(key) || seconds > 31536000) return vx_error("Invalid cookie name or age");
    NSCharacterSet *plain = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    NSString *value = [@(input) stringByAddingPercentEncodingWithAllowedCharacters:plain];
    if (value.length > 3800) return vx_error("Cookie is too large");
    VWSetHeader(@"Set-Cookie", [NSString stringWithFormat:
        @"%@=%@; Max-Age=%llu; Path=/; HttpOnly; SameSite=Lax%@", key, value, seconds,
        VWProduction() ? @"; Secure" : @""]);
    return vx_ok("", 0);
}

// Keep expiry inside the authenticated data so replaying a browser cookie
// after its advertised Max-Age cannot extend its lifetime.
static vx_result protect(const char *name, const char *text, uint64_t seconds, uint64_t encrypted) {
    if (!cookieName(@(name)) || !seconds || seconds > 31536000 || strlen(text) > 3800)
        return vx_error("Invalid cookie");
    NSString *payload = [NSString stringWithFormat:@"%llu.%@", time(NULL) + seconds, @(text)];
    if (encrypted) return VACookieCipher(payload.UTF8String, name, NO);
    NSData *key = VAKeys([@"vela-web/signed-cookie/v1/" stringByAppendingString:@(name)]).firstObject;
    if (!key) return vx_error("Invalid signing key");
    NSString *tag = [VAMac(key, payload) base64EncodedStringWithOptions:0];
    NSString *signedValue = [NSString stringWithFormat:@"s1.%@.%@", tag, payload];
    return vx_ok(signedValue.UTF8String, [signedValue lengthOfBytesUsingEncoding:NSUTF8StringEncoding]);
}

static vx_result openProtected(const char *name, const char *input, uint64_t encrypted) {
    if (!cookieName(@(name)) || strlen(input) > 3800) return vx_error("Invalid cookie");
    NSString *payload = nil;
    if (encrypted) {
        vx_result opened = VACookieCipher(input, name, YES);
        if (*opened.error) return opened;
        payload = [NSString stringWithUTF8String:opened.value];
        vx_release(opened.value);
        vx_release(opened.error);
    } else {
        NSString *raw = @(input);
        if (![raw hasPrefix:@"s1."] || raw.length < 49 || [raw characterAtIndex:47] != '.')
            return vx_error("Invalid cookie");
        NSString *tag = [raw substringWithRange:NSMakeRange(3, 44)];
        NSString *candidate = [raw substringFromIndex:48];
        for (NSData *key in VAKeys([@"vela-web/signed-cookie/v1/" stringByAppendingString:@(name)])) {
            NSString *expected = [VAMac(key, candidate) base64EncodedStringWithOptions:0];
            if (strlen(tag.UTF8String) == 44 && !timingsafe_bcmp(expected.UTF8String, tag.UTF8String, 44)) {
                payload = candidate;
                break;
            }
        }
    }
    if (!payload) return vx_error("Invalid cookie");
    NSRange split = [payload rangeOfString:@"."];
    if (split.location == NSNotFound || [payload substringToIndex:split.location].longLongValue <= time(NULL))
        return vx_error("Expired cookie");
    NSString *text = [payload substringFromIndex:NSMaxRange(split)];
    return vx_ok(text.UTF8String, [text lengthOfBytesUsingEncoding:NSUTF8StringEncoding]);
}


// Forward failures without consuming their owned strings. On success the
// outer result owns a fresh copy, so release both words of the intermediate.
vx_result vx_ext_authSetProtected(const char *name, const char *input, uint64_t seconds, uint64_t encrypted) {
    if (!seconds) return writeCookie(name, "", 0);
    vx_result value = protect(name, input, seconds, encrypted);
    if (*value.error) return value;
    vx_result result = writeCookie(name, value.value, seconds);
    vx_release(value.value);
    vx_release(value.error);
    return result;
}

vx_result vx_ext_authReadProtected(const char *name, uint64_t encrypted) {
    vx_result value = readCookie(name);
    if (*value.error) return value;
    vx_result result = openProtected(name, value.value, encrypted);
    vx_release(value.value);
    vx_release(value.error);
    return result;
}

vx_result vx_ext_cookie(const char *name) {
    return VWProduction() ? vx_ext_authReadProtected(name, 1) : readCookie(name);
}

vx_result vx_ext_setCookie(const char *name, const char *input, uint64_t seconds) {
    return VWProduction() ? vx_ext_authSetProtected(name, input, seconds, 1) : writeCookie(name, input, seconds);
}
