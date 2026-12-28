#pragma once
#import "transport.h"

BOOL VWInspect(void);
void VWRemember(VWRequest *request, uint64_t start);
NSArray *VWRecentRequests(void);
