#ifndef VELA_WEB_SERVICES_REDIS_CLUSTER_H
#define VELA_WEB_SERVICES_REDIS_CLUSTER_H
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

// The seed and explicit peers are the only endpoints that may receive AUTH.
// The command socket is never used to discover arbitrary network addresses.
typedef struct {
    char host[254];
    unsigned port;
} RedisNode;

typedef struct {
    RedisNode nodes[32];
    unsigned count;
} RedisPeers;

static int redis_node(RedisNode *out, const char *host, size_t length, const char *port, size_t digits) {
    if (!length || length >= sizeof out->host || !digits || digits > 5) return 0;
    memcpy(out->host, host, length);
    out->host[length] = 0;
    if (strspn(out->host, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-") != length)
        return 0;
    out->port = 0;
    for (size_t i = 0; i < digits; ++i) {
        if (port[i] < '0' || port[i] > '9') return 0;
        out->port = out->port * 10 + (unsigned)(port[i] - '0');
    }
    return out->port > 0 && out->port <= 65535;
}

static unsigned redis_find(const RedisPeers *peers, const RedisNode *node) {
    for (unsigned i = 0; i < peers->count; ++i)
        if (node->port == peers->nodes[i].port && !strcmp(node->host, peers->nodes[i].host)) return i;
    return peers->count;
}

static int redis_peers(RedisPeers *peers, const char *host, const char *port, const char *list) {
    if (!redis_node(peers->nodes, host, strlen(host), port, strlen(port))) return 0;
    peers->count = 1;
    if (!list) return 1;
    if (strlen(list) > 8320) return 0;
    for (unsigned i = 0; i < 32; ++i) {
        const char *end = list + strcspn(list, ",");
        const char *colon = memchr(list, ':', end - list);
        RedisNode next = {0};
        if (!colon || !redis_node(&next, list, colon - list, colon + 1, end - colon - 1)) return 0;
        if (redis_find(peers, &next) == peers->count) {
            if (peers->count == 32) return 0;
            peers->nodes[peers->count++] = next;
        }
        if (!*end) return peers->count > 1;
        list = end + 1;
    }
    return 0;
}

// Redis uses CRC16-XMODEM on the first nonempty {...} tag or the whole key
// when the first brace pair is absent or empty.
static unsigned redis_slot(const char *key) {
    const char *open = strchr(key, '{');
    const char *close = open ? strchr(open + 1, '}') : NULL;
    if (close && close != open + 1) key = open + 1;
    else close = key + strlen(key);
    uint16_t crc = 0;
    while (key < close) {
        crc ^= (uint16_t)(unsigned char)*key++ << 8;
        for (int bit = 0; bit < 8; ++bit)
            crc = (uint16_t)((crc << 1) ^ (crc & 0x8000 ? 0x1021 : 0));
    }
    return crc % 16384;
}

static int redis_redirect(const char *line, unsigned slot, const RedisPeers *peers,
                          unsigned *node, int asking) {
    const char *p = line + (asking ? 5 : 7); // "-ASK " or "-MOVED "
    size_t digits = strspn(p, "0123456789");
    if (!digits || digits > 5 || p[digits] != ' ' || strtoul(p, NULL, 10) != slot) return 0;
    const char *host = p + digits + 1;
    const char *colon = strchr(host, ':');
    if (!colon) return 0;
    size_t length = colon - host;
    if (!length) {
        host = peers->nodes[*node].host;
        length = strlen(host);
    }
    const char *port = colon + 1;
    digits = strspn(port, "0123456789");
    RedisNode next = {0};
    if (strcmp(port + digits, "\r\n") || !redis_node(&next, host, length, port, digits)) return 0;
    *node = redis_find(peers, &next);
    return *node < peers->count;
}
#endif
