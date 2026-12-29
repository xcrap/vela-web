// Local, sequential HTTP server. Each valid request dispatches directly to
// the same Vela program. No shell, subprocess or per-request executable.
#include "server.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

static int listener = -1;
static unsigned port, handler_timeout;
static web_request current = {.fd = -1};

int64_t web_now_ms(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) abort();
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

int64_t web_deadline(void) { return web_now_ms() + 5000; }
bool web_before(int64_t deadline) { return web_now_ms() < deadline; }

bool web_ready(int fd, short events, int64_t deadline) {
    struct pollfd p = {fd, events, 0};
    for (;;) {
        int64_t remaining = deadline - web_now_ms();
        if (remaining <= 0) return false;
        int n = poll(&p, 1, (int)remaining);
        if (n < 0 && errno == EINTR) continue;
        return n > 0 && (p.revents & events);
    }
}

static _Noreturn void fatal(const char *operation) {
    perror(operation);
    exit(1);
}

// Supervised native mode owns one client per process. Let the supervisor
// replace a blocked handler, even if it is stuck outside the Vela runtime.
static void handler_timer(unsigned ms) {
    if (!handler_timeout) return;
    struct itimerval timer = {.it_value = {ms / 1000, (ms % 1000) * 1000}};
    if (setitimer(ITIMER_REAL, &timer, NULL)) fatal("handler timer");
}

void vx_ext_startServer(const char *number) {
    // Background launchers may ignore or block shutdown signals across exec.
    // Restore both before acknowledging readiness or starting a watcher.
    sigset_t stop;
    if (signal(SIGINT, SIG_DFL) == SIG_ERR || signal(SIGTERM, SIG_DFL) == SIG_ERR ||
        sigemptyset(&stop) || sigaddset(&stop, SIGINT) || sigaddset(&stop, SIGTERM) ||
        sigprocmask(SIG_UNBLOCK, &stop, NULL)) fatal("shutdown signals");
    if (listener == -1 && !strncmp(number, "fd:", 3)) {
        listener = web_inherit(number + 3, &port, &handler_timeout);
        if (listener < 0) {
            fputs("Invalid inherited HTTP listener or supervisor channel\n", stderr);
            exit(1);
        }
        if (handler_timeout && signal(SIGALRM, SIG_DFL) == SIG_ERR) fatal("SIGALRM");
        return;
    }
    if (listener != -1 || !*number || strlen(number) > 5 ||
        number[strspn(number, "0123456789")] || strtoul(number, NULL, 10) > 65535) {
        fputs("Expected one local HTTP port in 0..65535\n", stderr);
        exit(1);
    }
    struct sockaddr_in addr = {
#ifdef __APPLE__
        .sin_len = sizeof addr,
#endif
        .sin_family = AF_INET,
        .sin_port = htons((uint16_t)strtoul(number, NULL, 10)),
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    listener = socket(AF_INET, SOCK_STREAM, 0);
    if (listener < 0) fatal("socket");
    int yes = 1;
    if (setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof yes) < 0) fatal("SO_REUSEADDR");
    if (bind(listener, (struct sockaddr *)&addr, sizeof addr) < 0) fatal("bind");
    if (listen(listener, 32) < 0) fatal("listen");
    socklen_t len = sizeof addr;
    if (getsockname(listener, (struct sockaddr *)&addr, &len) < 0) fatal("getsockname");
    port = ntohs(addr.sin_port);
    printf("Serving http://127.0.0.1:%u/\n", port);
    fflush(stdout);
}

static void finish(void) {
    if (current.path) vx_release(current.path);
    if (current.body) vx_release(current.body);
    close(current.fd);
    current = (web_request){.fd = -1};
}

uint64_t vx_ext_nextRequest(void) {
    if (current.fd != -1) {
        web_error(&current, 500);
        finish();
    }
    for (;;) {
        int fd = accept(listener, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            fatal("accept");
        }
#ifdef __APPLE__
        int yes = 1;
        if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof yes) < 0) {
            close(fd);
            continue;
        }
#endif
        if (fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
            close(fd);
            continue;
        }
        current.fd = fd;
        int status = web_read_request(&current, port);
        if (!status) {
            handler_timer(handler_timeout);
            return 1;
        }
        if (status > 0) web_error(&current, status);
        finish();
    }
}

const char *vx_ext_method(void) {
    return vx_ok(current.method, strlen(current.method)).value;
}

static const char *retain(const char *text) {
    vx_retain(text);
    return text;
}

const char *vx_ext_path(void) { return retain(current.path); }
const char *vx_ext_body(void) { return retain(current.body); }

void vx_ext_reply(uint64_t status, const char *format, const char *allow, const char *body) {
    if (current.fd == -1) return;
    handler_timer(0);
    web_response(&current, status, format, allow, body);
    finish();
}
