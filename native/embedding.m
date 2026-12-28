#import "auth_store.h"
#import <math.h>

// Convert one bounded JSON vector to the language's IEEE 754 word format.
// Normalize by the largest magnitude so squaring cannot overflow.
uint64_t vx_ext_embeddingWords(const char *text, uint64_t *words, uint64_t capacity) {
    @autoreleasepool {
        if (!vx_len(text) || vx_len(text) > 131072) return 0;
        NSData *bytes = [NSData dataWithBytes:text length:vx_len(text)];
        NSArray *items = [NSJSONSerialization JSONObjectWithData:bytes options:0 error:NULL];
        if (![items isKindOfClass:NSArray.class] || items.count > capacity) return 0;
        double scale = 0;
        for (NSNumber *item in items) {
            if (![item isKindOfClass:NSNumber.class] || CFGetTypeID((__bridge CFTypeRef)item) == CFBooleanGetTypeID())
                return 0;
            double n = item.doubleValue;
            if (!isfinite(n)) return 0;
            scale = fmax(scale, fabs(n));
        }
        if (!scale) return 0;
        for (NSUInteger i = 0; i < items.count; ++i) {
            double n = [items[i] doubleValue] / scale;
            memcpy(words + i, &n, sizeof(n));
        }
        return items.count;
    }
}

const char *vx_ext_embeddingKey(const char *context) {
    return VWText([VADigest(@(context)) base64EncodedStringWithOptions:0]);
}

const char *vx_ext_embeddingScore(uint64_t bits) {
    double n;
    memcpy(&n, &bits, sizeof(n));
    return VWText(@(n).stringValue);
}
