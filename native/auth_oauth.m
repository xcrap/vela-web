#import "auth_store.h"
#import "transport.h"

NSDictionary *VAProvider(NSString *name);
uint64_t vx_ext_authSignupEnabled(void);
NSString *VAStartSignup(VAStore *db, NSString *provider, NSString *subject, NSString *email, NSString *issued);
NSString *VAAuthorize(NSDictionary *config, NSString *state, NSString *verifier);
NSString *VAExchange(NSDictionary *config, NSString *code, NSString *verifier);

static NSString *begin(NSDictionary *config, const char *csrf, const char *password, BOOL link, BOOL unlink, NSString *enrollment) {
    NSData *proof = nil;
    if (link || unlink) {
        NSUInteger status = VACheckPassword(password, csrf, &proof);
        if (status != 200) return @(status).stringValue;
    }
    NSString *state = VARandomToken(), *verifier = VARandomToken();
    NSString *provider = config[@"provider"];
    return VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, csrf)) return @"403";
        if (proof && ![session[0] isEqual:proof]) return @"403";
        if (!proof && session[2] != NSNull.null) return @"409";
        if (unlink) {
            if (!VAQuery(db, "DELETE FROM auth_identities WHERE user_id=? AND provider=?", @[session[2], provider]))
                return nil;
            if (db->changes == 0) return @"404";
            if (!VAQuery(db, "DELETE FROM auth_sessions WHERE user_id=? AND token_hash!=?", @[session[2], session[0]]) ||
                !VAQuery(db, "DELETE FROM auth_challenges WHERE user_id=?", @[session[2]]) ||
                !VAQuery(db, "DELETE FROM auth_tokens WHERE user_id=?", @[session[2]]) ||
                !VAQuery(db, "DELETE FROM auth_oauth_states WHERE session=?", @[session[0]])) return nil;
            return @"{\"linked\":false}";
        }
        NSString *bucket = [@"oauth:" stringByAppendingString:[session[0] base64EncodedStringWithOptions:0]];
        NSUInteger reserved = VAReserve(db, bucket, csrf);
        if (reserved != 200) return @(reserved).stringValue;
        if (enrollment) {
            NSUInteger limit = VAReserve(db, [@"mail:signup:" stringByAppendingString:enrollment], csrf);
            if (limit != 200) return @(limit).stringValue;
        }
        if (!VAQuery(db, "DELETE FROM auth_oauth_states WHERE expires<=?", @[@(db->now)])) return nil;
        if (!VAQuery(db, "INSERT INTO auth_oauth_states(session,provider,digest,verifier,expires,enrollment) "
                         "VALUES(?,?,?,?,?,?) ON CONFLICT(session) DO UPDATE SET provider=excluded.provider,"
                         "digest=excluded.digest,verifier=excluded.verifier,expires=excluded.expires,"
                         "enrollment=excluded.enrollment", @[session[0], provider, VADigest(state), verifier,
                                                   @(db->now+300), enrollment ?: NSNull.null]))
            return nil;
        return VAJSON(@{@"url":VAAuthorize(config, state, verifier)});
    });
}

// One-shot state binds the callback to its provider, the current session and
// the login/link intent. Session IDs rotate on every identity change.
static NSString *callback(NSDictionary *config, NSString *state, NSString *code) {
    if (VWCurrent().head || !VWMatch(state, @"[a-f0-9]{64}")) return @"403";
    NSString *provider = config[@"provider"];
    __block NSArray *initial;
    __block NSString *enrollment;
    NSString *verifier = VATransaction(^id(VAStore *db) {
        initial = VASession(db);
        if (!initial.count) return nil;
        NSArray *row = VAQuery(db, "SELECT verifier,enrollment FROM auth_oauth_states "
                                   "WHERE session=? AND provider=? AND digest=? AND expires>?",
                               @[initial[0], provider, VADigest(state), @(db->now)]);
        if (!row.count || !VAQuery(db, "DELETE FROM auth_oauth_states WHERE session=?", @[initial[0]])) return nil;
        if (row[1] != NSNull.null) enrollment = row[1];
        return row[0];
    });
    if (!verifier) return @"403";
    if (VWCurrent().query[@"error"] || !code.length || code.length > 4096) return @"422";
    // No DB lock is held during either network round trip.
    NSString *subject = VAExchange(config, code, verifier);
    if (!subject) return @"502";
    NSString *issued = VARandomToken();
    NSString *result = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session.count || ![session[0] isEqual:initial[0]] || ![session[2] isEqual:initial[2]]) return @"403";
        if (enrollment) {
            if (session[2] != NSNull.null) return @"403";
            return VAStartSignup(db, provider, subject, enrollment, issued);
        }
        if (session[2] != NSNull.null) {
            if (!VAQuery(db, "INSERT INTO auth_identities(provider,subject,user_id) VALUES(?,?,?) "
                             "ON CONFLICT DO NOTHING", @[provider, subject, session[2]])) return nil;
            if (db->changes != 1) return @"409";
            return VAReplace(db, issued, session[2], VARandomToken()) ? @"{\"linked\":true}" : nil;
        }
        // Ordinary sign-in looks up the stable provider ID exclusively.
        NSArray *row = VAQuery(db, db->postgres ?
                               "SELECT user_id FROM auth_identities JOIN auth_users ON user_id=id "
                               "WHERE provider=? AND subject=? FOR UPDATE" :
                               "SELECT user_id FROM auth_identities WHERE provider=? AND subject=?",
                               @[provider, subject]);
        if (!row) return nil;
        if (!row.count) return @"401";
        NSNumber *status = VAFinishLogin(db, row[0], issued);
        if (!status) return nil;
        return status.integerValue == 202 ? @"202" : @"{\"ok\":true}";
    });
    if ([result hasPrefix:@"{"] || [result isEqual:@"202"] || [result isEqual:@"enrollment"]) VASetCookie(issued);
    return result;
}

const char *vx_ext_authOAuth(const char *provider, const char *action, const char *csrf,
                             const char *password, const char *state, const char *code, const char *email) {
    NSDictionary *config = VAProvider(@(provider));
    if (!config) return VWText(@"404");
    if (!strcmp(action, "callback")) return VWText(callback(config, @(state), @(code)));
    if (!strcmp(action, "enroll")) {
        if (!vx_ext_authSignupEnabled()) return VWText(@"403");
        NSString *address = VAMailbox(email);
        if (!address) return VWText(@"422");
        return VWText(begin(config, csrf, password, NO, NO, address));
    }
    BOOL link = !strcmp(action, "link"), unlink = !strcmp(action, "unlink");
    if (!link && !unlink && strcmp(action, "start")) return VWText(@"404");
    return VWText(begin(config, csrf, password, link, unlink, nil));
}
