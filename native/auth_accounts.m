#import "auth_store.h"
#import "auth_crypto.h"
#ifndef __linux__
#import <CommonCrypto/CommonCryptoError.h>
#import <CommonCrypto/CommonKeyDerivation.h>
#endif

enum { MaxAttempts = 5, Window = 60 };

// This starter accepts ASCII mailboxes. Registration never grants a permission.
NSString *VAMailbox(const char *input) {
    if (strlen(input) > 254) return nil;
    NSString *email = @(input);
    NSString *pattern = @"[A-Za-z0-9_+%-]+(?:\\.[A-Za-z0-9_+%-]+)*@"
                         "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                         "(?:\\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+";
    NSRange hit = [email rangeOfString:pattern options:NSRegularExpressionSearch];
    if (hit.location != 0 || hit.length != email.length || [email rangeOfString:@"@"].location > 64)
        return nil;
    return email.lowercaseString;
}

static NSUInteger characters(const char *s) {
    NSUInteger n = 0;
    for (; *s; s++) n += (*s & 0xc0) != 0x80;
    return n;
}

BOOL VAValidPassword(const char *password) {
    return strlen(password) <= 1024 && characters(password) >= 15;
}

NSData *VAPasswordHash(const char *password, NSData *salt, uint32_t rounds) {
    NSMutableData *hash = [NSMutableData dataWithLength:32];
#ifdef __linux__
    size_t size = strlen(password);
    if (size > INT_MAX || salt.length > INT_MAX || rounds > INT_MAX) return nil;
    int rc = PKCS5_PBKDF2_HMAC(password, (int)size, salt.bytes, (int)salt.length, (int)rounds,
                               EVP_sha256(), (int)hash.length, hash.mutableBytes);
    return rc == 1 ? hash : nil;
#else
    int rc = CCKeyDerivationPBKDF(kCCPBKDF2, password, strlen(password), salt.bytes, salt.length,
                                  kCCPRFHmacAlgSHA256, rounds, hash.mutableBytes, hash.length);
    return rc == kCCSuccess ? hash : nil;
#endif
}

NSData *VASalt(void) {
    unsigned char bytes[16];
    arc4random_buf(bytes, sizeof(bytes));
    return [NSData dataWithBytes:bytes length:sizeof(bytes)];
}

// Reserve an attempt atomically before doing expensive work outside the lock.
NSUInteger VAReserve(VAStore *db, NSString *email, const char *token) {
    NSArray *session = VASession(db);
    if (!session) return 500;
    if (!VAVerified(session, token)) return 403;
    NSNumber *now = @(db->now);
    if (!VAQuery(db, "DELETE FROM auth_attempts WHERE expires <= ?", @[now])) return 500;
    if (!VAQuery(db, "INSERT INTO auth_attempts(email, attempts, expires) VALUES(?,1,?) "
                     "ON CONFLICT(email) DO UPDATE SET attempts=auth_attempts.attempts+1 WHERE auth_attempts.attempts < ?",
                 @[email, @(now.longLongValue + Window), @(MaxAttempts)])) return 500;
    return db->changes == 1 ? 200 : 429;
}

uint64_t vx_ext_authLogin(const char *address, const char *password, const char *token, uint64_t create) {
    NSString *email = VAMailbox(address);
    if (!email || strlen(password) > 1024 || (create && !VAValidPassword(password))) return 422;

    __block NSArray *account = nil;
    NSNumber *status = VATransaction(^id(VAStore *db) {
        NSUInteger code = VAReserve(db, email, token);
        if (code != 200) return @(code);
        account = VAQuery(db, "SELECT id, salt, password_hash, rounds FROM auth_users WHERE email=?", @[email]);
        return account ? @200 : nil;
    });
    if (!status) return 500;
    if (status.integerValue == 429) VWSetHeader(@"Retry-After", @"60");
    if (status.integerValue != 200) return status.unsignedLongLongValue;

    // Unknown accounts still take the password-derivation path.
    NSData *salt = account.count ? account[1] : VASalt();
    uint32_t rounds = account.count ? [account[3] unsignedIntValue] : VANewRounds;
    NSData *hash = VAPasswordHash(password, salt, rounds);
    if (!hash) return 500;
    if (!create && (!account.count || timingsafe_bcmp(hash.bytes, [account[2] bytes], hash.length) != 0))
        return 401;

    NSString *issued = VARandomToken();
    status = VATransaction(^id(VAStore *db) {
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!VAVerified(session, token)) return @403;
        NSNumber *uid;
        if (create) {
            NSArray *added = VAQuery(db, "INSERT INTO auth_users(email,salt,password_hash,rounds) VALUES(?,?,?,?) "
                                         "ON CONFLICT(email) DO NOTHING RETURNING id", @[email, salt, hash, @(rounds)]);
            if (!added) return nil;
            if (!added.count) return @409;
            uid = added[0];
        } else {
            // A concurrent password change or account deletion revokes this attempt.
            uid = account[0];
            NSArray *current = VAQuery(db, db->postgres ?
                                       "SELECT 1 FROM auth_users WHERE id=? AND email=? AND password_hash=? FOR UPDATE" :
                                       "SELECT 1 FROM auth_users WHERE id=? AND email=? AND password_hash=?",
                                       @[uid, email, hash]);
            if (!current) return nil;
            if (!current.count) return @401;
        }
        NSNumber *login = VAFinishLogin(db, uid, issued);
        if (!login) return nil;
        if (!VAQuery(db, "DELETE FROM auth_attempts WHERE email=?", @[email])) return nil;
        return create ? @201 : login;
    });
    if (status.integerValue >= 200 && status.integerValue <= 202) VASetCookie(issued);
    return status ? status.unsignedLongLongValue : 500;
}

// Re-check that this exact session still exists before any mutation. A password
// change revokes it, so deriving the hash doesn't need to hold a write lock.
NSUInteger VACheckPassword(const char *password, const char *csrf, NSData **sessionID) {
    if (!*password || strlen(password) > 1024) return 422;
    __block NSArray *account, *session;
    NSNumber *status = VATransaction(^id(VAStore *db) {
        session = VASession(db);
        if (!VAVerified(session, csrf)) return @403;
        if (session[2] == NSNull.null) return @401;
        NSString *key = [@"password:" stringByAppendingString:[session[2] stringValue]];
        NSUInteger code = VAReserve(db, key, csrf);
        if (code != 200) return @(code);
        account = VAQuery(db, "SELECT salt,password_hash,rounds FROM auth_users WHERE id=?", @[session[2]]);
        return account.count ? @200 : nil;
    });
    if (!status || status.integerValue != 200) return status ? status.integerValue : 500;
    NSData *hash = VAPasswordHash(password, account[0], [account[2] unsignedIntValue]);
    if (!hash || [account[1] length] != hash.length) return 500;
    if (timingsafe_bcmp(hash.bytes, [account[1] bytes], hash.length)) return 401;
    NSString *key = [@"password:" stringByAppendingString:[session[2] stringValue]];
    id cleared = VATransaction(^id(VAStore *db) {
        return VAQuery(db, "DELETE FROM auth_attempts WHERE email=?", @[key]);
    });
    if (!cleared) return 500;
    *sessionID = session[0];
    return 200;
}
