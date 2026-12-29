#import "auth_store.h"
#import "cors.h"
#import "services_fake.h"
#import "slack.h"

// Only the private test fixture can change the origin. Do not send an
// installation to a webhook URL or to the default bot's custom endpoint.
static NSString *apiOrigin(NSDictionary *env) {
    if (![env[@"VELA_SLACK_APPS"] isEqual:@"1"] || VWIsFake(@"http") || VWIsFake(@"notification") ||
        !VWMatch(env[@"VELA_SLACK_APP_ID"], @"A[A-Z0-9]{1,63}") ||
        !VWMatch(env[@"VELA_SLACK_CLIENT_ID"], @"[0-9]{1,32}[.][0-9]{1,32}")) return nil;
    NSString *port = env[@"VELA_SLACK_API_TEST_PORT"], *ca = env[@"VELA_SLACK_API_TEST_CA"];
    if ([env[@"VELA_ENV"] isEqual:@"testing"]) {
        if (!ca.isAbsolutePath || !VWMatch(port, @"[1-9][0-9]{0,4}") || port.integerValue > 65535) return nil;
        return [@"https://127.0.0.1:" stringByAppendingString:port];
    }
    return VWProduction() && !port && !ca ? @"https://slack.com" : nil;
}

static BOOL accountKey(const char *account) {
    return vx_len(account) == strlen(account) && VWMatch(@(account), @"[A-Za-z0-9_.-]{1,128}");
}

static NSString *escape(NSString *value) {
    NSCharacterSet *safe = [NSCharacterSet characterSetWithCharactersInString:
        @"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"];
    return [value stringByAddingPercentEncodingWithAllowedCharacters:safe];
}

static NSString *oauthContext(NSDictionary *env, NSString *origin, const char *account) {
    NSString *redirect = env[@"VELA_SLACK_REDIRECT_URI"];
    if (!origin || !accountKey(account) || !VWMatch(env[@"VELA_SLACK_CLIENT_SECRET"], @"[!-~]{1,256}") ||
        redirect.length > 1024 || !VWMatch(redirect, @"https://[a-z0-9.-]+/[A-Za-z0-9_./-]+") ||
        !VAKeys(@"vela-web/slack-response/v1").count) return nil;
    return [NSString stringWithFormat:@"%@\n%@\n%@\n%@\n%@\n", origin, env[@"VELA_SLACK_APP_ID"],
            env[@"VELA_SLACK_CLIENT_ID"], redirect, @(account)];
}

vx_result vx_ext_slackAuthorize(const char *account) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *context = oauthContext(env, apiOrigin(env), account);
    if (!context || ![VWCurrent().method isEqual:@"POST"]) return vx_error("Slack authorization unavailable");
    NSString *state = VARandomToken();
    // Use the same one-pending-flow rule as browser login. A hyphen keeps
    // this provider distinct from the user-configurable sign-in providers.
    id saved = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, "") || session[2] == NSNull.null) return nil;
        return VAQuery(db, "INSERT INTO auth_oauth_states(session,provider,digest,verifier,expires,enrollment) "
                           "VALUES(?,'slack-bot',?,'',?,NULL) ON CONFLICT(session) DO UPDATE SET "
                           "provider=excluded.provider,digest=excluded.digest,expires=excluded.expires,"
                           "verifier='',enrollment=NULL",
                       @[session[0], VADigest([context stringByAppendingString:state]), @(db->now + 300)]);
    });
    if (!saved) return vx_error("Slack authorization unavailable");
    NSString *url = [NSString stringWithFormat:@"https://slack.com/oauth/v2/authorize?client_id=%@"
        @"&scope=chat%%3Awrite%%2Cincoming-webhook&redirect_uri=%@&state=%@",
        env[@"VELA_SLACK_CLIENT_ID"], escape(env[@"VELA_SLACK_REDIRECT_URI"]), state];
    return vx_ok(url.UTF8String, strlen(url.UTF8String));
}

static NSDictionary *post(NSString *url, NSData *body, NSString *type, NSString *auth) {
    NSString *ca = NSProcessInfo.processInfo.environment[@"VELA_SLACK_API_TEST_CA"];
    NSData *reply = VWSlackPost(url, ca, body, type, auth);
    if (!reply || !VWValidJSONObject(reply)) return nil;
    NSDictionary *obj = [NSJSONSerialization JSONObjectWithData:reply options:0 error:NULL];
    return [obj[@"ok"] isEqual:@YES] && !obj[@"error"] ? obj : nil;
}

static BOOL matches(id value, NSString *pattern) {
    return [value isKindOfClass:NSString.class] && VWMatch(value, pattern);
}

// The purpose prefix distinguishes bot grants from hashed action bindings.
// Workspace, destination and the app's account key are all authenticated.
static NSString *protect(NSString *input, BOOL decrypt, NSString *origin, NSString *account,
                         NSString *team, NSString *channel) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *binding = [NSString stringWithFormat:@"%@\n%@\n%@\n%@\n%@\n%@", origin,
        env[@"VELA_SLACK_APP_ID"], env[@"VELA_SLACK_CLIENT_ID"], account, team, channel];
    NSString *purpose = [@"bot:v1:" stringByAppendingString:[VADigest(binding) base64EncodedStringWithOptions:0]];
    vx_result result = VASlackCipher(input.UTF8String, purpose.UTF8String, decrypt);
    NSString *output = vx_len(result.error) ? nil : @(result.value);
    vx_release(result.value);
    vx_release(result.error);
    return output;
}

vx_result vx_ext_slackInstall(const char *account) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *origin = apiOrigin(env), *context = oauthContext(env, origin, account);
    VWRequest *request = VWCurrent();
    NSString *state = request.query[@"state"], *code = request.query[@"code"];
    if (!context || request.head || ![request.method isEqual:@"GET"] || !VWMatch(state, @"[a-f0-9]{64}") ||
        ![[NSURL URLWithString:env[@"VELA_SLACK_REDIRECT_URI"]].path isEqual:request.path])
        return vx_error("Slack installation unavailable");
    NSArray *owner = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session.count || session[2] == NSNull.null ||
            !VAQuery(db, "DELETE FROM auth_oauth_states WHERE session=? AND provider='slack-bot' "
                         "AND digest=? AND expires>?", @[session[0],
                         VADigest([context stringByAppendingString:state]), @(db->now)]) || db->changes != 1)
            return nil;
        return session;
    });
    if (!owner || request.query[@"error"] || !VWMatch(code, @"[A-Za-z0-9._-]{1,4096}"))
        return vx_error("Slack installation unavailable");

    // Consume state before the network call. No database lock spans HTTPS.
    NSString *form = [NSString stringWithFormat:@"code=%@&redirect_uri=%@", code, escape(env[@"VELA_SLACK_REDIRECT_URI"])];
    NSString *client = [NSString stringWithFormat:@"%@:%@", env[@"VELA_SLACK_CLIENT_ID"], env[@"VELA_SLACK_CLIENT_SECRET"]];
    NSString *auth = [@"Authorization: Basic " stringByAppendingString:[VWUTF8(client) base64EncodedStringWithOptions:0]];
    NSDictionary *reply = post([origin stringByAppendingString:@"/api/oauth.v2.access"], VWUTF8(form),
                               @"Content-Type: application/x-www-form-urlencoded", auth);
    if (![reply[@"team"] isKindOfClass:NSDictionary.class] ||
        ![reply[@"incoming_webhook"] isKindOfClass:NSDictionary.class] ||
        ![reply[@"token_type"] isEqual:@"bot"] || ![reply[@"app_id"] isEqual:env[@"VELA_SLACK_APP_ID"]] ||
        reply[@"refresh_token"] || reply[@"expires_in"] || [reply[@"is_enterprise_install"] isEqual:@YES])
        return vx_error("Slack installation unconfirmed");
    NSString *team = reply[@"team"][@"id"], *channel = reply[@"incoming_webhook"][@"channel_id"];
    NSString *token = reply[@"access_token"];
    if (!matches(team, @"T[A-Z0-9]{1,63}") || !matches(channel, @"[CGD][A-Z0-9]{1,63}") ||
        !matches(token, @"xoxb-[A-Za-z0-9_.-]{1,2043}")) return vx_error("Slack installation unconfirmed");
    NSString *sealed = protect(token, NO, origin, @(account), team, channel);
    id current = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        return session.count && [session[0] isEqual:owner[0]] && [session[2] isEqual:owner[2]] ? session : nil;
    });
    if (!current || !sealed) return vx_error("Slack installation unavailable");
    NSString *doc = VAJSON(@{@"team":team, @"channel":channel, @"grant":sealed});
    return doc ? vx_ok(doc.UTF8String, strlen(doc.UTF8String)) : vx_error("Slack installation unavailable");
}

vx_result vx_ext_slackPost(const char *account, const char *team, const char *channel,
                           const char *grant, const char *envelope) {
    NSString *origin = apiOrigin(NSProcessInfo.processInfo.environment);
    if (!origin || !accountKey(account) || vx_len(grant) > 4096 || vx_len(grant) != strlen(grant) ||
        vx_len(team) != strlen(team) || !VWMatch(@(team), @"T[A-Z0-9]{1,63}") ||
        vx_len(channel) != strlen(channel) || !VWMatch(@(channel), @"[CGD][A-Z0-9]{1,63}") ||
        vx_len(envelope) > 262144) return vx_error("Slack installation unavailable");
    NSString *token = protect(@(grant), YES, origin, @(account), @(team), @(channel));
    NSData *data = [NSData dataWithBytes:envelope length:vx_len(envelope)];
    if (!token || !VWValidJSONObject(data)) return vx_error("Slack installation unavailable");
    NSDictionary *input = [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL];
    if (![input[@"text"] isKindOfClass:NSString.class] || ![input[@"blocks"] isKindOfClass:NSArray.class])
        return vx_error("Invalid Slack message");
    NSMutableDictionary *body = [@{@"channel":@(channel), @"text":input[@"text"], @"mrkdwn":@NO,
                                    @"unfurl_links":@NO, @"unfurl_media":@NO} mutableCopy];
    if ([input[@"blocks"] count]) body[@"blocks"] = input[@"blocks"];
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:body options:0 error:NULL];
    if (!encoded || encoded.length > 262144) return vx_error("Invalid Slack message");
    NSDictionary *reply = post([origin stringByAppendingString:@"/api/chat.postMessage"], encoded,
        @"Content-Type: application/json; charset=utf-8", [@"Authorization: Bearer " stringByAppendingString:token]);
    NSString *timestamp = reply[@"ts"];
    if (![reply[@"channel"] isEqual:@(channel)] || !matches(timestamp, @"[0-9]{1,20}[.][0-9]{1,10}"))
        return vx_error("Slack post unconfirmed");
    return vx_ok(timestamp.UTF8String, strlen(timestamp.UTF8String));
}
