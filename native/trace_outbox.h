#pragma once
#import "transport.h"

// Absolute VELA_TRACES_OUTBOX directory, or nil when unset or invalid.
NSString *VWTraceOutbox(void);
// Persist one OTLP JSON batch. Call from a single serial queue.
void VWTraceOutboxWrite(NSString *root, NSData *batch);
