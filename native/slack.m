#import "cors.h"
#import "auth_store.h"
#import "services_fake.h"
#import "slack_signature.h"
#include <curl/curl.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

// Accept only a Slack action path bound to this installation. A notification
// webhook, userinfo, escapes, ports, query strings and fragments are invalid.
static NSString *responsePath(NSDictionary *doc) {
    NSString *url = doc[@"response_url"];
    if (![doc[@"type"] isEqual:@"block_actions"] || ![url isKindOfClass:NSString.class] ||
        !VWMatch(url, @"https://hooks[.]slack[.]com/actions/[AT][A-Z0-9]{1,63}/[0-9]{1,32}/[A-Za-z0-9_-]{1,256}"))
        return nil;
    NSString *owner = [url componentsSeparatedByString:@"/"][4];
    NSDictionary *team = doc[@"team"];
    if (![owner isEqual:doc[@"api_app_id"]] &&
        !([team isKindOfClass:NSDictionary.class] && [owner isEqual:team[@"id"]])) return nil;
    return [url substringFromIndex:@"https://hooks.slack.com".length];
}

// Read the active worker's original form, never a caller-provided document,
// normalized input or a query parameter. Keep signing credentials native.
vx_result vx_ext_slackPayload(void) {
    VWRequest *request = VWCurrent();
    NSData *body = request.state[@"rawBody"];
    if (![request.method isEqual:@"POST"] ||
        ![VWHeader(@"content-type").lowercaseString hasPrefix:@"application/x-www-form-urlencoded"] ||
        !VWSlackSigned(getenv("VELA_SLACK_SIGNING_SECRET"), VWHeader(@"x-slack-request-timestamp").UTF8String,
                       VWHeader(@"x-slack-signature").UTF8String, body.bytes, body.length, time(NULL)))
        return vx_error("Invalid Slack signature");
    // The listener has already checked form encoding and rejected duplicate names.
    NSDictionary *form = [NSJSONSerialization JSONObjectWithData:VWUTF8(request.body) options:0 error:NULL];
    if (![form isKindOfClass:NSDictionary.class] || form.count != 1 ||
        ![form[@"payload"] isKindOfClass:NSString.class]) return vx_error("Invalid Slack form");
    NSData *payload = VWUTF8(form[@"payload"]);
    if (!VWValidJSONObject(payload)) return vx_error("Invalid Slack payload");
    NSDictionary *doc = [NSJSONSerialization JSONObjectWithData:payload options:0 error:NULL];
    // Keep the response capability private to this request. A missing or
    // invalid destination must not prevent ordinary queued interactions.
    NSString *path = responsePath(doc);
    if (path) request.state[@"slack.path"] = path;
    NSMutableDictionary *safe = [NSMutableDictionary dictionary];
    for (NSString *key in @[@"type", @"api_app_id", @"team", @"channel", @"user", @"actions"])
        if (doc[key]) safe[key] = doc[key];
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:safe options:0 error:NULL];
    return encoded ? vx_ok(encoded.bytes, encoded.length) : vx_error("Invalid Slack payload");
}

static size_t readReply(char *bytes, size_t unit, size_t count, void *target) {
    NSMutableData *reply = (__bridge NSMutableData *)target;
    if (!unit || count > (64 - reply.length) / unit) return 0;
    [reply appendBytes:bytes length:unit * count];
    return unit * count;
}

// The signed URL is itself a credential. Never attach a bot token, trace,
// cookie or Authorization header, follow a redirect or expose a provider body.
static BOOL postResponse(NSString *url, NSString *ca, NSData *body) {
    static dispatch_once_t once;
    static BOOL ready;
    dispatch_once(&once, ^{ ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; });
    CURL *curl = ready ? curl_easy_init() : NULL;
    if (!curl) return NO;
    struct curl_slist *fields = curl_slist_append(NULL, "Content-Type: application/json");
    NSMutableData *reply = [NSMutableData data];
    long status = 0;
    if (!fields) goto done;
#define SET(key, value) do { if (curl_easy_setopt(curl, CURLOPT_##key, value)) goto done; } while (0)
    SET(URL, url.UTF8String);
    SET(PROXY, "");
    SET(FOLLOWLOCATION, 0L);
    SET(NOSIGNAL, 1L);
    SET(SSLVERSION, (long)CURL_SSLVERSION_TLSv1_2);
    SET(SSL_VERIFYPEER, 1L);
    SET(SSL_VERIFYHOST, 2L);
    if (ca.length) {
        SET(CAINFO, ca.fileSystemRepresentation);
        SET(CAPATH, NULL);
    }
    SET(CONNECTTIMEOUT_MS, 1000L);
    SET(TIMEOUT_MS, 2000L);
    SET(HTTPHEADER, fields);
    SET(POSTFIELDSIZE_LARGE, (curl_off_t)body.length);
    SET(POSTFIELDS, body.bytes);
    SET(WRITEFUNCTION, readReply);
    SET(WRITEDATA, (__bridge void *)reply);
#undef SET
    if (curl_easy_perform(curl) == CURLE_OK) curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
done:
    curl_slist_free_all(fields);
    curl_easy_cleanup(curl);
    return status == 200 && [[VWDecode(reply) stringByTrimmingCharactersInSet:
                              NSCharacterSet.newlineCharacterSet] isEqual:@"ok"];
}

static NSString *responseOrigin(BOOL queued) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    if (![env[@"VELA_SLACK_RESPONSES"] isEqual:@"1"] || VWIsFake(@"http") || VWIsFake(@"notification"))
        return nil;
    NSString *driver = env[@"VELA_QUEUE_DRIVER"];
    if (queued && (![env[@"VELA_SLACK_JOB_RESPONSES"] isEqual:@"1"] || VWIsFake(@"queue") ||
                   (driver.length && ![driver isEqual:@"sqlite"]))) return nil;
    NSString *port = env[@"VELA_SLACK_RESPONSE_TEST_PORT"];
    NSString *ca = env[@"VELA_SLACK_RESPONSE_TEST_CA"];
    if ([env[@"VELA_ENV"] isEqual:@"testing"]) {
        if (!ca.isAbsolutePath || !VWMatch(port, @"[1-9][0-9]{0,4}") || port.integerValue > 65535)
            return nil;
        return [@"https://127.0.0.1:" stringByAppendingString:port];
    }
    return VWProduction() && !port && !ca ? @"https://hooks.slack.com" : nil;
}

static NSData *responseBody(const char *text) {
    if (vx_len(text) > 262144) return nil;
    NSData *body = [NSData dataWithBytes:text length:vx_len(text)];
    return VWValidJSONObject(body) ? body : nil;
}

static vx_result sendResponse(NSString *origin, NSString *path, NSData *body) {
    NSString *ca = NSProcessInfo.processInfo.environment[@"VELA_SLACK_RESPONSE_TEST_CA"];
    if (!postResponse([origin stringByAppendingString:path], ca, body))
        return vx_error("Slack response unconfirmed");
    return vx_ok("", 0);
}

vx_result vx_ext_slackRespond(const char *text) {
    NSMutableDictionary *state = VWState();
    NSString *path = state[@"slack.path"];
    if (!path || state[@"slack.sent"]) return vx_error("Slack response unavailable");
    NSString *origin = responseOrigin(NO);
    if (!origin) return vx_error("Slack responses disabled");
    NSData *body = responseBody(text);
    if (!body) return vx_error("Invalid Slack response");
    state[@"slack.sent"] = @YES;
    return sendResponse(origin, path, body);
}

// Always use the local job database, independently of the auth store.
// Commit before handing a claimed path to the transport.
static id queueTransaction(NSString *database, id (^work)(VAStore *)) {
    VAStore db = {0};
    id result = nil;
    if (sqlite3_open_v2(database.fileSystemRepresentation, &db.local, SQLITE_OPEN_READWRITE, NULL) == SQLITE_OK &&
        sqlite3_busy_timeout(db.local, 750) == SQLITE_OK &&
        sqlite3_exec(db.local, "PRAGMA foreign_keys=ON; BEGIN IMMEDIATE", NULL, NULL, NULL) == SQLITE_OK) {
        result = work(&db);
        if (!result || sqlite3_exec(db.local, "COMMIT", NULL, NULL, NULL) != SQLITE_OK) {
            sqlite3_exec(db.local, "ROLLBACK", NULL, NULL, NULL);
            result = nil;
        }
    }
    sqlite3_close(db.local);
    return result;
}

vx_result VASlackCipher(const char *input, const char *job, BOOL decrypt);

// Authenticate the exact job, its projected action, expiry and environment.
// The Vela-facing application cipher uses a different key domain.
static NSString *protectPath(NSString *input, BOOL decrypt, NSString *origin, NSString *database,
                             NSNumber *job, NSString *name, NSString *payload, NSNumber *expires) {
    NSString *binding = [NSString stringWithFormat:@"%@\n%@\n%@\n%@\n%@\n%@", origin,
        database.stringByResolvingSymlinksInPath, job, expires, name, payload];
    NSString *purpose = [VADigest(binding) base64EncodedStringWithOptions:0];
    vx_result result = VASlackCipher(input.UTF8String, purpose.UTF8String, decrypt);
    NSString *output = vx_len(result.error) ? nil : @(result.value);
    vx_release(result.value);
    vx_release(result.error);
    return output;
}

static const char *replySchema =
    "CREATE TABLE IF NOT EXISTS _vx_slack_actions("
    "receipt TEXT PRIMARY KEY, expires_at INTEGER NOT NULL) WITHOUT ROWID;"
    "CREATE INDEX IF NOT EXISTS _vx_slack_expiry ON _vx_slack_actions(expires_at);"
    "CREATE TABLE IF NOT EXISTS _vx_slack_replies("
    "job_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL, sealed TEXT NOT NULL, lease BLOB);"
    "CREATE INDEX IF NOT EXISTS _vx_slack_deadline ON _vx_slack_replies(expires_at);"
    "CREATE TRIGGER IF NOT EXISTS _vx_slack_cancel AFTER DELETE ON _vx_jobs BEGIN "
    "DELETE FROM _vx_slack_replies WHERE job_id=OLD.id; END;"
    "CREATE TRIGGER IF NOT EXISTS _vx_slack_revoke AFTER UPDATE ON _vx_jobs BEGIN "
    "DELETE FROM _vx_slack_replies WHERE job_id=OLD.id AND NEW.failed_at IS NOT NULL;"
    "UPDATE _vx_slack_replies SET lease=NULL WHERE job_id=OLD.id; END;"
    "DELETE FROM _vx_slack_actions WHERE expires_at<=unixepoch();"
    "DELETE FROM _vx_slack_replies WHERE expires_at<=unixepoch();";

vx_result vx_ext_slackQueueReply(const char *file, const char *receipt, const char *job, const char *data) {
    NSMutableDictionary *state = VWState();
    NSString *path = state[@"slack.path"], *origin = responseOrigin(YES);
    NSString *database = VWDatabase();
    if (!origin || !path || state[@"slack.sent"] || ![database isEqual:@(file)])
        return vx_error("Slack job response unavailable");
    long long signedAt = VWHeader(@"x-slack-request-timestamp").longLongValue;
    NSNumber *expires = @(MIN(signedAt, time(NULL)) + 1800);
    id queued = queueTransaction(database, ^id(VAStore *db) {
        if (sqlite3_exec(db->local, replySchema, NULL, NULL, NULL) != SQLITE_OK) return nil;
        NSArray *key = @[@(receipt)];
        NSArray *seen = VAQuery(db, "SELECT 1 FROM _vx_slack_actions WHERE receipt=?", key);
        if (!seen || seen.count) return seen;
        if (!VAQuery(db, "INSERT INTO _vx_slack_actions VALUES(?,?)", @[@(receipt), expires]) || !db->changes ||
            !VAQuery(db, "INSERT INTO _vx_jobs(name,payload) VALUES(?,?)", @[@(job), @(data)]) || !db->changes)
            return nil;
        NSNumber *number = @(sqlite3_last_insert_rowid(db->local));
        NSString *sealed = protectPath(path, NO, origin, database, number, @(job), @(data), expires);
        if (!sealed || !VAQuery(db, "INSERT INTO _vx_slack_replies(job_id,expires_at,sealed) VALUES(?,?,?)",
                                @[number, expires, sealed]) || !db->changes) return nil;
        return @YES;
    });
    if (!queued) return vx_error("Cannot queue Slack response");
    state[@"slack.sent"] = @YES;
    return vx_ok("", 0);
}

vx_result vx_ext_slackJobRespond(const char *file, const char *job, const char *text) {
    NSDictionary *env = NSProcessInfo.processInfo.environment;
    NSString *token = env[@"VELA_JOB_ID"], *attempt = env[@"VELA_JOB_ATTEMPT"];
    NSString *lease = env[@"VELA_SLACK_JOB_LEASE"], *origin = responseOrigin(YES);
    if (!origin || VWCurrent() || !VWMatch(lease, @"[1-9][0-9]{0,18}:[1-9][0-9]{0,9}:[a-f0-9]{64}") ||
        !VWMatch(token, @"job:[1-9][0-9]{0,18}") || !VWMatch(attempt, @"[1-9][0-9]{0,2}"))
        return vx_error("Slack job response unavailable");
    // A nested job or an orphan cannot inherit the original worker's grant.
    NSArray *grant = [lease componentsSeparatedByString:@":"];
    if ([grant[1] longLongValue] != getppid()) return vx_error("Slack job response unavailable");
    NSData *body = responseBody(text);
    if (!body) return vx_error("Invalid Slack response");
    NSString *database = @(file), *name = @(job);
    NSNumber *number = @([token substringFromIndex:4].longLongValue);
    __block long long deadline = 0;
    NSString *path = queueTransaction(database, ^id(VAStore *db) {
        NSArray *row = VAQuery(db,
            "SELECT r.sealed,j.payload,r.expires_at,j.available_at-30 FROM _vx_slack_replies r "
            "JOIN _vx_jobs j ON j.id=r.job_id WHERE j.id=? AND j.name=? AND j.generation=? AND j.attempts=? "
            "AND r.lease=? AND j.failed_at IS NULL AND j.error IS NULL "
            "AND j.available_at>unixepoch()+30 AND r.expires_at>unixepoch()",
            @[number, name, @([grant[0] longLongValue]), @(attempt.longLongValue), VADigest(lease)]);
        if (row.count != 4 || ![row[0] isKindOfClass:NSString.class] || ![row[1] isKindOfClass:NSString.class] ||
            ![row[2] isKindOfClass:NSNumber.class] || ![row[3] isKindOfClass:NSNumber.class]) return nil;
        deadline = MIN([row[2] longLongValue], [row[3] longLongValue]);
        NSString *opened = protectPath(row[0], YES, origin, database, number, name, row[1], row[2]);
        if (!opened || !VAQuery(db, "DELETE FROM _vx_slack_replies WHERE job_id=?", @[number]) || !db->changes)
            return nil;
        return opened;
    });
    if (!path || deadline <= time(NULL)) return vx_error("Slack job response unavailable");
    return sendResponse(origin, path, body);
}
