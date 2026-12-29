// One length-prefixed UTF-8 message per direction. The HTTP process always
// supplies a single absolute deadline covering the whole exchange.
#include "channel.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

bool web_no_sigpipe(int fd) {
#ifdef __APPLE__
    int on = 1;
    return setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof on) == 0;
#else
    (void)fd;
    return true; // MSG_NOSIGNAL on send
#endif
}

static bool transfer(int fd, void *bytes, size_t length, bool sending, int64_t deadline) {
    char *p = bytes;
    int flags = deadline ? MSG_DONTWAIT : 0;
#ifdef __linux__
    if (sending) flags |= MSG_NOSIGNAL;
#endif
    while (length) {
        if (deadline && !web_before(deadline)) return false;
        ssize_t n = sending ? send(fd, p, length, flags) : recv(fd, p, length, flags);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && deadline && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!web_ready(fd, sending ? POLLOUT : POLLIN, deadline)) return false;
            continue;
        }
        if (n <= 0) return false;
        p += n;
        length -= n;
    }
    return !deadline || web_before(deadline);
}

bool web_write_frame(int fd, const char *data, size_t length, int64_t deadline) {
    uint32_t size = (uint32_t)length;
    return size == length && transfer(fd, &size, sizeof size, true, deadline) &&
           transfer(fd, (void *)data, length, true, deadline);
}

vx_result web_read_frame(int fd, size_t limit, int64_t deadline) {
    uint32_t size;
    if (!transfer(fd, &size, sizeof size, false, deadline) || size > limit)
        return vx_error("invalid frame");
    if (!size) return vx_ok("", 0);
    char *data = malloc(size);
    if (!data) return vx_error("allocation failed");
    vx_result result = transfer(fd, data, size, false, deadline)
        ? vx_ok(data, size) : vx_error("incomplete frame");
    free(data);
    return result;
}

// One descriptor and its absolute deadline travel together. The shared
// submission queue is datagram based, so simultaneous writers cannot mix.
// Only the broker writes to each worker's private stream, one call at a time.
typedef union {
    struct cmsghdr align;
    char bytes[CMSG_SPACE(sizeof(int))];
} envelope;

bool web_send_call(int fd, int call, int64_t deadline) {
    envelope control = {0};
    struct iovec data = { &deadline, sizeof deadline };
    struct msghdr message = {.msg_iov = &data, .msg_iovlen = 1,
                             .msg_control = control.bytes, .msg_controllen = sizeof control.bytes};
    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    header->cmsg_level = SOL_SOCKET;
    header->cmsg_type = SCM_RIGHTS;
    header->cmsg_len = CMSG_LEN(sizeof call);
    memcpy(CMSG_DATA(header), &call, sizeof call);
    int flags = MSG_DONTWAIT;
#ifdef __linux__
    flags |= MSG_NOSIGNAL;
#endif
    ssize_t n;
    do { n = sendmsg(fd, &message, flags); } while (n < 0 && errno == EINTR);
    // A nonnegative return must never be resubmitted, even if short.
    if (n >= 0 && n != sizeof deadline) errno = EIO;
    return n == sizeof deadline;
}

// Forked callbacks share a single datagram sender. Darwin may return
// EAGAIN for concurrent writers even with space left in the receive queue.
// Wait only here, before a successful handoff. A broker serving other
// clients must never block on a busy handler or resubmit an accepted call.
bool web_submit_call(int fd, int call, int64_t deadline) {
    while (web_before(deadline)) {
        if (web_send_call(fd, call, deadline)) return true;
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != ENOBUFS) return false;
        // POLLOUT can already be set when another writer holds the lock.
        if (poll(NULL, 0, 1) < 0 && errno != EINTR) return false;
    }
    return false;
}

int web_receive_call(int fd, int64_t *deadline) {
    envelope control = {0};
    struct iovec data = { deadline, sizeof *deadline };
    struct msghdr message = {.msg_iov = &data, .msg_iovlen = 1,
                             .msg_control = control.bytes, .msg_controllen = sizeof control.bytes};
    ssize_t n;
    do { n = recvmsg(fd, &message, 0); } while (n < 0 && errno == EINTR);
    if (n <= 0) return -1;
    struct cmsghdr *header = CMSG_FIRSTHDR(&message);
    if (!header || header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
        header->cmsg_len != CMSG_LEN(sizeof(int))) return -1;
    int call;
    memcpy(&call, CMSG_DATA(header), sizeof call);
    if (n != sizeof *deadline || (message.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) ||
        fcntl(call, F_SETFD, FD_CLOEXEC) || !web_no_sigpipe(call)) {
        close(call);
        return -1;
    }
    return call;
}

// The broker sends a single shutdown byte in the otherwise unused
// reverse direction. Leave it queued for every in-flight callback.
bool web_broker_draining(int fd) {
    char c;
    ssize_t n;
    do { n = recv(fd, &c, 1, MSG_PEEK | MSG_DONTWAIT); } while (n < 0 && errno == EINTR);
    return n == 1 && c == '+';
}

bool web_notify(int fd) {
    int flags = MSG_DONTWAIT;
#ifdef __linux__
    flags |= MSG_NOSIGNAL;
#endif
    ssize_t n;
    do { n = send(fd, "+", 1, flags); } while (n < 0 && errno == EINTR);
    return n == 1;
}

bool web_ack(int fd) {
    char c;
    ssize_t n;
    do { n = recv(fd, &c, 1, MSG_DONTWAIT); } while (n < 0 && errno == EINTR);
    return n == 1 && c == '+';
}

static int current = -1;
static int64_t expires;

vx_result vx_ext_acceptCalls(void) {
    struct sockaddr_storage peer;
    socklen_t len = sizeof peer;
    if (getpeername(CALL_FD, (struct sockaddr *)&peer, &len) || peer.ss_family != AF_UNIX ||
        fcntl(CALL_FD, F_SETFD, FD_CLOEXEC) || fcntl(WATCH_FD, F_SETFD, FD_CLOEXEC) ||
        !web_no_sigpipe(CALL_FD) || !web_watch_supervisor(WATCH_FD))
        return vx_error("Expected a Vela web supervisor");
    return vx_ok("", 0);
}

vx_result vx_ext_readCall(void) {
    // At startup and after request-local cleanup, announce readiness.
    if (!web_notify(CALL_FD)) _exit(1);
    current = web_receive_call(CALL_FD, &expires);
    if (current < 0 || !web_notify(current)) _exit(1);
    vx_result call = web_read_frame(current, CALL_LIMIT, expires);
    if (vx_len(call.error) || !web_notify(CALL_FD)) _exit(1);
    return call;
}

vx_result vx_ext_sendReply(const char *reply) {
    size_t size = vx_len(reply);
    if (size > REPLY_LIMIT || !web_write_frame(current, reply, size, expires))
        return vx_error("Could not send handler reply");
    close(current);
    current = -1;
    return vx_ok("", 0);
}
