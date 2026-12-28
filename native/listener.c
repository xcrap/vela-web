// The supervisor creates one blocking loopback socket. Each process owns an
// inherited descriptor for that listener and its own private control socket.
#include "server.h"
#include <arpa/inet.h>
#include <errno.h>
#include <limits.h>
#include <pthread.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

static int descriptor(const char **number, char delimiter) {
    if (**number < '0' || **number > '9') return -1;
    char *end;
    long fd = strtol(*number, &end, 10);
    if (*end != delimiter || fd < 3 || fd > INT_MAX) return -1;
    *number = end + 1;
    return (int)fd;
}

// This thread owns no Vela values. On supervisor death, even a handler
// blocked outside the HTTP adapter must release its sockets and exit.
static void *watch_supervisor(void *arg) {
    int control = (int)(intptr_t)arg;
    char byte;
    while (read(control, &byte, 1) < 0 && errno == EINTR) {}
    _exit(1);
}

int web_inherit(const char *spec, unsigned *port) {
    int listener = descriptor(&spec, ':');
    if (listener < 0) return -1;
    int control = descriptor(&spec, '\0');
    if (control < 0 || control == listener) return -1;
    struct sockaddr_in addr;
    socklen_t len = sizeof addr;
    struct sockaddr_storage peer;
    socklen_t plen = sizeof peer;
    if (getsockname(listener, (struct sockaddr *)&addr, &len) ||
        len != sizeof addr || addr.sin_family != AF_INET || !addr.sin_port ||
        addr.sin_addr.s_addr != htonl(INADDR_LOOPBACK) ||
        listen(listener, 32) ||
        getpeername(control, (struct sockaddr *)&peer, &plen) || peer.ss_family != AF_UNIX)
        return -1;
    *port = ntohs(addr.sin_port);
    pthread_t watcher;
    if (pthread_create(&watcher, NULL, watch_supervisor, (void *)(intptr_t)control) ||
        pthread_detach(watcher) || write(control, "+", 1) != 1) return -1;
    return listener;
}
