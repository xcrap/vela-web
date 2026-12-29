#import "orm.h"

VWConnection *vwCheckout(NSString *database, VWConnection *previous, NSString **error);
void vwPark(VWConnection *session);
NSString *vwEndpoint(NSString *writer, BOOL read);
void vwResetPool(void);
