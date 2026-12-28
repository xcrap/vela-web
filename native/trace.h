#pragma once
#import "transport.h"

void VWTraceBegin(VWRequest *request);
void VWTraceEnd(VWRequest *request, uint64_t start);
