#import "transport.h"
#include <arpa/inet.h>

static BOOL string(id value) { return [value isKindOfClass:NSString.class]; }
static BOOL array(id value) { return [value isKindOfClass:NSArray.class]; }
static BOOL object(id value) { return [value isKindOfClass:NSDictionary.class]; }
static BOOL boolean(id value) { return value && CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID(); }

static BOOL empty(id value) {
    if (!value || value == NSNull.null) return YES;
    if (string(value)) return ![value stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].length;
    return (object(value) || array(value)) && ![value count];
}

static id lookup(id body, NSString *path) {
    for (NSString *key in [path componentsSeparatedByString:@"."]) {
        if (object(body)) body = body[key];
        else if (array(body) && VWMatch(key, @"[0-9]{1,6}") && key.integerValue < (NSInteger)[body count])
            body = body[key.integerValue];
        else return nil;
    }
    return body;
}

static BOOL validDate(NSString *value) {
    if (!VWMatch(value, @"[0-9]{4}-[0-9]{2}-[0-9]{2}")) return NO;
    NSDateFormatter *format = [NSDateFormatter new];
    format.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    format.timeZone = [NSTimeZone timeZoneForSecondsFromGMT:0];
    format.dateFormat = @"yyyy-MM-dd";
    NSDate *date = [format dateFromString:value];
    return date && [[format stringFromDate:date] isEqual:value];
}

static BOOL passes(NSString *name, NSArray *args, id value, NSString *key, NSDictionary *body, BOOL numeric) {
    NSString *arg = args.firstObject, *text = string(value) ? value : nil;
    NSString *scalar = text ?: ([value isKindOfClass:NSNumber.class] && !boolean(value) ? [value stringValue] : nil);
    if ([name isEqual:@"string"]) return !!text;
    if ([name isEqual:@"object"]) return object(value);
    if ([name isEqual:@"array"]) return array(value);
    if ([name isEqual:@"distinct"]) return array(value) && [NSSet setWithArray:value].count == [value count];
    if ([name isEqual:@"boolean"]) return boolean(value) || [@[@"0",@"1",@"true",@"false"] containsObject:scalar];
    if ([name isEqual:@"accepted"]) return (boolean(value) && [value boolValue]) ||
        [@[@"on",@"yes",@"true",@"1"] containsObject:scalar];
    if ([name isEqual:@"integer"]) return VWMatch(scalar, @"-?(0|[1-9][0-9]*)");
    if ([name isEqual:@"numeric"]) return VWMatch(scalar, @"-?(0|[1-9][0-9]*)([.][0-9]+)?");
    if ([name isEqual:@"digits"]) return VWMatch(scalar, @"[0-9]+") && (NSInteger)scalar.length == arg.integerValue;
    if ([name isEqual:@"min"] || [name isEqual:@"max"] || [name isEqual:@"between"]) {
        if (!numeric && !text && !array(value)) return NO;
        double size = numeric ? scalar.doubleValue : text ? [text lengthOfBytesUsingEncoding:NSUTF32LittleEndianStringEncoding]/4 : [value count];
        if (!isfinite(size)) return NO;
        if ([name isEqual:@"min"]) return size >= arg.doubleValue;
        if ([name isEqual:@"max"]) return size <= arg.doubleValue;
        return size >= arg.doubleValue && size <= [args.lastObject doubleValue];
    }
    if ([name isEqual:@"max_bytes"]) {
        NSData *bytes = VWCurrent().uploads[key][@"data"];
        if (!bytes && !text) return NO;
        return (NSInteger)(bytes ? bytes.length : VWUTF8(text).length) <= arg.integerValue;
    }
    if ([name isEqual:@"file"]) return VWCurrent().uploads[key] != nil;
    if ([name isEqual:@"extensions"]) {
        NSString *label = VWCurrent().uploads[key][@"label"];
        return label && [args containsObject:label.pathExtension.lowercaseString];
    }
    if ([name isEqual:@"line"]) return text && [text rangeOfCharacterFromSet:NSCharacterSet.controlCharacterSet].location == NSNotFound;
    if ([name isEqual:@"email"]) return text.length <= 254 && VWMatch(text, @"[^@\\s]{1,64}@[^@\\s.]+(?:[.][^@\\s.]+)+");
    if ([name isEqual:@"url"]) {
        NSURLComponents *url = text ? [NSURLComponents componentsWithString:text] : nil;
        return [@[@"http",@"https"] containsObject:url.scheme.lowercaseString] && url.host.length && !url.user && !url.password;
    }
    if ([name isEqual:@"uuid"]) return text && [[NSUUID alloc] initWithUUIDString:text] != nil;
    if ([name isEqual:@"ip"]) {
        struct in6_addr address;
        return text && (inet_pton(AF_INET, text.UTF8String, &address) == 1 ||
                        inet_pton(AF_INET6, text.UTF8String, &address) == 1);
    }
    if ([name isEqual:@"json"]) return text && [NSJSONSerialization JSONObjectWithData:VWUTF8(text)
        options:NSJSONReadingFragmentsAllowed error:NULL] != nil;
    if ([name isEqual:@"alpha"]) return VWMatch(text, @"\\p{L}+");
    if ([name isEqual:@"alpha_num"]) return VWMatch(text, @"[\\p{L}\\p{N}]+");
    if ([name isEqual:@"date"]) return validDate(text);
    if ([name isEqual:@"before"] || [name isEqual:@"after"]) {
        id other = lookup(body, arg) ?: arg;
        return string(other) && validDate(text) && validDate(other) &&
            [text compare:other] == ([name isEqual:@"before"] ? NSOrderedAscending : NSOrderedDescending);
    }
    if ([name isEqual:@"starts_with"]) return [text hasPrefix:arg];
    if ([name isEqual:@"ends_with"]) return [text hasSuffix:arg];
    if ([name isEqual:@"in"]) return [args containsObject:scalar];
    if ([name isEqual:@"not_in"]) return scalar && ![args containsObject:scalar];
    if ([name isEqual:@"confirmed"]) return [value isEqual:lookup(body, [key stringByAppendingString:@"_confirmation"])];
    if ([name isEqual:@"same"]) return [value isEqual:lookup(body, arg)];
    if ([name isEqual:@"different"]) return ![value isEqual:lookup(body, arg)];
    if ([name isEqual:@"password"]) return text && VWUTF8(text).length <= 1024 &&
        [text lengthOfBytesUsingEncoding:NSUTF32LittleEndianStringEncoding] / 4 >= 15;
    return NO;
}

static NSArray *expand(NSDictionary *body, NSString *pattern) {
    NSMutableArray *paths = [NSMutableArray arrayWithObject:@""];
    for (NSString *segment in [pattern componentsSeparatedByString:@"."]) {
        NSMutableArray *next = [NSMutableArray array];
        for (NSString *path in paths) {
            NSString *prefix = path.length ? [path stringByAppendingString:@"."] : @"";
            if (![segment isEqual:@"*"]) [next addObject:[prefix stringByAppendingString:segment]];
            else {
                id rows = lookup(body, path);
                if (!array(rows)) continue;
                if ([rows count] + next.count > 512) return nil;
                for (NSUInteger i = 0; i < [rows count]; i++)
                    [next addObject:[prefix stringByAppendingString:@(i).stringValue]];
            }
        }
        paths = next;
    }
    return paths;
}

static NSArray *rules(NSString *spec) {
    static NSDictionary *arity;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSMutableDictionary *definition = [NSMutableDictionary dictionary];
        NSArray *groups = @[@"string object array distinct boolean accepted integer numeric file line email url uuid ip json alpha alpha_num date confirmed password required present prohibited missing sometimes nullable trim lower upper bail",
                            @"digits max_bytes min max before after starts_with ends_with same different required_with required_without",
                            @"between required_if required_unless prohibited_if"];
        for (NSUInteger i = 0; i < groups.count; i++)
            for (NSString *key in [groups[i] componentsSeparatedByString:@" "]) definition[key] = @(i);
        for (NSString *key in @[@"in",@"not_in",@"extensions"]) definition[key] = @(-1);
        arity = [definition copy];
    });
    NSMutableArray *out = [NSMutableArray array];
    for (NSString *item in [spec componentsSeparatedByString:@"|"]) {
        NSRange colon = [item rangeOfString:@":"];
        NSString *name = colon.location == NSNotFound ? item : [item substringToIndex:colon.location];
        NSArray *args = colon.location == NSNotFound ? @[] :
            [[item substringFromIndex:NSMaxRange(colon)] componentsSeparatedByString:@","];
        NSInteger n = [arity[name] integerValue];
        if (!arity[name] || [args containsObject:@""] || (n < 0 ? !args.count : (NSInteger)args.count != n)) return nil;
        if ([@[@"digits",@"max_bytes",@"min",@"max",@"between"] containsObject:name])
            for (NSString *arg in args) if (!VWMatch(arg, @"-?[0-9]{1,15}(?:[.][0-9]{1,10})?")) return nil;
        [out addObject:@[name, args]];
        if (out.count > 32) return nil;
    }
    return out;
}

static void validate(NSString *path, NSArray *rules, NSDictionary *body, NSMutableDictionary *errors,
                     NSMutableDictionary *values) {
    id input = lookup(body, path);
    if (!input && VWCurrent().uploads[path]) input = VWCurrent().uploads[path][@"label"];
    NSMutableSet *names = [NSMutableSet set];
    for (NSArray *pair in rules) [names addObject:pair[0]];
    if (!input && [names containsObject:@"sometimes"]) return;
    if (string(input)) {
        if ([names containsObject:@"trim"]) input = [input stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if ([names containsObject:@"upper"]) input = [input uppercaseString];
        if ([names containsObject:@"lower"]) input = [input lowercaseString];
    }
    BOOL numeric = [names containsObject:@"numeric"] || [names containsObject:@"integer"];
    NSMutableArray *problems = [NSMutableArray array];
    for (NSArray *pair in rules) {
        NSString *name = pair[0];
        NSArray *args = pair[1];
        id other = args.count ? lookup(body, args.firstObject) : nil;
        BOOL ok;
        if ([name isEqual:@"required"]) ok = !empty(input);
        else if ([name isEqual:@"present"]) ok = input != nil;
        else if ([name isEqual:@"missing"]) ok = !input;
        else if ([name isEqual:@"prohibited"]) ok = empty(input);
        else if ([name isEqual:@"prohibited_if"]) ok = ![[other description] isEqual:args[1]] || empty(input);
        else if ([name isEqual:@"required_if"]) ok = ![[other description] isEqual:args[1]] || !empty(input);
        else if ([name isEqual:@"required_unless"]) ok = [[other description] isEqual:args[1]] || !empty(input);
        else if ([name isEqual:@"required_with"]) ok = empty(other) || !empty(input);
        else if ([name isEqual:@"required_without"]) ok = !empty(other) || !empty(input);
        else if ([@[@"sometimes",@"nullable",@"trim",@"upper",@"lower",@"bail"] containsObject:name]) continue;
        else if (!input || (input == NSNull.null && [names containsObject:@"nullable"])) continue;
        else ok = passes(name, args, input, path, body, numeric);
        if (!ok) {
            [problems addObject:[NSString stringWithFormat:@"%@ failed %@", path, name]];
            if ([names containsObject:@"bail"]) break;
        }
    }
    if (problems.count) errors[path] = problems;
    // Container rules never copy unvalidated fields from a nested object.
    else if (input && !array(input) && !object(input) && !VWCurrent().uploads[path]) values[path] = input;
}

vx_result vx_ext_formCheck(const char *json, const char *schema, const char *only) {
    id body = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(json)) options:0 error:NULL];
    id definitions = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(schema)) options:0 error:NULL];
    if (!object(body) || !array(definitions) || [definitions count] > 128) return vx_error("Invalid form or schema");
    NSMutableDictionary *errors = [NSMutableDictionary dictionary], *values = [NSMutableDictionary dictionary];
    NSMutableSet *selected = [NSMutableSet set];
    if (*only) for (NSString *field in [@(only) componentsSeparatedByString:@","])
        [selected addObject:[field stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet]];
    NSUInteger total = 0;
    for (id pair in definitions) {
        if (!array(pair) || [pair count] != 2 || !string(pair[0]) || !string(pair[1]) ||
            !VWMatch(pair[0], @"[A-Za-z0-9_-]+(?:[.](?:[A-Za-z0-9_-]+|[*])){0,12}"))
            return vx_error("Invalid field definition");
        NSArray *checks = rules(pair[1]), *paths = expand(body, pair[0]);
        if (!checks || !paths) return vx_error("Invalid rule or too many array elements");
        for (NSString *field in paths) {
            if (++total > 2048) return vx_error("Too many fields");
            if (!selected.count || [selected containsObject:field] || [selected containsObject:pair[0]])
                validate(field, checks, body, errors, values);
        }
    }
    NSData *report = [NSJSONSerialization dataWithJSONObject:@{@"errors":errors,
        @"values":errors.count ? @{} : values} options:NSJSONWritingSortedKeys error:NULL];
    return report ? vx_ok(report.bytes, report.length) : vx_error("Invalid validation report");
}
