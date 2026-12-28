#pragma once
#import "transport.h"

BOOL VWValidJSONObject(NSData *data);
int VWCORSCheck(VWRequest *request, NSString *origin);
void VWCORSHeaders(VWRequest *request);
