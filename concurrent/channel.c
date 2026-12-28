// One length-prefixed UTF-8 message per direction. The HTTP process always
// supplies a single absolute deadline covering the whole exchange. A worker
// may wait indefinitely because its supervisor can independently kill it.
#include "channel.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

// The service runtime has the same scope hooks as an in-process http.run
// invocation. Clear sessions, pending transfers and open handles after each
// application call, even when the process will handle another request.
extern void vx_http_enter_handler(void);
extern void vx_http_leave_handler(void);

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

vx_result vx_ext_acceptCalls(void) {
    struct sockaddr_storage peer;
    socklen_t len = sizeof peer;
    if (getpeername(CALL_FD, (struct sockaddr *)&peer, &len) || peer.ss_family != AF_UNIX ||
        fcntl(CALL_FD, F_SETFD, FD_CLOEXEC) || fcntl(WATCH_FD, F_SETFD, FD_CLOEXEC) ||
        !web_no_sigpipe(CALL_FD) || !web_watch_supervisor(WATCH_FD) ||
        !web_write_frame(CALL_FD, "", 0, 0))
        return vx_error("Expected a Vela web supervisor");
    return vx_ok("", 0);
}

vx_result vx_ext_readCall(void) {
    vx_result call = web_read_frame(CALL_FD, CALL_LIMIT, 0);
    if (vx_len(call.error)) _exit(1);
    vx_http_enter_handler();
    return call;
}

vx_result vx_ext_sendReply(const char *reply) {
    vx_http_leave_handler();
    size_t size = vx_len(reply);
    if (size > REPLY_LIMIT || !web_write_frame(CALL_FD, reply, size, 0))
        return vx_error("Could not send handler reply");
    return vx_ok("", 0);
}
