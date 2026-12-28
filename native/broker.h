#pragma once
#import "transport.h"

BOOL VWStartBroker(void);
void VWStopBroker(void);
uint64_t VWDistribute(NSString *channel, NSString *message, uint64_t deadline);
NSDictionary *VWLocalMembers(void);
void VWPresenceChanged(void);
NSArray *VWLocalSubscriptions(void);
NSArray *VWSubscriptions(void);
