#import "auth_store.h"
#import "transport.h"

extern uint64_t vx_ext_registrationEnabled(void);

uint64_t vx_ext_authSignupEnabled(void) {
    const char *enabled = getenv("VELA_OAUTH_REGISTRATION");
    return vx_ext_registrationEnabled() && enabled && !strcmp(enabled, "1");
}

// No provider email is trusted for enrollment. A random code proves ownership
// of the chosen address in the same browser that authorized this provider ID.
NSString *VAStartSignup(sqlite3 *db, NSString *provider, NSString *subject, NSString *email, NSString *issued) {
    if (!vx_ext_authSignupEnabled()) return @"403";
    NSString *code = VARandomToken();
    NSData *digest = VADigest(code);
    if (!VAReplace(db, issued, nil, VARandomToken())) return nil;
    if (!VAQuery(db, "DELETE FROM auth_signup WHERE expires<=?", @[@(time(NULL))])) return nil;
    if (!VAQuery(db, "INSERT INTO auth_signup(session,provider,subject,email,digest,expires) "
                     "SELECT ?,?,?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM auth_users WHERE email=?) "
                     "AND NOT EXISTS(SELECT 1 FROM auth_identities WHERE provider=? AND subject=?)",
                 @[VADigest(issued), provider, subject, email, digest, @(time(NULL)+900), email, provider, subject]))
        return nil;
    NSString *body = [NSString stringWithFormat:
        @"Finish creating your account in the browser you used to sign up. "
         "Enter this code within 15 minutes. If you did not request it, ignore this message.\n\n%@", code];
    if (!VAQuery(db, "INSERT INTO _vx_mail(recipient,subject,body,state) "
                     "SELECT email,'Confirm your new account',?,? FROM auth_signup WHERE digest=?",
                 @[body, VWProduction() ? @"private" : @"local", digest])) return nil;
    // Do not reveal whether the email address or provider ID already exists.
    return @"enrollment";
}

uint64_t vx_ext_authSignupConfirm(const char *token, const char *password, const char *csrf) {
    if (!vx_ext_authSignupEnabled()) return 403;
    if (strlen(token) != 64 || !VAValidPassword(password)) return 422;
    NSData *digest = VADigest(@(token));
    __block NSData *sessionID;
    NSNumber *status = VATransaction(^id(sqlite3 *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, csrf) || session[2] != NSNull.null) return @403;
        sessionID = session[0];
        NSString *bucket = [@"signup:" stringByAppendingString:[sessionID base64EncodedStringWithOptions:0]];
        NSUInteger code = VAReserve(db, bucket, csrf);
        if (code != 200) return @(code);
        NSArray *row = VAQuery(db, "SELECT 1 FROM auth_signup WHERE session=? AND digest=? AND expires>?",
                               @[sessionID, digest, @(time(NULL))]);
        return row ? (row.count ? @200 : @422) : nil;
    });
    if (!status || status.integerValue != 200) return status ? status.unsignedLongLongValue : 500;

    NSData *salt = VASalt();
    NSData *hash = VAPasswordHash(password, salt, VANewRounds);
    if (!hash) return 500;
    NSString *issued = VARandomToken();
    status = VATransaction(^id(sqlite3 *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, csrf) || ![session[0] isEqual:sessionID] || session[2] != NSNull.null) return @403;
        NSNumber *now = @(time(NULL));
        NSArray *row = VAQuery(db, "SELECT provider,subject,email FROM auth_signup s "
                                   "WHERE session=? AND digest=? AND expires>? "
                                   "AND NOT EXISTS(SELECT 1 FROM auth_users u WHERE u.email=s.email) "
                                   "AND NOT EXISTS(SELECT 1 FROM auth_identities i "
                                   "WHERE i.provider=s.provider AND i.subject=s.subject)", @[sessionID,digest,now]);
        if (!row) return nil;
        if (!row.count) return @422;
        if (!VAQuery(db, "INSERT INTO auth_users(email,salt,password_hash,rounds,verified_at) VALUES(?,?,?,?,?)",
                     @[row[2], salt, hash, @(VANewRounds), now])) return nil;
        NSNumber *uid = @(sqlite3_last_insert_rowid(db));
        if (!VAQuery(db, "INSERT INTO auth_identities(provider,subject,user_id) VALUES(?,?,?)",
                     @[row[0], row[1], uid])) return nil;
        // Replacing the guest session also consumes the one-time proof.
        return VAReplace(db, issued, uid, VARandomToken()) ? @201 : nil;
    });
    if (status.integerValue == 201) VASetCookie(issued);
    return status ? status.unsignedLongLongValue : 500;
}
