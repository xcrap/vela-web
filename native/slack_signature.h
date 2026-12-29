#pragma once
#include "auth_crypto.h"
#include <stdint.h>
#include <string.h>

// Verify the exact bytes received by the form listener. Slack signs neither
// the decoded JSON nor a re-encoding of the form's name and value.
static inline int VWSlackSigned(const char *secret, const char *timestamp, const char *signature,
                                const void *body, size_t length, int64_t now) {
    if (!secret || !timestamp || !signature || !body || !length || length > 16384 || now <= 0) return 0;
    size_t keyLength = strlen(secret), digits = strlen(timestamp);
    if (keyLength < 16 || keyLength > 256 || !digits || digits > 11 || timestamp[0] == '0' ||
        strlen(signature) != 67) return 0;
    for (size_t i = 0; i < keyLength; ++i)
        if (secret[i] < '!' || secret[i] > '~') return 0;
    int64_t seconds = 0;
    for (size_t i = 0; i < digits; ++i) {
        if (timestamp[i] < '0' || timestamp[i] > '9') return 0;
        seconds = seconds * 10 + timestamp[i] - '0';
    }
    if (now - seconds > 300 || seconds - now > 300) return 0;
    char input[4 + 11 + 16384] = "v0:";
    memcpy(input + 3, timestamp, digits);
    input[3 + digits] = ':';
    memcpy(input + 4 + digits, body, length);
    unsigned char hash[CC_SHA256_DIGEST_LENGTH];
    CCHmac(kCCHmacAlgSHA256, secret, keyLength, input, 4 + digits + length, hash);
    static const char hex[] = "0123456789abcdef";
    char expected[67] = "v0=";
    for (size_t i = 0; i < sizeof(hash); ++i) {
        expected[3 + 2 * i] = hex[hash[i] >> 4];
        expected[4 + 2 * i] = hex[hash[i] & 15];
    }
    return !timingsafe_bcmp(expected, signature, sizeof(expected));
}
