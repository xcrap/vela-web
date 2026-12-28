#import <Foundation/Foundation.h>
#import <sqlite3.h>
#import "web.h"
#import "vela.h"

@class VWConnection;
typedef struct {
    sqlite3 *local;
    __unsafe_unretained VWConnection *postgres;
    time_t now;
    long long changes;
} VAStore;

id VASharedTransaction(NSString *url, id (^body)(VAStore *db));
NSArray *VASharedQuery(VAStore *db, const char *sql, NSArray *args);
BOOL VAMail(VAStore *db, NSString *recipient, NSString *subject, NSString *body);

// Statement results are nil for errors, [] for no rows, or the single row.
NSArray *VAQuery(VAStore *db, const char *sql, NSArray *args);
id VATransaction(id (^body)(VAStore *db));
id VAStoreTransaction(NSString *path, id (^body)(VAStore *db));
NSString *VARandomToken(void);
NSData *VADigest(NSString *text);
BOOL VAHasAuthorization(void);
NSNumber *VAUserID(VAStore *db, NSString *permission);
NSArray *VASession(VAStore *db);
BOOL VAVerified(NSArray *session, const char *token);
BOOL VAReplace(VAStore *db, NSString *token, NSNumber *user, NSString *csrf);
void VASetCookie(NSString *token);

enum { VANewRounds = 600000 };
NSString *VAMailbox(const char *input);
NSUInteger VAReserve(VAStore *db, NSString *key, const char *token);
BOOL VAValidPassword(const char *password);
NSData *VASalt(void);
NSData *VAPasswordHash(const char *password, NSData *salt, uint32_t rounds);

// A successful first factor creates either a full session or a short guest challenge.
NSNumber *VAFinishLogin(VAStore *db, NSNumber *uid, NSString *issued);
NSUInteger VACheckPassword(const char *password, const char *csrf, NSData **sessionID);
NSString *VAJSON(id object);
NSData *VAWrapSeed(NSNumber *uid, NSData *seed);
NSData *VAUnwrapSeed(NSNumber *uid, NSData *wrapped);
NSNumber *VATimeStep(NSData *seed, const char *code, uint64_t previous);
NSString *VASetupJSON(NSData *seed, NSString *email);

NSArray<NSData *> *VAKeys(NSString *domain);
NSData *VAMac(NSData *key, NSString *text);
vx_result VACookieCipher(const char *input, const char *name, BOOL decrypt);
void VAFlashBegin(void);
