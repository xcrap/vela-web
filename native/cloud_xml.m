#import "cloud.h"

// S3's two success documents have a flat sequence of scalar fields. Use a
// bounded UTF-8 subset with no DTDs or entity declarations. An Error document
// is a failure even after the service has sent HTTP 200 and keepalive spaces.
@interface VWMultipartResult : NSObject <NSXMLParserDelegate>
@property(copy) NSString *root;
@property(strong) NSMutableDictionary<NSString *, NSString *> *fields;
@property(strong) NSMutableString *text;
@property NSUInteger depth;
@property BOOL failed;
@end

@implementation VWMultipartResult
- (void)parser:(NSXMLParser *)parser didStartElement:(NSString *)name
  namespaceURI:(NSString *)uri qualifiedName:(NSString *)qualifiedName attributes:(NSDictionary *)attributes {
    (void)uri; (void)qualifiedName; (void)attributes;
    self.depth++;
    if ((self.depth == 1 && ![self.root isEqual:name]) || self.depth > 2 || self.fields[name] ||
        self.fields.count >= 64) {
        self.failed = YES;
        [parser abortParsing];
    } else if (self.depth == 2) {
        self.text = [NSMutableString string];
    }
}

- (void)parser:(NSXMLParser *)parser foundCharacters:(NSString *)string {
    if (self.depth == 2) {
        [self.text appendString:string];
    } else if ([string stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].length) {
        self.failed = YES;
        [parser abortParsing];
    }
}

- (void)parser:(NSXMLParser *)parser didEndElement:(NSString *)name
  namespaceURI:(NSString *)uri qualifiedName:(NSString *)qualifiedName {
    (void)parser; (void)uri; (void)qualifiedName;
    if (self.depth == 2) self.fields[name] = self.text;
    self.depth--;
}
@end

NSData *VWCloudXML(NSData *data, NSUInteger limit) {
    if (data.length > limit) return nil;
    NSString *xml = [VWDecode(data) stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    if ([xml hasPrefix:@"\ufeff"]) xml = [xml substringFromIndex:1];
    // Parse only UTF-8 bytes. Restrict the optional declaration before
    // parsing so another encoding cannot reinterpret the rejected markup.
    if ([xml hasPrefix:@"<?xml"]) {
        NSRange end = [xml rangeOfString:@"?>"];
        if (end.location == NSNotFound || end.location > 256) return nil;
        NSString *declaration = [xml substringToIndex:NSMaxRange(end)];
        if (!VWMatch(declaration, @"<\\?xml\\s+version\\s*=\\s*(?:\"1[.]0\"|'1[.]0')"
                     "(?:\\s+encoding\\s*=\\s*(?i:\"utf-8\"|'utf-8'))?"
                     "(?:\\s+standalone\\s*=\\s*(?:\"(?:yes|no)\"|'(?:yes|no)'))?\\s*\\?>")) return nil;
        xml = [xml substringFromIndex:NSMaxRange(end)];
    }
    if (!xml.length || [xml containsString:@"<!"] || [xml containsString:@"<?"]) return nil;
    return VWUTF8(xml);
}

NSDictionary *VWCloudFields(NSData *data, NSString *root) {
    NSData *xml = VWCloudXML(data, 128 * 1024);
    if (!xml) return nil;
    NSXMLParser *parser = [[NSXMLParser alloc] initWithData:xml];
    parser.shouldResolveExternalEntities = NO;
#ifdef __APPLE__
    parser.externalEntityResolvingPolicy = NSXMLParserResolveExternalEntitiesNever;
#endif
    VWMultipartResult *result = [VWMultipartResult new];
    result.root = root;
    result.fields = [NSMutableDictionary dictionary];
    parser.delegate = result;
    if (![parser parse] || parser.parserError || result.failed || result.depth || result.fields[@"Error"]) return nil;
    return result.fields;
}

NSString *VWCloudResult(NSData *data, NSString *bucket, NSString *key, BOOL initiating) {
    NSDictionary *fields = VWCloudFields(data, initiating ? @"InitiateMultipartUploadResult"
                                                          : @"CompleteMultipartUploadResult");
    if (![fields[@"Bucket"] isEqual:bucket] || ![fields[@"Key"] isEqual:key]) return nil;
    return fields[initiating ? @"UploadId" : @"ETag"];
}
