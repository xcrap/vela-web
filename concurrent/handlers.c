// http.run forks each callback. Only the broker owns application processes.
// A callback inherits the submission socket and creates its own reply channel.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "channel.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

extern char **environ;
static pid_t broker, supervisor;
static int submissions = -1, control = -1;
static int64_t timeout_ms;

// A broker receives the submission socket and parent control connection.
// A handler receives the broker command socket and the guard pipe reader.
// Neither inherits listeners, client connections or a guard writer.
bool web_spawn(pid_t *pid, int channel, int guard, const char *database, unsigned workers) {
    char executable[PATH_MAX];
#ifdef __APPLE__
    uint32_t size = sizeof executable;
    if (_NSGetExecutablePath(executable, &size)) return false;
#else
    strcpy(executable, "/proc/self/exe");
#endif
    posix_spawnattr_t attr;
    posix_spawn_file_actions_t files;
    if (posix_spawnattr_init(&attr)) return false;
    if (posix_spawn_file_actions_init(&files)) {
        posix_spawnattr_destroy(&attr);
        return false;
    }
    // Terminal SIGINT belongs to the HTTP supervisor. Let it drain active
    // calls before terminating workers, including for direct binary runs.
    short flags = POSIX_SPAWN_SETPGROUP;
#ifdef __APPLE__
    flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
    char number[16];
    snprintf(number, sizeof number, "%u", workers);
    char *args[] = { executable, workers ? "--vela-broker" : "--vela-handler",
                     (char *)database, workers ? number : NULL, NULL };
    bool ok = !posix_spawnattr_setflags(&attr, flags) &&
              !posix_spawnattr_setpgroup(&attr, 0) &&
              !posix_spawn_file_actions_adddup2(&files, channel, CALL_FD) &&
              !posix_spawn_file_actions_adddup2(&files, guard, WATCH_FD) &&
#ifdef __APPLE__
              !posix_spawn_file_actions_addinherit_np(&files, STDERR_FILENO) &&
#else
              !posix_spawn_file_actions_addclosefrom_np(&files, WATCH_FD + 1) &&
#endif
              !posix_spawn_file_actions_addopen(&files, STDIN_FILENO, "/dev/null", O_RDONLY, 0) &&
              !posix_spawn_file_actions_addopen(&files, STDOUT_FILENO, "/dev/null", O_WRONLY, 0) &&
              !posix_spawn(pid, executable, &files, &attr, args, environ);
    posix_spawn_file_actions_destroy(&files);
    posix_spawnattr_destroy(&attr);
    return ok;
}

vx_result vx_ext_watchLauncher(uint64_t fd) {
    struct stat state;
    if (fd < 3 || fd > INT_MAX || fstat((int)fd, &state) || !S_ISFIFO(state.st_mode) ||
        fcntl((int)fd, F_SETFD, FD_CLOEXEC) || !web_watch_supervisor((int)fd))
        return vx_error("Invalid CLI control pipe");
    return vx_ok("", 0);
}

void vx_ext_stopHandlers(void) {
    if (!broker) return;
    shutdown(control, SHUT_RDWR);
    close(control);
    close(submissions);
    while (waitpid(broker, NULL, 0) < 0 && errno == EINTR) {}
    broker = 0;
    submissions = control = -1;
}

vx_result vx_ext_startHandlers(uint64_t workers, uint64_t timeout, const char *database) {
    if (broker || !workers || workers > 32 || !timeout || timeout > 300000)
        return vx_error("Invalid handler settings");
    if (signal(SIGCHLD, SIG_DFL) == SIG_ERR) return vx_error("Cannot supervise handlers");
    int queue[2], watch[2];
    if (socketpair(AF_UNIX, SOCK_DGRAM, 0, queue))
        return vx_error("Cannot create handler queue");
    // Each admitted HTTP callback submits a descriptor with its deadline.
    // Darwin's 4 KiB default fits only 22 SCM_RIGHTS datagrams. Reserve room
    // for the entire 32-call admission window before the broker can run.
    // Keep a larger system buffer intact, including on Linux.
    int space = 0;
    socklen_t len = sizeof space;
    const int window = 32 * 512;
    if (getsockopt(queue[1], SOL_SOCKET, SO_RCVBUF, &space, &len) ||
        (space < window && setsockopt(queue[1], SOL_SOCKET, SO_RCVBUF, &window, sizeof window))) {
        close(queue[0]);
        close(queue[1]);
        return vx_error("Cannot size handler queue");
    }
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, watch)) {
        close(queue[0]);
        close(queue[1]);
        return vx_error("Cannot create broker channel");
    }
    pid_t pid;
    bool started = web_no_sigpipe(queue[0]) &&
                   web_spawn(&pid, queue[1], watch[1], database, (unsigned)workers);
    close(queue[1]);
    close(watch[1]);
    if (!started) {
        close(queue[0]);
        close(watch[0]);
        return vx_error("Cannot start Vela web broker");
    }
    supervisor = getpid();
    broker = pid;
    submissions = queue[0];
    control = watch[0];
    timeout_ms = timeout;
    if (!web_ready(control, POLLIN, web_deadline()) || !web_ack(control)) {
        vx_ext_stopHandlers();
        return vx_error("Cannot start Vela web handler");
    }
    return vx_ok("", 0);
}

vx_result vx_ext_callHandler(const char *frame) {
    // Only the HTTP parent should hold the broker control writer. On
    // supervisor loss the callback must close the client without replying.
    if (getpid() != supervisor) {
        if (getppid() != supervisor) _exit(1);
        if (control >= 0) close(control);
        control = -1;
    }
    size_t size = vx_len(frame);
    if (size > CALL_LIMIT) return vx_error("invalid request");
    int64_t deadline = web_now_ms() + timeout_ms;
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return vx_error("unavailable");
    int fd = pair[0];
    bool submitted = web_no_sigpipe(fd) && web_submit_call(submissions, pair[1], deadline);
    // Never replay a request, even on EOF before a reply. The worker may
    // already have committed a write. Both handshakes share the call deadline.
    bool ready = submitted && web_ready(fd, POLLIN, deadline) && web_ack(fd);
    // Keep an installed descriptor until the worker has received its copy.
    // Releasing it while the datagram is in flight can yield early EOF on Darwin.
    close(pair[1]);
    vx_result out;
    if (!ready) {
        out = vx_error("unavailable");
    } else if (!web_write_frame(fd, frame, size, deadline)) {
        out = vx_error("send failed");
    } else {
        out = web_read_frame(fd, REPLY_LIMIT, deadline);
        if (!vx_len(out.error) && (!web_ready(fd, POLLIN, deadline) || !web_ack(fd))) {
            vx_release(out.value);
            out = vx_error("handler failed");
        }
    }
    close(fd);
    if (getpid() != supervisor && (getppid() != supervisor ||
        (vx_len(out.error) && web_broker_draining(submissions)))) _exit(1);
    if (!web_before(deadline)) {
        vx_release(out.value);
        vx_release(out.error);
        out = vx_error("timeout");
    }
    return out;
}
