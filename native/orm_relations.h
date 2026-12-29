#import "orm.h"

// Validated before any branch is loaded, including branches with no parents.
@interface VWRelation : NSObject
@property(copy) NSString *name, *model, *source, *target;
@property(copy) NSString *intermediate, *ownerKey, *joinKey;
@property(copy) NSString *discriminator;
@property(copy) NSDictionary *models;
@property(copy) NSArray<NSString *> *columns, *pivotColumns;
@property(copy) NSArray<NSArray *> *filters;
@property(copy) NSArray<VWRelation *> *children;
@property(copy) NSString *aggregate, *measure;
@property(copy) NSString *order, *direction;
@property NSUInteger take;
@property BOOL pivot, single, latest, pivotOrder;
@end

VWRelation *vwPlanRelation(NSString *name, NSArray *definition);
NSMutableArray *vwPredicates(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values, BOOL *bulk);
NSString *vwFTS5Terms(NSString *words, NSMutableArray *values);
NSString *vwJoinCondition(VWConnection *db, id definition, NSString *left, NSString *right);
NSString *vwJSONCondition(VWConnection *db, NSString *column, NSString *op, NSArray *args, NSMutableArray *values);
NSString *vwDateCondition(VWConnection *db, NSString *column, NSString *op, NSArray *args, NSMutableArray *values);
NSString *vwSameValue(VWConnection *db, NSString *a, NSString *b);
BOOL vwWritableColumn(VWConnection *db, NSString *column);
NSArray *vwProjection(VWConnection *db, NSString *fields, BOOL aliases, NSMutableArray *names);
NSString *vwFilteredTable(VWConnection *db, NSString *model, NSArray *pairs, NSMutableArray *values);
id vwUpdateFrom(VWConnection *db, NSString *model, NSArray *pairs, NSArray *args, NSString *op, NSString **error);
NSArray *vwSetQuery(VWConnection *db, NSString *model, NSArray *pairs, NSString *op, NSArray *args,
                    NSString *order, uint64_t page, uint64_t size, NSString **error);
NSString *vwRelatedCondition(VWConnection *db, NSString *outer, NSArray *spec, NSMutableArray *values);
NSArray *vwFetchRelation(VWConnection *db, VWRelation *plan, NSString *model,
                         NSArray *keys, NSUInteger limit, NSString **error);
