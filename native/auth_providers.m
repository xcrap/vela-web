#import "auth_store.h"
#import "transport.h"
#import <curl/curl.h>
#import <time.h>

static NSArray<NSString *> *listed(void) {
    NSMutableArray *named = [NSMutableArray array];
    NSString *extra = NSProcessInfo.processInfo.environment[@"VELA_OAUTH_PROVIDERS"];
    for (NSString *name in [extra componentsSeparatedByString:@","]) {
        if (VWMatch(name, @"[a-z][a-z0-9_]{0,30}")) [named addObject:name];
    }
    return named;
}

static NSArray<NSString *> *names(void) {
    NSMutableOrderedSet *configured = [NSMutableOrderedSet orderedSetWithArray:
        @[@"google", @"github", @"github_enterprise", @"microsoft", @"gitlab", @"bitbucket", @"discord",
          @"linkedin", @"custom"]];
    [configured addObjectsFromArray:listed()];
    return configured.array;
}

static NSString *setting(NSString *provider, NSString *key) {
    NSString *name = [NSString stringWithFormat:@"VELA_OAUTH_%@_%@", provider.uppercaseString, key];
    return NSProcessInfo.processInfo.environment[name];
}

static BOOL validPath(NSString *path) {
    if (!VWMatch(path, @"/[A-Za-z0-9._/-]+") || [path containsString:@"//"]) return NO;
    NSArray *parts = [path componentsSeparatedByString:@"/"];
    return ![parts containsObject:@"."] && ![parts containsObject:@".."];
}

// An HTTPS origin, or the loopback HTTP fixture when VELA_ENV=testing.
static BOOL allowed(NSString *url, BOOL testing) {
    return VWMatch(url, @"https://[a-z0-9.-]+(?::[0-9]{1,5})?") ||
           (testing && VWMatch(url, @"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}"));
}

// An allowed origin and a plain path. Queries, fragments and user info never match.
static BOOL endpoint(NSString *url, BOOL testing) {
    if (url.length <= 8) return NO;
    NSUInteger slash = [url rangeOfString:@"/" options:0 range:NSMakeRange(8, url.length - 8)].location;
    return slash != NSNotFound && allowed([url substringToIndex:slash], testing) &&
           validPath([url substringFromIndex:slash]);
}

// Pinned vendor endpoints. "kind" is the documented JSON type of the stable
// account ID: a positive integer, a decimal snowflake string, a braced UUID or
// opaque text. "verified" names the flag that proves an address, on the
// profile or on the single primary entry of the "emails" list, and "mail" is
// the scope that grants it. Vendors without such a flag cannot map addresses.
// LinkedIn's web flow has no PKCE, so state and the client secret bind it.
static NSDictionary *vendor(NSString *provider) {
    static NSDictionary *table;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        table = @{
            @"google":@{@"authorize":@"https://accounts.google.com/o/oauth2/v2/auth",
                        @"token":@"https://oauth2.googleapis.com/token",
                        @"profile":@"https://openidconnect.googleapis.com/v1/userinfo",
                        @"subject":@"sub", @"kind":@"text", @"scope":@"openid profile", @"label":@"Google",
                        @"verified":@"email_verified", @"mail":@"email"},
            @"github":@{@"authorize":@"https://github.com/login/oauth/authorize",
                        @"token":@"https://github.com/login/oauth/access_token",
                        @"profile":@"https://api.github.com/user",
                        @"emails":@"https://api.github.com/user/emails", @"primary":@"primary",
                        @"verified":@"verified", @"mail":@"user:email",
                        @"subject":@"id", @"kind":@"integer", @"scope":@"read:user", @"label":@"GitHub"},
            @"microsoft":@{@"authorize":@"https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                           @"token":@"https://login.microsoftonline.com/common/oauth2/v2.0/token",
                           @"profile":@"https://graph.microsoft.com/v1.0/me",
                           @"subject":@"id", @"kind":@"text", @"scope":@"User.Read", @"label":@"Microsoft"},
            @"gitlab":@{@"authorize":@"https://gitlab.com/oauth/authorize",
                        @"token":@"https://gitlab.com/oauth/token",
                        @"profile":@"https://gitlab.com/api/v4/user",
                        @"subject":@"id", @"kind":@"integer", @"scope":@"read_user", @"label":@"GitLab"},
            @"bitbucket":@{@"authorize":@"https://bitbucket.org/site/oauth2/authorize",
                           @"token":@"https://bitbucket.org/site/oauth2/access_token",
                           @"profile":@"https://api.bitbucket.org/2.0/user",
                           @"emails":@"https://api.bitbucket.org/2.0/user/emails", @"list":@"values",
                           @"primary":@"is_primary", @"verified":@"is_confirmed", @"mail":@"email",
                           @"subject":@"uuid", @"kind":@"uuid", @"scope":@"account", @"label":@"Bitbucket",
                           @"basic":@YES},
            @"discord":@{@"authorize":@"https://discord.com/oauth2/authorize",
                         @"token":@"https://discord.com/api/v10/oauth2/token",
                         @"profile":@"https://discord.com/api/v10/users/@me",
                         @"subject":@"id", @"kind":@"snowflake", @"scope":@"identify", @"label":@"Discord",
                         @"verified":@"verified", @"mail":@"email"},
            @"linkedin":@{@"authorize":@"https://www.linkedin.com/oauth/v2/authorization",
                          @"token":@"https://www.linkedin.com/oauth/v2/accessToken",
                          @"profile":@"https://api.linkedin.com/v2/userinfo",
                          @"subject":@"sub", @"kind":@"text", @"scope":@"openid profile",
                          @"label":@"LinkedIn", @"pkce":@NO, @"verified":@"email_verified", @"mail":@"email"},
        };
    });
    return table[provider];
}

// Only the isolated test fixture may move a vendor, and only to loopback.
// Paths, scope and subject typing stay pinned. Any other URL setting disables
// the provider instead of sending its client secret to an unintended host.
static NSMutableDictionary *relocate(NSDictionary *pinned, NSString *base, BOOL loopback) {
    if (!base.length) return [pinned mutableCopy];
    if (!loopback) return nil;
    NSMutableDictionary *local = [pinned mutableCopy];
    for (NSString *key in @[@"authorize", @"token", @"profile", @"emails"]) {
        NSString *url = pinned[key];
        if (!url) continue;
        NSUInteger path = [url rangeOfString:@"/" options:0 range:NSMakeRange(8, url.length - 8)].location;
        local[key] = [base stringByAppendingString:[url substringFromIndex:path]];
    }
    return local;
}

// GitHub Enterprise Server serves its API under /api/v3 on the web host, and
// GHE.com names a separate API origin. Account IDs are scoped to the API that
// returned them, so github.com and other enterprises never share a namespace.
static NSMutableDictionary *enterprise(NSString *base, NSString *api, BOOL testing) {
    api = api ?: [base stringByAppendingString:@"/api/v3"];
    if (!allowed(base, testing) || !(allowed(api, testing) || endpoint(api, testing))) return nil;
    NSMutableDictionary *config = [vendor(@"github") mutableCopy];
    config[@"authorize"] = [base stringByAppendingString:@"/login/oauth/authorize"];
    config[@"token"] = [base stringByAppendingString:@"/login/oauth/access_token"];
    config[@"profile"] = [api stringByAppendingString:@"/user"];
    config[@"emails"] = [api stringByAppendingString:@"/user/emails"];
    config[@"label"] = @"GitHub Enterprise";
    config[@"issuer"] = [@"github:" stringByAppendingString:api];
    return config;
}

// Custom and named providers use paths on one origin, or an OpenID issuer
// with each endpoint spelled out because real providers often split hosts.
// Nothing is discovered at runtime. The namespace is the origin or issuer.
static NSMutableDictionary *configured(NSString *provider, BOOL testing) {
    NSString *base = setting(provider, @"URL"), *issuer = setting(provider, @"ISSUER");
    NSMutableDictionary *config;
    if (issuer.length) {
        NSString *authorize = setting(provider, @"AUTHORIZE_URL"), *token = setting(provider, @"TOKEN_URL");
        NSString *profile = setting(provider, @"USERINFO_URL");
        // Some issuers publish a trailing slash. The namespace keeps it verbatim.
        NSString *trimmed = [issuer hasSuffix:@"/"] ? [issuer substringToIndex:issuer.length - 1] : issuer;
        if (base.length || !(allowed(trimmed, testing) || endpoint(trimmed, testing)) || !endpoint(authorize, testing) ||
            !endpoint(token, testing) || !endpoint(profile, testing)) return nil;
        config = [@{@"authorize":authorize, @"token":token, @"profile":profile} mutableCopy];
    } else {
        NSString *authorize = setting(provider, @"AUTHORIZE_PATH") ?: @"/authorize";
        NSString *token = setting(provider, @"TOKEN_PATH") ?: @"/token";
        NSString *profile = setting(provider, @"PROFILE_PATH") ?: @"/userinfo";
        if (!allowed(base, testing) || !validPath(authorize) || !validPath(token) || !validPath(profile)) return nil;
        config = [@{@"authorize":[base stringByAppendingString:authorize], @"token":[base stringByAppendingString:token],
                    @"profile":[base stringByAppendingString:profile]} mutableCopy];
        issuer = base;
    }
    NSString *sub = setting(provider, @"SUBJECT") ?: @"sub", *scope = setting(provider, @"SCOPE");
    NSString *method = setting(provider, @"TOKEN_AUTH") ?: @"client_secret_post";
    // Address claims skip the verified check. IDENTITY=email maps them safely.
    NSArray *addresses = @[@"email", @"mail", @"email_address", @"emailaddress", @"upn", @"preferred_username",
                           @"unique_name"];
    if (!VWMatch(sub, @"[A-Za-z0-9_-]+") || [addresses containsObject:sub.lowercaseString] ||
        (scope && !VWMatch(scope, @"[ -~]+")) ||
        ![@[@"client_secret_post", @"client_secret_basic"] containsObject:method]) return nil;
    config[@"subject"] = sub;
    config[@"scope"] = scope ?: @"openid profile";
    if (!scope) config[@"mail"] = @"email";
    config[@"verified"] = @"email_verified";
    config[@"basic"] = @([method isEqual:@"client_secret_basic"]);
    config[@"issuer"] = [provider isEqual:@"custom"] ? issuer : [NSString stringWithFormat:@"%@:%@", provider, issuer];
    return config;
}

static BOOL authority(NSString *path) {
    if (!path.isAbsolutePath) return NO;
    NSString *pem = [NSString stringWithContentsOfFile:path encoding:NSASCIIStringEncoding error:NULL];
    return [pem containsString:@"-----BEGIN CERTIFICATE-----"];
}

// Credentials and provider hosts come from trusted startup configuration.
// Restrict custom HTTP endpoints to the isolated loopback test fixture.
static NSMutableDictionary *endpoints(NSString *provider) {
    BOOL testing = [NSProcessInfo.processInfo.environment[@"VELA_ENV"] isEqual:@"testing"];
    NSString *base = setting(provider, @"URL");
    BOOL loopback = testing && VWMatch(base, @"https?://127[.]0[.]0[.]1:[1-9][0-9]{0,4}");
    // Names listed in VELA_OAUTH_PROVIDERS before these vendors became built
    // in keep their configured origin, mapping and namespace.
    BOOL named = [@[@"gitlab", @"discord", @"linkedin", @"bitbucket", @"github_enterprise"] containsObject:provider] &&
                 [listed() containsObject:provider];
    BOOL pinned = !named && vendor(provider);
    NSMutableDictionary *config = nil;
    if (!named && [provider isEqual:@"github_enterprise"])
        config = enterprise(base, setting(provider, @"API_URL"), testing);
    else if (pinned) config = relocate(vendor(provider), base, loopback);
    else if ([names() containsObject:provider]) config = configured(provider, testing);
    if (!config) return nil;
    // A private CA replaces the system store for configured endpoints. It adds
    // no trust to a public vendor outside the loopback test fixture.
    NSString *ca = setting(provider, @"CA");
    if (ca.length) {
        if (!authority(ca) || (pinned && !loopback)) return nil;
        config[@"ca"] = ca;
    }
    NSString *identity = setting(provider, @"IDENTITY");
    if ([identity isEqual:@"email"]) {
        if (!config[@"verified"]) return nil;
        config[@"identity"] = identity;
        if (config[@"mail"]) config[@"scope"] = [NSString stringWithFormat:@"%@ %@", config[@"scope"], config[@"mail"]];
    } else if (identity.length && ![identity isEqual:@"subject"]) {
        return nil;
    }
    return config;
}

NSDictionary *VAProvider(NSString *name) {
    NSMutableDictionary *config = endpoints(name);
    if (!config) return nil;
    NSString *client = setting(name, @"CLIENT_ID"), *secret = setting(name, @"CLIENT_SECRET");
    if (!client.length || !secret.length) return nil;
    NSString *origin = VWProduction() ? VWOrigin() : [@"http://" stringByAppendingString:VWHeader(@"host")];
    if (!origin.length) return nil;
    // Mapped addresses get their own namespace, so an address and an ID never meet.
    NSString *space = config[@"issuer"] ?: name;
    config[@"provider"] = config[@"identity"] ? [space stringByAppendingString:@"#email"] : space;
    config[@"client_id"] = client;
    config[@"client_secret"] = secret;
    config[@"redirect_uri"] = [NSString stringWithFormat:@"%@/auth/oauth/%@/callback", origin, name];
    return config;
}

// The browser only sees configured names. Client secrets and endpoint
// configuration stay in the worker.
const char *vx_ext_authProviderList(const char *csrf) {
    NSMutableArray *providers = [NSMutableArray array];
    NSMutableArray *issuers = [NSMutableArray array];
    for (NSString *name in names()) {
        NSDictionary *provider = VAProvider(name);
        if (!provider) continue;
        NSString *label = provider[@"label"] ?: name.capitalizedString;
        [issuers addObject:provider[@"provider"]];
        [providers addObject:[@{@"name":name, @"label":label, @"csrf":@(csrf), @"linked":@NO} mutableCopy]];
    }
    if (!providers.count) return VWText(@"[]");
    NSString *listing = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session.count) return nil;
        if (session[2] != NSNull.null) {
            for (NSUInteger i = 0; i < providers.count; i++) {
                NSArray *row = VAQuery(db, "SELECT 1 FROM auth_identities WHERE user_id=? AND provider=?",
                                       @[session[2], issuers[i]]);
                if (!row) return nil;
                providers[i][@"linked"] = @(row.count != 0);
            }
        }
        return VAJSON(providers);
    });
    return VWText(listing);
}

static NSString *escape(NSString *value) {
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    return [value stringByAddingPercentEncodingWithAllowedCharacters:safe];
}

static NSString *form(NSDictionary *fields) {
    NSMutableArray *parts = [NSMutableArray array];
    for (NSString *key in fields) [parts addObject:[NSString stringWithFormat:@"%@=%@", key, escape(fields[key])]];
    return [parts componentsJoinedByString:@"&"];
}

static BOOL pkce(NSDictionary *config) {
    return ![config[@"pkce"] isEqual:@NO];
}

NSString *VAAuthorize(NSDictionary *config, NSString *state, NSString *verifier) {
    NSMutableDictionary *fields = [@{@"response_type":@"code", @"client_id":config[@"client_id"],
                                     @"redirect_uri":config[@"redirect_uri"], @"scope":config[@"scope"],
                                     @"state":state} mutableCopy];
    if (pkce(config)) {
        NSString *challenge = [VADigest(verifier) base64EncodedStringWithOptions:0];
        challenge = [challenge stringByReplacingOccurrencesOfString:@"+" withString:@"-"];
        challenge = [challenge stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
        fields[@"code_challenge"] = [challenge stringByReplacingOccurrencesOfString:@"=" withString:@""];
        fields[@"code_challenge_method"] = @"S256";
    }
    return [NSString stringWithFormat:@"%@?%@", config[@"authorize"], form(fields)];
}

static size_t append(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *buffer = (__bridge NSMutableData *)target;
    if (!unit || count > (65536 - buffer.length) / unit) return 0;
    [buffer appendBytes:bytes length:unit * count];
    return unit * count;
}

static int64_t milliseconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

// Never forward a client secret or a bearer to a redirect target. Read the
// profile only from the provider's configured endpoint, without caching
// tokens. Every request verifies the peer and host name against the system
// store or the configured CA, and all of them share one deadline.
static id fetch(NSDictionary *config, NSString *url, NSString *body, NSString *authorization, int64_t deadline) {
    long left = (long)(deadline - milliseconds());
    if (left < 100) return nil;
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    if (!ready) return nil;
    CURL *curl = curl_easy_init();
    if (!curl) return nil;
    NSMutableData *buffer = [NSMutableData data];
    struct curl_slist *headers = curl_slist_append(NULL, "Accept: application/json");
    struct curl_slist *list = headers;
    if (authorization) list = curl_slist_append(headers, [@"Authorization: " stringByAppendingString:authorization].UTF8String);
    NSString *ca = config[@"ca"];
    // Drop any default CA directory so only the configured bundle is trusted.
    // Backends without directory support refuse this option harmlessly.
    if (ca) (void)curl_easy_setopt(curl, CURLOPT_CAPATH, NULL);
    long status = 0;
    BOOL ok = headers && list &&
        !curl_easy_setopt(curl, CURLOPT_URL, url.UTF8String) &&
        !curl_easy_setopt(curl, CURLOPT_USERAGENT, "Vela-Web") &&
        !curl_easy_setopt(curl, CURLOPT_HTTPHEADER, list) &&
        !curl_easy_setopt(curl, CURLOPT_PROXY, "") &&
        !curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_FOLLOWLOCATION, 0L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L) &&
        !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L) &&
        !curl_easy_setopt(curl, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) &&
        (!ca || !curl_easy_setopt(curl, CURLOPT_CAINFO, ca.fileSystemRepresentation)) &&
        !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, MIN(2000L, left)) &&
        !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, MIN(4000L, left)) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, append) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEDATA, (__bridge void *)buffer) &&
        (!body || !curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.UTF8String)) &&
        !curl_easy_perform(curl) &&
        !curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status) && status == 200;
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
    if (!ok) return nil;
    id result = [NSJSONSerialization JSONObjectWithData:buffer options:0 error:NULL];
    return [result isKindOfClass:NSDictionary.class] || [result isKindOfClass:NSArray.class] ? result : nil;
}

// Each vendor documents one JSON type for its account ID. Other types are
// refused rather than coerced, so a changed profile shape cannot alias users.
// Integers stay within 2^53 - 1, where every JSON parser keeps them exact.
static NSString *subject(NSDictionary *profile, NSDictionary *config) {
    id value = profile[config[@"subject"]];
    NSString *kind = config[@"kind"];
    if ([kind isEqual:@"integer"]) {
        if (![value isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID() ||
            CFNumberIsFloatType((__bridge CFNumberRef)value)) return nil;
        long long number = [value longLongValue];
        NSString *text = [value stringValue];
        return number > 0 && number <= 9007199254740991LL && [text isEqual:@(number).stringValue] ? text : nil;
    }
    if (![value isKindOfClass:NSString.class] || [value length] > 255) return nil;
    if ([kind isEqual:@"snowflake"]) return VWMatch(value, @"[1-9][0-9]{0,19}") ? value : nil;
    if ([kind isEqual:@"uuid"]) return VWMatch(value, @"[{][0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}[}]") ? value : nil;
    return VWMatch(value, @"[!-~]+") ? value : nil;
}

static BOOL affirmed(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID() &&
           [value boolValue];
}

// Map an address only when the vendor marks it verified with JSON true. A
// list must name exactly one primary entry, so adding or verifying another
// address cannot move the identity. Every other shape fails closed.
static NSString *mailbox(NSDictionary *config, NSDictionary *profile, NSString *bearer, int64_t deadline) {
    id entries = @[profile];
    if (config[@"emails"]) {
        entries = fetch(config, config[@"emails"], nil, bearer, deadline);
        if (config[@"list"])
            entries = [entries isKindOfClass:NSDictionary.class] ? ((NSDictionary *)entries)[config[@"list"]] : nil;
    }
    if (![entries isKindOfClass:NSArray.class]) return nil;
    NSString *primary = config[@"primary"];
    NSDictionary *chosen = nil;
    for (NSDictionary *entry in entries) {
        if (![entry isKindOfClass:NSDictionary.class]) return nil;
        if (primary && !affirmed(entry[primary])) continue;
        if (chosen) return nil;
        chosen = entry;
    }
    NSString *email = chosen[@"email"];
    if (!affirmed(chosen[config[@"verified"]]) || ![email isKindOfClass:NSString.class]) return nil;
    return VAMailbox(email.UTF8String);
}

NSString *VAExchange(NSDictionary *config, NSString *code, NSString *verifier) {
    // Three requests at most, kept below the default ten-second handler limit.
    int64_t deadline = milliseconds() + 8000;
    NSMutableDictionary *fields = [@{@"grant_type":@"authorization_code", @"code":code,
                                     @"redirect_uri":config[@"redirect_uri"]} mutableCopy];
    NSString *client = nil;
    if ([config[@"basic"] boolValue]) {
        // RFC 6749 section 2.3.1 form-encodes each credential before base64.
        NSString *pair = [NSString stringWithFormat:@"%@:%@", escape(config[@"client_id"]),
                          escape(config[@"client_secret"])];
        client = [@"Basic " stringByAppendingString:
                  [[pair dataUsingEncoding:NSUTF8StringEncoding] base64EncodedStringWithOptions:0]];
    } else {
        fields[@"client_id"] = config[@"client_id"];
        fields[@"client_secret"] = config[@"client_secret"];
    }
    if (pkce(config)) fields[@"code_verifier"] = verifier;
    NSDictionary *reply = fetch(config, config[@"token"], form(fields), client, deadline);
    if (![reply isKindOfClass:NSDictionary.class]) return nil;
    NSString *access = reply[@"access_token"];
    NSString *type = reply[@"token_type"];
    if (![type isKindOfClass:NSString.class] || ![type.lowercaseString isEqual:@"bearer"]) return nil;
    if (reply[@"error"] || ![access isKindOfClass:NSString.class] || access.length > 8192 ||
        !VWMatch(access, @"[A-Za-z0-9._~+/-]+=*")) return nil;
    NSString *bearer = [@"Bearer " stringByAppendingString:access];
    NSDictionary *profile = fetch(config, config[@"profile"], nil, bearer, deadline);
    if (![profile isKindOfClass:NSDictionary.class]) return nil;
    // Address mapping still requires the documented account ID.
    NSString *stable = subject(profile, config);
    return stable && config[@"identity"] ? mailbox(config, profile, bearer, deadline) : stable;
}
