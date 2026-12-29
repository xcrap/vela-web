// Fixed arities and a single key per command keep each batch in one app slot.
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

static BOOL valid(NSArray *row) {
    // s = text, i = signed integer, f = finite score, t = positive TTL.
    static NSDictionary *formats;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        formats = @{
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
    if (![row isKindOfClass:NSArray.class] || row.count < 2 || row.count > 4) return NO;
    for (NSString *part in row) {
        if (![part isKindOfClass:NSString.class] || !part.UTF8String ||
            strlen(part.UTF8String) != [part lengthOfBytesUsingEncoding:NSUTF8StringEncoding]) return NO;
    }
    NSString *format = formats[row[0]];
    if (!format || row.count != format.length + 2 || ![row[1] length] || strlen([row[1] UTF8String]) > 1024) return NO;
    for (NSUInteger i = 0; i < format.length; ++i) {
        NSString *arg = row[i + 2];
        switch ([format characterAtIndex:i]) {
            case 'i': if (!validInteger(arg)) return NO; break;
            case 't': if (!validInteger(arg) || arg.longLongValue <= 0 || arg.longLongValue > 31536000) return NO; break;
            case 'f':
                if (arg.length > 64 || !VWMatch(arg, @"-?[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?") ||
                           !isfinite(arg.doubleValue)) return NO;
                break;
        }
    }
    return YES;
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

vx_result vx_ext_redisData(const char *scope, const char *plan, uint64_t atomic) {
    const char *space = getenv("VELA_REDIS_NAMESPACE");
    if (!space || !VWMatch(@(space), @"[a-zA-Z0-9._-]{1,64}") || vx_len(scope) != strlen(scope) ||
        !VWMatch(@(scope), @"[a-zA-Z0-9._-]{1,64}")) return vx_error("invalid Redis namespace or scope");
    if (atomic > 1 || vx_len(plan) > WireLimit || vx_len(plan) != strlen(plan))
        return vx_error("invalid Redis plan");
    size_t start = strspn(plan, " \r\n\t"), end = vx_json_scan(plan, start, 0);
    if (!end || end + strspn(plan + end, " \r\n\t") != vx_len(plan))
        return vx_error("invalid Redis plan");
    NSData *input = [NSData dataWithBytes:plan length:vx_len(plan)];
    NSArray *rows = [NSJSONSerialization JSONObjectWithData:input options:0 error:NULL];
    if (![rows isKindOfClass:NSArray.class] || !rows.count || rows.count > BatchLimit)
        return vx_error("expected 1 to 64 Redis commands");
    NSMutableData *wire = [NSMutableData data];
    if (atomic) encode(wire, @[@"MULTI"]);
    NSString *route = nil;
    for (NSArray *row in rows) {
        if (!valid(row)) return vx_error("invalid Redis data command");
        NSMutableArray *command = [row mutableCopy];
        command[1] = [NSString stringWithFormat:@"vela:data:{%s:%s}:%@", space, scope, row[1]];
        if (!route) route = command[1];
        encode(wire, command);
    }
    if (atomic) encode(wire, @[@"EXEC"]);
    if (wire.length > WireLimit) return vx_error("Redis request exceeds 1 MiB");
    VWRedisBatch batch = {wire.bytes, wire.length, rows.count, (int)atomic};
    return VWRedisRunBatch(route.UTF8String, &batch);
}

typedef struct {
    void *client;
    size_t bytes, items;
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
    if (*line == '$' && n == -1) return NSNull.null;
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
    Input in = {client, WireLimit, ReplyElements};
    NSArray *out;
    if (batch->atomic) {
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
