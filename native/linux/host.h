#pragma once
// Included only for Linux host adapters. libdispatch and the Objective-C
// runtime must use the same BlocksRuntime to retain captures across threads.
#import <Foundation/Foundation.h>
#include <dispatch/dispatch.h>
#include <time.h>
#include <unistd.h>
#include <string.h>

#define NSJSONReadingFragmentsAllowed NSJSONReadingAllowFragments
// GNUstep accepts top-level scalars by default.
#define NSJSONWritingFragmentsAllowed 0
#define QOS_CLASS_USER_INITIATED DISPATCH_QUEUE_PRIORITY_HIGH
#define QOS_CLASS_UTILITY DISPATCH_QUEUE_PRIORITY_LOW

static inline uint64_t clock_gettime_nsec_np(clockid_t clock) {
    struct timespec ts;
    if (clock_gettime(clock, &ts)) abort();
    return (uint64_t)ts.tv_sec * NSEC_PER_SEC + ts.tv_nsec;
}

// NSNumber's boolean singletons have their own class on GNUstep. Comparing
// integer values instead would also admit ordinary JSON numbers 0 and 1.
typedef const void *CFTypeRef;
typedef const void *CFNumberRef;
static inline Class CFGetTypeID(CFTypeRef ref) { return [(__bridge id)ref class]; }
static inline Class CFBooleanGetTypeID(void) { return [@YES class]; }
static inline BOOL CFNumberIsFloatType(CFNumberRef ref) {
    const char *type = [(__bridge NSNumber *)ref objCType];
    return !strcmp(type, @encode(float)) || !strcmp(type, @encode(double));
}

@interface VWStrictJSON : NSJSONSerialization
@end
#define NSJSONSerialization VWStrictJSON
