// Adapt already framed HTTP requests to the portable notebook's stricter
// loopback policy. The port is set once before http.run starts its workers.
#include "../native/server.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static unsigned local_port;

void vx_ext_announce(const char *number) {
    local_port = strtoul(number, NULL, 10);
    printf("Serving http://127.0.0.1:%u/\n", local_port);
    fflush(stdout);
}

vx_result vx_ext_webPath(const char *target) {
    const char *path = web_decode_path(target);
    if (!path) return vx_error("400");
    vx_result out = vx_ok("", 0);
    out.value = path;
    return out;
}

vx_result vx_ext_webBody(const char *method, const char *target,
                         const char *headers, const char *payload) {
    if (vx_len(target) > WEB_TARGET_LIMIT) return vx_error("414");
    if (vx_len(payload) > WEB_BODY_LIMIT) return vx_error("413");
    // The transport only supplies parsed methods, URI paths and normalized
    // fields. Validate them as one block so duplicate headers are visible.
    char block[WEB_HEADER_LIMIT + 1];
    int n = snprintf(block, sizeof block, "%s %s HTTP/1.1\r\n%s\r\n\r\n",
                     method, target, headers);
    if (n < 0 || (size_t)n >= sizeof block) return vx_error("431");
    web_request request = {0};
    size_t size = 0;
    bool form = false;
    int status = web_parse_headers(&request, block, n, local_port, &size, &form);
    if (request.path) vx_release(request.path);
    if (status) {
        char code[12];
        snprintf(code, sizeof code, "%d", status);
        return vx_error(code);
    }
    if (size != vx_len(payload)) return vx_error("400");
    const char *body = web_decode_body(payload, size, form);
    if (!body) return vx_error("400");
    vx_result out = vx_ok("", 0);
    out.value = body;
    return out;
}

uint64_t vx_ext_webValid(uint64_t status, const char *format, const char *allow, const char *body) {
    return web_valid_response(status, format, allow, body);
}
