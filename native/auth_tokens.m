#import "auth_store.h"
#import "transport.h"

BOOL VAHasAuthorization(void) {
    // An empty Authorization header also disables all cookie fallback.
    return VWCurrent().headers[@"authorization"] != nil;
}

uint64_t vx_ext_authHasAuthorization(void) { return VAHasAuthorization(); }

NSNumber *VAUserID(VAStore *db, NSString *permission) {
    if (!VAHasAuthorization()) {
        NSArray *session = VASession(db);
        return session.count && session[2] != NSNull.null ? session[2] : nil;
    }
    NSString *header = VWHeader(@"authorization");
    if (!VWMatch(header, @"(?i:Bearer) vxt_[a-f0-9]{64}")) return nil;
    NSData *fingerprint = VADigest([header substringFromIndex:7]);
    NSArray *row = VAQuery(db, db->postgres ?
        "SELECT user_id FROM auth_tokens WHERE token_hash=? AND expires>? AND (? OR jsonb_exists(abilities,?))" :
        "SELECT user_id FROM auth_tokens WHERE token_hash=? AND expires>? "
        "AND (? OR EXISTS(SELECT 1 FROM json_each(abilities) WHERE value=?))",
                           @[fingerprint, @(db->now), @(!permission), permission ?: @""]);
    return row.firstObject;
}

static NSString *issue(VAStore *db, NSNumber *uid, NSData *sessionID, NSString *name, NSString *permission, NSString *abilities) {
    // A long-lived cookie alone cannot mint another long-lived credential.
    NSArray *recent = VAQuery(db, "SELECT 1 FROM auth_sessions WHERE token_hash=? AND created>?",
                              @[sessionID, @(db->now - 900)]);
    if (!recent) return nil;
    if (!recent.count) return @"recent";
    NSArray *scopes = permission.length ? @[permission] : @[];
    if (abilities.length) {
        if (permission.length || abilities.length > 4096) return @"invalid";
        scopes = [NSJSONSerialization JSONObjectWithData:VWUTF8(abilities) options:0 error:NULL];
        if (![scopes isKindOfClass:NSArray.class] || scopes.count > 16) return @"invalid";
    }
    NSMutableSet *seen = [NSMutableSet set];
    for (NSString *ability in scopes) {
        if (![ability isKindOfClass:NSString.class] || !ability.length || [seen containsObject:ability] ||
            VWUTF8(ability).length > 80 || !VWDecode(VWUTF8(ability))) return @"invalid";
        [seen addObject:ability];
        NSArray *grant = VAQuery(db, "SELECT 1 FROM auth_permissions WHERE user_id=? AND permission=?",
                                 @[uid, ability]);
        if (!grant) return nil;
        if (!grant.count) return @"forbidden";
    }
    if (!VAQuery(db, "DELETE FROM auth_tokens WHERE user_id=? AND expires<=?", @[uid, @(db->now)]))
        return nil;
    NSArray *count = VAQuery(db, "SELECT count(*) FROM auth_tokens WHERE user_id=?", @[uid]);
    if (!count.count) return nil;
    if ([count[0] integerValue] >= 32) return @"limit";
    NSString *secret = [@"vxt_" stringByAppendingString:VARandomToken()];
    NSNumber *expires = @(db->now + 30 * 86400);
    NSArray *added = VAQuery(db, "INSERT INTO auth_tokens(token_hash,user_id,name,permission,expires,abilities) "
                                 "VALUES(?,?,?,?,?,?) RETURNING id",
                         @[VADigest(secret), uid, name, permission, expires, VAJSON(scopes)]);
    if (!added.count) return nil;
    NSDictionary *token = @{@"id":added[0], @"name":name,
                            @"token":secret, @"permission":permission, @"expires":expires, @"abilities":scopes};
    NSData *data = [NSJSONSerialization dataWithJSONObject:token options:0 error:NULL];
    return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
}

// Keep the browser list free of bearer secrets and pass distinct field names
// to the form. Every submitted ability is checked again by issue().
static NSString *settings(VAStore *db, NSNumber *uid) {
    NSArray *fields = VAQuery(db, db->postgres ?
        "SELECT coalesce(json_agg(json_build_object('name',permission)), '[]') FROM "
        "(SELECT permission FROM auth_permissions WHERE user_id=? AND octet_length(permission) "
        "BETWEEN 1 AND 80 ORDER BY permission LIMIT 100) AS fields" :
        "SELECT json_group_array(json_object('name',permission)) FROM "
        "(SELECT permission FROM auth_permissions WHERE user_id=? AND length(CAST(permission AS BLOB)) "
        "BETWEEN 1 AND 80 ORDER BY permission LIMIT 100)", @[uid]);
    NSArray *rows = VAQuery(db, db->postgres ?
        "SELECT coalesce(json_agg(json_build_object('id',id,'name',name,"
        "'expires',(to_timestamp(expires) AT TIME ZONE 'UTC')::date,"
        "'access',coalesce((SELECT string_agg(value,', ') FROM jsonb_array_elements_text(abilities)),"
        "'Basic access')) ORDER BY id), '[]') FROM auth_tokens WHERE user_id=? AND expires>?" :
        "SELECT json_group_array(json_object('id',id,'name',name,'expires',date(expires,'unixepoch'),"
        "'access',coalesce((SELECT group_concat(value,', ') FROM json_each(abilities)), 'Basic access'))) "
        "FROM (SELECT id,name,abilities,expires FROM auth_tokens WHERE user_id=? AND expires>? ORDER BY id)",
        @[uid, @(db->now)]);
    if (!fields.count || !rows.count) return nil;
    return [NSString stringWithFormat:@"{\"permissions\":%@,\"tokens\":%@}", fields[0], rows[0]];
}

const char *vx_ext_authTokens(const char *method, const char *key, const char *scope, const char *abilities, const char *token) {
    NSString *result = VATransaction(^id(VAStore *db) {
        // Only a signed-in browser with a matching synchronizer token can
        // manage credentials. Bearers never fall back to a cookie.
        NSArray *session = VASession(db);
        if (!session) return nil;
        if (!VAVerified(session, token)) return @"forbidden";
        NSNumber *uid = session[2];
        if ((id)uid == NSNull.null) return @"guest";
        if (!strcmp(method, "FORM")) return settings(db, uid);
        if (!strcmp(method, "POST")) return issue(db, uid, session[0], @(key), @(scope), @(abilities));
        if (!strcmp(method, "DELETE")) {
            if (!VAQuery(db, "DELETE FROM auth_tokens WHERE user_id=? AND CAST(id AS TEXT)=?", @[uid, @(key)]))
                return nil;
            return db->changes == 1 ? @"{\"ok\":true}" : @"missing";
        }
        if (strcmp(method, "GET")) return nil;
        NSArray *list = VAQuery(db, db->postgres ?
            "SELECT coalesce(json_agg(json_build_object('id',id,'name',name,'permission',permission,"
            "'abilities',abilities,'expires',expires) ORDER BY id), '[]') "
            "FROM auth_tokens WHERE user_id=? AND expires>?" :
            "SELECT json_group_array(json_object('id',id,'name',name,'permission',permission,"
            "'abilities',json(abilities),'expires',expires)) "
            "FROM (SELECT id,name,permission,abilities,expires FROM auth_tokens WHERE user_id=? AND expires>? ORDER BY id)",
            @[uid, @(db->now)]);
        return list.firstObject;
    });
    return VWText(result);
}
