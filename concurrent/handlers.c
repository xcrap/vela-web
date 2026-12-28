// The transport already limits active callbacks to the worker count. Lease
// one process per callback, holding no pool locks across IPC or child startup.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "channel.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <spawn.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

extern char **environ;
typedef struct { pid_t pid; int fd; bool busy; } handler;
static handler slots[32];
static unsigned count;
static int64_t timeout_ms;
static int guard_fd = -1, guard_writer = -1;
static char executable[PATH_MAX];
static char *database_path;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;

static void discard(handler *h) {
    if (!h->pid) return;
    close(h->fd);
    kill(h->pid, SIGKILL);
    while (waitpid(h->pid, NULL, 0) < 0 && errno == EINTR) {}
    h->pid = 0;
}

// posix_spawn is safe even when the network reactor and other handlers are
// running. No child may inherit a client socket, listener or guard writer.
static bool spawn_handler(pid_t *pid, int channel) {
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
    char *args[] = { executable, "--vela-handler", database_path, NULL };
    bool ok = !posix_spawnattr_setflags(&attr, flags) &&
              !posix_spawnattr_setpgroup(&attr, 0) &&
              !posix_spawn_file_actions_adddup2(&files, channel, CALL_FD) &&
              !posix_spawn_file_actions_adddup2(&files, guard_fd, WATCH_FD) &&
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

static bool start(handler *h, int64_t deadline) {
    if (h->pid) {
        pid_t status;
        do { status = waitpid(h->pid, NULL, WNOHANG); } while (status < 0 && errno == EINTR);
        if (!status) return true;
        close(h->fd);
        h->pid = 0;
    }
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair)) return false;
    pid_t pid;
    bool ok = web_no_sigpipe(pair[0]) && spawn_handler(&pid, pair[1]);
    close(pair[1]);
    if (!ok) {
        close(pair[0]);
        return false;
    }
    h->pid = pid;
    h->fd = pair[0];
    vx_result hello = web_read_frame(h->fd, 0, deadline);
    if (!vx_len(hello.error)) return true;
    vx_release(hello.error);
    discard(h);
    return false;
}

vx_result vx_ext_watchLauncher(uint64_t fd) {
    struct stat state;
    if (fd < 3 || fd > INT_MAX || fstat((int)fd, &state) || !S_ISFIFO(state.st_mode) ||
        fcntl((int)fd, F_SETFD, FD_CLOEXEC) || !web_watch_supervisor((int)fd))
        return vx_error("Invalid CLI control pipe");
    return vx_ok("", 0);
}

void vx_ext_stopHandlers(void) {
    if (guard_writer >= 0) close(guard_writer);
    if (guard_fd >= 0) close(guard_fd);
    guard_fd = guard_writer = -1;
    for (unsigned i = 0; i < count; ++i) discard(&slots[i]);
    count = 0;
    free(database_path);
    database_path = NULL;
}

vx_result vx_ext_startHandlers(uint64_t workers, uint64_t timeout, const char *database) {
    if (count || !workers || workers > 32 || !timeout || timeout > 300000)
        return vx_error("Invalid handler settings");
    // A caller may have ignored SIGCHLD. Keep each PID reserved until
    // this supervisor explicitly reaps it, even on a very fast trap.
    if (signal(SIGCHLD, SIG_DFL) == SIG_ERR) return vx_error("Cannot supervise handlers");
#ifdef __APPLE__
    uint32_t size = sizeof executable;
    if (_NSGetExecutablePath(executable, &size)) return vx_error("Executable path too long");
#else
    strcpy(executable, "/proc/self/exe");
#endif
    // A single pipe writer stays in the supervisor. Its disappearance also
    // interrupts workers blocked in a handler when the supervisor is killed.
    int guard[2];
    if (pipe(guard)) return vx_error("Cannot create supervisor pipe");
    guard_writer = guard[1];
    guard_fd = fcntl(guard[0], F_DUPFD_CLOEXEC, WATCH_FD + 1);
    close(guard[0]);
    database_path = strdup(database);
    count = workers;
    timeout_ms = timeout;
    int64_t deadline = web_deadline();
    for (unsigned i = 0; i < count; ++i) {
        if (guard_fd < 0 || !database_path || !start(&slots[i], deadline)) {
            vx_ext_stopHandlers();
            return vx_error("Cannot start Vela web handler");
        }
    }
    return vx_ok("", 0);
}

static handler *reserve(void) {
    handler *h = NULL;
    pthread_mutex_lock(&lock);
    for (unsigned i = 0; i < count; ++i) {
        if (!slots[i].busy) {
            h = &slots[i];
            h->busy = true;
            break;
        }
    }
    pthread_mutex_unlock(&lock);
    return h;
}

vx_result vx_ext_callHandler(const char *frame) {
    size_t size = vx_len(frame);
    if (size > CALL_LIMIT) return vx_error("invalid request");
    int64_t deadline = web_now_ms() + timeout_ms;
    handler *h = reserve();
    if (!h) return vx_error("unavailable");
    vx_result out;
    if (!start(h, deadline)) {
        out = vx_error(web_before(deadline) ? "unavailable" : "timeout");
    } else {
        // Never retry, even after EOF before the first byte of a reply.
        // The application may already have committed an irreversible write.
        out = web_write_frame(h->fd, frame, size, deadline)
            ? web_read_frame(h->fd, REPLY_LIMIT, deadline) : vx_error("send failed");
        if (vx_len(out.error)) {
            bool expired = !web_before(deadline);
            discard(h);
            if (expired) {
                vx_release(out.error);
                out = vx_error("timeout");
            }
        }
    }
    pthread_mutex_lock(&lock);
    h->busy = false;
    pthread_mutex_unlock(&lock);
    return out;
}
