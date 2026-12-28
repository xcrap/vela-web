#pragma once
#import <Foundation/Foundation.h>
#include "vela.h"

enum { VWTargetLimit = 2048 };

// Only the active request's worker can see these values.
NSString *VWUUID(void);
NSString *VWUnescape(NSString *raw);
NSString *VWHeader(NSString *name);
void VWSetHeader(NSString *name, NSString *value);
NSString *VWDatabase(void);
BOOL VWProduction(void);
void VWDatabaseReset(void);
NSMutableDictionary *VWState(void);

static inline const char *VWText(NSString *text) {
    const char *s = (text ?: @"").UTF8String;
    return vx_ok(s, strlen(s)).value;
}
