#pragma once
#import "transport.h"

// Where a streamed GET delivers bytes. File is the zero default.
enum { VWCloudToFile, VWCloudToStream, VWCloudToMemory };
enum { VWCloudErrorBytes = 65536, VWCloudBufferedLimit = 2 * 1024 * 1024 };

typedef struct {
    int fd;
    uint64_t limit;
    uint64_t written;
    int sink;
    BOOL ranged;          // Send Range: bytes=start-end, both inclusive.
    uint64_t start, end;
    uint8_t *output;      // Memory sink with limit bytes of capacity.
    BOOL checked;         // Status and framing accepted before the first byte.
    uint64_t discarded;   // Error document bytes read and dropped.
    void *curl, *headers; // Valid only during the transfer.
} VWCloudFile;

BOOL VWCloudKey(NSString *key);
BOOL VWCloudConfig(NSDictionary *env);
NSDictionary *VWCloudEncryption(NSDictionary *env);
NSString *VWCloudEscape(NSString *value);
long VWCloudTransfer(NSDictionary *env, NSString *method, NSString *key, NSData *body, NSMutableData *result,
                     NSString *query, NSMutableDictionary *response);
long VWCloudCopy(NSDictionary *env, NSString *from, NSString *to, NSMutableData *result);
long VWCloudDownload(NSDictionary *env, NSString *key, VWCloudFile *file);
BOOL VWCloudUploadFile(NSDictionary *env, NSString *key, int fd, uint64_t length);
BOOL VWCloudFramed(VWCloudFile *file);
size_t VWCloudWriteFile(char *bytes, size_t unit, size_t count, void *target);
NSData *VWCloudXML(NSData *data, NSUInteger limit);
NSDictionary *VWCloudFields(NSData *data, NSString *root);
