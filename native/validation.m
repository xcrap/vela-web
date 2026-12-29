#import "transport.h"
#include <arpa/inet.h>

static NSString *const Decimal = @"-?(0|[1-9][0-9]*)([.][0-9]+)?";

static BOOL string(id value) { return [value isKindOfClass:NSString.class]; }
static BOOL array(id value) { return [value isKindOfClass:NSArray.class]; }
static BOOL object(id value) { return [value isKindOfClass:NSDictionary.class]; }
static BOOL boolean(id value) { return value && CFGetTypeID((__bridge CFTypeRef)value) == CFBooleanGetTypeID(); }
static BOOL number(id value) { return [value isKindOfClass:NSNumber.class] && !boolean(value); }
static BOOL contains(NSString *text, NSString *pattern) {
    return text && [text rangeOfString:pattern options:NSRegularExpressionSearch].location != NSNotFound;
}
static NSUInteger scalars(NSString *text) { return [text lengthOfBytesUsingEncoding:NSUTF32LittleEndianStringEncoding] / 4; }

static BOOL empty(id value) {
    if (!value || value == NSNull.null) return YES;
    if (string(value)) return ![value stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].length;
    return (object(value) || array(value)) && ![value count];
}

// Text used to compare a field with rule arguments. Booleans match true/false and 1/0.
static NSString *scalarText(id value) {
    if (string(value)) return value;
    if (boolean(value)) return [value boolValue] ? @"true" : @"false";
    if (number(value)) return [value stringValue];
    return value == NSNull.null ? @"null" : nil;
}

static BOOL matches(id value, NSArray *options) {
    if (boolean(value) && [options containsObject:[value boolValue] ? @"1" : @"0"]) return YES;
    NSString *text = scalarText(value);
    return text && [options containsObject:text];
}

static BOOL accepted(id value) { return (boolean(value) && [value boolValue]) || matches(value, @[@"on",@"yes",@"true",@"1"]); }
static BOOL declined(id value) { return (boolean(value) && ![value boolValue]) || matches(value, @[@"off",@"no",@"false",@"0"]); }

static id lookup(id body, NSString *path) {
    for (NSString *key in [path componentsSeparatedByString:@"."]) {
        if (object(body)) body = body[key];
        else if (array(body) && VWMatch(key, @"[0-9]{1,6}") && key.integerValue < (NSInteger)[body count])
            body = body[key.integerValue];
        else return nil;
    }
    return body;
}

// Replace each * in a referenced field with the index of the field under validation.
static NSString *resolve(NSString *ref, NSArray *indices) {
    if (![ref containsString:@"*"]) return ref;
    NSMutableArray *parts = [[ref componentsSeparatedByString:@"."] mutableCopy];
    NSUInteger next = 0;
    for (NSUInteger i = 0; i < parts.count && next < indices.count; i++)
        if ([parts[i] isEqual:@"*"]) parts[i] = indices[next++];
    return [parts componentsJoinedByString:@"."];
}

static NSDateFormatter *formatter(NSString *pattern) {
    NSDateFormatter *format = [NSDateFormatter new];
    format.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    format.timeZone = [NSTimeZone timeZoneForSecondsFromGMT:0];
    format.dateFormat = pattern;
    return format;
}

static BOOL validFormat(NSString *value, NSString *pattern) {
    if (!value.length) return NO;
    NSDateFormatter *format = formatter(pattern);
    NSDate *date = [format dateFromString:value];
    return date && [[format stringFromDate:date] isEqual:value];
}

static BOOL validDate(NSString *value) {
    return VWMatch(value, @"[0-9]{4}-[0-9]{2}-[0-9]{2}") && validFormat(value, @"yyyy-MM-dd");
}

// PHP date_format tokens Y m d H i s with - / : . space and T separators.
static NSString *icuFormat(NSString *php) {
    NSDictionary *tokens = @{@"Y":@"yyyy", @"m":@"MM", @"d":@"dd", @"H":@"HH", @"i":@"mm", @"s":@"ss", @"T":@"'T'"};
    NSMutableString *out = [NSMutableString string];
    for (NSUInteger i = 0; i < php.length; i++) {
        NSString *c = [php substringWithRange:NSMakeRange(i, 1)];
        if (tokens[c]) [out appendString:tokens[c]];
        else if ([@"-/:. " containsString:c]) [out appendString:c];
        else return nil;
    }
    return out.length ? out : nil;
}

// A literal ISO date, today, tomorrow, yesterday or another field.
static NSString *dateArg(NSDictionary *body, NSString *arg, NSArray *indices) {
    if (validDate(arg)) return arg;
    NSDictionary *shift = @{@"today":@0, @"tomorrow":@1, @"yesterday":@-1};
    if (shift[arg]) return [formatter(@"yyyy-MM-dd") stringFromDate:
        [NSDate dateWithTimeIntervalSinceNow:[shift[arg] integerValue] * 86400]];
    id other = lookup(body, resolve(arg, indices));
    return string(other) ? other : nil;
}

static BOOL measure(id value, BOOL numeric, double *size) {
    NSString *scalar = string(value) ? value : number(value) ? [value stringValue] : nil;
    if (numeric && VWMatch(scalar, Decimal)) *size = scalar.doubleValue;
    else if (string(value)) *size = scalars(value);
    else if (array(value)) *size = [value count];
    else return NO;
    return isfinite(*size);
}

static int kind(id value) { return string(value) ? 1 : array(value) ? 2 : number(value) ? 3 : 0; }

static id distinctKey(id value, NSArray *args) {
    if (string(value) && [args containsObject:@"ignore_case"]) value = [value lowercaseString];
    if ([args containsObject:@"strict"]) return @[@(boolean(value) ? 4 : kind(value)), value];
    if (boolean(value)) return [value boolValue] ? @"1" : @"0";
    return string(value) || number(value) ? scalarText(value) : value;
}

static BOOL unique(NSArray *values, NSArray *args) {
    NSMutableSet *seen = [NSMutableSet set];
    for (id value in values) [seen addObject:distinctKey(value, args)];
    return seen.count == values.count;
}

static BOOL passes(NSString *name, NSArray *args, id value, NSString *key, NSDictionary *body, BOOL numeric,
                   NSArray *indices) {
    NSString *arg = args.firstObject, *text = string(value) ? value : nil;
    NSString *scalar = text ?: (number(value) ? [value stringValue] : nil);
    id other = arg ? lookup(body, resolve(arg, indices)) : nil;
    if ([name isEqual:@"string"]) return !!text;
    if ([name isEqual:@"object"]) return object(value);
    if ([name isEqual:@"array"]) return array(value);
    if ([name isEqual:@"distinct"]) return !array(value) || unique(value, args);
    if ([name isEqual:@"boolean"]) return boolean(value) || [@[@"0",@"1",@"true",@"false"] containsObject:scalar];
    if ([name isEqual:@"integer"]) return VWMatch(scalar, @"-?(0|[1-9][0-9]*)");
    if ([name isEqual:@"numeric"]) return VWMatch(scalar, Decimal);
    if ([name isEqual:@"decimal"]) {
        if (!VWMatch(scalar, @"-?[0-9]+([.][0-9]+)?")) return NO;
        NSRange dot = [scalar rangeOfString:@"."];
        NSInteger places = dot.location == NSNotFound ? 0 : (NSInteger)(scalar.length - NSMaxRange(dot));
        return places >= arg.integerValue && places <= [args.lastObject integerValue];
    }
    if ([name isEqual:@"multiple_of"]) {
        double step = arg.doubleValue, quotient = scalar.doubleValue / step;
        return VWMatch(scalar, Decimal) && step != 0 && isfinite(quotient) &&
            fabs(quotient - round(quotient)) <= 1e-9 * fmax(1, fabs(quotient));
    }
    if ([name hasSuffix:@"digits"] || [name isEqual:@"digits_between"]) {
        if (!VWMatch(scalar, @"[0-9]+")) return NO;
        NSInteger n = scalar.length;
        if ([name isEqual:@"digits"]) return n == arg.integerValue;
        if ([name isEqual:@"min_digits"]) return n >= arg.integerValue;
        if ([name isEqual:@"max_digits"]) return n <= arg.integerValue;
        return n >= arg.integerValue && n <= [args.lastObject integerValue];
    }
    if ([@[@"min",@"max",@"between",@"size"] containsObject:name]) {
        double size;
        if (!measure(value, numeric, &size)) return NO;
        if ([name isEqual:@"min"]) return size >= arg.doubleValue;
        if ([name isEqual:@"max"]) return size <= arg.doubleValue;
        if ([name isEqual:@"size"]) return size == arg.doubleValue;
        return size >= arg.doubleValue && size <= [args.lastObject doubleValue];
    }
    if ([@[@"gt",@"gte",@"lt",@"lte"] containsObject:name]) {
        double size = 0, limit = 0;
        if (other) {
            BOOL figures = numeric && measure(value, YES, &size) && measure(other, YES, &limit) &&
                VWMatch(scalarText(value), Decimal) && VWMatch(scalarText(other), Decimal);
            if (!figures && (kind(value) != kind(other) || !measure(value, numeric, &size) ||
                             !measure(other, numeric, &limit))) return NO;
        } else if (VWMatch(arg, Decimal) && measure(value, numeric, &size)) limit = arg.doubleValue;
        else return NO;
        if ([name isEqual:@"gt"]) return size > limit;
        if ([name isEqual:@"gte"]) return size >= limit;
        if ([name isEqual:@"lt"]) return size < limit;
        return size <= limit;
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
    if ([name isEqual:@"date_format"]) {
        for (NSString *format in args) if (validFormat(text, icuFormat(format))) return YES;
        return NO;
    }
    if ([@[@"before",@"after",@"before_or_equal",@"after_or_equal",@"date_equals"] containsObject:name]) {
        NSString *limit = dateArg(body, arg, indices);
        if (!validDate(text) || !validDate(limit)) return NO;
        NSComparisonResult order = [text compare:limit];
        if ([name isEqual:@"before"]) return order == NSOrderedAscending;
        if ([name isEqual:@"after"]) return order == NSOrderedDescending;
        if ([name isEqual:@"before_or_equal"]) return order != NSOrderedDescending;
        if ([name isEqual:@"after_or_equal"]) return order != NSOrderedAscending;
        return order == NSOrderedSame;
    }
    if ([name isEqual:@"starts_with"] || [name isEqual:@"ends_with"]) {
        for (NSString *edge in args)
            if ([name isEqual:@"starts_with"] ? [text hasPrefix:edge] : [text hasSuffix:edge]) return YES;
        return NO;
    }
    if ([name isEqual:@"in"]) return [args containsObject:scalar];
    if ([name isEqual:@"not_in"]) return scalar && ![args containsObject:scalar];
    if ([name isEqual:@"confirmed"]) return [value isEqual:lookup(body, [key stringByAppendingString:@"_confirmation"])];
    if ([name isEqual:@"same"]) return [value isEqual:other];
    if ([name isEqual:@"different"]) return ![value isEqual:other];
    if ([name isEqual:@"password"]) {
        NSUInteger minimum = 15;
        for (NSString *option in args) if (VWMatch(option, @"[0-9]+")) minimum = option.integerValue;
        if (!text || VWUTF8(text).length > 1024 || scalars(text) < minimum) return NO;
        if ([args containsObject:@"letters"] && !contains(text, @"\\p{L}")) return NO;
        if ([args containsObject:@"mixed"] && !(contains(text, @"\\p{Lu}") && contains(text, @"\\p{Ll}"))) return NO;
        if ([args containsObject:@"numbers"] && !contains(text, @"\\p{N}")) return NO;
        return ![args containsObject:@"symbols"] || contains(text, @"[\\p{P}\\p{S}\\p{Z}]");
    }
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
        NSDictionary *groups = @{
            @"0 0": @"string object array boolean accepted declined integer numeric file line email url uuid ip json "
                     "alpha alpha_num date confirmed required present prohibited missing filled sometimes nullable "
                     "trim lower upper bail exclude",
            @"1 1": @"digits min_digits max_digits max_bytes min max size multiple_of gt gte lt lte before after "
                     "before_or_equal after_or_equal date_equals same different required_if_accepted "
                     "required_if_declined prohibited_if_accepted exclude_with exclude_without",
            @"2 2": @"between digits_between",
            @"1 2": @"decimal",
            @"0 2": @"distinct",
            @"0 5": @"password",
            @"1 256": @"in not_in extensions date_format starts_with ends_with required_with required_with_all "
                       "required_without required_without_all prohibits",
            @"2 256": @"required_if required_unless prohibited_if prohibited_unless present_if present_unless "
                       "missing_if missing_unless accepted_if declined_if exclude_if exclude_unless"};
        for (NSString *range in groups) {
            NSArray *bounds = [range componentsSeparatedByString:@" "];
            for (NSString *key in [groups[range] componentsSeparatedByString:@" "])
                definition[key] = @[@([bounds[0] integerValue]), @([bounds[1] integerValue])];
        }
        arity = [definition copy];
    });
    NSMutableArray *out = [NSMutableArray array];
    for (NSString *item in [spec componentsSeparatedByString:@"|"]) {
        NSRange colon = [item rangeOfString:@":"];
        NSString *name = colon.location == NSNotFound ? item : [item substringToIndex:colon.location];
        NSArray *args = colon.location == NSNotFound ? @[] :
            [[item substringFromIndex:NSMaxRange(colon)] componentsSeparatedByString:@","];
        NSArray *bounds = arity[name];
        if (!bounds || [args containsObject:@""] || (NSInteger)args.count < [bounds[0] integerValue] ||
            (NSInteger)args.count > [bounds[1] integerValue]) return nil;
        if ([@[@"max_bytes",@"min",@"max",@"between",@"size",@"multiple_of"] containsObject:name])
            for (NSString *arg in args) if (!VWMatch(arg, @"-?[0-9]{1,15}(?:[.][0-9]{1,10})?")) return nil;
        if ([@[@"digits",@"min_digits",@"max_digits",@"digits_between",@"decimal"] containsObject:name])
            for (NSString *arg in args) if (!VWMatch(arg, @"[0-9]{1,4}")) return nil;
        if ([name isEqual:@"date_format"]) for (NSString *arg in args) if (!icuFormat(arg)) return nil;
        if ([name isEqual:@"distinct"])
            for (NSString *arg in args) if (![@[@"strict",@"ignore_case"] containsObject:arg]) return nil;
        if ([name isEqual:@"password"])
            for (NSString *arg in args)
                if (![@[@"letters",@"mixed",@"numbers",@"symbols"] containsObject:arg] &&
                    !(VWMatch(arg, @"[0-9]{1,4}") && arg.integerValue >= 8 && arg.integerValue <= 1024)) return nil;
        [out addObject:@[name, args]];
        if (out.count > 32) return nil;
    }
    return out;
}

// A label names the field in messages. Error keys always stay the submitted path.
static NSString *message(NSString *name, NSArray *args, NSString *pattern, NSString *path, NSDictionary *messages,
                         NSDictionary *labels) {
    NSString *attribute = labels[path] ?: labels[pattern] ?: path;
    NSString *custom = messages[[path stringByAppendingFormat:@".%@", name]] ?:
        messages[[pattern stringByAppendingFormat:@".%@", name]] ?: messages[name];
    if (!custom) return [NSString stringWithFormat:@"%@ failed %@", attribute, name];
    NSString *first = args.firstObject ?: @"", *last = args.lastObject ?: @"";
    NSArray *swaps = @[@[@":attribute", attribute], @[@":values", [args componentsJoinedByString:@", "]],
                       @[@":other", labels[first] ?: first], @[@":value", first], @[@":date", first], @[@":size", first],
                       @[@":digits", first], @[@":min", first], @[@":max", last]];
    for (NSArray *swap in swaps) custom = [custom stringByReplacingOccurrencesOfString:swap[0] withString:swap[1]];
    return custom;
}

static NSSet *implicit(void) {
    static NSSet *names;
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        names = [NSSet setWithArray:[@"required required_if required_unless required_with required_with_all "
            "required_without required_without_all required_if_accepted required_if_declined present present_if "
            "present_unless missing missing_if missing_unless prohibited prohibited_if prohibited_unless "
            "prohibited_if_accepted prohibits filled accepted accepted_if declined declined_if"
            componentsSeparatedByString:@" "]];
    });
    return names;
}

// Evaluate a rule that also applies to a missing or empty field.
static BOOL present(NSString *name, NSArray *args, id input, NSDictionary *body, NSArray *indices) {
    NSMutableArray *filled = [NSMutableArray array];
    for (NSString *arg in args) [filled addObject:@(!empty(lookup(body, resolve(arg, indices))))];
    id other = args.count ? lookup(body, resolve(args.firstObject, indices)) : nil;
    NSArray *rest = args.count > 1 ? [args subarrayWithRange:NSMakeRange(1, args.count - 1)] : @[];
    BOOL when = matches(other, rest), any = [filled containsObject:@YES], all = ![filled containsObject:@NO];
    if ([name isEqual:@"required"]) return !empty(input);
    if ([name isEqual:@"filled"]) return !input || !empty(input);
    if ([name isEqual:@"present"]) return input != nil;
    if ([name isEqual:@"missing"]) return !input;
    if ([name isEqual:@"prohibited"]) return empty(input);
    if ([name isEqual:@"accepted"]) return accepted(input);
    if ([name isEqual:@"declined"]) return declined(input);
    if ([name isEqual:@"required_if"]) return !when || !empty(input);
    if ([name isEqual:@"required_unless"]) return when || !empty(input);
    if ([name isEqual:@"required_with"]) return !any || !empty(input);
    if ([name isEqual:@"required_with_all"]) return !all || !empty(input);
    if ([name isEqual:@"required_without"]) return all || !empty(input);
    if ([name isEqual:@"required_without_all"]) return any || !empty(input);
    if ([name isEqual:@"required_if_accepted"]) return !accepted(other) || !empty(input);
    if ([name isEqual:@"required_if_declined"]) return !declined(other) || !empty(input);
    if ([name isEqual:@"present_if"]) return !when || input;
    if ([name isEqual:@"present_unless"]) return when || input;
    if ([name isEqual:@"missing_if"]) return !when || !input;
    if ([name isEqual:@"missing_unless"]) return when || !input;
    if ([name isEqual:@"prohibited_if"]) return !when || empty(input);
    if ([name isEqual:@"prohibited_unless"]) return when || empty(input);
    if ([name isEqual:@"prohibited_if_accepted"]) return !accepted(other) || empty(input);
    if ([name isEqual:@"prohibits"]) return empty(input) || !any;
    if ([name isEqual:@"accepted_if"]) return !when || accepted(input);
    return !when || declined(input);
}

static BOOL excluded(NSArray *rules, NSDictionary *body, NSArray *indices) {
    for (NSArray *pair in rules) {
        NSString *name = pair[0];
        NSArray *args = pair[1];
        if (![name hasPrefix:@"exclude"]) continue;
        if ([name isEqual:@"exclude"]) return YES;
        id other = lookup(body, resolve(args.firstObject, indices));
        NSArray *rest = [args subarrayWithRange:NSMakeRange(1, args.count - 1)];
        if ([name isEqual:@"exclude_if"] && matches(other, rest)) return YES;
        if ([name isEqual:@"exclude_unless"] && !matches(other, rest)) return YES;
        if ([name isEqual:@"exclude_with"] && !empty(other)) return YES;
        if ([name isEqual:@"exclude_without"] && empty(other)) return YES;
    }
    return NO;
}

static void validate(NSString *pattern, NSString *path, NSCountedSet *peers, NSArray *rules, NSDictionary *body,
                     NSDictionary *messages, NSDictionary *labels, NSMutableDictionary *errors,
                     NSMutableDictionary *values) {
    NSMutableArray *indices = [NSMutableArray array];
    NSArray *shape = [pattern componentsSeparatedByString:@"."], *parts = [path componentsSeparatedByString:@"."];
    for (NSUInteger i = 0; i < shape.count && i < parts.count; i++)
        if ([shape[i] isEqual:@"*"]) [indices addObject:parts[i]];
    if (excluded(rules, body, indices)) return;
    id raw = lookup(body, path), input = raw;
    if (!input && VWCurrent().uploads[path]) input = VWCurrent().uploads[path][@"label"];
    NSMutableSet *names = [NSMutableSet set];
    for (NSArray *pair in rules) [names addObject:pair[0]];
    if (!input && [names containsObject:@"sometimes"]) return;
    if (string(input)) {
        if ([names containsObject:@"trim"]) input = [input stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        if ([names containsObject:@"upper"]) input = [input uppercaseString];
        if ([names containsObject:@"lower"]) input = [input lowercaseString];
    }
    BOOL numeric = [names containsObject:@"numeric"] || [names containsObject:@"integer"] ||
        [names containsObject:@"decimal"];
    NSMutableArray *problems = [NSMutableArray array];
    for (NSArray *pair in rules) {
        NSString *name = pair[0];
        NSArray *args = pair[1];
        BOOL ok;
        if ([implicit() containsObject:name]) ok = present(name, args, input, body, indices);
        else if ([@[@"sometimes",@"nullable",@"trim",@"upper",@"lower",@"bail"] containsObject:name] ||
                 [name hasPrefix:@"exclude"]) continue;
        else if (!input || (input == NSNull.null && [names containsObject:@"nullable"])) continue;
        else ok = passes(name, args, input, path, body, numeric, indices);
        // Laravel's wildcard distinct compares a value with the same field in every sibling.
        if (ok && [name isEqual:@"distinct"] && !array(input) && raw && peers)
            ok = [peers countForObject:distinctKey(raw, args)] < 2;
        if (!ok) {
            [problems addObject:message(name, args, pattern, path, messages, labels)];
            if ([names containsObject:@"bail"]) break;
        }
    }
    if (problems.count) errors[path] = problems;
    // Container rules never copy unvalidated fields from a nested object.
    else if (input && !array(input) && !object(input) && !VWCurrent().uploads[path]) values[path] = input;
}

// A JSON object of short strings, or nil when it is malformed or too large.
static NSDictionary *textMap(const char *text, NSUInteger limit) {
    id map = *text ? [NSJSONSerialization JSONObjectWithData:VWUTF8(@(text)) options:0 error:NULL] : @{};
    if (!object(map) || [map count] > 256) return nil;
    for (id key in map)
        if (!string(key) || !string(map[key]) || [key length] > 256 || [map[key] length] > limit) return nil;
    return map;
}

vx_result vx_ext_formCheck(const char *json, const char *schema, const char *only, const char *text,
                           const char *names) {
    id body = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(json)) options:0 error:NULL];
    id definitions = [NSJSONSerialization JSONObjectWithData:VWUTF8(@(schema)) options:0 error:NULL];
    if (!object(body) || !array(definitions) || [definitions count] > 128) return vx_error("Invalid form or schema");
    NSDictionary *messages = textMap(text, 1024), *labels = textMap(names, 256);
    if (!messages) return vx_error("Invalid validation messages");
    if (!labels) return vx_error("Invalid field labels");
    if (strlen(only) > 4096) return vx_error("Invalid field selection");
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
        NSCountedSet *peers = nil;
        for (NSArray *check in checks)
            if ([check[0] isEqual:@"distinct"] && [pair[0] containsString:@"*"] && !peers) {
                peers = [NSCountedSet set];
                for (NSString *field in paths) {
                    id value = lookup(body, field);
                    if (value) [peers addObject:distinctKey(value, check[1])];
                }
            }
        for (NSString *field in paths) {
            if (++total > 2048) return vx_error("Too many fields");
            if (!selected.count || [selected containsObject:field] || [selected containsObject:pair[0]])
                validate(pair[0], field, peers, checks, body, messages, labels, errors, values);
        }
    }
    NSData *report = [NSJSONSerialization dataWithJSONObject:@{@"errors":errors,
        @"values":errors.count ? @{} : values} options:NSJSONWritingSortedKeys error:NULL];
    return report ? vx_ok(report.bytes, report.length) : vx_error("Invalid validation report");
}
