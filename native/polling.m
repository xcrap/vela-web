#import "web.h"
#include <errno.h>
#include <time.h>

// Long-poll waits stay inside the worker deadline. A request may wait at most
// half of VELA_REQUEST_TIMEOUT_MS, and never more than 25 s, across all reads.
enum { VWPollCeiling = 25000, VWPollStep = 1000 };

uint64_t vx_ext_pollingNow(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + (uint64_t)t.tv_nsec / 1000000;
}

static uint64_t requestTimeout(void) {
    const char *s = getenv("VELA_REQUEST_TIMEOUT_MS");
    if (!s) return 10000;
    char *end = NULL;
    errno = 0;
    long long value = strtoll(s, &end, 10);
    // The pool refuses such a setting. Stay at the smallest deadline anyway.
    if (!*s || *end || errno || value < 100 || value > 120000) return 100;
    return (uint64_t)value;
}

uint64_t vx_ext_pollingBudget(uint64_t requested) {
    uint64_t cap = requestTimeout() / 2;
    if (cap > VWPollCeiling) cap = VWPollCeiling;
    NSMutableDictionary *state = VWState();
    uint64_t used = [state[@"vx-poll-waited"] unsignedLongLongValue];
    uint64_t left = cap > used ? cap - used : 0;
    uint64_t grant = requested < left ? requested : left;
    if (state) state[@"vx-poll-waited"] = @(used + grant);
    return grant;
}

void vx_ext_pollingPause(uint64_t ms) {
    if (ms > VWPollStep) ms = VWPollStep;
    struct timespec left = { (time_t)(ms / 1000), (long)(ms % 1000) * 1000000 };
    while (nanosleep(&left, &left) && errno == EINTR) {}
}
