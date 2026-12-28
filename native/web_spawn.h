#pragma once
#include <spawn.h>
#include <unistd.h>
#ifdef __linux__
extern char **environ;
static inline int VWExecutablePath(char *path, uint32_t size) {
    ssize_t count = readlink("/proc/self/exe", path, size);
    if (count < 0 || count >= size) return -1;
    path[count] = 0;
    return 0;
}
#define VWEnvironment environ
#define VWSpawnFlags 0
#else
#include <crt_externs.h>
#include <mach-o/dyld.h>
static inline int VWExecutablePath(char *path, uint32_t size) {
    return _NSGetExecutablePath(path, &size);
}
#define VWEnvironment (*_NSGetEnviron())
#define VWSpawnFlags POSIX_SPAWN_CLOEXEC_DEFAULT
#endif
