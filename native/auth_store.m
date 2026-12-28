#import "auth_store.h"
#import "auth_crypto.h"

static int bindValue(sqlite3_stmt *stmt, int index, id value) {
    if ([value isKindOfClass:NSNumber.class])
        return sqlite3_bind_int64(stmt, index, [value longLongValue]);
    if ([value isKindOfClass:NSData.class])
        return sqlite3_bind_blob(stmt, index, [value bytes], (int)[value length], SQLITE_TRANSIENT);
    if (value == NSNull.null) return sqlite3_bind_null(stmt, index);
    return sqlite3_bind_text(stmt, index, [value UTF8String], -1, SQLITE_TRANSIENT);
}

static id column(sqlite3_stmt *stmt, int index) {
    switch (sqlite3_column_type(stmt, index)) {
        case SQLITE_INTEGER: return @(sqlite3_column_int64(stmt, index));
        case SQLITE_NULL: return NSNull.null;
        case SQLITE_BLOB:
            return [NSData dataWithBytes:sqlite3_column_blob(stmt, index)
                                 length:sqlite3_column_bytes(stmt, index)];
        case SQLITE_TEXT: {
            const unsigned char *p = sqlite3_column_text(stmt, index);
            return p ? [NSString stringWithUTF8String:(const char *)p] : nil;
        }
        default: return nil;
    }
}

NSArray *VAQuery(VAStore *db, const char *sql, NSArray *args) {
    if (db->postgres) return VASharedQuery(db, sql, args);
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(db->local, sql, -1, &stmt, NULL) != SQLITE_OK) return nil;
    int rc = SQLITE_OK;
    for (NSUInteger i = 0; i < args.count && rc == SQLITE_OK; i++)
        rc = bindValue(stmt, (int)i + 1, args[i]);
    NSMutableArray *row = [NSMutableArray array];
    if (rc == SQLITE_OK) rc = sqlite3_step(stmt);
    if (rc == SQLITE_ROW) {
        for (int i = 0; i < sqlite3_column_count(stmt); i++) {
            id value = column(stmt, i);
            if (!value) {
                sqlite3_finalize(stmt);
                return nil;
            }
            [row addObject:value];
        }
        rc = sqlite3_step(stmt);
    }
    if (sqlite3_finalize(stmt) != SQLITE_OK || rc != SQLITE_DONE) return nil;
    db->changes = sqlite3_changes64(db->local);
    return row;
}

static BOOL begin(VAStore *db, NSString *path) {
    return sqlite3_open_v2(path.fileSystemRepresentation, &db->local, SQLITE_OPEN_READWRITE, NULL) == SQLITE_OK &&
        sqlite3_busy_timeout(db->local, 2000) == SQLITE_OK &&
        sqlite3_exec(db->local, "PRAGMA foreign_keys = ON; BEGIN IMMEDIATE", NULL, NULL, NULL) == SQLITE_OK;
}

// Keep mail invisible to the local delivery worker until the account change
// has committed. An outbox insertion failure aborts that change on both stores.
BOOL VAMail(VAStore *db, NSString *recipient, NSString *subject, NSString *body) {
    if (!db->local && !begin(db, VWDatabase())) return NO;
    VAStore mail = {.local = db->local};
    return VAQuery(&mail, "INSERT INTO _vx_mail(recipient,subject,body,state) SELECT ?,?,?,? WHERE ?",
                   @[recipient ?: @"", subject, body, VWProduction() ? @"private" : @"local", @(recipient != nil)]) != nil;
}

// The same lock covers checking a session and changing the associated rows.
id VATransaction(id (^body)(VAStore *db)) {
    if (!VWDatabase().length || !VWState() || VWState()[@"auth.unavailable"]) return nil;
    return VAStoreTransaction(VWDatabase(), body);
}

// Offline maintenance uses the same database selection and commit boundary.
id VAStoreTransaction(NSString *path, id (^body)(VAStore *db)) {
    const char *url = getenv("VELA_AUTH_DATABASE_URL");
    if (url) return VASharedTransaction([NSString stringWithUTF8String:url], body);
    VAStore db = {.now = time(NULL)};
    id result = nil;
    if (begin(&db, path)) {
        result = body(&db);
        if (result && sqlite3_exec(db.local, "COMMIT", NULL, NULL, NULL) != SQLITE_OK)
            result = nil;
        if (!result) sqlite3_exec(db.local, "ROLLBACK", NULL, NULL, NULL);
    }
    sqlite3_close(db.local);
    return result;
}

uint64_t vx_ext_authUnavailable(void) {
    return VWState()[@"auth.unavailable"] != nil;
}

NSData *VADigest(NSString *text) {
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    const char *bytes = text.UTF8String;
    CC_SHA256(bytes, (CC_LONG)strlen(bytes), hash);
    return [NSData dataWithBytes:hash length:sizeof(hash)];
}

static NSString *hex(const unsigned char *bytes, size_t count) {
    static const char digits[] = "0123456789abcdef";
    char buf[65];
    for (size_t i = 0; i < count; ++i) {
        buf[2 * i] = digits[bytes[i] >> 4];
        buf[2 * i + 1] = digits[bytes[i] & 15];
    }
    buf[count * 2] = 0;
    return [NSString stringWithUTF8String:buf];
}

NSString *VARandomToken(void) {
    unsigned char buf[32];
    arc4random_buf(buf, sizeof(buf));
    return hex(buf, sizeof(buf));
}

// Multiple local projects can share one browser. Cookies have no port scope.
static NSString *cookieName(void) {
    NSString *prefix = VWProduction() ? @"__Host-vela_session_" : @"vela_session_";
    return [prefix stringByAppendingString:hex(VADigest(VWState()[@"auth.scope"] ?: VWDatabase()).bytes, 8)];
}

static NSData *sessionKey(void) {
    NSString *cookie = VWState()[@"auth.cookie"];
    if (!cookie) {
        NSString *prefix = [cookieName() stringByAppendingString:@"="];
        for (NSString *pair in [VWHeader(@"cookie") componentsSeparatedByString:@";"]) {
            NSString *part = [pair stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
            if (![part hasPrefix:prefix]) continue;
            if (cookie) return nil;
            cookie = [part substringFromIndex:prefix.length];
        }
    }
    return cookie.length == 64 ? VADigest(cookie) : nil;
}

void VASetCookie(NSString *token) {
    VWState()[@"auth.cookie"] = token;
    NSString *value = [NSString stringWithFormat:@"%@=%@; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d",
                       cookieName(), token, token.length ? 28800 : 0];
    VWSetHeader(@"Set-Cookie", VWProduction() ? [value stringByAppendingString:@"; Secure"] : value);
}

NSArray *VASession(VAStore *db) {
    if (VAHasAuthorization()) return @[];
    NSData *key = sessionKey();
    if (!key) return @[];
    NSNumber *now = @(db->now);
    // Take locks in the same order as account maintenance, then recheck the
    // session after any concurrent password change or privilege revocation.
    if (db->postgres && !VAQuery(db,
        "SELECT id FROM auth_users WHERE id=(SELECT user_id FROM auth_sessions WHERE token_hash=?) FOR UPDATE",
        @[key])) return nil;
    NSArray *row = VAQuery(db, db->postgres ?
        "SELECT token_hash, csrf, user_id, last_used FROM auth_sessions "
        "WHERE token_hash=? AND last_used>? AND created>? FOR UPDATE" :
        "SELECT token_hash, csrf, user_id, last_used FROM auth_sessions "
        "WHERE token_hash=? AND last_used>? AND created>?", @[key, @(db->now - 1800), @(db->now - 28800)]);
    if (row.count && ![row[3] isEqual:now] &&
        !VAQuery(db, "UPDATE auth_sessions SET last_used=? WHERE token_hash=?", @[now, key]))
        return nil;
    return row;
}

BOOL VAVerified(NSArray *session, const char *token) {
    NSString *header = VWHeader(@"x-csrf-token");
    if (header.length) token = header.UTF8String;
    return session.count && strlen(token) == 64 && [session[1] lengthOfBytesUsingEncoding:NSUTF8StringEncoding] == 64
        && timingsafe_bcmp(token, [session[1] UTF8String], 64) == 0;
}

// A fresh random ID and CSRF token also discard all prior session data.
BOOL VAReplace(VAStore *db, NSString *token, NSNumber *user, NSString *csrf) {
    NSData *old = sessionKey();
    if (old && !VAQuery(db, "DELETE FROM auth_sessions WHERE token_hash=?", @[old])) return NO;
    if (!token.length) return YES;
    NSNumber *now = @(db->now);
    if (!VAQuery(db, "DELETE FROM auth_sessions WHERE last_used<=? OR created<=?",
                 @[@(db->now - 1800), @(db->now - 28800)]))
        return NO;
    return VAQuery(db, "INSERT INTO auth_sessions(token_hash,user_id,csrf,created,last_used) VALUES(?,?,?,?,?)",
                   @[VADigest(token), user ?: NSNull.null, csrf, now, now]) != nil;
}

NSString *VAJSON(id object) {
    NSData *bytes = [NSJSONSerialization dataWithJSONObject:object options:0 error:NULL];
    return [[NSString alloc] initWithData:bytes encoding:NSUTF8StringEncoding];
}

// Age flash data once per HTTP request, even if the handler doesn't read it.
// Refer only to the token digest here so idle session expiry stays independent.
void VAFlashBegin(void) {
    if (VAHasAuthorization() || !VWHeader(@"cookie").length) return;
    if (!getenv("VELA_AUTH_DATABASE_URL") && !sessionKey()) return;
    VATransaction(^id(VAStore *db) {
        NSData *digest = sessionKey();
        if (!digest) return @YES;
        if (!VAQuery(db, "DELETE FROM auth_values WHERE token_hash=? AND flash=2", @[digest])) return nil;
        return VAQuery(db, "UPDATE auth_values SET flash=2 WHERE token_hash=? AND flash=1", @[digest]);
    });
}
