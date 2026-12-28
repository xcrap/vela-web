#pragma once
#import "transport.h"

typedef struct {
    int fd;
    uint64_t limit;
    uint64_t written;
} VWCloudFile;

BOOL VWCloudKey(NSString *key);
BOOL VWCloudConfig(NSDictionary *env);
long VWCloudTransfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response);
long VWCloudDownload(NSDictionary *env, NSString *key, VWCloudFile *file);
size_t VWCloudWriteFile(char *bytes, size_t unit, size_t count, void *target);
