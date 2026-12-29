// Every key position is known and scoped before a command can reach Redis.
#import "transport.h"
#import "services_redis.h"
#include <errno.h>
#include <math.h>

extern uint64_t vx_json_scan(const char *, uint64_t, uint64_t);

enum { WireLimit = 1024 * 1024, ReplyElements = 4096, BatchLimit = 64 };

static BOOL validInteger(NSString *arg) {
    if (!VWMatch(arg, @"0|-?[1-9][0-9]{0,18}")) return NO;
    errno = 0;
    (void)strtoll(arg.UTF8String, NULL, 10);
    return !errno;
}

static BOOL validKey(NSString *text) {
    return text.length && strlen(text.UTF8String) <= 1024;
}

// The return value identifies all key arguments. An empty index set is invalid.
static NSIndexSet *keys(NSArray *row) {
    // s = text, i = signed integer, f = finite score, t = positive TTL.
    static NSDictionary *formats;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        formats = @{
            @"APPEND":@"s", @"GETDEL":@"", @"GETSET":@"s", @"GETRANGE":@"ii", @"STRLEN":@"",
            @"SETEX":@"ts", @"SETNX":@"s", @"INCR":@"", @"DECR":@"", @"DECRBY":@"i",
            @"TYPE":@"", @"PERSIST":@"", @"PTTL":@"", @"UNLINK":@"", @"HSETNX":@"ss",
            @"HSTRLEN":@"s", @"LREM":@"is", @"LPUSHX":@"s", @"RPUSHX":@"s",
            @"GET":@"", @"SET":@"s", @"DEL":@"", @"EXISTS":@"", @"EXPIRE":@"t", @"TTL":@"", @"INCRBY":@"i",
            @"HSET":@"ss", @"HGET":@"s", @"HDEL":@"s", @"HGETALL":@"", @"HEXISTS":@"s", @"HLEN":@"",
            @"HINCRBY":@"si", @"HKEYS":@"", @"HVALS":@"",
            @"LPUSH":@"s", @"RPUSH":@"s", @"LPOP":@"", @"RPOP":@"", @"LLEN":@"", @"LRANGE":@"ii",
            @"LINDEX":@"i", @"LSET":@"is", @"LTRIM":@"ii",
            @"SADD":@"s", @"SREM":@"s", @"SISMEMBER":@"s", @"SMEMBERS":@"", @"SCARD":@"", @"SPOP":@"",
            @"ZADD":@"fs", @"ZREM":@"s", @"ZSCORE":@"s", @"ZRANK":@"s", @"ZREVRANK":@"s", @"ZCARD":@"",
            @"ZRANGE":@"ii", @"ZREVRANGE":@"ii", @"ZINCRBY":@"fs"
        };
    });
    if (![row isKindOfClass:NSArray.class] || row.count < 2 || row.count > 129) return nil;
    for (NSString *part in row) {
        if (![part isKindOfClass:NSString.class] || !part.UTF8String ||
            strlen(part.UTF8String) != [part lengthOfBytesUsingEncoding:NSUTF8StringEncoding]) return nil;
    }
    NSMutableIndexSet *positions = [NSMutableIndexSet indexSetWithIndex:1];
    NSString *op = row[0];
    NSString *format = formats[op];
    if ([@[@"MGET", @"SUNION", @"SINTER", @"SDIFF", @"DEL", @"EXISTS", @"UNLINK"] containsObject:op]) {
        if (row.count > 65) return nil;
        [positions addIndexesInRange:NSMakeRange(1, row.count - 1)];
    } else if ([op isEqual:@"MSET"] || [op isEqual:@"MSETNX"]) {
        if (row.count % 2 == 0) return nil;
        for (NSUInteger i = 3; i < row.count; i += 2) [positions addIndex:i];
    } else if ([op isEqual:@"SMOVE"] || [op isEqual:@"RPOPLPUSH"] || [op isEqual:@"RENAMENX"]) {
        if (row.count != ([op isEqual:@"SMOVE"] ? 4 : 3)) return nil;
        [positions addIndex:2];
    } else if ([op isEqual:@"HMGET"]) {
        if (row.count < 3 || row.count > 66) return nil;
    } else if (!format || row.count != format.length + 2) return nil;
    for (NSUInteger i = 1; i < row.count; i++)
        if ([positions containsIndex:i] && !validKey(row[i])) return nil;
    if (positions.count > 1 || !format) return positions;
    for (NSUInteger i = 0; i < format.length; ++i) {
        NSString *arg = row[i + 2];
        switch ([format characterAtIndex:i]) {
            case 'i': if (!validInteger(arg)) return nil; break;
            case 't': if (!validInteger(arg) || arg.longLongValue <= 0 || arg.longLongValue > 31536000) return nil; break;
            case 'f':
                if (arg.length > 64 || !VWMatch(arg, @"-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?") ||
                           !isfinite(arg.doubleValue)) return nil;
                break;
        }
    }
    return positions;
}

static void encode(NSMutableData *wire, NSArray *row) {
    [wire appendData:VWUTF8([NSString stringWithFormat:@"*%lu\r\n", (unsigned long)row.count])];
    for (NSString *arg in row) {
        NSData *bytes = VWUTF8(arg);
        [wire appendData:VWUTF8([NSString stringWithFormat:@"$%lu\r\n", (unsigned long)bytes.length])];
        [wire appendData:bytes];
        [wire appendBytes:"\r\n" length:2];
    }
}

static NSString *prefixFor(const char *scope) {
    const char *space = getenv("VELA_REDIS_NAMESPACE");
    if (!space || !VWMatch(@(space), @"[a-zA-Z0-9._-]{1,64}") || vx_len(scope) != strlen(scope) ||
        !VWMatch(@(scope), @"[a-zA-Z0-9._-]{1,64}")) return nil;
    return [NSString stringWithFormat:@"vela:data:{%s:%s}:", space, scope];
}

static NSArray *commands(const char *plan) {
    if (vx_len(plan) > WireLimit || vx_len(plan) != strlen(plan)) return nil;
    size_t start = strspn(plan, " \r\n\t"), end = vx_json_scan(plan, start, 0);
    if (!end || end + strspn(plan + end, " \r\n\t") != vx_len(plan))
        return nil;
    NSData *input = [NSData dataWithBytes:plan length:vx_len(plan)];
    NSArray *rows = [NSJSONSerialization JSONObjectWithData:input options:0 error:NULL];
    return [rows isKindOfClass:NSArray.class] && rows.count && rows.count <= BatchLimit ? rows : nil;
}

vx_result vx_ext_redisData(const char *scope, const char *plan, uint64_t atomic) {
    NSString *prefix = prefixFor(scope);
    if (!prefix) return vx_error("invalid Redis namespace or scope");
    NSArray *rows = commands(plan);
    if (atomic > 1 || !rows) return vx_error("expected 1 to 64 Redis commands");
    NSMutableData *wire = [NSMutableData data];
    if (atomic) encode(wire, @[@"MULTI"]);
    NSString *route = nil;
    for (NSArray *row in rows) {
        NSIndexSet *positions = keys(row);
        if (!positions) return vx_error("invalid Redis data command");
        NSMutableArray *command = [row mutableCopy];
        for (NSUInteger i = 1; i < row.count; i++)
            if ([positions containsIndex:i]) command[i] = [prefix stringByAppendingString:row[i]];
        if (!route) route = command[1];
        encode(wire, command);
    }
    if (atomic) encode(wire, @[@"EXEC"]);
    if (wire.length > WireLimit) return vx_error("Redis request exceeds 1 MiB");
    VWRedisBatch batch = {wire.bytes, wire.length, rows.count, (int)atomic, NULL};
    return VWRedisRunBatch(route.UTF8String, &batch);
}

// The script is constant. Its only inputs are scoped KEYS, a guard value,
// and a validated plan. Numeric positions in the plan refer to KEYS.
// Neither application code nor a request supplies executable Lua.
vx_result vx_ext_redisGuard(const char *scope, const char *key, const char *expected,
                            uint64_t missing, const char *plan) {
    NSString *prefix = prefixFor(scope);
    NSArray *rows = commands(plan);
    if (!prefix || !rows || !*key || vx_len(key) > 1024 || vx_len(key) != strlen(key) ||
        vx_len(expected) > WireLimit || vx_len(expected) != strlen(expected) || missing > 1)
        return vx_error("invalid Redis conditional plan");
    NSString *script = @"local v=redis.call('GET',KEYS[1]); "
        "if ARGV[1]=='missing' then if v then return false end "
        "elseif v~=ARGV[2] then return false end; "
        "local result={}; for i,row in ipairs(cjson.decode(ARGV[3])) do "
        "for j,arg in ipairs(row) do if type(arg)=='number' then row[j]=KEYS[arg] end end; "
        "result[i]=redis.call(unpack(row)) end; return result";
    NSString *route = [prefix stringByAppendingString:@(key)];
    NSMutableArray *args = [NSMutableArray arrayWithObjects:@"EVAL", script, @"", route, nil];
    NSMutableArray *calls = [NSMutableArray array];
    for (NSArray *row in rows) {
        NSIndexSet *positions = keys(row);
        if (!positions || args.count - 3 + positions.count > 128)
            return vx_error("invalid conditional command or too many keys");
        NSMutableArray *call = [row mutableCopy];
        for (NSUInteger i = 1; i < row.count; i++) {
            if (![positions containsIndex:i]) continue;
            [args addObject:[prefix stringByAppendingString:row[i]]];
            call[i] = @(args.count - 3);
        }
        [calls addObject:call];
    }
    args[2] = @(args.count - 3).stringValue;
    NSData *encoded = [NSJSONSerialization dataWithJSONObject:calls options:0 error:NULL];
    if (!encoded || encoded.length > WireLimit) return vx_error("invalid conditional command data");
    [args addObjectsFromArray:@[missing ? @"missing" : @"equal", @(expected), VWDecode(encoded)]];
    NSMutableData *wire = [NSMutableData data];
    encode(wire, args);
    if (wire.length > WireLimit) return vx_error("Redis request exceeds 1 MiB");
    VWRedisBatch batch = {wire.bytes, wire.length, 1, 0, NULL};
    return VWRedisRunBatch(route.UTF8String, &batch);
}

// Waits use a private socket which closes after the first result, avoiding
// subscribed or blocked connections in an ordinary pipeline or transaction.
vx_result vx_ext_redisWait(const char *scope, const char *op, const char *key, const char *value, uint64_t ms) {
    NSString *prefix = prefixFor(scope);
    const char *cluster = getenv("VELA_REDIS_CLUSTER");
    if (cluster && *cluster) return vx_error("expected standalone Redis");
    if (!prefix || !*key || vx_len(key) > 1024 || vx_len(key) != strlen(key) ||
        vx_len(value) > WireLimit || vx_len(value) != strlen(value) || vx_len(op) != strlen(op))
        return vx_error("invalid Redis key or message");
    BOOL publish = !strcmp(op, "PUBLISH"), subscribe = !strcmp(op, "SUBSCRIBE");
    BOOL pop = !strcmp(op, "BLPOP") || !strcmp(op, "BRPOP");
    if ((!publish && !subscribe && !pop) || (!publish && *value) ||
        (pop ? (!ms || ms > 3000) : ms != 0)) return vx_error("invalid Redis operation or wait");
    NSString *route = [prefix stringByAppendingString:@(key)];
    NSMutableArray *row = [NSMutableArray arrayWithObjects:@(op), route, nil];
    if (publish) [row addObject:@(value)];
    if (pop) [row addObject:[NSString stringWithFormat:@"%u.%03u", (unsigned)ms / 1000, (unsigned)ms % 1000]];
    NSMutableData *wire = [NSMutableData data];
    encode(wire, row);
    if (wire.length > WireLimit) return vx_error("Redis request exceeds 1 MiB");
    VWRedisBatch batch = {wire.bytes, wire.length, subscribe ? 2 : 1, 0, publish ? NULL : route.UTF8String};
    return VWRedisRunBatch(route.UTF8String, &batch);
}

typedef struct {
    void *client;
    size_t bytes, items;
    BOOL nullableArray;
} Input;

static int readBytes(Input *in, char *out, size_t count) {
    if (count > in->bytes) return 0;
    in->bytes -= count;
    return VWRedisReceive(in->client, out, count);
}

static id reply(Input *in, unsigned depth) {
    if (!in->items || depth > 2) return nil;
    --in->items;
    char line[128];
    size_t i = 0;
    do {
        if (i == sizeof line || !readBytes(in, &line[i], 1) || !line[i]) return nil;
    } while (line[i++] != '\n');
    if (i < 4 || line[i - 2] != '\r') return nil;
    line[i - 2] = 0;
    if (*line == '+') return [NSString stringWithUTF8String:line + 1];
    if (*line != ':' && *line != '$' && *line != '*') return nil;
    char *tail;
    errno = 0;
    long long n = strtoll(line + 1, &tail, 10);
    if (errno || *tail || tail == line + 1) return nil;
    if (*line == ':') return @(n);
    if (n == -1 && (*line == '$' || (!depth && in->nullableArray))) return NSNull.null;
    if (n < 0 || n > WireLimit) return nil;
    if (*line == '$') {
        if ((size_t)n + 2 > in->bytes) return nil;
        NSMutableData *data = [NSMutableData dataWithLength:(NSUInteger)n];
        char end[2];
        if (!readBytes(in, data.mutableBytes, n) || !readBytes(in, end, 2) || memcmp(end, "\r\n", 2)) return nil;
        return [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    }
    if ((size_t)n > in->items) return nil;
    NSMutableArray *result = [NSMutableArray array];
    for (long long j = 0; j < n; ++j) {
        id element = reply(in, depth + 1);
        if (!element) return nil;
        [result addObject:element];
    }
    return result;
}

vx_result VWRedisBatchReply(void *client, const VWRedisBatch *batch) {
    Input in = {client, WireLimit, ReplyElements, batch->expected && batch->count == 1};
    NSArray *out;
    if (batch->expected) {
        NSString *name = @(batch->expected);
        if (batch->count == 2) {
            NSArray *ack = reply(&in, 0);
            if (![ack isKindOfClass:NSArray.class] || ![ack isEqual:@[@"subscribe", name, @1]])
                return vx_error("Redis subscription unconfirmed");
            NSArray *event = reply(&in, 0);
            if (![event isKindOfClass:NSArray.class] || event.count != 3 ||
                ![event[0] isEqual:@"message"] || ![event[1] isEqual:name] ||
                ![event[2] isKindOfClass:NSString.class])
                return vx_error("Redis subscription expired or invalid message");
            out = @[event[2]];
        } else {
            id row = reply(&in, 0);
            if (row == NSNull.null) return vx_error("Redis blocking pop timed out");
            if (![row isKindOfClass:NSArray.class] || [row count] != 2 || ![row[0] isEqual:name] ||
                ![row[1] isKindOfClass:NSString.class])
                return vx_error("Redis blocking pop unconfirmed, check the list before retry");
            out = @[row[1]];
        }
    } else if (batch->atomic) {
        if (![reply(&in, 0) isEqual:@"OK"]) return vx_error("Redis MULTI unconfirmed");
        for (size_t i = 0; i < batch->count; ++i)
            if (![reply(&in, 0) isEqual:@"QUEUED"]) return vx_error("Redis transaction unconfirmed");
        out = reply(&in, 0);
        if (![out isKindOfClass:NSArray.class] || out.count != batch->count)
            return vx_error("Redis EXEC failed or incomplete, verify writes before retry");
    } else {
        NSMutableArray *rows = [NSMutableArray array];
        for (size_t i = 0; i < batch->count; ++i) {
            id row = reply(&in, 0);
            if (!row) return vx_error("Redis pipeline failed or incomplete, verify writes before retry");
            [rows addObject:row];
        }
        out = rows;
    }
    NSData *result = [NSJSONSerialization dataWithJSONObject:out options:0 error:NULL];
    if (!result || result.length > WireLimit) return vx_error("Redis reply too large, verify writes before retry");
    return vx_ok(result.bytes, result.length);
}
