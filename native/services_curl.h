#pragma once
#import "services_events.h"

// Modes of the shared verified HTTPS client. Media requests reach only the
// openai profile's fixed media routes, carry up to 16 MiB of audio plus form
// fields and accept a 16 MiB reply. A binary reply body arrives as base64.
enum { VWModeStream = 1, VWModeMedia = 2, VWModeBinary = 4 };
enum { VWMediaBytes = 16 * 1024 * 1024 };

static inline NSUInteger VWBodyLimit(int mode) { return mode & VWModeMedia ? VWMediaBytes : 4 * 1024 * 1024; }
static inline const char *VWOversize(int mode) {
    return mode & VWModeMedia ? "HTTP response exceeds 16 MiB" : "HTTP response exceeds 4 MiB";
}

// Implemented in services_http.m for services_media.m. Returns the usual
// status, lowercase headers and body envelope, or a redacted error.
vx_result VWMediaHTTP(const char *path, NSString *type, NSData *body, NSString *record, int mode);

#if defined(__linux__) || defined(VW_USE_CURL)
// Receives a validated request from services_http.m. Both profiles use the
// same TLS and isolation policy. The Apple URL session remains the default
// on macOS, with VW_USE_CURL available to test this transport there.
vx_result VWSendHTTP(NSURLRequest *request, NSString *ca, uint64_t timeout, int mode);
#endif
