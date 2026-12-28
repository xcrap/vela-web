#import "auth_store.h"

const char *vx_ext_authCsrf(void) {
    if (VAHasAuthorization()) return VWText(nil);
    __block NSString *issued = nil;
    NSString *csrf = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (session.count) return session[1];
        issued = VARandomToken();
        NSString *token = VARandomToken();
        return VAReplace(db, issued, nil, token) ? token : nil;
    });
    if (csrf && issued) VASetCookie(issued);
    return VWText(csrf);
}

uint64_t vx_ext_authVerify(const char *token) {
    NSNumber *ok = VATransaction(^id(VAStore *db) {
        return @(VAVerified(VASession(db), token));
    });
    return ok.boolValue;
}

uint64_t vx_ext_authLogout(const char *token) {
    NSNumber *status = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!VAVerified(session, token)) return @403;
        return VAReplace(db, @"", nil, nil) ? @200 : nil;
    });
    if (status.integerValue == 200) VASetCookie(@"");
    return status ? status.unsignedLongLongValue : 500;
}

const char *vx_ext_authIdentity(void) {
    NSString *text = VATransaction(^id(VAStore *db) {
        NSNumber *uid = VAUserID(db, nil);
        if (!uid) return nil;
        NSArray *user = VAQuery(db, "SELECT email FROM auth_users WHERE id=?", @[uid]);
        if (!user.count) return nil;
        NSDictionary *record = @{@"id":uid, @"email":user[0]};
        NSData *bytes = [NSJSONSerialization dataWithJSONObject:record options:0 error:NULL];
        return [[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
    });
    return VWText(text);
}

uint64_t vx_ext_authAllows(const char *permission) {
    NSNumber *allowed = VATransaction(^id(VAStore *db) {
        NSNumber *uid = VAUserID(db, @(permission));
        if (!uid) return nil;
        NSArray *grant = VAQuery(db, "SELECT 1 FROM auth_permissions p JOIN auth_users u ON p.user_id=u.id "
                                    "WHERE u.id=? AND p.permission=?", @[uid, @(permission)]);
        return @(grant.count == 1);
    });
    return allowed.boolValue;
}

const char *vx_ext_authGet(const char *name) {
    NSString *encoded = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session.count) return nil;
        NSArray *row = VAQuery(db, "SELECT value FROM auth_values WHERE token_hash=? AND name=?",
                               @[session[0], @(name)]);
        return row.count ? row[0] : @"";
    });
    return VWText(encoded);
}

uint64_t vx_ext_authSet(const char *name, const char *encoded) {
    if (VAHasAuthorization() || !name[0] || strlen(name) > 128 || strlen(encoded) > 4096) return 0;
    __block NSString *issued = nil;
    id result = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!session.count) {
            if (!*encoded) return @YES;
            issued = VARandomToken();
            if (!VAReplace(db, issued, nil, VARandomToken())) return nil;
            // Keep the new cookie private until the transaction has committed.
            session = @[VADigest(issued)];
        }
        if (!*encoded)
            return VAQuery(db, "DELETE FROM auth_values WHERE token_hash=? AND name=?", @[session[0], @(name)]);
        return VAQuery(db, "INSERT INTO auth_values(token_hash,name,value) VALUES(?,?,?) "
                           "ON CONFLICT(token_hash,name) DO UPDATE SET value=excluded.value,flash=0",
                       @[session[0], @(name), @(encoded)]);
    });
    if (result && issued) VASetCookie(issued);
    return result != nil;
}

uint64_t vx_ext_authFlash(const char *name, const char *encoded, uint64_t mode) {
    if (VAHasAuthorization() || (!*name && mode != 4) || strlen(name) > 128 ||
        strlen(encoded) > 4096 || mode < 1 || mode > 4) return 0;
    __block NSString *issued = nil;
    id result = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!session.count) {
            if (mode > 2) return @NO;
            issued = VARandomToken();
            if (!VAReplace(db, issued, nil, VARandomToken())) return nil;
            session = @[VADigest(issued)];
        }
        if (mode == 3 || mode == 4) {
            if (!VAQuery(db, "UPDATE auth_values SET flash=1 WHERE token_hash=? AND flash>0 AND (? OR name=?)",
                         @[session[0], @(mode == 4), @(name)])) return nil;
            return @(db->changes > 0);
        }
        return VAQuery(db, "INSERT INTO auth_values(token_hash,name,value,flash) VALUES(?,?,?,?) "
                           "ON CONFLICT(token_hash,name) DO UPDATE SET value=excluded.value,flash=excluded.flash",
                       @[session[0], @(name), @(encoded), @(mode)]) ? @YES : nil;
    });
    if (issued && [result boolValue]) VASetCookie(issued);
    return [result boolValue];
}

const char *vx_ext_authPull(const char *name) {
    NSString *encoded = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session.count) return nil;
        NSArray *row = VAQuery(db, "SELECT value FROM auth_values WHERE token_hash=? AND name=?",
                               @[session[0], @(name)]);
        if (!row.count) return nil;
        if (!VAQuery(db, "DELETE FROM auth_values WHERE token_hash=? AND name=?", @[session[0], @(name)]))
            return nil;
        return row[0];
    });
    return VWText(encoded);
}

// An invitation must never target a number that could be assigned to a
// future account. Require the inviting browser's active session and CSRF.
uint64_t vx_ext_authCanInvite(const char *target, const char *csrf) {
    NSNumber *exists = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!VAVerified(session, csrf) || session[2] == NSNull.null) return @NO;
        NSArray *account = VAQuery(db, "SELECT 1 FROM auth_users WHERE id=?", @[@(target)]);
        return account ? @(account.count == 1) : nil;
    });
    return exists.boolValue;
}
