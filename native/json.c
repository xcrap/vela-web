// Reuse the same JSON grammar and string decoder as import json. Web input
// additionally rejects duplicate names in any object, including escaped names.
#include "server.h"
#include <math.h>
#include <stdlib.h>
#include <string.h>

extern uint64_t vx_json_scan(const char *s, uint64_t start, uint64_t depth);
extern vx_result vx_unquote(const char *s);
typedef struct vx_map vx_map;
extern vx_map *vx_dict_new(void);
extern void vx_dict_free(vx_map *map);
extern uint64_t vx_dict_has(const vx_map *map, const char *key);
extern void vx_dict_set(vx_map *map, const char *key, uint64_t value);

static size_t skip(const char *s, size_t i) {
    return i + strspn(s + i, " \t\r\n");
}

static bool remember(vx_map *keys, const char *s, size_t length) {
    vx_result raw = vx_ok(s, length);
    if (vx_len(raw.error)) { vx_release(raw.error); return false; }
    vx_result key = vx_unquote(raw.value);
    vx_release(raw.value);
    if (vx_len(key.error)) { vx_release(key.error); return false; }
    bool fresh = !vx_dict_has(keys, key.value);
    if (fresh) vx_dict_set(keys, key.value, 1);
    vx_release(key.value);
    return fresh;
}

// Called only after full syntax, UTF-8, surrogate and depth validation.
static size_t unique(const char *s, size_t i) {
    bool object = s[i] == '{';
    if (!object && s[i] != '[') {
        size_t end = vx_json_scan(s, i, 0);
        if (!end) return 0;
        if ((s[i] == '-' || (s[i] >= '0' && s[i] <= '9')) &&
            strcspn(s + i, "eE.,}] \r\n\t") < end - i && !isfinite(strtod(s + i, NULL))) return 0;
        return end;
    }
    vx_map *keys = object ? vx_dict_new() : NULL;
    char close = object ? '}' : ']';
    size_t end = 0;
    i = skip(s, i + 1);
    while (s[i] != close) {
        if (object) {
            size_t stop = vx_json_scan(s, i, 0);
            if (!stop || !remember(keys, s + i, stop - i)) goto done;
            i = skip(s, skip(s, stop) + 1);
        }
        size_t stop = unique(s, i);
        if (!stop) goto done;
        i = skip(s, stop);
        if (s[i] == ',') i = skip(s, i + 1);
    }
    end = i + 1;
done:
    if (keys) vx_dict_free(keys);
    return end;
}

bool web_valid_json(const char *s, bool object) {
    size_t start = skip(s, 0);
    if (object && s[start] != '{') return false;
    size_t end = vx_json_scan(s, start, 0);
    if (!end || skip(s, end) != vx_len(s)) return false;
    return !object || unique(s, start) == end;
}
