#ifndef VELA_WEB_SERVER_H
#define VELA_WEB_SERVER_H
#include "../../vela/src/vela.h"
#include <stdbool.h>

// One accepted connection and at most one dispatch at any time.
enum { WEB_HEADER_LIMIT = 16384, WEB_BODY_LIMIT = 16384, WEB_TARGET_LIMIT = 2048 };
typedef struct {
    int fd;
    const char *method;          // static ASCII method name
    const char *path, *body;     // owned Vela strings
    bool head;
} web_request;

bool web_watch_supervisor(int control);
int web_inherit(const char *spec, unsigned *port, unsigned *timeout_ms);
int web_parse_headers(web_request *request, const char *data, size_t size, unsigned port,
                      size_t *length, bool *form);
bool web_valid_response(uint64_t status, const char *format, const char *allow, const char *body);
int web_read_request(web_request *request, unsigned port);
const char *web_decode_path(const char *target);
const char *web_decode_body(const char *bytes, size_t count, bool form);
bool web_valid_json(const char *text, bool object);
void web_error(web_request *request, int status);
void web_response(web_request *request, uint64_t status, const char *format,
                  const char *allow, const char *body);
int64_t web_now_ms(void);
int64_t web_deadline(void);
bool web_before(int64_t deadline);
bool web_ready(int fd, short events, int64_t deadline);

#endif
