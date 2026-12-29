#pragma once
#import <Foundation/Foundation.h>
#import "vela.h"

vx_result VASlackCipher(const char *input, const char *job, BOOL decrypt);
NSData *VWSlackPost(NSString *url, NSString *ca, NSData *body, NSString *type, NSString *authorization);
