#import <Foundation/Foundation.h>
#import <sqlite3.h>
#import "web.h"
#import "vela.h"

// Statement results are nil for errors, [] for no rows, or the single row.
NSArray *VAQuery(sqlite3 *db, const char *sql, NSArray *args);
id VATransaction(id (^body)(sqlite3 *db));
NSString *VARandomToken(void);
NSData *VADigest(NSString *text);
BOOL VAHasAuthorization(void);
NSNumber *VAUserID(sqlite3 *db, NSString *permission);
NSArray *VASession(sqlite3 *db);
BOOL VAVerified(NSArray *session, const char *token);
BOOL VAReplace(sqlite3 *db, NSString *token, NSNumber *user, NSString *csrf);
void VASetCookie(NSString *token);

enum { VANewRounds = 600000 };
NSString *VAMailbox(const char *input);
NSUInteger VAReserve(sqlite3 *db, NSString *key, const char *token);
BOOL VAValidPassword(const char *password);
NSData *VASalt(void);
NSData *VAPasswordHash(const char *password, NSData *salt, uint32_t rounds);

// A successful first factor creates either a full session or a short guest challenge.
NSNumber *VAFinishLogin(sqlite3 *db, NSNumber *uid, NSString *issued);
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
