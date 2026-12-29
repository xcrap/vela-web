#pragma once
#import "orm.h"
#import "web.h"
#include <poll.h>

enum { VWDBSlots = 8, VWDBBytes = 4 * 1024 * 1024, VWDBRows = 10000 };
uint64_t VWDBNow(void);
void VWDBReset(void);
BOOL VWTransactionActive(void);
uint64_t vx_ext_dbPending(void);

// One request thread owns the descriptor and every continuation. A driver
// only advances when signalled. No connection or result crosses a request.
@interface VWDBTask : NSObject
@property uint64_t ticket, deadline, wake;
@property int fd;
@property short events;
@property BOOL read;
@property uint64_t reactor;
@property(copy) NSString *database, *sql, *error;
@property(copy) NSArray *values;
@property(strong) NSData *output;
@property(strong) NSMutableData *rows;
@property NSUInteger count;
- (void)advance:(short)events;
- (void)stop;
- (BOOL)append:(NSDictionary *)row;
- (void)finish;
- (void)changed:(uint64_t)count;
- (BOOL)done;
@end

VWDBTask *VWDBPostgres(void);
VWDBTask *VWDBMySQL(void);
VWDBTask *VWDBFile(void);
VWDBTask *VWDBStatement(NSString *database, NSString *sql, NSArray *values, BOOL read, NSString **error);
vx_result VWDBSubmit(VWDBTask *task, uint64_t ms);

// Spawn an isolated instance of this app. Private commands and results use
// a socket pair, never command-line arguments for a server DSN.
@interface VWFileTask : VWDBTask {
    pid_t pid;
    NSData *request;
    NSMutableData *reply;
    NSUInteger sent;
}
@property(strong) NSDictionary *batch;
- (void)receive:(NSDictionary *)response;
@end
int VWRunModelBatch(void);
vx_result VWSubmitModelBatch(VWConnection *owner, NSArray *steps, BOOL single, uint64_t ms);
