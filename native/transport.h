#pragma once
#import "web.h"

@interface VWRequest : NSObject
@property int fd;
@property BOOL head;
@property(copy) NSString *method, *target, *path, *body, *database;
@property(copy) NSDictionary<NSString *, NSString *> *headers, *query;
@property(strong) NSMutableDictionary *state, *uploads, *outgoing;
@property NSInteger status;
@property(copy) NSString *format, *payload;
@property(strong) NSData *binary;
@end

VWRequest *VWCurrent(void);
BOOL VWMatch(NSString *text, NSString *pattern);
NSString *VWDecode(NSData *data);
NSData *VWUTF8(NSString *text);
BOOL VWWrite(int fd, NSData *data);
BOOL VWLocalLocation(NSString *path);
NSString *VWFieldName(NSString *name, NSMutableDictionary *seen, BOOL file);
int VWReadRequest(VWRequest *request, int port);
BOOL VWMultipart(VWRequest *request, NSData *data, NSString *contentType);
NSData *VWReadStoredFile(NSString *owner, NSString *key, NSUInteger limit);
vx_result VWAttachmentHTTP(const char *path, NSString *type, NSData *body, NSString *record);
BOOL VWUpgrade(VWRequest *request);

// The listener owns client sockets. A worker runs one Vela request at a time.
BOOL VWStartPool(void);
void VWStopPool(void);
int VWWorkerMain(void);
int VWDispatch(VWRequest *request);
int VWDeferred(VWRequest *request, uint64_t deadline);
void VWDrainDeferred(void);
NSDictionary *VWResponseTicket(NSDictionary *message);
void VWEnterResponseHandler(unsigned int seconds);
void VWEnableAwait(unsigned int seconds);
NSDictionary *VWRunDeferredTask(NSDictionary *task, NSString *database, uint64_t deadline,
                                BOOL (^cancelled)(void));
int VWCallHandler(VWRequest *request);
uint64_t VWPublish(NSString *channel, NSString *message);
uint64_t VWBroadcast(NSString *channel, NSString *message);
void VWCloseSockets(void);
NSString *VWOrigin(void);
void VWClient(int fd, int port, NSString *database);
NSDictionary *VWRunBatch(NSArray *items, NSString *database, uint64_t deadline);

// Synchronous worker-to-supervisor messages share the handler deadline.
NSDictionary *VWControlCall(NSDictionary *message);
BOOL VWWriteUntil(int fd, NSData *bytes, uint64_t deadline);
NSData *VWResponseHead(VWRequest *request, NSString *mime, NSInteger length);
BOOL VWStreamFrame(VWRequest *request, NSDictionary *frame, uint64_t deadline);
BOOL VWStreamFinish(VWRequest *request, uint64_t deadline);
