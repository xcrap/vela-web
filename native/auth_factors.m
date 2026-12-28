#import "auth_store.h"

NSNumber *VAFinishLogin(VAStore *db, NSNumber *uid, NSString *issued) {
    NSArray *factor = VAQuery(db, "SELECT 1 FROM auth_factors WHERE user_id=?", @[uid]);
    if (!factor || !VAReplace(db, issued, factor.count ? nil : uid, VARandomToken())) return nil;
    if (!factor.count) return @200;
    if (!VAQuery(db, "DELETE FROM auth_challenges WHERE expires<=?", @[@(db->now)])) return nil;
    return VAQuery(db, "INSERT INTO auth_challenges(session,user_id,expires) VALUES(?,?,?)",
                   @[VADigest(issued), uid, @(db->now + 300)]) ? @202 : nil;
}

static NSString *statusJSON(VAStore *db, NSNumber *uid) {
    NSArray *row = VAQuery(db, "SELECT EXISTS(SELECT 1 FROM auth_factors WHERE user_id=?), "
                              "count(*) FROM auth_recoveries WHERE user_id=?", @[uid, uid]);
    return row.count ? VAJSON(@{@"enabled":@([row[0] boolValue]), @"remaining":row[1]}) : nil;
}

static NSString *enroll(VAStore *db, NSArray *session, NSData *seed, NSString **email) {
    NSNumber *uid = session[2];
    NSArray *row = VAQuery(db, "SELECT email FROM auth_users WHERE id=? AND NOT EXISTS "
                              "(SELECT 1 FROM auth_factors WHERE user_id=?)", @[uid, uid]);
    if (!row) return nil;
    if (!row.count) return @"409";
    NSData *wrapped = VAWrapSeed(uid, seed);
    if (!wrapped) return @"503";
    if (!VAQuery(db, "INSERT INTO auth_enrollments(session,wrapped,expires) VALUES(?,?,?) "
                     "ON CONFLICT(session) DO UPDATE SET wrapped=excluded.wrapped,expires=excluded.expires",
                 @[session[0], wrapped, @(db->now + 600)])) return nil;
    *email = row[0];
    return @"200";
}

static NSString *recoveryCodes(VAStore *db, NSNumber *uid) {
    if (!VAQuery(db, "DELETE FROM auth_recoveries WHERE user_id=?", @[uid])) return nil;
    NSMutableArray *codes = [NSMutableArray array];
    for (int i = 0; i < 8; ++i) {
        NSString *code = [VARandomToken() substringToIndex:32];
        if (!VAQuery(db, "INSERT INTO auth_recoveries(user_id,digest) VALUES(?,?)", @[uid, VADigest(code)]))
            return nil;
        [codes addObject:code];
    }
    return VAJSON(@{@"recovery_codes":codes});
}

// Account security changes invalidate existing credentials and pending logins.
// The caller issues the replacement cookie only after commit.
static BOOL rotate(VAStore *db, NSNumber *uid, NSString *issued) {
    return VAQuery(db, "DELETE FROM auth_challenges WHERE user_id=?", @[uid]) &&
           VAQuery(db, "DELETE FROM auth_tokens WHERE user_id=?", @[uid]) &&
           VAQuery(db, "DELETE FROM auth_sessions WHERE user_id=?", @[uid]) &&
           VAReplace(db, issued, uid, VARandomToken());
}

static NSString *confirm(VAStore *db, NSArray *session, const char *code, NSString *issued) {
    NSNumber *uid = session[2];
    NSArray *row = VAQuery(db, "SELECT wrapped FROM auth_enrollments WHERE session=? AND expires>?",
                           @[session[0], @(db->now)]);
    if (!row) return nil;
    if (!row.count) return @"422";
    NSData *seed = VAUnwrapSeed(uid, row[0]);
    if (!seed) return @"503";
    NSNumber *step = VATimeStep(seed, code, 0);
    if (!step) return @"422";
    NSData *wrapped = VAWrapSeed(uid, seed);
    if (!wrapped || !VAQuery(db, "INSERT INTO auth_factors(user_id,wrapped,last_step) VALUES(?,?,?)",
                 @[uid, wrapped, step]) || !rotate(db, uid, issued)) return nil;
    return recoveryCodes(db, uid);
}

// Consumption and the action authorized by it share one write transaction.
static NSUInteger consume(VAStore *db, NSNumber *uid, const char *code) {
    if (strlen(code) == 32) {
        if (!VAQuery(db, "DELETE FROM auth_recoveries WHERE user_id=? AND digest=?",
                     @[uid, VADigest(@(code))])) return 500;
        return db->changes == 1 ? 200 : 422;
    }
    NSArray *row = VAQuery(db, db->postgres ?
        "SELECT wrapped,last_step FROM auth_factors WHERE user_id=? FOR UPDATE" :
        "SELECT wrapped,last_step FROM auth_factors WHERE user_id=?", @[uid]);
    if (!row) return 500;
    if (!row.count) return 422;
    NSData *seed = VAUnwrapSeed(uid, row[0]);
    if (!seed) return 503;
    NSNumber *step = VATimeStep(seed, code, [row[1] unsignedLongLongValue]);
    if (!step) return 422;
    // A valid authenticator proof also migrates the seed to the active key.
    NSData *wrapped = VAWrapSeed(uid, seed);
    return wrapped && VAQuery(db, "UPDATE auth_factors SET last_step=?,wrapped=? WHERE user_id=?",
                              @[step, wrapped, uid]) ? 200 : 500;
}

const char *vx_ext_authFactor(const char *action, const char *csrf, const char *password, const char *code) {
    BOOL setup = !strcmp(action, "enroll"), disable = !strcmp(action, "disable");
    BOOL renew = !strcmp(action, "recoveries"), challenge = !strcmp(action, "challenge");
    NSData *proof = nil;
    if (setup || disable || renew) {
        NSUInteger status = VACheckPassword(password, csrf, &proof);
        if (status != 200) return VWText(@(status).stringValue);
    }
    NSMutableData *seed = setup ? [NSMutableData dataWithLength:32] : nil;
    if (setup) arc4random_buf(seed.mutableBytes, seed.length);
    __block NSString *email = nil;
    NSString *issued = VARandomToken();
    NSString *result = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!strcmp(action, "status"))
            return session.count && session[2] != NSNull.null ? statusJSON(db, session[2]) : @"401";
        if (!VAVerified(session, csrf) || (proof && ![session[0] isEqual:proof])) return @"403";
        NSNumber *uid = session[2];
        if (challenge) {
            NSArray *row = VAQuery(db, db->postgres ?
                "SELECT user_id FROM auth_challenges JOIN auth_users ON id=user_id "
                "WHERE session=? AND expires>? FOR UPDATE" :
                "SELECT user_id FROM auth_challenges WHERE session=? AND expires>?", @[session[0], @(db->now)]);
            if (!row) return nil;
            if (!row.count || (id)uid != NSNull.null) return @"401";
            uid = row[0];
        } else if ((id)uid == NSNull.null) return @"401";
        if (setup) return enroll(db, session, seed, &email);
        if (!strcmp(action, "cancel"))
            return VAQuery(db, "DELETE FROM auth_enrollments WHERE session=?", @[session[0]]) ? @"{\"ok\":true}" : nil;
        NSString *bucket = [@"factor:" stringByAppendingString:uid.stringValue];
        NSUInteger reserved = VAReserve(db, bucket, csrf);
        if (reserved != 200) return @(reserved).stringValue;
        if (!strcmp(action, "confirm")) {
            NSString *reply = confirm(db, session, code, issued);
            if ([reply hasPrefix:@"{"] && !VAQuery(db, "DELETE FROM auth_attempts WHERE email=?", @[bucket]))
                return nil;
            return reply;
        }
        if (!challenge && !disable && !renew) return nil;
        NSUInteger checked = consume(db, uid, code);
        if (checked == 500) return nil;
        if (checked != 200) return @(checked).stringValue;
        if (!VAQuery(db, "DELETE FROM auth_attempts WHERE email=?", @[bucket])) return nil;
        if (challenge)
            return VAReplace(db, issued, uid, VARandomToken()) ? @"{\"ok\":true}" : nil;
        if (!rotate(db, uid, issued)) return nil;
        if (renew) return recoveryCodes(db, uid);
        return VAQuery(db, "DELETE FROM auth_factors WHERE user_id=?", @[uid]) ? @"{\"ok\":true}" : nil;
    });
    // QR rendering can start the system image renderer. Keep it outside the lock.
    if (setup && [result isEqual:@"200"]) return VWText(VASetupJSON(seed, email));
    if ((challenge || renew || disable || !strcmp(action, "confirm")) && [result hasPrefix:@"{"]) VASetCookie(issued);
    return VWText(result);
}
