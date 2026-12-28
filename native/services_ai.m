#import "web.h"
#include <math.h>

// A nil value checks the schema before paying for a request. JSON null uses NSNull.
// NSNumber treats false and zero as equal, so also check the JSON scalar type.
static BOOL isBoolean(id value) {
    return [value isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID();
}

static BOOL matches(id value, NSDictionary *schema, int depth) {
    if (depth > 32 || ![schema isKindOfClass:NSDictionary.class]) return NO;
    NSString *type = schema[@"type"];
    if (![type isKindOfClass:NSString.class]) return NO;
    BOOL object = [type isEqual:@"object"], array = [type isEqual:@"array"];
    for (NSString *key in schema) {
        if ([@[@"type", @"description", @"title", @"enum"] containsObject:key]) continue;
        if (object && [@[@"properties", @"required", @"additionalProperties"] containsObject:key]) continue;
        if (array && [key isEqual:@"items"]) continue;
        return NO;
    }
    NSArray *options = schema[@"enum"];
    if (options) {
        if (array || object || ![options isKindOfClass:NSArray.class] || !options.count) return NO;
        BOOL found = NO;
        for (id option in options) {
            if ([option isEqual:value] && isBoolean(option) == isBoolean(value)) found = YES;
        }
        if (value && !found) return NO;
    }
    if (object) {
        NSDictionary *fields = schema[@"properties"];
        NSArray *required = schema[@"required"];
        if (![fields isKindOfClass:NSDictionary.class] || ![required isKindOfClass:NSArray.class] ||
            !isBoolean(schema[@"additionalProperties"]) || [schema[@"additionalProperties"] boolValue] ||
            required.count != fields.count || fields.count > 256) return NO;
        if (value && (![value isKindOfClass:NSDictionary.class] || [value count] != fields.count)) return NO;
        for (NSString *key in fields) {
            if (![required containsObject:key] || (value && !value[key]) || !matches(value[key], fields[key], depth + 1)) return NO;
        }
        return YES;
    }
    if (array) {
        if (!value) return matches(nil, schema[@"items"], depth + 1);
        if (![value isKindOfClass:NSArray.class] || ![schema[@"items"] isKindOfClass:NSDictionary.class]) return NO;
        for (id item in value) if (!matches(item, schema[@"items"], depth + 1)) return NO;
        return YES;
    }
    if (!value) return [@[@"string", @"null", @"number", @"integer", @"boolean"] containsObject:type];
    if ([type isEqual:@"string"]) return [value isKindOfClass:NSString.class];
    if ([type isEqual:@"null"]) return value == NSNull.null;
    if (![value isKindOfClass:NSNumber.class]) return NO;
    if (isBoolean(value)) return [type isEqual:@"boolean"];
    double number = [value doubleValue];
    return isfinite(number) && ([type isEqual:@"number"] || ([type isEqual:@"integer"] && trunc(number) == number));
}

static id parse(const char *text) {
    return [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytes:text length:vx_len(text)]
                                          options:NSJSONReadingFragmentsAllowed error:nil];
}

vx_result vx_ext_aiValidate(const char *schema) {
    @autoreleasepool {
        if (vx_len(schema) > 65536 || !matches(nil, parse(schema), 0)) return vx_error("unsupported AI schema");
        return vx_ok("", 0);
    }
}

vx_result vx_ext_aiCheck(const char *schema, const char *content) {
    @autoreleasepool {
        id value = parse(content);
        if (!value || !matches(value, parse(schema), 0)) return vx_error("AI response does not match supported schema");
        return vx_ok(content, vx_len(content));
    }
}
