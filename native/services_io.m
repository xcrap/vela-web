#include "vela.h"
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

const char *vx_ext_jobId(void) {
    const char *key = getenv("VELA_JOB_ID");
    return key ? vx_ok(key, strlen(key)).value : vx_ok("", 0).value;
}

// Production jobs arrive over a private pipe, never in the process listing.
vx_result vx_ext_jobInput(void) {
    char body[16385];
    size_t n = 0;
    while (n < sizeof body) {
        ssize_t got = read(STDIN_FILENO, body + n, sizeof body - n);
        if (!got) return vx_ok(body, n);
        if (got < 0) {
            if (errno == EINTR) continue;
            return vx_error("job input failed");
        }
        n += got;
    }
    return vx_error("job exceeds 16 KiB");
}

uint64_t vx_ext_jobAttempt(void) {
    const char *attempt = getenv("VELA_JOB_ATTEMPT");
    return attempt ? strtoull(attempt, NULL, 10) : 0;
}
