#pragma once
#import "web.h"

BOOL VWIsFake(NSString *kind);
vx_result VWFakeHTTP(NSString *profile, NSString *method, NSString *path, NSString *body);
