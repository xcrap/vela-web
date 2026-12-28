// Same persistent loopback worker as native/server.vel. Each executable
// links exactly one notes_get implementation, supplied by Blood or Rust.
#include "vela.h"
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef BLOOD_WORKER
#include "notes.h"
#else
extern uint64_t notes_get(const uint8_t *, size_t, const uint8_t *, size_t,
                          const uint8_t *, size_t);
#endif

void vx_ext_startServer(const char *);
uint64_t vx_ext_nextRequest(void);
const char *vx_ext_method(void);
const char *vx_ext_path(void);
const char *vx_ext_body(void);
void vx_ext_reply(uint64_t, const char *, const char *, const char *);

// Both callbacks receive the title in their own 120-byte stack slot.
// The database schema bounds title length, independent of JSON escaping.
int32_t note_title(sqlite3_stmt *stmt, uint8_t out[120]) {
    const unsigned char *p = sqlite3_column_text(stmt, 1);
    int n = sqlite3_column_bytes(stmt, 1);
    if (!p || n <= 0 || n > 120 || memchr(p, 0, (size_t)n)) return -1;
    memcpy(out, p, (size_t)n);
    return n;
}

// Copy the finished JSON once to the same validated representation as vx_sql.
static const char *response;
uint64_t note_send(const uint8_t *bytes, size_t n) {
    if (response) abort();
    vx_result copy = vx_ok((const char *)bytes, n);
    if (*copy.error) {
        vx_release(copy.error);
        return 500;
    }
    response = copy.value;
    return 200;
}

static const char *failure(uint64_t status) {
    const char *s = status == 404 ? "{\"error\":\"Not found\"}" :
                    status == 405 ? "{\"error\":\"Method not allowed\"}" :
                                    "{\"error\":\"Could not load notes\"}";
    return vx_ok(s, strlen(s)).value;
}

int main(int argc, char **argv) {
    if (argc != 3 || !*argv[2]) return 1;
    const uint8_t *database = (const uint8_t *)argv[2];
    size_t size = strlen(argv[2]) + 1; // includes NUL for sqlite3_open_v2
    vx_ext_startServer(argv[1]);
    while (vx_ext_nextRequest()) {
        const char *method = vx_ext_method(), *path = vx_ext_path(), *body = vx_ext_body();
        uint64_t status = notes_get((const uint8_t *)method, vx_len(method),
                                    (const uint8_t *)path, vx_len(path), database, size);
#ifdef BLOOD_WORKER
        if (blood_last_trap_code()) {
            fprintf(stderr, "Blood trapped: %s\n", blood_last_trap_msg());
            return 1;
        }
#endif
        if (status != 200 && status != 404 && status != 405 && status != 500) return 1;
        if ((status == 200) != (response != NULL)) return 1;
        if (!response) response = failure(status);
        vx_ext_reply(status, "json", status == 405 ? "GET, HEAD, POST" : "", response);
        vx_release(response);
        response = NULL;
        vx_release(method);
        vx_release(path);
        vx_release(body);
    }
    return 0;
}
