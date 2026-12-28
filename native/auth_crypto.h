#pragma once

// Only these one-shot digest and MAC operations are shared by authentication,
// request signing, WebSockets and object storage. Keep all key material binary.
#ifdef __linux__
#include <limits.h>
#include <stdlib.h>
#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>
#include <openssl/sha.h>

typedef size_t CC_LONG;
#define CC_SHA1_DIGEST_LENGTH SHA_DIGEST_LENGTH
#define CC_SHA256_DIGEST_LENGTH SHA256_DIGEST_LENGTH
#define kCCHmacAlgSHA1 EVP_sha1()
#define kCCHmacAlgSHA256 EVP_sha256()
#define timingsafe_bcmp CRYPTO_memcmp

// These callers use the CommonCrypto contract that always initializes the
// output. Fail closed if the provider is unavailable instead of using it.
static inline unsigned char *CC_SHA1(const void *data, size_t length, unsigned char *out) {
    if (!SHA1(data, length, out)) abort();
    return out;
}

static inline unsigned char *CC_SHA256(const void *data, size_t length, unsigned char *out) {
    if (!SHA256(data, length, out)) abort();
    return out;
}

static inline void CCHmac(const EVP_MD *digest, const void *key, size_t keyLength,
                         const void *data, size_t length, void *out) {
    if (!digest || keyLength > INT_MAX || !HMAC(digest, key, (int)keyLength, data, length, out, NULL))
        abort();
}
#else
#include <CommonCrypto/CommonDigest.h>
#include <CommonCrypto/CommonHMAC.h>
#endif
