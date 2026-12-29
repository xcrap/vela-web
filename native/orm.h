#import <Foundation/Foundation.h>

#include <string.h>
#include "vela.h"

// One database connection per host worker. A transaction pins its destination.
@interface VWConnection : NSObject
{
    NSUInteger _eventStarts[32];
    NSUInteger _searchStarts[32];
}
@property(copy) NSString *database;
@property(assign) void *handle;
@property(copy) void (^releaseHandle)(void);
@property BOOL postgres, mysql, fresh, failed;
// Private Postgres callers can bind binary values and receive ordered columns.
@property BOOL typedRows;
// SQLite INSERT ... RETURNING yields rows while retaining write semantics.
@property BOOL returningIDs;
@property unsigned depth;
@property uint64_t statements;
@property NSUInteger reservedEvents;
@property(strong) NSMutableDictionary *lookups;
@property(strong) NSMutableSet<NSString *> *observed;
@property(strong) NSMutableArray<NSDictionary *> *events;
@property(copy) NSString *searchModel;
@property(strong) NSMutableArray<NSString *> *searchKeys;
- (void)close;
- (id)query:(NSString *)sql values:(NSArray *)values read:(BOOL)read error:(NSString **)error;
- (id)query:(NSString *)sql values:(NSArray *)values read:(BOOL)read lookup:(NSString *)model error:(NSString **)error;
- (BOOL)transaction:(NSString *)operation error:(NSString **)error;
@end

VWConnection *vwConnect(NSString *database, NSString **error);
void VWDatabaseReset(void);
NSDictionary *VWDatabaseStats(void);
void vwResetStats(void);
void vwResetSearchProfiles(void);
BOOL vwWatchesWrite(VWConnection *db, NSString *model, NSString *op);
NSDictionary *vwSearchProfile(VWConnection *db, NSString *model);
BOOL vwRestoreSearchProfile(VWConnection *db, NSString *model, NSDictionary *profile);
NSArray *vwLockJoinedRows(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op,
                          NSSet **changed, NSString **error);
id vwRegisteredModel(VWConnection *db, NSString *model, NSString *op, NSString *filters,
                     NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error);
void vwRecordQuery(VWConnection *connection, BOOL read, BOOL failed, uint64_t elapsed,
                   NSString *model, NSString *sql);
vx_result vwDatabaseResult(id value, NSString *error);

typedef id VWDriver(VWConnection *connection, NSString *sql, NSArray *values, BOOL read, NSString **error);
VWDriver vwSQLite, vwPostgres, vwMariaDB;

static inline id vwDatabaseError(NSString **error, NSString *reason) {
    *error = reason;
    return nil;
}

static inline NSString *vwText(const void *bytes, size_t length) {
    if (!bytes || memchr(bytes, 0, length)) return nil;
    return [[NSString alloc] initWithBytes:bytes length:length encoding:NSUTF8StringEncoding];
}

// Text protocols can still identify integer and floating point columns.
// Preserve exact decimals and other types as strings.
static inline id vwScalar(NSString *s, BOOL integer, BOOL real) {
    if (!s || !(integer || real)) return s;
    id number = [NSJSONSerialization JSONObjectWithData:[s dataUsingEncoding:NSUTF8StringEncoding]
                                                 options:NSJSONReadingFragmentsAllowed error:NULL];
    return [number isKindOfClass:NSNumber.class] ? number : nil;
}

// Shared helpers used by the query builder, cursor and relation loaders.
NSString *vwIdentifier(id name, BOOL mysql);
NSString *vwBind(NSMutableArray *values, id value, BOOL postgres);
id vwParse(NSString *text);
id vwRunModel(VWConnection *connection, NSString *model, NSString *op, NSString *filters,
              NSString *order, uint64_t page, uint64_t size, NSString *fields, NSString **error);
id vwInsertRows(VWConnection *connection, NSString *table, NSArray *rows, NSString **error);
id vwSearchInsert(VWConnection *db, NSString *table, NSDictionary *row, NSString **error);
id vwSearchInsertMany(VWConnection *db, NSString *table, NSArray *rows, NSString **error);
id vwUpsert(VWConnection *connection, NSString *table, NSArray *args, BOOL capture, NSString **error);
id vwCursor(VWConnection *connection, NSString *model, NSString *order, NSMutableArray *clauses,
            NSMutableArray *values, NSString *token, uint64_t size, NSString **error);
id vwWatch(VWConnection *connection, NSString *op, NSString *model, NSString **error);
id vwMutation(VWConnection *connection, NSString *op, NSString *model, id fields, NSArray *filters, id result);
NSArray *vwPivot(NSString *definition);
NSArray *vwLoad(VWConnection *connection, NSArray *rows, NSString *name, NSArray *relation, NSString **error);

id vwRunLink(VWConnection *db, NSString *table, NSString *key, NSString *definition,
             NSString *op, NSString *keys, NSString **error);
void vwMergeStats(NSDictionary *summary);
