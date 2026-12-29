#import "orm.h"

// One synchronous request per worker. Totals span connection switches, but
// a repeated statement on a different database starts its own group.
static NSString *const statsKey = @"vela.orm.stats";
enum { maxPatterns = 64, maxPatternSize = 1024, warnAfter = 3 };

@interface VWQueryStats : NSObject
@property uint64_t reads, writes, failed, nanos;
@property BOOL truncated;
@property(strong) NSMutableArray *patterns;
@end
@implementation VWQueryStats
@end

@interface VWLookup : NSObject
@property(copy) NSString *driver, *table, *shape;
@property uint64_t count, nanos;
@end
@implementation VWLookup
@end

void vwResetStats(void) {
    [NSThread.currentThread.threadDictionary removeObjectForKey:statsKey];
}

void vwRecordQuery(VWConnection *db, BOOL read, BOOL failed, uint64_t elapsed,
                   NSString *model, NSString *sql) {
    NSMutableDictionary *thread = NSThread.currentThread.threadDictionary;
    VWQueryStats *stats = thread[statsKey];
    if (!stats) thread[statsKey] = stats = [VWQueryStats new];
    if (read) stats.reads++;
    else stats.writes++;
    stats.nanos += elapsed;
    if (failed) stats.failed++;
    // Only the query builder supplies a model. Neither raw schema SQL,
    // migration text, bindings nor database paths enter the diagnostics.
    if (!model || failed) return;
    VWLookup *pattern = db.lookups[sql];
    if (!pattern) {
        if (stats.patterns.count >= maxPatterns || sql.length > maxPatternSize) {
            stats.truncated = YES;
            return;
        }
        pattern = [VWLookup new];
        pattern.driver = db.postgres ? @"postgres" : db.mysql ? @"mysql" : @"sqlite";
        pattern.table = model;
        pattern.shape = sql;
        if (!db.lookups) db.lookups = [NSMutableDictionary dictionary];
        if (!stats.patterns) stats.patterns = [NSMutableArray array];
        db.lookups[sql] = pattern;
        [stats.patterns addObject:pattern];
    }
    pattern.count++;
    pattern.nanos += elapsed;
}

void vwMergeStats(NSDictionary *summary) {
    NSMutableDictionary *thread = NSThread.currentThread.threadDictionary;
    VWQueryStats *stats = thread[statsKey];
    if (!stats) thread[statsKey] = stats = [VWQueryStats new];
    stats.reads += [summary[@"reads"] unsignedLongLongValue];
    stats.writes += [summary[@"writes"] unsignedLongLongValue];
    stats.failed += [summary[@"failed"] unsignedLongLongValue];
    stats.nanos += [summary[@"elapsed_us"] unsignedLongLongValue] * 1000;
    // The isolated session reports totals, never its individual SQL shapes.
    if ([summary[@"truncated"] boolValue] || [summary[@"n_plus_one"] unsignedLongLongValue]) stats.truncated = YES;
}

NSDictionary *VWDatabaseStats(void) {
    VWQueryStats *stats = NSThread.currentThread.threadDictionary[statsKey];
    NSMutableArray *warnings = [NSMutableArray array];
    for (VWLookup *p in stats.patterns) {
        if (p.count >= warnAfter) {
            [warnings addObject:@{@"driver":p.driver, @"table":p.table, @"shape":p.shape,
                                  @"count":@(p.count), @"elapsed_us":@(p.nanos / 1000)}];
        }
    }
    return @{@"count":@(stats.reads + stats.writes), @"reads":@(stats.reads),
             @"writes":@(stats.writes), @"failed":@(stats.failed), @"elapsed_us":@(stats.nanos / 1000),
             @"n_plus_one":@(warnings.count), @"warnings":[warnings copy], @"truncated":@(stats.truncated)};
}

uint64_t vx_ext_ormQueryCount(void) {
    VWQueryStats *stats = NSThread.currentThread.threadDictionary[statsKey];
    return stats.reads + stats.writes;
}

vx_result vx_ext_ormStats(void) {
    @autoreleasepool {
        return vwDatabaseResult(VWDatabaseStats(), nil);
    }
}
