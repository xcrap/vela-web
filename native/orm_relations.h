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
NSArray *vwSetQuery(VWConnection *db, NSString *model, NSArray *pairs, NSString *op, NSArray *args,
                    NSString *order, uint64_t page, uint64_t size, NSString **error);
NSString *vwRelatedCondition(VWConnection *db, NSString *outer, NSArray *spec, NSMutableArray *values);
NSArray *vwFetchRelation(VWConnection *db, VWRelation *plan, NSString *model,
                         NSArray *keys, NSUInteger limit, NSString **error);
