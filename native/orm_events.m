#import "orm.h"

// A worker runs one synchronous handler. Observers belong to that handler.
// Transaction savepoints in VWConnection truncate the same queue on rollback.
id vwWatch(VWConnection *connection, NSString *op, NSString *model, NSString **error) {
    if ([op isEqual:@"statements"]) return @(connection.statements);
    if ([op isEqual:@"events"] || [op isEqual:@"nextEvent"]) {
        if (connection.depth) return vwDatabaseError(error, @"Finish the transaction before reading events");
        if ([op isEqual:@"events"]) {
            NSArray *batch = [connection.events copy] ?: @[];
            [connection.events removeAllObjects];
            return batch;
        }
        NSDictionary *event = connection.events.firstObject;
        if (!event) return NSNull.null;
        [connection.events removeObjectAtIndex:0];
        return event;
    }
    if (!vwIdentifier(model, connection.mysql)) return vwDatabaseError(error, @"Invalid observed table");
    if ([op isEqual:@"mute"]) {
        [connection.observed removeObject:model];
    } else {
        if (!connection.observed) connection.observed = [NSMutableSet set];
        if (!connection.events) connection.events = [NSMutableArray array];
        [connection.observed addObject:model];
    }
    return @0;
}

id vwMutation(VWConnection *connection, NSString *op, NSString *model, id fields, NSArray *filters, id result) {
    if (![result longLongValue]) return result;
    NSString *event = [op hasPrefix:@"insert"] ? @"created" : [op isEqual:@"delete"] ? @"deleted" : @"updated";
    if ([op isEqual:@"upsert"]) event = @"upserted";
    id key = [fields isKindOfClass:NSDictionary.class] ? fields[@"id"] : nil;
    for (NSArray *pair in filters) {
        if ([pair[0] isEqual:@"id"] && [pair[1] isEqual:@"="]) key = pair[2];
    }
    // Never queue a copy of the input record. A bulk statement is one event.
    [connection.events addObject:@{@"model":model, @"event":event, @"operation":op,
                                   @"affected":result, @"id":key ?: NSNull.null}];
    return result;
}
