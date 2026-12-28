#pragma once
#include <unicode/utrans.h>

// Match Foundation's Latin transliteration and combining mark removal.
static BOOL VWTransliterate(NSMutableString *input) {
    if (input.length > INT32_MAX / 2) return NO;
    UErrorCode status = U_ZERO_ERROR;
    const UChar id[] = u"Any-Latin; NFD; [:Nonspacing Mark:] Remove; NFC";
    UTransliterator *tr = utrans_openU(id, -1, UTRANS_FORWARD, NULL, 0, NULL, &status);
    if (!tr || U_FAILURE(status)) return NO;
    int32_t capacity = (int32_t)input.length + 32;
    for (;;) {
        int32_t length = (int32_t)input.length, end = length;
        NSMutableData *data = [NSMutableData dataWithLength:(NSUInteger)capacity * sizeof(UChar)];
        [input getCharacters:data.mutableBytes range:NSMakeRange(0, length)];
        utrans_transUChars(tr, data.mutableBytes, &length, capacity, 0, &end, &status);
        if (status == U_BUFFER_OVERFLOW_ERROR && length > capacity && length < INT32_MAX) {
            capacity = length + 1;
            status = U_ZERO_ERROR;
            continue;
        }
        if (U_SUCCESS(status)) [input setString:[NSString stringWithCharacters:data.bytes length:length]];
        break;
    }
    utrans_close(tr);
    return U_SUCCESS(status);
}
