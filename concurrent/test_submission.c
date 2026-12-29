// Exercise the shared callback socket without changing production queue sizes.
// Give each datagram a distinct deadline so duplicates are observable.
#include "channel.h"
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

int main(void) {
    int pair[2], stream[2];
    assert(socketpair(AF_UNIX, SOCK_DGRAM, 0, pair) == 0);
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, stream) == 0);
    int size = 4096;
    assert(setsockopt(pair[1], SOL_SOCKET, SO_RCVBUF, &size, sizeof size) == 0);
    assert(setsockopt(pair[0], SOL_SOCKET, SO_SNDBUF, &size, sizeof size) == 0);
    int count = 0;
    int64_t first = web_now_ms() + 10000;
    while (web_send_call(pair[0], stream[1], first + count)) {
        ++count;
        assert(count < 4096);
    }
    assert(count > 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == ENOBUFS));
    int64_t expires = web_now_ms() + 20;
    assert(!web_submit_call(pair[0], stream[1], expires));
    assert(!web_before(expires));

    int64_t last = web_now_ms() + 2000;
    pid_t pid = fork();
    assert(pid >= 0);
    if (!pid) {
        close(pair[0]);
        poll(NULL, 0, 40);
        for (int i = 0; i <= count; ++i) {
            assert(web_ready(pair[1], POLLIN, last));
            int64_t stamp;
            int fd = web_receive_call(pair[1], &stamp);
            assert(fd >= 0 && stamp == (i == count ? last : first + i));
            close(fd);
        }
        struct pollfd fd = {pair[1], POLLIN, 0};
        assert(poll(&fd, 1, 0) == 0);
        _exit(0);
    }
    assert(web_submit_call(pair[0], stream[1], last));
    int status;
    assert(waitpid(pid, &status, 0) == pid && WIFEXITED(status) && !WEXITSTATUS(status));
    // A dying supervisor may still be the recorded parent. The broker's
    // marker must reach every caller without a callback consuming it.
    assert(!web_broker_draining(pair[0]));
    assert(web_notify(pair[1]));
    close(pair[1]);
    assert(web_broker_draining(pair[0]));
    assert(web_broker_draining(pair[0]));
    return 0;
}
