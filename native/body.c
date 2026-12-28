// Canonical path decoding and URL-encoded form fields. Return owned Vela
// UTF-8 strings so the input buffer can be reused after dispatch.
#include "server.h"
#include <string.h>

extern const char *vx_quote(const char *text);

static int hex(unsigned char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if ((c | 32) >= 'a' && (c | 32) <= 'f') return (c | 32) - 'a' + 10;
    return -1;
}

static const char *checked(const char *s, size_t n) {
    vx_result copy = vx_ok(s, n);
    if (!vx_len(copy.error)) return copy.value;
    vx_release(copy.error);
    return NULL;
}

static const char *decode(const char *s, size_t n, bool path) {
    char out[WEB_BODY_LIMIT + 1];
    size_t written = 0;
    if (n > WEB_BODY_LIMIT) return NULL;
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = s[i];
        if (path && c >= 128) return NULL;
        if (c == '%') {
            if (n - i < 3) return NULL;
            int a = hex(s[i+1]), b = hex(s[i+2]);
            if (a < 0 || b < 0) return NULL;
            c = (unsigned char)(a * 16 + b);
            i += 2;
            if (path && c == '/') return NULL;
        } else if (!path && c == '+') {
            c = ' ';
        }
        if (path && (c < 32 || c == 127 || c == '\\')) return NULL;
        out[written++] = c;
    }
    out[written] = 0;
    if (path) {
        char *part = out;
        while (*part) {
            part++;
            size_t len = strcspn(part, "/");
            if ((len == 1 || len == 2) && !memcmp(part, "..", len)) return NULL;
            part += len;
        }
    }
    return checked(out, written);
}

const char *web_decode_path(const char *target) {
    if (*target != '/' || strchr(target, '#')) return NULL;
    return decode(target, strcspn(target, "?"), true);
}

// At most 100 name/value pairs. Each source byte can expand to six bytes
// (a JSON control escape), plus punctuation and two pairs of quotes.
static const char *form_object(const char *s, size_t n) {
    char json[WEB_BODY_LIMIT * 6 + 100 * 6 + 2];
    size_t i = 0, used = 1, count = 0;
    json[0] = '{';
    while (i < n) {
        if (++count > 100) return NULL;
        size_t end = i;
        while (end < n && s[end] != '&') ++end;
        const char *separator = memchr(s + i, '=', end - i);
        if (!separator || end + 1 == n) return NULL;
        size_t split = (size_t)(separator - s);
        const char *key = decode(s + i, split - i, false);
        if (!key) return NULL;
        const char *value = decode(s + split + 1, end - split - 1, false);
        if (!value) { vx_release(key); return NULL; }
        const char *name = vx_quote(key);
        const char *text = vx_quote(value);
        vx_release(key);
        vx_release(value);
        if (count > 1) json[used++] = ',';
        memcpy(json + used, name, vx_len(name));
        used += vx_len(name);
        json[used++] = ':';
        memcpy(json + used, text, vx_len(text));
        used += vx_len(text);
        vx_release(name);
        vx_release(text);
        i = end + 1;
    }
    json[used++] = '}';
    return checked(json, used);
}

const char *web_decode_body(const char *bytes, size_t count, bool form) {
    if (!count) return checked("{}", 2);
    if (count > WEB_BODY_LIMIT) return NULL;
    const char *raw = checked(bytes, count);
    if (!raw) return NULL;
    const char *doc = raw;
    if (form) {
        doc = form_object(raw, count);
        vx_release(raw);
    }
    if (!doc) return NULL;
    if (web_valid_json(doc, true)) return doc;
    vx_release(doc);
    return NULL;
}
