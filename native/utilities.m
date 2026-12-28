#import "web.h"
#ifdef __linux__
#include <unicode/ubrk.h>
#endif

static const uint64_t maxSecond = 253402300799ULL;  // 9999-12-31T23:59:59Z

static NSMutableDictionary *testScope(void) {
    const char *env = getenv("VELA_ENV");
    if (!env || strcmp(env, "testing")) return nil;
    return VWState() ?: NSThread.currentThread.threadDictionary;
}

vx_result vx_ext_lotterySequence(const char *sequence) {
    NSMutableDictionary *state = testScope();
    if (!state) return vx_error("Lottery overrides require VELA_ENV=testing");
    if (strcmp(sequence, "win") && strcmp(sequence, "lose") &&
        (strlen(sequence) > 256 || sequence[strspn(sequence, "01")]))
        return vx_error("Invalid lottery sequence");
    state[@"vx-lottery"] = *sequence ? @(sequence) : nil;
    state[@"vx-lottery-index"] = nil;
    return vx_ok("", 0);
}

uint64_t vx_ext_lottery(uint64_t wins, uint64_t total) {
    if (!total || total > UINT32_MAX || wins > total) return 0;
    NSMutableDictionary *state = testScope();
    NSString *sequence = state[@"vx-lottery"];
    if (!sequence) return arc4random_uniform((uint32_t)total) < wins;
    if ([sequence isEqual:@"win"]) return 1;
    if ([sequence isEqual:@"lose"]) return 0;
    NSUInteger index = [state[@"vx-lottery-index"] unsignedIntegerValue];
    if (index + 1 < sequence.length) state[@"vx-lottery-index"] = @(index + 1);
    else [state removeObjectForKey:@"vx-lottery"];
    return [sequence characterAtIndex:index] == '1';
}

uint64_t VWClockNow(void) {
    NSNumber *frozen = testScope()[@"vx-clock-ms"];
    return frozen ? frozen.unsignedLongLongValue / 1000 : (uint64_t)time(NULL);
}

static vx_result dateDecimal(uint64_t n) {
    char text[24];
    int count = snprintf(text, sizeof text, "%llu", (unsigned long long)n);
    return vx_ok(text, count);
}

uint64_t vx_ext_clockMilliseconds(void) {
    NSNumber *frozen = testScope()[@"vx-clock-ms"];
    if (frozen) return frozen.unsignedLongLongValue;
    struct timespec value;
    clock_gettime(CLOCK_REALTIME, &value);
    return (uint64_t)value.tv_sec * 1000 + value.tv_nsec / 1000000;
}

vx_result vx_ext_clockChange(const char *action, uint64_t amount) {
    NSMutableDictionary *state = testScope();
    if (!state) return vx_error("clock changes require VELA_ENV=testing");
    if (amount > maxSecond) return vx_error("clock outside supported range");
    uint64_t current = vx_ext_clockMilliseconds();
    if (!strcmp(action, "reset")) {
        [state removeObjectForKey:@"vx-clock-ms"];
        return vx_ok("", 0);
    }
    if (!strcmp(action, "freeze")) current = amount * 1000;
    else if (!strcmp(action, "advance")) current += amount * 1000;
    else if (!strcmp(action, "pause")) current += amount;
    else if (!strcmp(action, "rewind") && amount * 1000 <= current) current -= amount * 1000;
    else return vx_error("invalid clock change");
    if (current / 1000 > maxSecond) return vx_error("clock outside supported range");
    state[@"vx-clock-ms"] = @(current);
    return vx_ok("", 0);
}

vx_result vx_ext_pauseMilliseconds(uint64_t amount) {
    if (amount > 5000) return vx_error("pause limited to five seconds");
    if (testScope()) return vx_ext_clockChange("pause", amount);
    if (amount) [NSThread sleepForTimeInterval:amount / 1000.0];
    return vx_ok("", 0);
}

static int digits(const char *s, int n) {
    int value = 0;
    for (int i = 0; i < n; ++i) value = value * 10 + s[i] - '0';
    return value;
}

static vx_result timestamp(NSDate *date) {
    NSTimeInterval seconds = date.timeIntervalSince1970;
    if (!date || !(seconds >= 0 && seconds <= maxSecond)) return vx_error("date outside supported range");
    return dateDecimal((uint64_t)seconds);
}

vx_result vx_ext_dateParse(const char *input) {
    @autoreleasepool {
        if (vx_len(input) > 40) return vx_error("invalid ISO date");
        NSString *s = @(input);
        NSString *pattern = @"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                            @"(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2}))?";
        NSRange match = [s rangeOfString:pattern options:NSRegularExpressionSearch];
        if (match.location != 0 || match.length != s.length) return vx_error("expected ISO date with explicit offset");
        NSDateComponents *c = [NSDateComponents new];
        c.year = digits(input, 4);
        c.month = digits(input + 5, 2);
        c.day = digits(input + 8, 2);
        NSInteger offset = 0;
        if (s.length > 10) {
            c.hour = digits(input + 11, 2);
            c.minute = digits(input + 14, 2);
            c.second = digits(input + 17, 2);
            if (![s hasSuffix:@"Z"]) {
                const char *zone = input + s.length - 6;
                int hours = digits(zone + 1, 2), minutes = digits(zone + 4, 2);
                if (minutes > 59 || hours > 14 || (hours == 14 && minutes)) return vx_error("invalid UTC offset");
                offset = (hours * 60 + minutes) * (zone[0] == '-' ? -60 : 60);
            }
        }
        NSCalendar *calendar = [[NSCalendar alloc] initWithCalendarIdentifier:NSCalendarIdentifierGregorian];
        calendar.timeZone = [NSTimeZone timeZoneForSecondsFromGMT:offset];
        NSDate *date = [calendar dateFromComponents:c];
        NSCalendarUnit units = NSCalendarUnitYear | NSCalendarUnitMonth | NSCalendarUnitDay |
            NSCalendarUnitHour | NSCalendarUnitMinute | NSCalendarUnitSecond;
        NSDateComponents *actual = [calendar components:units fromDate:date];
        if (!date || actual.year != c.year || actual.month != c.month || actual.day != c.day ||
            (s.length > 10 && (actual.hour != c.hour || actual.minute != c.minute || actual.second != c.second)))
            return vx_error("invalid calendar date");
        return timestamp(date);
    }
}

static NSDate *dayStart(NSCalendar *calendar, NSDate *date) {
#ifdef __linux__
    return [calendar dateFromComponents:[calendar components:NSCalendarUnitYear | NSCalendarUnitMonth |
        NSCalendarUnitDay fromDate:date]];
#else
    return [calendar startOfDayForDate:date];
#endif
}

static NSDate *shift(NSCalendar *calendar, NSDate *date, NSCalendarUnit field, NSInteger change) {
    NSDateComponents *delta = [NSDateComponents new];
    if (field == NSCalendarUnitYear) delta.year = change;
    else if (field == NSCalendarUnitMonth) delta.month = change;
    else if (field == NSCalendarUnitWeekOfYear) delta.day = change * 7;
    else delta.day = change;
    return [calendar dateByAddingComponents:delta toDate:date options:0];
}

vx_result vx_ext_dateShift(uint64_t seconds, const char *zone, const char *unit, uint64_t amount, uint64_t subtract) {
    @autoreleasepool {
        if (seconds > maxSecond || amount > maxSecond || vx_len(zone) > 128 || vx_len(unit) > 12)
            return vx_error("invalid date or interval");
        NSTimeZone *tz = [NSTimeZone timeZoneWithName:@(zone)];
        if (!tz) return vx_error("unknown time zone");
        NSCalendar *calendar = [[NSCalendar alloc] initWithCalendarIdentifier:NSCalendarIdentifierGregorian];
        calendar.timeZone = tz;
        NSDate *date = [NSDate dateWithTimeIntervalSince1970:seconds];
        if (!strcmp(unit, "start")) return timestamp(dayStart(calendar, date));
        if (!strcmp(unit, "end")) {
            NSDate *next = shift(calendar, date, NSCalendarUnitDay, 1);
            return timestamp([dayStart(calendar, next) dateByAddingTimeInterval:-1]);
        }
        NSDictionary *units = @{@"year":@(NSCalendarUnitYear), @"month":@(NSCalendarUnitMonth),
            @"week":@(NSCalendarUnitWeekOfYear), @"day":@(NSCalendarUnitDay), @"hour":@(NSCalendarUnitHour),
            @"minute":@(NSCalendarUnitMinute), @"second":@(NSCalendarUnitSecond)};
        NSDictionary *limits = @{@"year":@8100, @"month":@97200, @"week":@425000, @"day":@3000000,
                                  @"hour":@72000000, @"minute":@4300000000ULL, @"second":@(maxSecond)};
        NSCalendarUnit field = [units[@(unit)] unsignedIntegerValue];
        if (!field || amount > [limits[@(unit)] unsignedLongLongValue]) return vx_error("invalid date unit or interval");
        NSInteger change = subtract ? -(NSInteger)amount : (NSInteger)amount;
        // Calendar components can be clamped to 32 bits by the platform.
        if (field == NSCalendarUnitSecond || field == NSCalendarUnitMinute || field == NSCalendarUnitHour) {
            int scale = field == NSCalendarUnitSecond ? 1 : field == NSCalendarUnitMinute ? 60 : 3600;
            return timestamp([date dateByAddingTimeInterval:change * scale]);
        }
        return timestamp(shift(calendar, date, field, change));
    }
}

// Limit expansion before allocating replacement and padding output.
static const NSUInteger inputLimit = 65536, unitLimit = 262144;

static vx_result checkedText(NSString *text) {
    if (!text || text.length > unitLimit) return vx_error("invalid or oversized string result");
    NSData *utf8 = [text dataUsingEncoding:NSUTF8StringEncoding];
    return utf8 ? vx_ok(utf8.bytes, utf8.length) : vx_error("invalid string result");
}

#ifdef __linux__
// GNUstep composed sequences can split joined emoji. ICU implements the
// extended grapheme boundaries used by the same helpers on Apple Silicon.
static NSUInteger boundaries(NSString *text, NSMutableArray *result) {
    if (!text.length || text.length > INT32_MAX) return 0;
    NSMutableData *utf16 = [NSMutableData dataWithLength:text.length * sizeof(UChar)];
    [text getCharacters:utf16.mutableBytes range:NSMakeRange(0, text.length)];
    UErrorCode status = U_ZERO_ERROR;
    UBreakIterator *it = ubrk_open(UBRK_CHARACTER, "root", utf16.bytes, (int32_t)text.length, &status);
    if (!it || U_FAILURE(status)) return 0;
    NSUInteger count = 0;
    int32_t start = ubrk_first(it), end;
    while ((end = ubrk_next(it)) != UBRK_DONE) {
        if (result) [result addObject:[text substringWithRange:NSMakeRange(start, end - start)]];
        start = end;
        ++count;
    }
    ubrk_close(it);
    return count;
}
#endif

static NSArray *characters(NSString *text) {
    NSMutableArray *result = [NSMutableArray array];
#ifdef __linux__
    boundaries(text, result);
#else
    [text enumerateSubstringsInRange:NSMakeRange(0, text.length)
                            options:NSStringEnumerationByComposedCharacterSequences
                         usingBlock:^(NSString *part, NSRange range, NSRange all, BOOL *stop) {
        (void)range; (void)all; (void)stop;
        [result addObject:part];
    }];
#endif
    return result;
}

static NSString *regexReplace(NSString *s, NSString *pattern, NSString *replacement) {
    NSRegularExpression *regex = [NSRegularExpression regularExpressionWithPattern:pattern options:0 error:NULL];
    return [regex stringByReplacingMatchesInString:s options:0 range:NSMakeRange(0, s.length)
                                      withTemplate:replacement];
}

static NSString *caseWords(NSString *input, NSString *mode) {
    NSString *s = regexReplace(input, @"([[:upper:]])([[:upper:]][[:lower:]])", @"$1 $2");
    s = regexReplace(s, @"([[:lower:][:digit:]])([[:upper:]])", @"$1 $2");
    s = regexReplace(s, @"[^[:alnum:]\\p{M}]+", @" ");
    s = [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
    NSArray *parts = [s.lowercaseString componentsSeparatedByString:@" "];
    if ([mode isEqual:@"snake"]) return [parts componentsJoinedByString:@"_"];
    if ([mode isEqual:@"kebab"]) return [parts componentsJoinedByString:@"-"];
    NSMutableString *result = [NSMutableString string];
    for (NSString *part in parts) {
        [result appendString:!result.length && [mode isEqual:@"camel"] ? part : part.capitalizedString];
    }
    return result;
}

static vx_result splitOrReplace(NSString *input, NSString *needle, NSString *replacement, BOOL split) {
    if (!needle.length) return vx_error("empty string delimiter");
    NSMutableArray *parts = [NSMutableArray array];
    NSUInteger offset = 0, units = input.length;
    while (offset < input.length) {
        NSRange next = [input rangeOfString:needle options:NSLiteralSearch
                                   range:NSMakeRange(offset, input.length - offset)];
        if (next.location == NSNotFound) break;
        if (split && parts.count == 4095) return vx_error("too many split parts");
        units = units - next.length + replacement.length;
        if (units > unitLimit) return vx_error("replacement too large");
        [parts addObject:[input substringWithRange:NSMakeRange(offset, next.location - offset)]];
        offset = NSMaxRange(next);
    }
    [parts addObject:[input substringFromIndex:offset]];
    if (!split) return checkedText([parts componentsJoinedByString:replacement]);
    NSData *json = [NSJSONSerialization dataWithJSONObject:parts options:0 error:nil];
    return json && json.length <= 1048576 ? vx_ok(json.bytes, json.length) : vx_error("invalid split result");
}

static vx_result joined(NSString *input, NSString *separator) {
    NSArray *values = [NSJSONSerialization JSONObjectWithData:[input dataUsingEncoding:NSUTF8StringEncoding]
                                                      options:0 error:nil];
    if (![values isKindOfClass:NSArray.class] || values.count > 4096) return vx_error("expected JSON string array");
    NSUInteger length = values.count ? (values.count - 1) * separator.length : 0;
    for (NSString *value in values) {
        if (![value isKindOfClass:NSString.class]) return vx_error("expected JSON string array");
        length += value.length;
        if (length > unitLimit) return vx_error("joined result too large");
    }
    return checkedText([values componentsJoinedByString:separator]);
}

static NSString *repeat(NSString *symbol, NSUInteger count) {
    return [@"" stringByPaddingToLength:symbol.length * count withString:symbol startingAtIndex:0];
}

static vx_result layout(NSString *s, NSString *mode, NSString *symbol, uint64_t start, uint64_t count) {
    NSArray *parts = characters(s);
    if ([mode isEqual:@"reverse"]) return checkedText([parts.reverseObjectEnumerator.allObjects componentsJoinedByString:@""]);
    if ([mode isEqual:@"take"]) {
        NSRange range = NSMakeRange(0, MIN(start, parts.count));
        return checkedText([[parts subarrayWithRange:range] componentsJoinedByString:@""]);
    }
    if (!symbol.length || symbol.length > 64 || characters(symbol).count != 1)
        return vx_error("expected one short fill character");
    if ([mode isEqual:@"mask"]) {
        if (start >= parts.count || count == 0) return checkedText(s);
        NSUInteger n = MIN(count, parts.count - start);
        if (s.length + symbol.length * n > unitLimit) return vx_error("mask result too large");
        NSString *left = [[parts subarrayWithRange:NSMakeRange(0, start)] componentsJoinedByString:@""];
        NSString *right = [[parts subarrayWithRange:NSMakeRange(start+n, parts.count-start-n)] componentsJoinedByString:@""];
        return checkedText([NSString stringWithFormat:@"%@%@%@", left, repeat(symbol, n), right]);
    }
    if (![@[@"left", @"right", @"both"] containsObject:mode]) return vx_error("unknown text operation");
    if (start > inputLimit) return vx_error("invalid padding width");
    NSUInteger n = start > parts.count ? start - parts.count : 0;
    if (s.length + symbol.length * n > unitLimit) return vx_error("padding result too large");
    NSUInteger left = [mode isEqual:@"left"] ? n : [mode isEqual:@"both"] ? n / 2 : 0;
    return checkedText([NSString stringWithFormat:@"%@%@%@", repeat(symbol, left), s, repeat(symbol, n-left)]);
}

vx_result vx_ext_transformText(const char *action, const char *input, const char *a, const char *b,
                               uint64_t start, uint64_t count) {
    @autoreleasepool {
        if (vx_len(input) > inputLimit || vx_len(a) > inputLimit || vx_len(b) > inputLimit || vx_len(action) > 16)
            return vx_error("string input exceeds limit");
        NSString *s = @(input), *mode = @(action);
        if ([mode isEqual:@"trim"]) return checkedText([s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]);
        if ([mode isEqual:@"squish"]) return checkedText([regexReplace(s, @"\\s+", @" ")
            stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet]);
        if ([mode isEqual:@"upper"]) return checkedText(s.uppercaseString);
        if ([mode isEqual:@"lower"]) return checkedText(s.lowercaseString);
        if ([mode isEqual:@"title"]) return checkedText(s.capitalizedString);
        if ([@[@"snake", @"kebab", @"camel", @"studly"] containsObject:mode]) return checkedText(caseWords(s, mode));
        if ([mode isEqual:@"split"]) return splitOrReplace(s, @(a), @"", YES);
        if ([mode isEqual:@"replace"]) return splitOrReplace(s, @(a), @(b), NO);
        if ([mode isEqual:@"join"]) return joined(s, @(a));
        if ([mode isEqual:@"before"] || [mode isEqual:@"after"]) {
            if (!*a) return vx_error("empty string delimiter");
            NSRange match = [s rangeOfString:@(a) options:NSLiteralSearch];
            if (match.location == NSNotFound) return checkedText(s);
            return checkedText([mode isEqual:@"before"] ? [s substringToIndex:match.location] : [s substringFromIndex:NSMaxRange(match)]);
        }
        return layout(s, mode, @(a), start, count);
    }
}

vx_result vx_ext_randomText(uint64_t length) {
    if (length > 4096) return vx_error("random text exceeds 4096 characters");
    const char *alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    char output[4096];
    for (size_t i = 0; i < length; ++i) output[i] = alphabet[arc4random_uniform(62)];
    return vx_ok(output, length);
}

NSString *VWUUID(void) {
    unsigned char bytes[16];
    arc4random_buf(bytes, sizeof bytes);
    bytes[6] = 0x40 | (bytes[6] & 0x0f);
    bytes[8] = 0x80 | (bytes[8] & 0x3f);
    return [[NSUUID alloc] initWithUUIDBytes:bytes].UUIDString.lowercaseString;
}

const char *vx_ext_randomUuid(void) {
    return VWText(VWUUID());
}

uint64_t vx_ext_validUuid(const char *input) {
    return vx_len(input) == 36 && [[NSUUID alloc] initWithUUIDString:@(input)] != nil;
}

uint64_t vx_ext_graphemes(const char *text) {
    @autoreleasepool {
        NSString *s = @(text);
#ifdef __linux__
        return boundaries(s, nil);
#else
        __block uint64_t count = 0;
        [s enumerateSubstringsInRange:NSMakeRange(0, s.length)
                                options:NSStringEnumerationByComposedCharacterSequences | NSStringEnumerationSubstringNotRequired
                             usingBlock:^(NSString *part, NSRange range, NSRange enclosing, BOOL *stop) {
            (void)part; (void)range; (void)enclosing; (void)stop;
            ++count;
        }];
        return count;
#endif
    }
}
