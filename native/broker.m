#import "broker.h"
#import "pusher.h"
#import "services_redis.h"

// Each supervisor reads the stream independently. Its cursor starts at the
// current tail. Broadcasts are live signals, never a durable work queue.
static NSString *prefix, *node, *cursor;
static dispatch_queue_t serial;
static dispatch_source_t pulse, changes;
static dispatch_semaphore_t deliveries;
static NSMutableDictionary *snapshot;
static BOOL stopped;

static NSString *command(NSArray<NSString *> *parts) {
    const char *args[16];
    if (parts.count > 16) return nil;
    for (NSUInteger i = 0; i < parts.count; ++i) args[i] = parts[i].UTF8String;
    vx_result result = VWRedisCall(parts.count, args);
    NSString *reply = *result.error ? nil : @(result.value);
    vx_release(result.value);
    vx_release(result.error);
    return reply;
}

static NSString *stream(void) { return [prefix stringByAppendingString:@":events"]; }

static id decode(NSString *text) {
    return text ? [NSJSONSerialization JSONObjectWithData:VWUTF8(text) options:0 error:NULL] : nil;
}

static NSString *encode(id value) {
    return VWDecode([NSJSONSerialization dataWithJSONObject:value options:0 error:NULL]);
}

static uint64_t distribute(NSString *channel, NSString *message) {
    if (!VWPusherRelay(channel, message)) return UINT64_MAX;
    if (!prefix) return VWPublish(channel, message);
    if (!VWMatch(channel, @"[A-Za-z0-9._:=@,;#-]{1,288}") || VWUTF8(message).length > 65535) return UINT64_MAX;
    NSString *key = command(@[@"XADD", stream(), @"MAXLEN", @"~", @"1024", @"*",
                              @"node", node, @"channel", channel, @"message", message]);
    if (!key) return UINT64_MAX;
    return VWPublish(channel, message);
}

// A timed-out call may return before its block finishes. On platforms
// where dispatch objects are C pointers, each side owns one reference.
static BOOL waitForBlock(dispatch_queue_t queue, dispatch_time_t deadline, dispatch_block_t work) {
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
#if !OS_OBJECT_USE_OBJC
    dispatch_retain(done);
#endif
    dispatch_async(queue, ^{
        @autoreleasepool { work(); }
        dispatch_semaphore_signal(done);
#if !OS_OBJECT_USE_OBJC
        dispatch_release(done);
#endif
    });
    BOOL completed = dispatch_semaphore_wait(done, deadline) == 0;
#if !OS_OBJECT_USE_OBJC
    dispatch_release(done);
#endif
    return completed;
}

// Do not let a stalled Redis primary or a slow subscriber hold a worker
// past the original handler deadline. A started publish is never retried.
uint64_t VWDistribute(NSString *channel, NSString *message, uint64_t deadline) {
    uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
    if (now >= deadline || dispatch_semaphore_wait(deliveries, DISPATCH_TIME_NOW)) return UINT64_MAX;
    __block uint64_t count = UINT64_MAX;
    dispatch_queue_t queue = dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0);
    BOOL completed = waitForBlock(queue, dispatch_time(DISPATCH_TIME_NOW, deadline - now), ^{
        if (clock_gettime_nsec_np(CLOCK_MONOTONIC) < deadline)
            count = distribute(channel, message);
        dispatch_semaphore_signal(deliveries);
    });
    return completed ? count : UINT64_MAX;
}

static void receiveEvents(void) {
    // Limit both reply size and work per turn. The next pulse resumes here.
    NSString *read = @"local rows=redis.call('XRANGE',KEYS[1],'('..ARGV[1],'+','COUNT',2) "
                      "return cjson.encode(rows)";
    for (unsigned batch = 0; batch < 16; ++batch) @autoreleasepool {
        id rows = decode(command(@[@"EVAL", read, @"1", stream(), cursor]));
        if (![rows isKindOfClass:NSArray.class]) return;
        for (id row in rows) {
            if (![row isKindOfClass:NSArray.class] || [row count] != 2 ||
                ![row[0] isKindOfClass:NSString.class]) return;
            cursor = row[0];
            NSArray *fields = row[1];
            if (![fields isKindOfClass:NSArray.class] || fields.count != 6 ||
                ![fields[0] isEqual:@"node"] || ![fields[2] isEqual:@"channel"] ||
                ![fields[4] isEqual:@"message"] || [fields[1] isEqual:node] ||
                ![fields[3] isKindOfClass:NSString.class] || ![fields[5] isKindOfClass:NSString.class]) continue;
            if (VWPusherRelay(fields[3], fields[5])) VWPublish(fields[3], fields[5]);
        }
        if ([rows count] < 2) break;
    }
}

// One expiring entry per supervisor per room, using Redis time to tolerate
// clock differences. Multiple tabs count as one member across all nodes.
static NSArray *members(NSString *room, NSArray *here) {
    if (!prefix) return here;
    NSString *script = @"local k=KEYS[1] local t=tonumber(redis.call('TIME')[1]) "
        "local all=redis.call('HGETALL',k) local users={} "
        "for i=1,#all,2 do local r=cjson.decode(all[i+1]) "
        "if r.untilTime<=t then redis.call('HDEL',k,all[i]) "
        "elseif all[i]~=ARGV[1] then for _,u in ipairs(r.ids) do users[u]=true end end end "
        "local ids=cjson.decode(ARGV[2]) "
        "if #ids==0 then redis.call('HDEL',k,ARGV[1]) else "
        "redis.call('HSET',k,ARGV[1],cjson.encode({untilTime=t+10,ids=ids})) redis.call('EXPIRE',k,15) end "
        "for _,u in ipairs(ids) do users[u]=true end "
        "local list={} for u,_ in pairs(users) do table.insert(list,u) end table.sort(list) "
        "if #list==0 then return '[]' end return cjson.encode(list)";
    NSString *key = [NSString stringWithFormat:@"%@:presence:%@", prefix, room];
    id users = decode(command(@[@"EVAL", script, @"1", key, node, encode(here)]));
    return [users isKindOfClass:NSArray.class] ? users : nil;
}

// Inventory is a separate, expiring snapshot of each listener's connections.
// Fetch it only for signed channel queries. Do not retain client payloads.
static NSString *inventory(void) { return [prefix stringByAppendingString:@":subscriptions"]; }

static void updateInventory(void) {
    static BOOL announced;
    if (!prefix) return;
    NSArray *rows = stopped ? @[] : VWLocalSubscriptions();
    if (!rows.count && !announced) return;
    NSString *script = @"local k=KEYS[1] local t=tonumber(redis.call('TIME')[1]) "
        "local entries=redis.call('HGETALL',k) "
        "for i=1,#entries,2 do if tonumber(entries[i+1]:match('^(%d+)'))<=t "
        "then redis.call('HDEL',k,entries[i]) end end "
        "if ARGV[2]=='[]' then redis.call('HDEL',k,ARGV[1]) else "
        "redis.call('HSET',k,ARGV[1],(t+10)..':'..ARGV[2]) redis.call('EXPIRE',k,15) end return 'ok'";
    if (command(@[@"EVAL", script, @"1", inventory(), node, rows.count ? encode(rows) : @"[]"]))
        announced = rows.count > 0;
}

NSArray *VWSubscriptions(void) {
    NSMutableArray *rows = [VWLocalSubscriptions() mutableCopy];
    if (!prefix) return rows;
    NSString *script = @"local t=tonumber(redis.call('TIME')[1]) local rows={} local total=0 "
        "local entries=redis.call('HGETALL',KEYS[1]) "
        "for i=1,#entries,2 do local expiry,data=entries[i+1]:match('^(%d+):(.*)$') "
        "if entries[i]~=ARGV[1] and tonumber(expiry)>t then "
        "total=total+#data if total>1000000 then return redis.error_reply('Inventory too large') end "
        "table.insert(rows,data:sub(2,-2)) end end return '['..table.concat(rows,',')..']'";
    id remote = decode(command(@[@"EVAL", script, @"1", inventory(), node]));
    if (![remote isKindOfClass:NSArray.class]) return nil;
    [rows addObjectsFromArray:remote];
    return rows;
}

static void refresh(BOOL changed) {
    updateInventory();
    NSDictionary *local = stopped ? @{} : VWLocalMembers();
    NSMutableSet *rooms = [NSMutableSet setWithArray:local.allKeys];
    [rooms addObjectsFromArray:snapshot.allKeys];
    for (NSString *room in rooms) {
        NSArray *all = members(room, local[room] ?: @[]);
        if (!all) continue;
        if (!local[room]) { [snapshot removeObjectForKey:room]; continue; }
        if (changed || ![snapshot[room] isEqual:all]) {
            snapshot[room] = all;
            VWPublish(room, encode(@{@"event":@"presence", @"members":all}));
        }
    }
}

void VWPresenceChanged(void) {
    dispatch_source_merge_data(changes, 1);
}

BOOL VWStartBroker(void) {
    if (!VWPusherConfigured()) {
        fputs("Invalid Channels application settings\n", stderr);
        return NO;
    }
    serial = dispatch_queue_create("vela.web.presence", DISPATCH_QUEUE_SERIAL);
    snapshot = [NSMutableDictionary dictionary];
    deliveries = dispatch_semaphore_create(32);
    changes = dispatch_source_create(DISPATCH_SOURCE_TYPE_DATA_OR, 0, 0, serial);
    dispatch_source_set_event_handler(changes, ^{
        @autoreleasepool { if (!stopped) refresh(YES); }
    });
    dispatch_resume(changes);
    const char *driver = getenv("VELA_BROADCAST_DRIVER");
    if (!driver || !strcmp(driver, "local")) return YES;
    const char *ns = getenv("VELA_REDIS_NAMESPACE");
    if (strcmp(driver, "redis") || !ns || !VWMatch(@(ns), @"[A-Za-z0-9._-]{1,80}")) {
        fputs("Expected local or redis with a VELA_REDIS_NAMESPACE\n", stderr);
        return NO;
    }
    prefix = [@"vx:broadcast:" stringByAppendingString:@(ns)];
    node = VWUUID();
    NSString *tail = @"local r=redis.call('XREVRANGE',KEYS[1],'+','-','COUNT',1) "
                      "if #r==0 then return '0-0' else return r[1][1] end";
    cursor = command(@[@"EVAL", tail, @"1", stream()]);
    if (!cursor) { fputs("Could not start Redis broadcast listener\n", stderr); return NO; }
    pulse = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, serial);
    dispatch_source_set_timer(pulse, DISPATCH_TIME_NOW, 125 * NSEC_PER_MSEC, 10 * NSEC_PER_MSEC);
    dispatch_source_set_event_handler(pulse, ^{
        @autoreleasepool {
            static unsigned ticks;
            if (stopped) return;
            receiveEvents();
            if (++ticks % 8 == 0) refresh(NO);
        }
    });
    dispatch_resume(pulse);
    return YES;
}

void VWStopBroker(void) {
    if (pulse) dispatch_source_cancel(pulse);
    dispatch_source_cancel(changes);
    // If Redis is unreachable, memberships expire on the next refresh.
    waitForBlock(serial, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), ^{
        stopped = YES;
        refresh(NO);
    });
}
