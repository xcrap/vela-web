#import "auth_store.h"
#import "transport.h"

static NSString *purpose(uint64_t reset) {
    return reset ? @"reset" : @"verify";
}

uint64_t vx_ext_authSendCode(const char *address, const char *csrf, uint64_t reset) {
    NSString *email = VAMailbox(address);
    if (!email) return 422;
    NSString *kind = purpose(reset);
    NSString *bucket = [NSString stringWithFormat:@"mail:%@:%@", kind, email];
    NSString *code = VARandomToken();
    NSData *digest = VADigest(code);
    NSString *subject = reset ? @"Reset your password" : @"Verify your email";
    NSString *origin = VWOrigin() ?: [@"http://" stringByAppendingString:VWHeader(@"host")];
    NSString *route = [origin stringByAppendingString:reset ? @"/account/reset" : @"/account/verify"];
    NSString *body = [NSString stringWithFormat:@"Open %@ and enter this code within 15 minutes. "
                     "If you did not request it, ignore this message.\n\n%@", route, code];
    NSNumber *status = VATransaction(^id(VAStore *db) {
        NSUInteger reserved = VAReserve(db, bucket, csrf);
        if (reserved != 200) return @(reserved);
        // Lock the recipient before touching codes, as credential changes do.
        // SQLite already holds a write lock. Bind only the matched account ID
        // so an address reassigned in the meantime cannot pick up this code.
        NSArray *recipient = VAQuery(db, db->postgres ?
            "SELECT id FROM auth_users WHERE email=? AND (? OR verified_at IS NULL) FOR UPDATE" :
            "SELECT id FROM auth_users WHERE email=? AND (? OR verified_at IS NULL)", @[email, @(reset)]);
        if (!recipient) return nil;
        // Execute the same statements for unknown and already verified users.
        if (!VAQuery(db, "INSERT INTO auth_codes(user_id,purpose,token_hash,expires) "
                         "SELECT id,?,?,? FROM auth_users WHERE id=? "
                         "ON CONFLICT(user_id,purpose) DO UPDATE SET token_hash=excluded.token_hash,expires=excluded.expires",
                     @[kind, digest, @(db->now + 900), recipient.firstObject ?: NSNull.null])) return nil;
        if (!VAMail(db, db->changes ? email : nil, subject, body)) return nil;
        return @202;
    });
    return status ? status.unsignedLongLongValue : 500;
}

uint64_t vx_ext_authEmailStatus(void) {
    NSNumber *state = VATransaction(^id(VAStore *db) {
        NSNumber *uid = VAUserID(db, nil);
        if (!uid) return @0;
        NSArray *row = VAQuery(db, "SELECT verified_at IS NOT NULL FROM auth_users WHERE id=?", @[uid]);
        return row.count ? ([row[0] boolValue] ? @2 : @1) : nil;
    });
    return state.unsignedLongLongValue;
}

uint64_t vx_ext_authConfirmCode(const char *input, const char *password, const char *csrf, uint64_t reset) {
    if (strlen(input) != 64 || (reset && !VAValidPassword(password))) return 422;
    NSString *kind = purpose(reset);
    NSData *digest = VADigest(@(input));
    __block NSNumber *uid;
    NSNumber *status = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, csrf)) return @403;
        NSString *bucket = [@"confirm:" stringByAppendingString:[session[0] base64EncodedStringWithOptions:0]];
        NSUInteger reserved = VAReserve(db, bucket, csrf);
        if (reserved != 200) return @(reserved);
        NSArray *row = VAQuery(db, "SELECT user_id FROM auth_codes WHERE token_hash=? AND purpose=? AND expires>?",
                               @[digest, kind, @(db->now)]);
        if (!row) return nil;
        uid = row.firstObject;
        return uid ? @200 : @422;
    });
    if (!status) return 500;
    if (status.integerValue != 200) return status.unsignedLongLongValue;

    NSData *salt = reset ? VASalt() : nil;
    NSData *hash = reset ? VAPasswordHash(password, salt, VANewRounds) : nil;
    if (reset && !hash) return 500;
    status = VATransaction(^id(VAStore *db) {
        if (!VAVerified(VASession(db), csrf)) return @403;
        if (db->postgres) {
            NSArray *account = VAQuery(db, "SELECT id FROM auth_users WHERE id=? FOR UPDATE", @[uid]);
            if (!account) return nil;
            if (!account.count) return @422;
        }
        // Only one concurrent request can consume this code. Roll back the
        // deletion if updating the account or queuing the notice fails.
        if (!VAQuery(db, "DELETE FROM auth_codes WHERE user_id=? AND token_hash=? AND purpose=? AND expires>?",
                     @[uid, digest, kind, @(db->now)])) return nil;
        if (db->changes != 1) return @422;
        if (!reset) {
            if (!VAQuery(db, "UPDATE auth_users SET verified_at=? WHERE id=?", @[@(db->now), uid])) return nil;
        } else {
            if (!VAQuery(db, "UPDATE auth_users SET password_hash=?,salt=?,rounds=? WHERE id=?",
                         @[hash, salt, @(VANewRounds), uid])) return nil;
            if (!VAQuery(db, "DELETE FROM auth_attempts WHERE email=(SELECT email FROM auth_users WHERE id=?)",
                         @[uid])) return nil;
            NSArray *user = VAQuery(db, "SELECT email FROM auth_users WHERE id=?", @[uid]);
            if (!user.count || !VAMail(db, user[0], @"Password changed",
                                       @"Your password was reset. Sign in again.")) return nil;
        }
        return @200;
    });
    return status ? status.unsignedLongLongValue : 500;
}
