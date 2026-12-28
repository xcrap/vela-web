#pragma once
#include "vela.h"

// One authenticated, bounded RESP2 exchange. Replies may be bulk strings,
// simple strings or integers. A null bulk reply is a failed result.
vx_result VWRedisCall(size_t count, const char **args);
