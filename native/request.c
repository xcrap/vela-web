#include "server.h"
#include <errno.h>
#include <llhttp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>

// llhttp parses the bounded header block once in strict mode. Only a fixed
// Content-Length is allowed after that block. No upgrades or pipelining.
typedef struct {
    char target[WEB_TARGET_LIMIT + 1], field[128], value[8192];
    char host[64], origin[80], length[32], media[512];
    unsigned count, hosts, origins, lengths, types;
    bool encoded;
    int error;
} headers;

static int append(headers *h, char *out, size_t capacity, const char *at, size_t n, int error) {
    size_t i = strlen(out);
    if (n >= capacity - i) {
        h->error = error;
        return HPE_USER;
    }
    memcpy(out + i, at, n);
    out[i+n] = 0;
    return 0;
}

static int url(llhttp_t *parser, const char *at, size_t n) {
    headers *h = parser->data;
    return append(h, h->target, sizeof h->target, at, n, 414);
}

static int field(llhttp_t *parser, const char *at, size_t n) {
    headers *h = parser->data;
    return append(h, h->field, sizeof h->field, at, n, 431);
}

static int value(llhttp_t *parser, const char *at, size_t n) {
    headers *h = parser->data;
    return append(h, h->value, sizeof h->value, at, n, 431);
}

static char *trim(char *s) {
    s += strspn(s, " \t");
    size_t n = strlen(s);
    while (n && (s[n-1] == ' ' || s[n-1] == '\t')) s[--n] = 0;
    return s;
}

static int accept_header(llhttp_t *parser) {
    headers *h = parser->data;
    char *v = trim(h->value);
    if (++h->count > 100) { h->error = 431; return -1; }
    if (!strcasecmp(h->field, "Host")) {
        if (++h->hosts > 1 || strlcpy(h->host, v, sizeof h->host) >= sizeof h->host) return -1;
    } else if (!strcasecmp(h->field, "Origin")) {
        if (++h->origins > 1 || strlcpy(h->origin, v, sizeof h->origin) >= sizeof h->origin) {
            h->error = 403;
            return -1;
        }
    } else if (!strcasecmp(h->field, "Content-Length")) {
        if (++h->lengths > 1) return -1;
        if (strlcpy(h->length, v, sizeof h->length) >= sizeof h->length) {
            h->error = 413;
            return -1;
        }
    } else if (!strcasecmp(h->field, "Content-Type")) {
        h->types++;
        if (strlcpy(h->media, v, sizeof h->media) >= sizeof h->media) {
            h->error = 415;
            return -1;
        }
    } else if (!strcasecmp(h->field, "Content-Encoding")) {
        h->encoded = true;
    } else if (!strcasecmp(h->field, "Transfer-Encoding") || !strcasecmp(h->field, "Upgrade")) {
        return -1;
    }
    h->field[0] = h->value[0] = 0;
    return 0;
}

static int pause_at_body(llhttp_t *parser) {
    (void)parser;
    return HPE_PAUSED;
}

static bool content_type(char *s, bool *form) {
    char *type = trim(strsep(&s, ";"));
    *form = !strcasecmp(type, "application/x-www-form-urlencoded");
    if (!*form && strcasecmp(type, "application/json")) return false;
    bool charset = false;
    while (s) {
        char *parameter = strsep(&s, ";");
        char *key = trim(strsep(&parameter, "="));
        if (!parameter || !*key) return false;
        if (strcasecmp(key, "charset")) continue;
        char *encoding = trim(parameter);
        if (charset || (strcasecmp(encoding, "utf-8") && strcasecmp(encoding, "\"utf-8\""))) return false;
        charset = true;
    }
    return true;
}

static int check_headers(web_request *r, headers *h, llhttp_t *parser, unsigned port,
                         size_t *length, bool *form) {
    if (parser->http_major != 1 || parser->http_minor > 1 || parser->upgrade) return 400;
    switch (parser->method) {
        case HTTP_HEAD: case HTTP_GET: case HTTP_POST: case HTTP_PUT:
        case HTTP_PATCH: case HTTP_DELETE: case HTTP_OPTIONS: break;
        default: return 501;
    }
    r->head = parser->method == HTTP_HEAD;
    r->method = r->head ? "GET" : llhttp_method_name(parser->method);
    r->path = web_decode_path(h->target);
    if (!r->path) return 400;
    char local[32], numeric[32], expected[80];
    snprintf(local, sizeof local, "localhost:%u", port);
    snprintf(numeric, sizeof numeric, "127.0.0.1:%u", port);
    if (h->hosts != 1 || (strcasecmp(h->host, "localhost") && strcmp(h->host, "127.0.0.1") &&
        strcasecmp(h->host, local) && strcmp(h->host, numeric))) return 400;
    const char *name = strchr(h->host, ':')
        ? (h->host[0] == '1' ? numeric : local)
        : (h->host[0] == '1' ? "127.0.0.1" : "localhost");
    if (h->origins) {
        snprintf(expected, sizeof expected, "http://%s", name);
        if (strcmp(h->origin, expected)) return 403;
    }
    if (!h->lengths) {
        if (parser->method == HTTP_POST || parser->method == HTTP_PUT || parser->method == HTTP_PATCH)
            return 411;
        return 0;
    }
    if (!h->length[0] || h->length[strspn(h->length, "0123456789")]) return 400;
    if (strlen(h->length) > 8 || parser->content_length > WEB_BODY_LIMIT) return 413;
    *length = strtoul(h->length, NULL, 10);
    if (*length != parser->content_length) return 400;
    if (!*length) return 0;
    if (!strcmp(r->method, "GET")) return 400;
    if (h->types != 1 || h->encoded || !content_type(h->media, form)) return 415;
    return 0;
}

int web_parse_headers(web_request *r, const char *data, size_t size, unsigned port,
                         size_t *length, bool *form) {
    if (memchr(data, 0, size)) return 400;
    llhttp_settings_t callbacks;
    llhttp_settings_init(&callbacks);
    callbacks.on_url = url;
    callbacks.on_header_field = field;
    callbacks.on_header_value = value;
    callbacks.on_header_value_complete = accept_header;
    callbacks.on_headers_complete = pause_at_body;
    llhttp_t parser;
    headers h = {0};
    llhttp_init(&parser, HTTP_REQUEST, &callbacks);
    parser.data = &h;
    llhttp_errno_t rc = llhttp_execute(&parser, data, size);
    r->head = parser.method == HTTP_HEAD;
    if (rc != HPE_PAUSED) return h.error ? h.error : 400;
    return check_headers(r, &h, &parser, port, length, form);
}

int web_read_request(web_request *r, unsigned port) {
    char buffer[WEB_HEADER_LIMIT + WEB_BODY_LIMIT];
    size_t used = 0, start = 0, size = 0;
    bool form = false;
    int64_t deadline = web_deadline();
    while (!start || used < start + size) {
        if (!web_before(deadline)) return -1;
        size_t limit = start ? start + size : WEB_HEADER_LIMIT;
        ssize_t n = recv(r->fd, buffer + used, limit - used, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!web_ready(r->fd, POLLIN, deadline)) return -1;
            continue;
        }
        if (n <= 0) return used ? 400 : -1;
        size_t i = used > 3 ? used - 3 : 0;
        used += (size_t)n;
        if (start) continue;
        if (used >= 5 && !memcmp(buffer, "HEAD ", 5)) r->head = true;
        for (; i + 4 <= used; ++i) {
            if (!memcmp(buffer + i, "\r\n\r\n", 4)) { start = i + 4; break; }
        }
        if (start) {
            int error = web_parse_headers(r, buffer, start, port, &size, &form);
            if (error) return error;
            if (used > start + size) return 400;
        } else if (used == WEB_HEADER_LIMIT) return 431;
    }
    r->body = web_decode_body(buffer + start, size, form);
    return r->body ? 0 : 400;
}
