// RESP2 over a verified TLS connection. Plaintext is restricted to an
// unauthenticated IPv4 loopback instance outside production.
#include "services_redis.h"
#include "services_redis_cluster.h"
#include <curl/curl.h>
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define REDIS_LINE 384
#define CACHE_BYTES (1024 * 1024)
#define REDIS_TIMEOUT_MS 5000

typedef struct {
    CURL *handle;
    curl_socket_t fd;
    int64_t deadline;
    size_t offset, count;
    char input[8192];
} Redis;

static int64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static const char *setting(const char *name) {
    const char *s = getenv(name);
    return s && *s ? s : NULL;
}

static pthread_once_t once = PTHREAD_ONCE_INIT;
static int initialized;
static void init_curl(void) { initialized = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; }

// Only a connection failure before sending AUTH or any command can fall
// back to another seed. A TLS validation failure is terminal.
static int connect_cache(Redis *client, const char *host, unsigned port, int tls, const char *ca) {
    char url[320];
    long left = (long)(client->deadline - now_ms());
    if (left <= 0) return 0;
    snprintf(url, sizeof url, "%s://%s:%u/", tls ? "https" : "http", host, port);
    pthread_once(&once, init_curl);
    if (!initialized) return 0;
    CURL *curl = client->handle = curl_easy_init();
    if (!curl) return 0;
    // CONNECT_ONLY negotiates TLS and leaves all application bytes to RESP.
    int configured = !curl_easy_setopt(curl, CURLOPT_URL, url) &&
           !curl_easy_setopt(curl, CURLOPT_HTTP_VERSION, CURL_HTTP_VERSION_1_1) &&
           !curl_easy_setopt(curl, CURLOPT_PROXY, "") &&
           !curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L) &&
           !curl_easy_setopt(curl, CURLOPT_CONNECT_ONLY, 1L) &&
           !curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 3000L) &&
           !curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, left) &&
           !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L) &&
           !curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L) &&
           !curl_easy_setopt(curl, CURLOPT_SSLVERSION, (long)CURL_SSLVERSION_TLSv1_2) &&
           (!ca || (!curl_easy_setopt(curl, CURLOPT_CAINFO, ca) &&
                    !curl_easy_setopt(curl, CURLOPT_CAPATH, NULL)));
    if (!configured) return 0;
    CURLcode status = curl_easy_perform(curl);
    if (status == CURLE_COULDNT_CONNECT || status == CURLE_COULDNT_RESOLVE_HOST ||
        status == CURLE_OPERATION_TIMEDOUT) return -1;
    return !status && !curl_easy_getinfo(curl, CURLINFO_ACTIVESOCKET, &client->fd) && client->fd != CURL_SOCKET_BAD;
}

static size_t transfer(Redis *client, char *bytes, size_t n, int write) {
    while (now_ms() < client->deadline) {
        size_t used = 0;
        CURLcode status = write ? curl_easy_send(client->handle, bytes, n, &used)
                                : curl_easy_recv(client->handle, bytes, n, &used);
        if (!status) return used;
        if (status != CURLE_AGAIN) break;
        struct pollfd fd = { .fd = client->fd, .events = write ? POLLOUT : POLLIN };
        int remaining = (int)(client->deadline - now_ms());
        if (remaining <= 0 || (poll(&fd, 1, remaining) < 0 && errno != EINTR)) break;
    }
    return 0;
}

static int send_all(Redis *client, const char *s, size_t n) {
    while (n) {
        size_t used = transfer(client, (char *)s, n, 1);
        if (!used) return 0;
        s += used;
        n -= used;
    }
    return 1;
}

static int receive(Redis *client, char *s, size_t n) {
    while (n) {
        if (client->offset == client->count) {
            client->offset = 0;
            client->count = transfer(client, client->input, sizeof client->input, 0);
            if (!client->count) return 0;
        }
        size_t used = client->count - client->offset;
        if (used > n) used = n;
        memcpy(s, client->input + client->offset, used);
        s += used;
        n -= used;
        client->offset += used;
    }
    return 1;
}

int VWRedisReceive(void *client, char *bytes, size_t count) {
    return receive(client, bytes, count);
}

static int request(Redis *client, char line[REDIS_LINE], size_t count, const char **args) {
    char prefix[40];
    int size = snprintf(prefix, sizeof prefix, "*%zu\r\n", count);
    if (!send_all(client, prefix, size)) return 0;
    for (size_t i = 0; i < count; ++i) {
        size_t length = strlen(args[i]);
        size = snprintf(prefix, sizeof prefix, "$%zu\r\n", length);
        if (!send_all(client, prefix, size) || !send_all(client, args[i], length) ||
            !send_all(client, "\r\n", 2)) return 0;
    }
    for (size_t i = 0; i < REDIS_LINE - 1; ++i) {
        if (!receive(client, line + i, 1) || !line[i]) return 0;
        if (line[i] == '\n') {
            line[i + 1] = 0;
            return i > 0 && line[i - 1] == '\r';
        }
    }
    return 0;
}

static vx_result read_value(Redis *client, const char *header, size_t limit) {
    if (!strcmp(header, "$-1\r\n")) return vx_error("cache miss");
    if (header[0] != '$' || header[1] < '0' || header[1] > '9') return vx_error("Redis command failed");
    char *tail;
    unsigned long n = strtoul(header + 1, &tail, 10);
    if (strcmp(tail, "\r\n") || n > limit) return vx_error("invalid Redis length");
    char *data = malloc(n + 2);
    if (!data) return vx_error("cache allocation failed");
    int valid = receive(client, data, n + 2) && !memcmp(data + n, "\r\n", 2);
    vx_result result = valid ? vx_ok(data, n) : vx_error("invalid Redis value");
    free(data);
    return result;
}

static const char *exchange(Redis *client, size_t count, const char **args, const char *user,
                          const char *password, int asking, char *line) {
    if (password) {
        const char *auth[] = {"AUTH", user ? user : password, password};
        if (!request(client, line, user ? 3 : 2, auth) || strcmp(line, "+OK\r\n"))
            return "Redis authentication failed";
    }
    if (asking) {
        const char *ask[] = {"ASKING"};
        if (!request(client, line, 1, ask) || strcmp(line, "+OK\r\n"))
            return "Redis Cluster rejected ASKING";
    }
    return !count || request(client, line, count, args) ? NULL : "Redis I/O failed";
}

static vx_result redis_call(size_t count, const char **args, size_t limit, const VWRedisBatch *batch,
                            unsigned timeout_ms) {
    if (!count || count > 128 || !args) return vx_error("invalid Redis arguments");
    for (size_t i = 0; i < count; ++i)
        if (!args[i] || strlen(args[i]) > CACHE_BYTES) return vx_error("invalid Redis argument");
    const char *s = setting("VELA_REDIS_PORT"), *host = setting("VELA_REDIS_HOST");
    const char *user = setting("VELA_REDIS_USER"), *password = setting("VELA_REDIS_PASSWORD");
    const char *ca = setting("VELA_REDIS_CA"), *mode = setting("VELA_REDIS_TLS");
    const char *env = setting("VELA_ENV");
    if (!s || strlen(s) > 5 || strspn(s, "0123456789") != strlen(s))
        return vx_error("set VELA_REDIS_PORT to a port");
    if (!host) host = "127.0.0.1";
    RedisPeers peers = {0};
    if (!redis_peers(&peers, host, s, setting("VELA_REDIS_CLUSTER")))
        return vx_error("invalid Redis endpoint or cluster");
    int restricted = peers.count > 1 || strcmp(host, "127.0.0.1") || (env && !strcmp(env, "production"));
    if ((user || restricted) && !password) return vx_error("Redis authentication required");
    if (mode && strcmp(mode, "1") && strcmp(mode, "0")) return vx_error("invalid Redis TLS mode");
    int tls = restricted || ca || password || (mode && !strcmp(mode, "1"));
    if (tls && mode && !strcmp(mode, "0")) return vx_error("Redis TLS required");

    size_t first = (!strcmp(args[0], "FCALL") || !strcmp(args[0], "EVAL")) ? 3 : 1;
    if (count <= first) return vx_error("missing Redis key");
    unsigned slot = peers.count > 1 ? redis_slot(args[first]) : 0;
    static _Thread_local RedisNode last;
    static _Thread_local unsigned previous;
    unsigned node = 0;
    if (peers.count > 1 && last.port && previous == slot) {
        unsigned cached = redis_find(&peers, &last);
        if (cached < peers.count) node = cached;
    }
    int64_t deadline = now_ms() + timeout_ms;
    int asking = 0;
    for (unsigned redirects = 0; redirects < 5; ++redirects) {
        Redis client = {.deadline = deadline};
        for (unsigned tried = 0;; ++tried) {
            RedisNode *peer = &peers.nodes[node];
            int status = connect_cache(&client, peer->host, peer->port, tls, ca);
            if (status > 0) break;
            if (client.handle) curl_easy_cleanup(client.handle);
            client.handle = NULL;
            if (status == 0 || redirects || tried + 1 == peers.count)
                return vx_error("cannot establish Redis connection");
            node = (node + 1) % peers.count;
        }
        char line[REDIS_LINE];
        const char *error = exchange(&client, batch && peers.count == 1 ? 0 : count,
                                     args, user, password, asking, line);
        if (error) {
            curl_easy_cleanup(client.handle);
            return vx_error(error);
        }
        if (peers.count > 1 && (!strncmp(line, "-MOVED ", 7) || !strncmp(line, "-ASK ", 5))) {
            curl_easy_cleanup(client.handle);
            asking = line[1] == 'A';
            if (!redis_redirect(line, slot, &peers, &node, asking))
                return vx_error("invalid or unapproved Redis Cluster redirect");
            if (batch && asking) return vx_error("Redis slot is moving, batch was not sent");
            continue;
        }
        if (batch) {
            if (peers.count > 1 && strcmp(line, ":0\r\n") && strcmp(line, ":1\r\n")) {
                curl_easy_cleanup(client.handle);
                return vx_error("Redis cluster routing failed");
            }
            vx_result result = send_all(&client, batch->wire, batch->bytes)
                ? VWRedisBatchReply(&client, batch) : vx_error("Redis batch delivery unconfirmed");
            curl_easy_cleanup(client.handle);
            return result;
        }
        vx_result result = (*line == '+' || *line == ':')
            ? vx_ok(line + 1, strlen(line) - 3)
            : read_value(&client, line, limit);
        curl_easy_cleanup(client.handle);
        if (peers.count > 1 && !asking && !*result.error) {
            last = peers.nodes[node];
            previous = slot;
        }
        return result;
    }
    return vx_error("too many Redis Cluster redirects");
}

vx_result VWRedisCall(size_t count, const char **args) {
    return redis_call(count, args, CACHE_BYTES, NULL, REDIS_TIMEOUT_MS);
}

vx_result VWRedisRunBatch(const char *route, const VWRedisBatch *batch) {
    const char *args[] = {"EXISTS", route};
    return redis_call(2, args, CACHE_BYTES, batch, REDIS_TIMEOUT_MS);
}

vx_result vx_ext_redisCommand(const char *op, const char *key, const char *value, uint64_t ttl) {
    int read = !strcmp(op, "GET") || !strcmp(op, "GETDEL");
    int add = !strcmp(op, "ADD");
    int set = add || !strcmp(op, "SET");
    if (vx_len(op) != strlen(op) || (!read && !set && strcmp(op, "DEL")))
        return vx_error("invalid cache operation");
    if (vx_len(key) > 1024 || vx_len(value) > CACHE_BYTES || vx_len(key) != strlen(key) ||
        vx_len(value) != strlen(value) || (set && (!ttl || ttl > 31536000)))
        return vx_error("invalid cache size or TTL");
    char seconds[24];
    snprintf(seconds, sizeof seconds, "%llu", (unsigned long long)ttl);
    const char *args[] = {set ? "SET" : op, key, value, "EX", seconds, "NX"};
    vx_result result = VWRedisCall(add ? 6 : set ? 5 : 2, args);
    if (read) return result;
    // SET NX returns a nil bulk reply when an unexpired value exists.
    if (add && !strcmp(result.error, "cache miss")) {
        vx_release(result.value);
        vx_release(result.error);
        return vx_ok("false", 5);
    }
    if (*result.error) return result;
    int success = set ? !strcmp(result.value, "OK")
                      : (!strcmp(result.value, "1") || !strcmp(result.value, "0"));
    vx_release(result.value);
    vx_release(result.error);
    if (!success) return vx_error("Redis update failed");
    return add ? vx_ok("true", 4) : vx_ok("", 0);
}

// Match service/redis.py. An invalid driver never silently redirects writes
// to the host-local SQLite store.
uint64_t vx_ext_queueRemote(void) {
    const char *driver = setting("VELA_QUEUE_DRIVER");
    return driver && strcmp(driver, "sqlite") != 0;
}

uint64_t vx_ext_redisQueue(void) {
    const char *driver = setting("VELA_QUEUE_DRIVER");
    return driver && !strcmp(driver, "redis");
}

static int valid_scope(const char *s) {
    return s && *s && strlen(s) <= 64 &&
           strspn(s, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") == strlen(s);
}

vx_result VWSQSPush(const char *name, const char *payload, const char *delay, const char *unique);
const char *vx_ext_leaseOwner(void);

vx_result vx_ext_queueCall(const char *op, const char *a, const char *b, const char *c, const char *d) {
    // The transport accepts C strings. A key must reach Redis byte-for-byte.
    if (vx_len(op) != strlen(op) || vx_len(a) != strlen(a) || vx_len(b) != strlen(b) ||
        vx_len(c) != strlen(c) || vx_len(d) != strlen(d))
        return vx_error("Embedded NUL in queue argument");
    const char *driver = setting("VELA_QUEUE_DRIVER");
    const char *scope = setting("VELA_REDIS_NAMESPACE"), *queue = setting("VELA_QUEUE");
    if (driver && !strcmp(driver, "sqs")) {
        if (vx_len(op) != 10 || strcmp(op, "queue:push")) return vx_error("unsupported SQS operation");
        return VWSQSPush(a, b, c, d);
    }
    if (!driver || strcmp(driver, "redis")) return vx_error("expected VELA_QUEUE_DRIVER=redis or sqs");
    if (!queue) queue = "default";
    if (!valid_scope(scope) || !valid_scope(queue)) return vx_error("invalid Redis queue or namespace");
    const char *names[] = {"state", "ready", "reserved", "failed", "schedule", "runs", "history", "flags"};
    const char *args[19] = {"FCALL", "vela_queue_v1", "8"};
    char keys[8][180];
    for (int i = 0; i < 8; ++i) {
        snprintf(keys[i], sizeof keys[i], "vela:{%s:%s}:%s", scope, queue, names[i]);
        args[i + 3] = keys[i];
    }
    int slack = !strcmp(op, "queue:slack") || !strcmp(op, "queue:slack-reply");
    if (slack || !strncmp(op, "cache:", 6)) {
        if (!*a || vx_len(a) > 1024) return vx_error(slack ? "invalid Slack receipt" : "invalid cache key");
        int counter = !strcmp(op, "cache:add") || !strcmp(op, "cache:counter") || !strcmp(op, "cache:reset");
        char entry[1200];
        const char *kind = slack ? "slack" : counter ? "tally" : "swr";
        snprintf(entry, sizeof entry, "vela:{%s:%s}:%s:%s", scope, queue, kind, a);
        const char *owner = (!strcmp(op, "cache:lookup") || !strcmp(op, "cache:flexible")) ? vx_ext_leaseOwner() : NULL;
        args[2] = "9";
        args[11] = entry;
        args[12] = op;
        args[13] = a;
        args[14] = owner ? owner : b;
        args[15] = c;
        args[16] = d;
        // Leave time in Slack's three-second callback window for the HTTP response.
        if (slack) return redis_call(17, args, 9, NULL, 2000);
        // A stale cache read carries a status byte and optional 32-byte lease.
        size_t framing = !strcmp(op, "cache:lookup") ? 33 : 0;
        vx_result reply = redis_call(17, args, CACHE_BYTES + framing, NULL, REDIS_TIMEOUT_MS);
        if (owner) vx_release(owner);
        return reply;
    }
    int debounce = !strcmp(op, "queue:debounce");
    args[11] = debounce ? "queue:push" : op;
    args[12] = a;
    args[13] = b;
    args[14] = c;
    args[15] = d;
    args[16] = "3";
    args[17] = "30";
    args[18] = "1";
    return VWRedisCall(debounce ? 19 : 16, args);
}

const char *vx_ext_leaseOwner(void) {
    unsigned char bytes[16];
    char owner[32];
    arc4random_buf(bytes, sizeof bytes);
    const char *hex = "0123456789abcdef";
    for (size_t i = 0; i < sizeof bytes; ++i) {
        owner[i * 2] = hex[bytes[i] >> 4];
        owner[i * 2 + 1] = hex[bytes[i] & 15];
    }
    return vx_ok(owner, sizeof owner).value;
}

// Only the current owner can renew or release a lock, even if a stale worker
// wakes up after the lease expired and another host acquired the same key.
vx_result vx_ext_redisLease(const char *op, const char *key, const char *owner, uint64_t ttl) {
    const char *scope = setting("VELA_REDIS_NAMESPACE"), *driver = setting("VELA_QUEUE_DRIVER");
    if (!driver || strcmp(driver, "redis") || !valid_scope(scope) || !*key || vx_len(key) > 512 ||
        ttl > 31536000 || !ttl) return vx_error("invalid Redis coordination settings");
    const char *script = NULL;
    int count = !strcmp(op, "increment");
    if (count) script = "local n=redis.call('INCR',KEYS[1]) "
        "if n==1 then redis.call('EXPIRE',KEYS[1],ARGV[2]) end return n";
    else if (!strcmp(op, "acquire")) script =
        "return redis.call('SET',KEYS[1],ARGV[1],'NX','EX',ARGV[2]) and 1 or 0";
    else if (!strcmp(op, "refresh")) script =
        "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('EXPIRE',KEYS[1],ARGV[2]) end return 0";
    else if (!strcmp(op, "release")) script =
        "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0";
    if (!script || (!count && vx_len(owner) != 32)) return vx_error("invalid lock command or owner");
    char name[640], seconds[24];
    snprintf(name, sizeof name, "vela:%s:%s:%s", count ? "counter" : "lock", scope, key);
    snprintf(seconds, sizeof seconds, "%llu", (unsigned long long)ttl);
    const char *args[] = {"EVAL", script, "1", name, owner, seconds};
    return VWRedisCall(6, args);
}
