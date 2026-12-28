#include "vela.h"
#include <fcntl.h>
#include <pthread.h>
#include <stdlib.h>
#include <unistd.h>

// This code runs only in the single-use --handler-stdin process. A
// net.submit child inherits the process group but not its parent's alarm.
// Give it a watchdog even if both the listener and controller disappear.
static pid_t owner;
static unsigned int watchdog;
static void providerChild(void) {
    alarm(watchdog);
    int fd = open("/dev/null", O_RDWR);
    if (fd < 0) _exit(1);
    for (int i = 0; i <= 2; ++i) if (dup2(fd, i) < 0) _exit(1);
    if (fd > 2) close(fd);
}

void VWEnableAwait(unsigned int seconds) {
    watchdog = seconds;
    if (!pthread_atfork(NULL, NULL, providerChild)) owner = getpid();
}

// A step completes at most one job. Retain the strings only across the
// return from the callback. Taking a result transfers both references.
static uint64_t completed;
static vx_result pending;

vx_result vx_ext_webBeginAwait(void) {
    if (owner != getpid() || pending.value) return vx_error("Await requires an isolated response handler");
    return vx_ok("", 0);
}

void vx_ext_webKeepReply(uint64_t key, const char *value, const char *error) {
    if (owner != getpid() || pending.value) return;
    vx_retain(value);
    vx_retain(error);
    pending = (vx_result){value, error};
    completed = key;
}

vx_result vx_ext_webTakeReply(uint64_t key) {
    if (owner != getpid() || !pending.value || key != completed) return vx_error("Missing provider result");
    vx_result result = pending;
    pending = (vx_result){0};
    return result;
}
