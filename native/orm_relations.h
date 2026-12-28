#import "orm.h"

// Validated before any branch is loaded, including branches with no parents.
@interface VWRelation : NSObject
@property(copy) NSString *name, *model, *source, *target;
@property(copy) NSString *intermediate, *ownerKey, *joinKey;
@property(copy) NSString *discriminator;
@property(copy) NSDictionary *models;
@property(copy) NSArray<NSString *> *columns;
@property(copy) NSArray<NSArray *> *filters;
@property(copy) NSArray<VWRelation *> *children;
@property BOOL pivot, single, latest, counted;
@end

VWRelation *vwPlanRelation(NSString *name, NSArray *definition);
NSArray *vwFetchRelation(VWConnection *db, VWRelation *plan, NSString *model,
                         NSArray *keys, NSUInteger limit, NSString **error);
