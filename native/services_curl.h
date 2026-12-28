#pragma once
#import "services_events.h"

// Receives a validated request from services_http.m. Both profiles use the
// same TLS and isolation policy. The Apple URL session remains the default
// on macOS, with VW_USE_CURL available to test this transport there.
vx_result VWSendHTTP(NSURLRequest *request, NSString *ca, uint64_t timeout, BOOL stream);
