#ifdef __linux__
extern int VWCompleteJSON(const char *bytes, size_t length, int fragments);

@implementation VWStrictJSON
+ (id)JSONObjectWithData:(NSData *)data options:(NSJSONReadingOptions)options error:(NSError **)error {
    if (!VWCompleteJSON(data.bytes, data.length, options & NSJSONReadingAllowFragments)) {
        if (error) *error = [NSError errorWithDomain:NSCocoaErrorDomain code:3840 userInfo:nil];
        return nil;
    }
    if (options & NSJSONReadingAllowFragments) {
        // GNUstep handles primitive roots inconsistently, including "1".
        NSMutableData *wrapped = [NSMutableData dataWithBytes:"[" length:1];
        [wrapped appendData:data];
        [wrapped appendBytes:"]" length:1];
        NSArray *items = [super JSONObjectWithData:wrapped options:options & ~NSJSONReadingAllowFragments error:error];
        return items.firstObject;
    }
    return [super JSONObjectWithData:data options:options error:error];
}
@end
#endif
