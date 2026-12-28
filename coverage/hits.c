// Linked exclusively into instrumented test executables. Shared memory retains
// completed probes if a worker crashes or exits before returning a response.
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

void vx_ext_webTestHit(uint64_t index) {
    // Each worker handles a single application request at a time.
    static uint64_t *counts;
    static uint64_t size;
    if (!counts) {
        const char *path = getenv("VELA_WEB_HITS");
        if (!path) return;  // Inventory (--routes) is not part of a test.
        const char *mode = getenv("VELA_ENV");
        if (!mode || strcmp(mode, "testing")) abort();
        int fd = open(path, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
        struct stat st;
        if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) ||
            st.st_size <= 0 || st.st_size % sizeof(uint64_t)) abort();
        size = st.st_size / sizeof(uint64_t);
        counts = mmap(NULL, st.st_size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        close(fd);
        if (counts == MAP_FAILED) abort();
    }
    if (index >= size) abort();
    __atomic_fetch_add(counts + index, 1, __ATOMIC_RELAXED);
}
