#import "cors.h"

// The HTTP profile's request limit includes the multipart framing.
enum { attachmentLimit = 1024 * 1024 };

static BOOL matches(id value, NSString *pattern) {
    return [value isKindOfClass:NSString.class] && VWMatch(value, pattern);
}

static BOOL fieldName(id value) {
    return matches(value, @"[A-Za-z0-9_.-]{1,80}");
}

static BOOL mediaType(id value) {
    return matches(value, @"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,62}") &&
        ![[value lowercaseString] hasPrefix:@"multipart/"] && ![[value lowercaseString] hasPrefix:@"message/"];
}

static BOOL append(NSMutableData *body, NSString *boundary, NSString *field, NSString *extra, NSData *bytes) {
    NSString *head = [NSString stringWithFormat:@"--%@\r\nContent-Disposition: form-data; name=\"%@\"%@\r\n\r\n",
                      boundary, field, extra];
    NSData *header = VWUTF8(head);
    if (body.length + header.length + bytes.length + 2 > attachmentLimit ||
        [bytes rangeOfData:VWUTF8(boundary) options:0 range:NSMakeRange(0, bytes.length)].location != NSNotFound)
        return NO;
    [body appendData:header];
    [body appendData:bytes];
    [body appendBytes:"\r\n" length:2];
    return YES;
}

vx_result vx_ext_clientMultipart(const char *path, const char *owner, const char *document) {
    @autoreleasepool {
        if (!VWCurrent() || vx_len(owner) > 80 || vx_len(owner) != strlen(owner) ||
            !VWMatch(@(owner), @"[A-Za-z0-9_-]{1,80}")) return vx_error("Invalid storage owner");
        if (vx_len(document) > 82000) return vx_error("Multipart metadata exceeds limit");
        NSData *bytes = [NSData dataWithBytes:document length:vx_len(document)];
        if (!VWValidJSONObject(bytes)) return vx_error("Invalid multipart metadata");
        NSDictionary *spec = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
        NSDictionary *fields = spec[@"fields"];
        NSArray *files = spec[@"files"];
        if (spec.count != 2 || ![fields isKindOfClass:NSDictionary.class] || fields.count > 32 ||
            ![files isKindOfClass:NSArray.class] || !files.count || files.count > 8)
            return vx_error("Expected up to 32 fields and 1 to 8 attachments");

        NSString *boundary = [@"vela-" stringByAppendingString:VWUUID()];
        NSMutableData *body = [NSMutableData data];
        for (NSString *name in [fields.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
            if (!fieldName(name) || ![fields[name] isKindOfClass:NSString.class] ||
                !append(body, boundary, name, @"", VWUTF8(fields[name])))
                return vx_error("Invalid multipart field");
        }

        NSMutableArray *summary = [NSMutableArray array];
        for (NSDictionary *file in files) {
            if (![file isKindOfClass:NSDictionary.class] || file.count != 4 ||
                ![file[@"key"] isKindOfClass:NSString.class] || !fieldName(file[@"field"]) ||
                fields[file[@"field"]] || !matches(file[@"name"], @"[A-Za-z0-9][A-Za-z0-9_. -]{0,159}") ||
                !mediaType(file[@"type"])) return vx_error("Invalid attachment metadata");
            NSData *data = VWReadStoredFile(@(owner), file[@"key"], attachmentLimit - body.length);
            if (!data) return vx_error("Stored attachment unavailable or too large");
            NSString *extra = [NSString stringWithFormat:@"; filename=\"%@\"\r\nContent-Type: %@",
                               file[@"name"], file[@"type"]];
            if (!append(body, boundary, file[@"field"], extra, data))
                return vx_error("Invalid or oversized multipart body");
            [summary addObject:@{@"field":file[@"field"], @"bytes":@(data.length)}];
        }
        [body appendData:VWUTF8([NSString stringWithFormat:@"--%@--\r\n", boundary])];
        if (body.length > attachmentLimit) return vx_error("Multipart body exceeds 1 MiB");
        // Test doubles retain neither private storage identifiers nor contents.
        NSData *record = [NSJSONSerialization dataWithJSONObject:@{@"files":summary} options:0 error:NULL];
        NSString *type = [@"multipart/form-data; boundary=" stringByAppendingString:boundary];
        return VWAttachmentHTTP(path, type, body, VWDecode(record));
    }
}
