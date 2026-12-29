// One process owns the whole pool. It hands a private socket to one handler
// per call and supervises deadlines without copying request or reply data.
#include "channel.h"
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

typedef struct {
    pid_t pid;
    int fd;                  // broker <-> worker
    int call;                // worker <-> callback, also monitored here
    int64_t deadline;
    enum { READY, STARTING, READING, RUNNING, FINISHING } phase;
} handler;

static void discard(handler *h) {
    if (h->call >= 0) {
        shutdown(h->call, SHUT_RDWR);
        close(h->call);
    }
    if (h->pid) {
        close(h->fd);
        kill(h->pid, SIGKILL);
        while (waitpid(h->pid, NULL, 0) < 0 && errno == EINTR) {}
    }
    *h = (handler){.fd = -1, .call = -1};
}

static bool launch(handler *h, int guard, const char *database) {
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return false;
    pid_t pid;
    bool ok = web_no_sigpipe(pair[0]) && web_spawn(&pid, pair[1], guard, database, 0);
    close(pair[1]);
    if (!ok) {
        close(pair[0]);
        return false;
    }
    h->pid = pid;
    h->fd = pair[0];
    h->phase = STARTING;
    return true;
}

static void dispatch(handler *h) {
    // At most one handoff. Even a failed write cannot replay a call.
    h->phase = READING;
    if (!web_before(h->deadline) || !web_send_call(h->fd, h->call, h->deadline)) discard(h);
}

// The reply can fill the socket. Defer the final byte until the callback
// drains it, keeping other workers responsive under the same deadline.
static void finish(handler *h) {
    if (!web_notify(h->call) && (errno == EAGAIN || errno == EWOULDBLOCK)) {
        h->phase = FINISHING;
        return;
    }
    close(h->call);
    h->call = -1;
    h->phase = READY;
}

static void progress(handler *h, short worker, short caller) {
    if (h->call >= 0 && (!web_before(h->deadline) || (caller && h->phase != FINISHING))) {
        // Never keep a slot busy after callback loss or deadline expiry.
        discard(h);
    } else if (caller) {
        finish(h);
    } else if (worker) {
        if (h->call < 0 || !web_ack(h->fd)) {
            discard(h);
        } else if (h->phase == STARTING) {
            dispatch(h);
        } else if (h->phase == READING) {
            h->phase = RUNNING;
        } else {
            finish(h);
        }
    }
}

static bool supervise(handler *slots, unsigned count, int guard, const char *database, pid_t parent) {
    // A forked callback may temporarily inherit the HTTP parent's endpoint.
    // Check parent identity too, so SIGKILL still releases blocked workers.
    while (getppid() == parent) {
        struct pollfd fds[2 + 2 * 32];
        int64_t now = web_now_ms(), until = now + 250;
        handler *idle = NULL;
        for (unsigned i = 0; i < count; ++i) {
            handler *h = &slots[i];
            if (h->call < 0) {
                if (!idle) idle = h;
            } else if (h->deadline < until) {
                until = h->deadline;
            }
            fds[2 + 2 * i] = (struct pollfd){h->fd, POLLIN, 0};
            // After the worker has read the complete request, readability
            // means the caller has gone away or violated the one-call rule.
            short events = h->phase == FINISHING ? POLLOUT : POLLIN;
            fds[3 + 2 * i] = (struct pollfd){h->phase >= RUNNING ? h->call : -1, events, 0};
        }
        fds[0] = (struct pollfd){WATCH_FD, POLLIN, 0};
        fds[1] = (struct pollfd){idle ? CALL_FD : -1, POLLIN, 0};
        int n = poll(fds, 2 + 2 * count, until > now ? (int)(until - now) : 0);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) return false;
        if (fds[0].revents || getppid() != parent) break;
        for (unsigned i = 0; i < count; ++i) {
            progress(&slots[i], fds[2 + 2 * i].revents, fds[3 + 2 * i].revents);
        }
        if (idle && (fds[1].revents & POLLIN)) {
            idle->call = web_receive_call(CALL_FD, &idle->deadline);
            if (idle->call < 0) continue;
            if (!web_before(idle->deadline)) {
                close(idle->call);
                idle->call = -1;
            } else if (idle->pid) {
                dispatch(idle);
            } else if (!launch(idle, guard, database)) {
                discard(idle);
            }
            // Replacement readiness is polled alongside active siblings.
        }
    }
    return true;
}

vx_result vx_ext_runBroker(uint64_t workers, const char *database) {
    pid_t parent = getppid();
    int guard[2], type;
    socklen_t len = sizeof type;
    if (!workers || workers > 32 || getsockopt(CALL_FD, SOL_SOCKET, SO_TYPE, &type, &len) ||
        type != SOCK_DGRAM || !web_no_sigpipe(WATCH_FD) || !web_no_sigpipe(CALL_FD) || pipe(guard))
        return vx_error("Invalid Vela web broker");
    // Only the broker owns the writer. Even its abrupt death interrupts
    // application workers blocked in a provider or in user code.
    handler slots[32];
    int64_t deadline = web_deadline();
    bool ok = true;
    for (unsigned i = 0; i < workers; ++i) {
        handler *h = &slots[i];
        *h = (handler){.fd = -1, .call = -1};
        if (ok) ok = launch(h, guard[0], database);
    }
    for (unsigned i = 0; ok && i < workers; ++i) {
        handler *h = &slots[i];
        ok = web_ready(h->fd, POLLIN, deadline) && web_ack(h->fd);
        h->phase = READY;
    }
    if (ok) ok = web_notify(WATCH_FD) && supervise(slots, workers, guard[0], database, parent);
    // Control EOF can precede reparenting of the HTTP children. Signal
    // supervisor loss before interrupting their blocked application calls.
    if (ok) web_notify(CALL_FD);
    close(guard[1]);
    close(guard[0]);
    for (unsigned i = 0; i < workers; ++i) discard(&slots[i]);
    return ok ? vx_ok("", 0) : vx_error("Cannot supervise Vela web handlers");
}
