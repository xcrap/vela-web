#import "orm_pool.h"
#import "db_async.h"

// The same builder validates predicates, projections, joins and row shapes for
// both APIs. A plan supplies completed rows in order and yields at the first
// missing statement. Only the driver below can perform I/O.
@interface VWModelPlan : VWConnection
@property(strong) VWConnection *owner;
@property(strong) NSMutableArray *completed;
@property NSUInteger index;
@property(strong) VWDBTask *pending;
@property(copy) NSString *lookupModel;
@end

@implementation VWModelPlan
- (id)query:(NSString *)sql values:(NSArray *)values read:(BOOL)read
     lookup:(NSString *)model error:(NSString **)error {
    if (_index < _completed.count) {
        NSArray *frame = _completed[_index++];
        if (![frame[0] isEqual:sql] || ![frame[1] isEqual:values] || [frame[2] boolValue] != read)
            return vwDatabaseError(error, @"Inconsistent model statement");
        return frame[3];
    }
    // A write is always one atomic statement. Never issue it again.
    if (_pending || _completed.count >= 64 ||
        (_completed.count && (!read || ![_completed[0][2] boolValue])))
        return vwDatabaseError(error, @"Unexpected model statement");
    if (!_completed.count) self.database = vwEndpoint(_owner.database, read);
    _pending = VWDBStatement(self.database, sql, values, read, error);
    _lookupModel = model;
    return nil;
}
@end

// All three operations preserve their pagination envelope and replace only
// the page's data. The simple paginator discards its lookahead row first.
static NSString *eagerPageOperation(NSString *operation) {
    if ([operation isEqual:@"eagerCursor"]) return @"cursor";
    if ([operation isEqual:@"eagerPaginate"]) return @"paginate";
    if ([operation isEqual:@"eagerSimplePaginate"]) return @"simplePaginate";
    return nil;
}

@interface VWModelTask : VWDBTask
@property(strong) VWModelPlan *plan;
@property(copy) NSString *model, *operation, *filters, *ordering, *fields;
@property(copy) NSArray *relation;
@property uint64_t page, size;
@property BOOL reserved;
- (void)prepare;
@end

@implementation VWModelTask {
    BOOL started;
    uint64_t began;
    NSUInteger volume;
}

- (id)build:(NSString **)error {
    if ([_operation isEqual:@"missingParent"]) return NSNull.null;
    BOOL eager = [_operation isEqual:@"eager"], one = [_operation isEqual:@"eagerOne"];
    BOOL load = [_operation isEqual:@"load"];
    NSString *pagination = eagerPageOperation(_operation);
    NSString *op = pagination ?: _operation;
    if (eager) op = @"all";
    if (one || [_operation isEqual:@"firstOrFail"]) op = @"first";
    id result = load ? vwParse(_fields) : vwRunModel(_plan, _model, op, _filters, _ordering,
                                                   _page, _size, _fields, error);
    if (!result) return nil;
    if (result == NSNull.null && [_operation isEqual:@"firstOrFail"])
        return vwDatabaseError(error, @"Model not found");
    if (!eager && !one && !pagination && !load) return result;
    if (one && result == NSNull.null) return result;
    NSArray *rows = one ? @[result] : pagination ? result[@"data"] : result;
    NSArray *loaded = vwLoad(_plan, rows, _relation[0], _relation[1], error);
    if (!loaded) return nil;
    if (one) return loaded.firstObject;
    if (!pagination) return loaded;
    NSMutableDictionary *page = [result mutableCopy];
    page[@"data"] = loaded;
    return page;
}

- (void)prepare {
    _plan.index = 0;
    NSString *error = nil;
    id result = [self build:&error];
    if (error || _plan.index != _plan.completed.count) {
        self.error = error ?: @"Incomplete model result";
    } else if (_plan.pending) {
        if (result) self.error = @"Ambiguous model result";
    } else if (!result) {
        self.error = @"Invalid model result";
    } else {
        NSData *bytes = [NSJSONSerialization dataWithJSONObject:result
                    options:NSJSONWritingFragmentsAllowed error:NULL];
        if (!bytes || bytes.length > VWDBBytes) self.error = @"Model result too large or invalid";
        else self.output = bytes;
    }
}

- (void)finishStatement:(BOOL)failed {
    VWDBTask *statement = _plan.pending;
    if (started) {
        vwRecordQuery(_plan.owner, statement.read, failed, (VWDBNow() - began) * 1000000,
                      _plan.lookupModel, statement.sql);
        started = NO;
    }
    [statement stop];
    _plan.pending = nil;
    self.fd = -1;
    self.wake = 0;
    self.events = 0;
}

- (void)stop {
    if (_plan.pending) [self finishStatement:YES];
    if (_reserved) {
        _plan.owner.reservedEvents--;
        _reserved = NO;
    }
    _plan = nil;
}

- (void)advance:(short)events {
    if (self.done) return;
    VWDBTask *statement = _plan.pending;
    if (!started) {
        if (!statement.read && [_plan.observed containsObject:_model]) {
            if (_plan.owner.events.count + _plan.owner.reservedEvents >= 1024) {
                self.error = @"Drain pending model events before writing";
                return;
            }
            _plan.owner.reservedEvents++;
            _reserved = YES;
        }
        statement.deadline = self.deadline;
        _plan.owner.statements++;
        began = VWDBNow();
        started = YES;
    }
    [statement advance:events];
    self.fd = statement.fd;
    self.wake = statement.wake;
    self.events = statement.events;
    if (!statement.done) return;
    [self finishStatement:statement.error != nil];
    if (statement.error) { self.error = statement.error; return; }
    volume += statement.output.length;
    if (volume > VWDBBytes) { self.error = @"Model result too large"; return; }
    id value = [NSJSONSerialization JSONObjectWithData:statement.output
                      options:NSJSONReadingFragmentsAllowed error:NULL];
    if (!value) { self.error = @"Invalid model response"; return; }
    [_plan.completed addObject:@[statement.sql, statement.values, @(statement.read), value]];
    [self prepare];
    // Yield to sibling tickets before submitting a related read.
    if (_plan.pending && !self.done) self.wake = VWDBNow();
}
@end

vx_result vx_ext_modelSubmit(const char *dsn, const char *table, const char *filters, const char *order,
                             uint64_t page, uint64_t size, const char *spec, uint64_t ms) {
    @autoreleasepool {
        if (!*dsn || vx_len(dsn) > 8192 || vx_len(table) > 63 || vx_len(order) > 64 ||
            vx_len(filters) > 262144 || vx_len(spec) > 2 * VWDBBytes || vx_len(dsn) != strlen(dsn) ||
            vx_len(table) != strlen(table) || vx_len(filters) != strlen(filters) ||
            vx_len(order) != strlen(order) || vx_len(spec) != strlen(spec))
            return vx_error("Invalid model arguments");
        if (VWTransactionActive()) return vx_error("Model futures require an independent session");
        NSArray *request = vwParse(@(spec));
        if (![request isKindOfClass:NSArray.class] || request.count != 3 ||
            ![request[0] isKindOfClass:NSString.class] || ![request[1] isKindOfClass:NSString.class] ||
            ![request[2] isKindOfClass:NSArray.class])
            return vx_error("Invalid model operation");
        NSString *op = request[0];
        if ([@[@"begin", @"commit", @"rollback", @"schema", @"observe", @"mute", @"events",
               @"nextEvent", @"statements", @"forUpdate"] containsObject:op])
            return vx_error("Operation requires a pinned session");
        NSArray *relation = request[2];
        NSString *pagination = eagerPageOperation(op);
        if (pagination && size > 128) return vx_error("Eager loading accepts up to 128 parents per page");
        if ((pagination || [@[@"eager", @"eagerOne", @"load"] containsObject:op]) &&
            (relation.count != 2 || ![relation[0] isKindOfClass:NSString.class] ||
             ![relation[1] isKindOfClass:NSArray.class]))
            return vx_error("Invalid model relationship");
        NSString *error = nil;
        VWConnection *owner = vwConnect(@(dsn), &error);
        if (!owner) return vx_error(error.UTF8String);
        VWModelPlan *plan = [VWModelPlan new];
        plan.owner = owner;
        plan.database = owner.database;
        plan.postgres = owner.postgres;
        plan.mysql = owner.mysql;
        plan.events = owner.events;
        plan.observed = [owner.observed mutableCopy];
        plan.completed = [NSMutableArray array];
        VWModelTask *task = [VWModelTask new];
        task.plan = plan;
        task.model = @(table);
        task.operation = op;
        task.fields = request[1];
        task.filters = @(filters);
        task.ordering = @(order);
        task.page = page;
        task.size = size;
        task.relation = relation;
        task.fd = -1;
        [task prepare];
        if (task.error) return vx_error(task.error.UTF8String);
        // Watched writes need the outbox and the model on one connection.
        // Validate the statement as usual, then use a dedicated worker.
        // No driver has advanced yet, so the planned write cannot run twice.
        if ([@[@"insert", @"insertRelated", @"update", @"increment", @"delete"] containsObject:op] &&
            vwSearchProfile(owner, task.model)) {
            NSArray *step = @[task.model, op, task.filters, task.ordering, @(page), @(size), task.fields];
            return VWSubmitModelBatch(owner, @[step], YES, ms);
        }
        return VWDBSubmit(task, ms);
    }
}
