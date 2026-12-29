#import "orm_pool.h"
#import "db_async.h"
#import "transport.h"
#include <stdio.h>
#include <unistd.h>

// One session for the entire batch, including row locks and pivot savepoints.
// A failed or oversized result rolls back before the child can report success.
static NSString *encode(id value) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:value options:0 error:NULL];
    return data ? [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : nil;
}

static NSArray *triple(NSString *fields) {
    NSArray *args = vwParse(fields);
    if (![args isKindOfClass:NSArray.class] || args.count != 3) return nil;
    for (id part in args) if (![part isKindOfClass:NSString.class]) return nil;
    return args;
}

static id matchRow(VWConnection *db, NSString *model, NSArray *args, BOOL change, NSString **error) {
    if (!args || !vwIdentifier(args[0], db.mysql) || ![vwParse(args[2]) isKindOfClass:NSDictionary.class])
        return vwDatabaseError(error, @"Expected a unique lookup and a model object");
    NSArray *match = @[args[0], @"=", args[1]];
    NSString *filters = encode(@[match]);
    NSArray *rows = vwRunModel(db, model, @"forUpdate", filters, @"", 1, 2, @"", error);
    if (!rows) return nil;
    if (rows.count > 1) return vwDatabaseError(error, @"Ambiguous lookup");
    NSDictionary *found = rows.firstObject;
    if (!found) {
        if (!vwRegisteredModel(db, model, @"insertRelated", @"[]", @"", 0, 0, encode(args), error)) return nil;
    } else {
        if (!change) return found;
        if (!found[@"id"] || found[@"id"] == NSNull.null) return vwDatabaseError(error, @"Missing model ID");
        NSString *target = encode(@[match, @[@"id", @"=", [found[@"id"] description]]]);
        if (!vwRegisteredModel(db, model, @"update", target, @"", 0, 0, args[2], error)) return nil;
    }
    id saved = vwRunModel(db, model, @"first", filters, @"", 0, 0, @"", error);
    if (!saved || saved == NSNull.null || (found && ![found[@"id"] isEqual:saved[@"id"]]))
        return vwDatabaseError(error, @"Missing or changed model ID");
    return saved;
}

static id runStep(VWConnection *db, NSArray *step, NSString **error) {
    NSString *model = step[0], *op = step[1], *fields = step[6];
    if ([op isEqual:@"firstOrCreate"] || [op isEqual:@"updateOrCreate"])
        return matchRow(db, model, triple(fields), [op isEqual:@"updateOrCreate"], error);
    if ([@[@"related", @"attach", @"detach", @"toggle", @"sync", @"attachWithPivot",
           @"syncWithPivot", @"updatePivot"] containsObject:op]) {
        NSArray *args = triple(fields);
        return args ? vwRunLink(db, model, args[0], args[1], op, args[2], error) : nil;
    }
    if (![@[@"all", @"first", @"firstOrFail", @"count", @"forUpdate", @"insert", @"insertRelated", @"insertMany",
            @"upsert", @"increment", @"update", @"delete", @"updateFrom", @"updateFromLatest",
            @"updateFromSum"] containsObject:op]) return nil;
    BOOL require = [op isEqual:@"firstOrFail"];
    id row = vwRegisteredModel(db, model, require ? @"first" : op, step[2], step[3],
                        [step[4] unsignedLongLongValue], [step[5] unsignedLongLongValue], fields, error);
    return require && row == NSNull.null ? nil : row;
}

static BOOL validSteps(NSArray *steps) {
    if (![steps isKindOfClass:NSArray.class] || !steps.count || steps.count > 64) return NO;
    for (NSArray *step in steps) {
        if (![step isKindOfClass:NSArray.class] || step.count != 7) return NO;
        for (int i = 0; i < 7; i++)
            if (![step[i] isKindOfClass:(i == 4 || i == 5) ? NSNumber.class : NSString.class]) return NO;
    }
    return YES;
}

static NSData *perform(VWConnection *db, NSDictionary *job) {
    NSString *error = nil;
    uint64_t deadline = [job[@"deadline"] unsignedLongLongValue];
    if (VWDBNow() >= deadline || ![db transaction:@"begin" error:&error]) return nil;
    NSMutableArray *results = [NSMutableArray array];
    NSUInteger size = 0;
    for (NSArray *step in job[@"steps"]) {
        @autoreleasepool {
            if (VWDBNow() >= deadline) return nil;
            id value = runStep(db, step, &error);
            if (!value) return nil;
            NSData *part = [NSJSONSerialization dataWithJSONObject:value options:NSJSONWritingFragmentsAllowed error:NULL];
            if (!part || (size += part.length) > VWDBBytes) return nil;
            [results addObject:value];
        }
    }
    NSDictionary *out = @{@"value":[job[@"single"] boolValue] ? results.firstObject : results,
                          @"events":db.events, @"stats":VWDatabaseStats()};
    NSData *data = [NSJSONSerialization dataWithJSONObject:out options:0 error:NULL];
    if (!data || data.length > VWDBBytes || VWDBNow() >= deadline ||
        ![db transaction:@"commit" error:&error]) return nil;
    return data;
}

// Only model metadata and destination fingerprints cross the private worker
// socket. Projection sets must be rebuilt before the transaction starts.
static NSDictionary *snapshot(VWConnection *owner, NSArray *steps) {
    NSMutableDictionary *profiles = [NSMutableDictionary dictionary];
    for (NSArray *step in steps) {
        NSString *model = step[0];
        if (profiles[model]) continue;
        NSDictionary *profile = vwSearchProfile(owner, model);
        if (!profile) continue;
        NSMutableDictionary *saved = [profile mutableCopy];
        saved[@"fields"] = [profile[@"fields"] allObjects];
        saved[@"inputs"] = [profile[@"inputs"] allObjects];
        profiles[model] = saved;
    }
    return profiles;
}

static BOOL restoreProfiles(VWConnection *db, NSDictionary *profiles) {
    if (![profiles isKindOfClass:NSDictionary.class] || profiles.count > 64) return NO;
    for (NSString *model in profiles) {
        NSDictionary *saved = profiles[model];
        if (!vwIdentifier(model, db.mysql) || [model.lowercaseString isEqual:@"_vx_search_outbox"] ||
            ![saved isKindOfClass:NSDictionary.class] || saved.count != 7 ||
            ![saved[@"filtered"] isKindOfClass:NSNumber.class] || ![saved[@"bulk"] isKindOfClass:NSNumber.class] ||
            ![saved[@"column"] isKindOfClass:NSString.class]) return NO;
        NSMutableDictionary *profile = [saved mutableCopy];
        for (NSString *field in @[@"fields", @"inputs"]) {
            NSString *digest = saved[[field isEqual:@"fields"] ? @"keywords" : @"vectors"];
            NSArray *names = saved[field];
            if (![names isKindOfClass:NSArray.class] || names.count > 64 ||
                ![digest isKindOfClass:NSString.class] ||
                (names.count ? !VWMatch(digest, @"[0-9a-f]{64}") : digest.length != 0)) return NO;
            for (id name in names) if (!vwIdentifier(name, db.mysql)) return NO;
            profile[field] = [NSSet setWithArray:names];
        }
        NSSet *fields = profile[@"fields"], *inputs = profile[@"inputs"];
        NSString *column = profile[@"column"];
        if ((!fields.count && !inputs.count) || (fields.count && ![fields containsObject:@"id"]) ||
            (inputs.count && (!vwIdentifier(column, db.mysql) || [inputs containsObject:column] ||
                              [fields containsObject:column])) ||
            !vwRestoreSearchProfile(db, model, profile)) return NO;
    }
    return YES;
}

int VWRunModelBatch(void) {
    NSMutableData *input = [NSMutableData data];
    char block[16384];
    ssize_t n;
    while ((n = read(STDIN_FILENO, block, sizeof block)) > 0) {
        if (input.length + n > VWDBBytes) return 2;
        [input appendBytes:block length:n];
    }
    NSDictionary *job = [NSJSONSerialization JSONObjectWithData:input options:0 error:NULL];
    if (n < 0 || ![job isKindOfClass:NSDictionary.class] || !validSteps(job[@"steps"]) ||
        ![job[@"database"] isKindOfClass:NSString.class] || ![job[@"observed"] isKindOfClass:NSArray.class])
        return 2;
    NSString *error = nil;
    VWConnection *db = vwConnect(job[@"database"], &error);
    if (!db || !restoreProfiles(db, job[@"profiles"])) return 2;
    db.observed = [NSMutableSet setWithArray:job[@"observed"]];
    db.events = [NSMutableArray array];
    NSData *data = perform(db, job);
    if (!data) {
        if (db.depth) [db transaction:@"rollback" error:&error];
        data = [NSJSONSerialization dataWithJSONObject:@{@"stats":VWDatabaseStats()} options:0 error:NULL];
    }
    [db close];
    return data && fwrite(data.bytes, 1, data.length, stdout) == data.length &&
        fputc('\n', stdout) != EOF && !fflush(stdout) ? 0 : 1;
}

// Reserve observer capacity before dispatch, just as a single model write does.
@interface VWBatchTask : VWFileTask
@property(strong) VWConnection *owner;
@property NSUInteger reserved;
@end

@implementation VWBatchTask
- (void)receive:(NSDictionary *)response {
    NSDictionary *stats = response[@"stats"];
    if (stats) {
        vwMergeStats(stats);
        _owner.statements += [stats[@"count"] unsignedLongLongValue];
    }
    if (!response[@"value"]) { self.error = @"Model transaction failed"; return; }
    NSArray *events = response[@"events"];
    if (events.count > _reserved) { self.error = @"Invalid model event count"; return; }
    [_owner.events addObjectsFromArray:events];
    self.output = [NSJSONSerialization dataWithJSONObject:response[@"value"]
                                                 options:NSJSONWritingFragmentsAllowed error:NULL];
    if (!self.output) self.error = @"Invalid model transaction response";
}

- (void)stop {
    [super stop];
    _owner.reservedEvents -= _reserved;
    _reserved = 0;
    _owner = nil;
    self.batch = nil;
}
@end

vx_result vx_ext_modelBatch(const char *dsn, const char *commands, uint64_t single, uint64_t ms) {
    @autoreleasepool {
        if (!*dsn || vx_len(dsn) > 8192 || vx_len(dsn) != strlen(dsn) || !strcmp(dsn, ":memory:") ||
            vx_len(commands) > 262144 || vx_len(commands) != strlen(commands) || single > 1)
            return vx_error("Invalid model transaction");
        NSArray *steps = vwParse(@(commands));
        if (!validSteps(steps) || (single && steps.count != 1)) return vx_error("Invalid transaction steps");
        NSString *error = nil;
        VWConnection *owner = vwConnect(@(dsn), &error);
        if (!owner) return vx_error(error.UTF8String);
        return VWSubmitModelBatch(owner, steps, single != 0, ms);
    }
}

vx_result VWSubmitModelBatch(VWConnection *owner, NSArray *steps, BOOL single, uint64_t ms) {
    NSUInteger reserve = 0;
    for (NSArray *step in steps) {
        if ([@[@"attach", @"detach", @"toggle", @"sync", @"attachWithPivot", @"syncWithPivot",
               @"updatePivot"] containsObject:step[1]]) {
            NSArray *args = triple(step[6]);
            NSArray *pivot = args ? vwPivot(args[1]) : nil;
            if (!pivot) return vx_error("Invalid pivot");
            if ([owner.observed containsObject:pivot[2]]) {
                if ([step[1] isEqual:@"syncWithPivot"]) reserve += 3;
                else if ([@[@"sync", @"toggle"] containsObject:step[1]]) reserve += 2;
                else reserve++;
            }
        } else if ([owner.observed containsObject:step[0]] &&
                   [@[@"insert", @"insertRelated", @"insertMany", @"upsert", @"increment", @"update", @"delete",
                      @"updateFrom", @"updateFromLatest", @"updateFromSum",
                      @"firstOrCreate", @"updateOrCreate"] containsObject:step[1]]) reserve++;
    }
    if (owner.events.count + owner.reservedEvents + reserve > 1024)
        return vx_error("Drain pending model events before writing");
    VWBatchTask *task = [VWBatchTask new];
    task.fd = -1;
    task.owner = owner;
    task.reserved = reserve;
    owner.reservedEvents += reserve;
    task.batch = @{@"database":owner.database, @"steps":steps, @"single":@(single),
                   @"observed":owner.observed.allObjects ?: @[], @"profiles":snapshot(owner, steps)};
    vwEndpoint(owner.database, NO);
    vx_result result = VWDBSubmit(task, ms);
    if (vx_len(result.error)) [task stop];
    return result;
}
