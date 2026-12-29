#pragma once
#include "vela.h"

// One authenticated, bounded RESP2 exchange. Replies may be bulk strings,
// simple strings or integers. A null bulk reply is a failed result.
vx_result VWRedisCall(size_t count, const char **args);

typedef struct {
    const char *wire;
    size_t bytes, count;
    int atomic;
    const char *expected; // for one blocking pop or a subscription and its first message
} VWRedisBatch;

// Batches use the same authenticated transport. Only the read-only routing
// probe can follow redirects. Never replay a batch after sending any bytes.
vx_result VWRedisRunBatch(const char *route, const VWRedisBatch *batch);
int VWRedisReceive(void *client, char *bytes, size_t count);
vx_result VWRedisBatchReply(void *client, const VWRedisBatch *batch);
