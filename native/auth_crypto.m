#import "auth_store.h"
#import "transport.h"
#import "auth_crypto.h"
#ifdef __linux__
#import <sodium.h>
#else
#import <dlfcn.h>
#endif

NSData *VAMac(NSData *key, NSString *text) {
    NSData *message = VWUTF8(text);
    NSMutableData *out = [NSMutableData dataWithLength:32];
    CCHmac(kCCHmacAlgSHA256, key.bytes, key.length, message.bytes, message.length, out.mutableBytes);
    return out;
}

// Every write uses the primary key. Previous keys are accepted for reading
// only, and never become a substitute for a missing or invalid primary key.
NSArray<NSData *> *VAKeys(NSString *domain) {
    const char *primary = getenv("VELA_APP_KEY");
    const char *previous = getenv("VELA_APP_PREVIOUS_KEYS");
    if (!primary || !*primary) return nil;
    NSMutableArray *keys = [NSMutableArray arrayWithObject:@(primary)];
    if (previous && *previous) [keys addObjectsFromArray:[@(previous) componentsSeparatedByString:@","]];
    NSMutableArray *derived = [NSMutableArray array];
    for (NSString *encoded in keys) {
        NSData *key = [[NSData alloc] initWithBase64EncodedString:encoded options:0];
        if (key.length != 32) return nil;
        [derived addObject:VAMac(key, domain)];
    }
    return derived;
}

static vx_result textResult(NSString *text) {
    return vx_ok(text.UTF8String, [text lengthOfBytesUsingEncoding:NSUTF8StringEncoding]);
}

// Accept one representation per component. Encoded separators can change
// routing across proxies, and a plus in a query decodes as a space.
static BOOL canonical(NSString *raw, BOOL path) {
    NSString *decoded = VWUnescape(raw);
    if (!decoded || [decoded rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location != NSNotFound)
        return NO;
    if (path && (!raw.length || [decoded isEqual:@"."] || [decoded isEqual:@".."] ||
                 [decoded containsString:@"/"] || [decoded containsString:@"\\"] || [decoded containsString:@"%"]))
        return NO;
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    return [raw isEqual:[decoded stringByAddingPercentEncodingWithAllowedCharacters:safe]];
}

static BOOL validTarget(NSString *target) {
    if (target.length > VWTargetLimit || ![target hasPrefix:@"/"]) return NO;
    NSArray *parts = [target componentsSeparatedByString:@"?"];
    if (parts.count > 2) return NO;
    if (![parts[0] isEqual:@"/"]) {
        for (NSString *segment in [[parts[0] substringFromIndex:1] componentsSeparatedByString:@"/"])
            if (!canonical(segment, YES)) return NO;
    }
    if (parts.count == 1) return YES;
    NSMutableSet *keys = [NSMutableSet set];
    for (NSString *pair in [parts[1] componentsSeparatedByString:@"&"]) {
        NSArray *kv = [pair componentsSeparatedByString:@"="];
        if (kv.count != 2 || !VWMatch(kv[0], @"[a-zA-Z0-9_-]+") || !canonical(kv[1], NO)) return NO;
        NSString *key = [kv[0] lowercaseString];
        if ([key isEqual:@"expires"] || [key isEqual:@"signature"] || [keys containsObject:key]) return NO;
        [keys addObject:key];
    }
    return keys.count <= 98;
}

// Include method, origin, exact path, ordered query bytes and expiration.
// Derive the public origin from the configured proxy, never forwarding headers.
static NSString *signedTarget(NSString *target, NSString *origin, uint64_t expires, NSData *key) {
    if (!key || !origin.length || !validTarget(target)) return nil;
    NSString *delimiter = [target containsString:@"?"] ? @"&" : @"?";
    NSString *timed = [NSString stringWithFormat:@"%@%@expires=%llu", target, delimiter, (unsigned long long)expires];
    NSString *input = [NSString stringWithFormat:@"GET\n%@\n%@", origin, timed];
    NSString *sig = [VAMac(key, input) base64EncodedStringWithOptions:0];
    sig = [sig stringByReplacingOccurrencesOfString:@"+" withString:@"-"];
    sig = [sig stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
    sig = [sig stringByReplacingOccurrencesOfString:@"=" withString:@""];
    NSString *result = [timed stringByAppendingFormat:@"&signature=%@", sig];
    return result.length <= VWTargetLimit ? result : nil;
}

static NSString *appOrigin(void) {
    if (VWOrigin() || VWProduction()) return VWOrigin();
    NSString *host = VWHeader(@"host").lowercaseString;
    return host.length ? [@"http://" stringByAppendingString:host] : nil;
}

vx_result vx_ext_signedUrl(const char *target, uint64_t seconds) {
    if (!seconds || seconds > 31536000) return vx_error("Invalid URL lifetime");
    NSString *origin = appOrigin();
    NSString *signedPath = signedTarget(@(target), origin, time(NULL) + seconds, VAKeys(@"vela-web/url/v1").firstObject);
    if (!signedPath) return vx_error("Invalid path, origin or signing key");
    return textResult([origin stringByAppendingString:signedPath]);
}

uint64_t vx_ext_authValidSignature(void) {
    VWRequest *r = VWCurrent();
    if (![r.method isEqual:@"GET"]) return 0;
    NSString *expires = r.query[@"expires"];
    if (!VWMatch(expires, @"[1-9][0-9]{0,10}") || expires.longLongValue <= time(NULL)) return 0;
    NSRange marker = [r.target rangeOfString:@"expires=" options:NSBackwardsSearch];
    if (marker.location == NSNotFound || marker.location < 2) return 0;
    NSString *target = [r.target substringToIndex:marker.location - 1];
    for (NSData *key in VAKeys(@"vela-web/url/v1")) {
        NSString *expected = signedTarget(target, appOrigin(), expires.longLongValue, key);
        if (!expected || strlen(expected.UTF8String) != strlen(r.target.UTF8String)) return 0;
        if (!timingsafe_bcmp(expected.UTF8String, r.target.UTF8String, strlen(expected.UTF8String))) return 1;
    }
    return 0;
}

typedef const unsigned char *Bytes;
typedef unsigned long long VABoxSize;
#ifdef __linux__
// The Linux binary links the distribution's libsodium directly.
#define seal crypto_aead_xchacha20poly1305_ietf_encrypt
#define openBox crypto_aead_xchacha20poly1305_ietf_decrypt
static BOOL sodium(void) {
    return sodium_init() >= 0;
}
#else
// This optional adapter loads only the installed Homebrew library. A missing
// library fails explicitly, with no fallback encryption format.
static int (*seal)(unsigned char *, VABoxSize *, Bytes, VABoxSize, Bytes, VABoxSize, Bytes, Bytes, Bytes);
static int (*openBox)(unsigned char *, VABoxSize *, unsigned char *, Bytes, VABoxSize, Bytes, VABoxSize, Bytes, Bytes);

static BOOL sodium(void) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{
        void *lib = dlopen("/opt/homebrew/opt/libsodium/lib/libsodium.dylib", RTLD_LOCAL | RTLD_NOW);
        if (!lib) return;
        int (*initialize)(void) = dlsym(lib, "sodium_init");
        seal = dlsym(lib, "crypto_aead_xchacha20poly1305_ietf_encrypt");
        openBox = dlsym(lib, "crypto_aead_xchacha20poly1305_ietf_decrypt");
        ready = initialize && seal && openBox && initialize() >= 0;
    });
    return ready;
}
#endif

enum { Nonce = 24, Tag = 16, MaxBytes = 1024 * 1024 };

static vx_result cipher(const char *input, const char *purpose, BOOL decrypt, NSString *domain) {
    if (!*purpose || strlen(purpose) > 256) return vx_error("Expected a purpose of 1 to 256 bytes");
    NSArray<NSData *> *keys = VAKeys(domain);
    if (!keys.count) return vx_error("Expected a valid VELA_APP_KEY and previous keys");
    if (!sodium()) return vx_error("Encryption requires libsodium with XChaCha20-Poly1305 support");
    NSData *context = VWUTF8(@(purpose));
    VABoxSize length = 0;
    if (!decrypt) {
        size_t size = strlen(input);
        if (size > MaxBytes) return vx_error("Expected at most 1 MiB");
        NSMutableData *data = [NSMutableData dataWithLength:Nonce + size + Tag];
        unsigned char *nonce = data.mutableBytes;
        arc4random_buf(nonce, Nonce);
        if (seal(nonce + Nonce, &length, (Bytes)input, size, context.bytes, context.length,
                 NULL, nonce, keys.firstObject.bytes) || length != size + Tag) return vx_error("Encryption unavailable");
        return textResult([@"v1." stringByAppendingString:[data base64EncodedStringWithOptions:0]]);
    }
    if (strncmp(input, "v1.", 3) || strlen(input) > 2 * MaxBytes) return vx_error("Invalid ciphertext");
    NSString *encoded = @(input + 3);
    NSData *data = [[NSData alloc] initWithBase64EncodedString:encoded options:0];
    if (data.length < Nonce + Tag || data.length > Nonce + MaxBytes + Tag ||
        ![encoded isEqual:[data base64EncodedStringWithOptions:0]]) return vx_error("Invalid ciphertext");
    const unsigned char *nonce = data.bytes;
    NSMutableData *plain = [NSMutableData dataWithLength:data.length - Nonce - Tag + 1];
    for (NSData *key in keys) {
        if (openBox(plain.mutableBytes, &length, NULL, nonce + Nonce, data.length - Nonce,
                    context.bytes, context.length, nonce, key.bytes)) continue;
        plain.length = length;
        NSString *text = VWDecode(plain);
        return text ? textResult(text) : vx_error("Invalid plaintext");
    }
    return vx_error("Invalid ciphertext");
}

vx_result vx_ext_authCipher(const char *input, const char *purpose, uint64_t decrypt) {
    return cipher(input, purpose, decrypt, @"vela-web/xchacha20-poly1305/v1");
}

vx_result VACookieCipher(const char *input, const char *name, BOOL decrypt) {
    return cipher(input, name, decrypt, @"vela-web/private-cookie/v1");
}

vx_result VASlackCipher(const char *input, const char *job, BOOL decrypt) {
    return cipher(input, job, decrypt, @"vela-web/slack-response/v1");
}
