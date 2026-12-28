#import "auth_store.h"
#import "transport.h"
#import <curl/curl.h>

static NSArray<NSString *> *names(void) {
    NSMutableOrderedSet *configured = [NSMutableOrderedSet orderedSetWithArray:
        @[@"google", @"github", @"microsoft", @"custom"]];
    NSString *extra = NSProcessInfo.processInfo.environment[@"VELA_OAUTH_PROVIDERS"];
    for (NSString *name in [extra componentsSeparatedByString:@","]) {
        if (VWMatch(name, @"[a-z][a-z0-9_]{0,30}")) [configured addObject:name];
    }
    return configured.array;
}

static BOOL validPath(NSString *path) {
    if (!VWMatch(path, @"/[A-Za-z0-9._/-]+") || [path containsString:@"//"]) return NO;
    NSArray *parts = [path componentsSeparatedByString:@"/"];
    return ![parts containsObject:@"."] && ![parts containsObject:@".."];
}

// Credentials and provider hosts come from trusted startup configuration.
// Restrict custom HTTP endpoints to the isolated loopback test fixture.
static NSDictionary *endpoints(NSString *provider) {
    if ([provider isEqual:@"google"])
        return @{@"authorize":@"https://accounts.google.com/o/oauth2/v2/auth",
                 @"token":@"https://oauth2.googleapis.com/token",
                 @"profile":@"https://openidconnect.googleapis.com/v1/userinfo",
                 @"subject":@"sub", @"scope":@"openid profile"};
    if ([provider isEqual:@"github"])
        return @{@"authorize":@"https://github.com/login/oauth/authorize",
                 @"token":@"https://github.com/login/oauth/access_token",
                 @"profile":@"https://api.github.com/user",
                 @"subject":@"id", @"scope":@"read:user"};
    if ([provider isEqual:@"microsoft"])
        return @{@"authorize":@"https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                 @"token":@"https://login.microsoftonline.com/common/oauth2/v2.0/token",
                 @"profile":@"https://graph.microsoft.com/v1.0/me",
                 @"subject":@"id", @"scope":@"User.Read"};
    if (![names() containsObject:provider]) return nil;
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *prefix = [@"VELA_OAUTH_" stringByAppendingString:provider.uppercaseString];
    NSString *base = env[[prefix stringByAppendingString:@"_URL"]];
    BOOL loopback = [env[@"VELA_ENV"] isEqual:@"testing"] &&
                    VWMatch(base, @"http://127[.]0[.]0[.]1:[1-9][0-9]{0,4}");
    if (!loopback && !VWMatch(base, @"https://[a-z0-9.-]+(?::[0-9]{1,5})?")) return nil;
    NSString *authorize = env[[prefix stringByAppendingString:@"_AUTHORIZE_PATH"]] ?: @"/authorize";
    NSString *token = env[[prefix stringByAppendingString:@"_TOKEN_PATH"]] ?: @"/token";
    NSString *profile = env[[prefix stringByAppendingString:@"_PROFILE_PATH"]] ?: @"/userinfo";
    NSString *sub = env[[prefix stringByAppendingString:@"_SUBJECT"]] ?: @"sub";
    NSString *scope = env[[prefix stringByAppendingString:@"_SCOPE"]] ?: @"openid profile";
    if (!validPath(authorize) || !validPath(token) || !validPath(profile) ||
        !VWMatch(sub, @"[A-Za-z0-9_-]+") || !VWMatch(scope, @"[ -~]+")) return nil;
    NSString *issuer = [provider isEqual:@"custom"] ? base : [NSString stringWithFormat:@"%@:%@", provider, base];
    return @{@"authorize":[base stringByAppendingString:authorize], @"token":[base stringByAppendingString:token],
             @"profile":[base stringByAppendingString:profile], @"subject":sub, @"scope":scope, @"issuer":issuer};
}

NSDictionary *VAProvider(NSString *name) {
    NSMutableDictionary *config = [endpoints(name) mutableCopy];
    if (!config) return nil;
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *prefix = [@"VELA_OAUTH_" stringByAppendingString:name.uppercaseString];
    NSString *client = env[[prefix stringByAppendingString:@"_CLIENT_ID"]];
    NSString *secret = env[[prefix stringByAppendingString:@"_CLIENT_SECRET"]];
    if (!client.length || !secret.length) return nil;
    NSString *origin = VWProduction() ? VWOrigin() : [@"http://" stringByAppendingString:VWHeader(@"host")];
    if (!origin.length) return nil;
    config[@"provider"] = config[@"issuer"] ?: name;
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
        NSString *label = [name isEqual:@"github"] ? @"GitHub" : name.capitalizedString;
        [issuers addObject:provider[@"provider"]];
        [providers addObject:[@{@"name":name, @"label":label, @"csrf":@(csrf), @"linked":@NO} mutableCopy]];
    }
    if (!providers.count) return VWText(@"[]");
    NSString *listing = VATransaction(^id(sqlite3 *db) {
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

static NSString *form(NSDictionary *fields) {
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    NSMutableArray *parts = [NSMutableArray array];
    for (NSString *key in fields) {
        NSString *value = [fields[key] stringByAddingPercentEncodingWithAllowedCharacters:safe];
        [parts addObject:[NSString stringWithFormat:@"%@=%@", key, value]];
    }
    return [parts componentsJoinedByString:@"&"];
}

NSString *VAAuthorize(NSDictionary *config, NSString *state, NSString *verifier) {
    NSString *challenge = [VADigest(verifier) base64EncodedStringWithOptions:0];
    challenge = [challenge stringByReplacingOccurrencesOfString:@"+" withString:@"-"];
    challenge = [challenge stringByReplacingOccurrencesOfString:@"/" withString:@"_"];
    challenge = [challenge stringByReplacingOccurrencesOfString:@"=" withString:@""];
    NSString *params = form(@{@"response_type":@"code", @"client_id":config[@"client_id"],
                              @"redirect_uri":config[@"redirect_uri"], @"scope":config[@"scope"],
                              @"state":state, @"code_challenge":challenge, @"code_challenge_method":@"S256"});
    return [NSString stringWithFormat:@"%@?%@", config[@"authorize"], params];
}

static size_t append(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *buffer = (__bridge NSMutableData *)target;
    if (!unit || count > (65536 - buffer.length) / unit) return 0;
    [buffer appendBytes:bytes length:unit * count];
    return unit * count;
}

// Never forward a client secret or a bearer to a redirect target. Read the
// profile only from the provider's pinned endpoint, without caching tokens.
static NSDictionary *fetch(NSString *url, NSString *body, NSString *access) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    if (!ready) return nil;
    CURL *curl = curl_easy_init();
    if (!curl) return nil;
    NSMutableData *buffer = [NSMutableData data];
    struct curl_slist *headers = curl_slist_append(NULL, "Accept: application/json");
    struct curl_slist *list = headers;
    if (access) list = curl_slist_append(headers, [@"Authorization: Bearer " stringByAppendingString:access].UTF8String);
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
        !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 2000L) &&
        !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 4000L) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, append) &&
        !curl_easy_setopt(curl, CURLOPT_WRITEDATA, (__bridge void *)buffer) &&
        (!body || !curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.UTF8String)) &&
        !curl_easy_perform(curl) &&
        !curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status) && status == 200;
    curl_easy_cleanup(curl);
    curl_slist_free_all(headers);
    if (!ok) return nil;
    id result = [NSJSONSerialization JSONObjectWithData:buffer options:0 error:NULL];
    return [result isKindOfClass:NSDictionary.class] ? result : nil;
}

NSString *VAExchange(NSDictionary *config, NSString *code, NSString *verifier) {
    NSString *body = form(@{@"grant_type":@"authorization_code", @"code":code, @"code_verifier":verifier,
                            @"redirect_uri":config[@"redirect_uri"], @"client_id":config[@"client_id"],
                            @"client_secret":config[@"client_secret"]});
    NSDictionary *reply = fetch(config[@"token"], body, nil);
    NSString *access = reply[@"access_token"];
    NSString *type = reply[@"token_type"];
    if (![type isKindOfClass:NSString.class] || ![type.lowercaseString isEqual:@"bearer"]) return nil;
    if (reply[@"error"] || ![access isKindOfClass:NSString.class] || access.length > 8192 ||
        !VWMatch(access, @"[A-Za-z0-9._~+/-]+=*")) return nil;
    NSDictionary *profile = fetch(config[@"profile"], nil, access);
    id sub = profile[config[@"subject"]];
    if ([config[@"provider"] isEqual:@"github"] && [sub isKindOfClass:NSNumber.class]) {
        if (CFGetTypeID((__bridge CFTypeRef)sub) == CFBooleanGetTypeID()) return nil;
        sub = [sub stringValue];
        if (!VWMatch(sub, @"[1-9][0-9]*")) return nil;
    }
    return [sub isKindOfClass:NSString.class] && [sub length] <= 255 && VWMatch(sub, @"[!-~]+") ? sub : nil;
}
