#import "auth_store.h"
#import <CommonCrypto/CommonHMAC.h>
#import <CommonCrypto/CommonSymmetricKeywrap.h>
#import <CoreImage/CoreImage.h>

// RFC 3394 key wrap uses an account-specific wrapping key so copying one
// user's ciphertext over another's cannot change the authenticator binding.
static NSArray<NSData *> *wrappingKeys(NSNumber *uid) {
    return VAKeys([@"vela-web/totp/v1/" stringByAppendingString:uid.stringValue]);
}

NSData *VAWrapSeed(NSNumber *uid, NSData *seed) {
    NSData *key = wrappingKeys(uid).firstObject;
    if (!key || seed.length != 32) return nil;
    size_t size = CCSymmetricWrappedSize(kCCWRAPAES, seed.length);
    NSMutableData *wrapped = [NSMutableData dataWithLength:size];
    int rc = CCSymmetricKeyWrap(kCCWRAPAES, CCrfc3394_iv, CCrfc3394_ivLen, key.bytes, key.length,
                                seed.bytes, seed.length, wrapped.mutableBytes, &size);
    return !rc && size == wrapped.length ? wrapped : nil;
}

NSData *VAUnwrapSeed(NSNumber *uid, NSData *wrapped) {
    if (wrapped.length != 40) return nil;
    for (NSData *key in wrappingKeys(uid)) {
        size_t size = CCSymmetricUnwrappedSize(kCCWRAPAES, wrapped.length);
        NSMutableData *seed = [NSMutableData dataWithLength:size];
        int rc = CCSymmetricKeyUnwrap(kCCWRAPAES, CCrfc3394_iv, CCrfc3394_ivLen, key.bytes, key.length,
                                      wrapped.bytes, wrapped.length, seed.mutableBytes, &size);
        if (!rc && size == 32 && size == seed.length) return seed;
    }
    return nil;
}

// RFC 6238, using the default authenticator profile. Match every step in
// the small drift window, then let the transaction persist the newest match.
NSNumber *VATimeStep(NSData *seed, const char *code, uint64_t previous) {
    if (strlen(code) != 6 || strspn(code, "0123456789") != 6) return nil;
    uint64_t now = time(NULL) / 30;
    NSNumber *accepted = nil;
    for (uint64_t step = now - 1; step <= now + 1; ++step) {
        uint64_t counter = CFSwapInt64HostToBig(step);
        uint8_t mac[20];
        CCHmac(kCCHmacAlgSHA1, seed.bytes, seed.length, &counter, sizeof(counter), mac);
        uint32_t word;
        memcpy(&word, mac + (mac[19] & 15), sizeof(word));
        char expected[7];
        snprintf(expected, sizeof(expected), "%06u", (CFSwapInt32BigToHost(word) & 0x7fffffff) % 1000000);
        if (!timingsafe_bcmp(expected, code, 6) && step > previous) accepted = @(step);
    }
    return accepted;
}

static NSString *base32(NSData *seed) {
    const char *alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
    const uint8_t *input = seed.bytes;
    NSMutableString *out = [NSMutableString string];
    unsigned buffer = 0, bits = 0;
    for (NSUInteger i = 0; i < seed.length; ++i) {
        buffer = (buffer << 8) | input[i];
        bits += 8;
        while (bits >= 5) {
            bits -= 5;
            [out appendFormat:@"%c", alphabet[(buffer >> bits) & 31]];
        }
    }
    if (bits) [out appendFormat:@"%c", alphabet[(buffer << (5 - bits)) & 31]];
    return out;
}

// Generate the QR code on this host. The enrollment secret never goes to a QR service.
static NSString *qrCode(NSString *uri) {
    CIFilter *filter = [CIFilter filterWithName:@"CIQRCodeGenerator"];
    [filter setValue:[uri dataUsingEncoding:NSUTF8StringEncoding] forKey:@"inputMessage"];
    CIImage *image = filter.outputImage;
    if (!image) return nil;
    CGRect rect = CGRectInset(image.extent, -4, -4);
    CIImage *white = [[CIImage imageWithColor:CIColor.whiteColor] imageByCroppingToRect:rect];
    CIImage *qr = [[image imageByCompositingOverImage:white] imageByApplyingTransform:CGAffineTransformMakeScale(6,6)];
    CIContext *ctx = [CIContext contextWithOptions:@{kCIContextUseSoftwareRenderer:@YES}];
    CGColorSpaceRef space = CGColorSpaceCreateDeviceRGB();
    NSData *png = [ctx PNGRepresentationOfImage:qr format:kCIFormatRGBA8 colorSpace:space options:@{}];
    CGColorSpaceRelease(space);
    return [png base64EncodedStringWithOptions:0];
}

NSString *VASetupJSON(NSData *seed, NSString *email) {
    NSString *secret = base32(seed);
    NSString *label = [email stringByAddingPercentEncodingWithAllowedCharacters:NSCharacterSet.alphanumericCharacterSet];
    NSString *uri = [NSString stringWithFormat:@"otpauth://totp/Vela:%@?secret=%@&issuer=Vela"
                                               "&algorithm=SHA1&digits=6&period=30", label, secret];
    NSString *qr = qrCode(uri);
    return qr ? VAJSON(@{@"secret":secret, @"uri":uri, @"qr_png":qr}) : nil;
}
