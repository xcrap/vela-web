#include "server.h"
#include <errno.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/uio.h>

// Write headers and body in one syscall when the socket has room. A short
// send may stop inside either part, so advance only the bytes actually sent.
static void send_response(int fd, char *headers, size_t n, const char *body, size_t length) {
    struct iovec parts[] = {{headers, n}, {(void *)body, length}};
    struct msghdr msg = {.msg_iov = parts, .msg_iovlen = length ? 2 : 1};
    int64_t deadline = web_deadline();
    while (msg.msg_iovlen && web_before(deadline)) {
#ifdef __linux__
        ssize_t sent = sendmsg(fd, &msg, MSG_NOSIGNAL);
#else
        ssize_t sent = sendmsg(fd, &msg, 0);
#endif
        if (sent < 0 && errno == EINTR) continue;
        if (sent < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!web_ready(fd, POLLOUT, deadline)) return;
            continue;
        }
        if (sent <= 0) return;
        size_t used = (size_t)sent;
        while (msg.msg_iovlen && used >= msg.msg_iov->iov_len) {
            used -= msg.msg_iov->iov_len;
            msg.msg_iov++;
            msg.msg_iovlen--;
        }
        if (used && msg.msg_iovlen) {
            msg.msg_iov->iov_base = (char *)msg.msg_iov->iov_base + used;
            msg.msg_iov->iov_len -= used;
        }
    }
}

static bool valid_allow(const char *p) {
    if (!*p) return true;
    for (;;) {
        size_t n = strspn(p, "ABCDEFGHIJKLMNOPQRSTUVWXYZ");
        if (!n) return false;
        p += n;
        if (!*p) return true;
        if (p[0] != ',' || p[1] != ' ') return false;
        p += 2;
    }
}

static bool local_redirect(const char *p) {
    const char *safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./-";
    return p[0] == '/' && p[1] != '/' && p[strspn(p, safe)] == '\0';
}

static const char *reason(unsigned status) {
    switch (status) {
        case 200: return "OK";
        case 201: return "Created";
        case 204: return "No Content";
        case 303: return "See Other";
        case 400: return "Bad Request";
        case 403: return "Forbidden";
        case 404: return "Not Found";
        case 405: return "Method Not Allowed";
        case 411: return "Length Required";
        case 413: return "Content Too Large";
        case 414: return "URI Too Long";
        case 415: return "Unsupported Media Type";
        case 422: return "Unprocessable Content";
        case 431: return "Request Header Fields Too Large";
        case 500: return "Internal Server Error";
        case 501: return "Not Implemented";
        default: return "";
    }
}

// Only validated Allow and Location values are ever inserted in a header.
static void emit(web_request *r, unsigned status, bool html, const char *allow,
                 const char *location, const char *body) {
    size_t length = strlen(body);
    char headers[4096];
    int n = snprintf(headers, sizeof headers,
        "HTTP/1.1 %u %s\r\nConnection: close\r\n"
        "Content-Type: %s; charset=utf-8\r\nContent-Length: %zu\r\n"
        "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'\r\n"
        "X-Content-Type-Options: nosniff\r\nCache-Control: no-store\r\n"
        "%s%s%s%s%s%s\r\n",
        status, reason(status), html ? "text/html" : "application/json", length,
        *allow ? "Allow: " : "", allow, *allow ? "\r\n" : "",
        *location ? "Location: " : "", location, *location ? "\r\n" : "");
    if (n <= 0 || (size_t)n >= sizeof headers) return;
    send_response(r->fd, headers, (size_t)n, body, r->head ? 0 : length);
}

void web_error(web_request *r, int status) {
    char body[128];
    snprintf(body, sizeof body, "{\"error\":\"%s\"}", reason(status));
    emit(r, status, false, "", "", body);
}

bool web_valid_response(uint64_t status, const char *format, const char *allow, const char *body) {
    if (status < 200 || status > 599 || strlen(allow) > 512 || !valid_allow(allow)) return false;
    if (!strcmp(format, "html")) return true;
    if (!strcmp(format, "json")) return web_valid_json(body, false);
    return !strcmp(format, "redirect") && status == 303 &&
           strlen(body) <= WEB_TARGET_LIMIT && local_redirect(body);
}

void web_response(web_request *r, uint64_t status, const char *format,
                  const char *allow, const char *body) {
    if (!web_valid_response(status, format, allow, body)) {
        web_error(r, 500);
        return;
    }
    bool redirect = !strcmp(format, "redirect");
    emit(r, status, !strcmp(format, "html"), allow, redirect ? body : "", redirect ? "" : body);
}
