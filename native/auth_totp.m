#import "auth_store.h"
#import "auth_crypto.h"
#include <arpa/inet.h>
#ifdef __linux__
#include <png.h>
#include <qrencode.h>
#else
#import <CommonCrypto/CommonSymmetricKeywrap.h>
#import <CoreImage/CoreImage.h>
#endif

// RFC 3394 key wrap uses an account-specific wrapping key so copying one
// user's ciphertext over another's cannot change the authenticator binding.
static NSArray<NSData *> *wrappingKeys(NSNumber *uid) {
    return VAKeys([@"vela-web/totp/v1/" stringByAppendingString:uid.stringValue]);
}

static NSData *keyWrap(NSData *key, NSData *input, BOOL encrypt) {
    if (key.length != 32 || input.length != (encrypt ? 32 : 40)) return nil;
#ifdef __linux__
    // EVP's unpadded AES-256-WRAP uses the same RFC 3394 IV as CommonCrypto.
    EVP_CIPHER_CTX *ctx = EVP_CIPHER_CTX_new();
    if (!ctx) return nil;
    EVP_CIPHER_CTX_set_flags(ctx, EVP_CIPHER_CTX_FLAG_WRAP_ALLOW);
    unsigned char bytes[40 + 2 * EVP_MAX_BLOCK_LENGTH];
    int count = 0, tail = 0;
    BOOL ok = EVP_CipherInit_ex(ctx, EVP_aes_256_wrap(), NULL, key.bytes, NULL, encrypt) == 1 &&
              EVP_CipherUpdate(ctx, bytes, &count, input.bytes, (int)input.length) == 1 &&
              EVP_CipherFinal_ex(ctx, bytes + count, &tail) == 1 &&
              count + tail == (encrypt ? 40 : 32);
    EVP_CIPHER_CTX_free(ctx);
    NSData *result = ok ? [NSData dataWithBytes:bytes length:count + tail] : nil;
    OPENSSL_cleanse(bytes, sizeof(bytes));
    return result;
#else
    size_t size = encrypt ? 40 : 32;
    NSMutableData *output = [NSMutableData dataWithLength:size];
    int rc = encrypt
        ? CCSymmetricKeyWrap(kCCWRAPAES, CCrfc3394_iv, CCrfc3394_ivLen, key.bytes, key.length,
                             input.bytes, input.length, output.mutableBytes, &size)
        : CCSymmetricKeyUnwrap(kCCWRAPAES, CCrfc3394_iv, CCrfc3394_ivLen, key.bytes, key.length,
                               input.bytes, input.length, output.mutableBytes, &size);
    return !rc && size == output.length ? output : nil;
#endif
}

NSData *VAWrapSeed(NSNumber *uid, NSData *seed) {
    return keyWrap(wrappingKeys(uid).firstObject, seed, YES);
}

NSData *VAUnwrapSeed(NSNumber *uid, NSData *wrapped) {
    if (wrapped.length != 40) return nil;
    for (NSData *key in wrappingKeys(uid)) {
        NSData *seed = keyWrap(key, wrapped, NO);
        if (seed) return seed;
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
        uint32_t counter[] = {htonl((uint32_t)(step >> 32)), htonl((uint32_t)step)};
        uint8_t mac[20];
        CCHmac(kCCHmacAlgSHA1, seed.bytes, seed.length, counter, sizeof(counter), mac);
        uint32_t word;
        memcpy(&word, mac + (mac[19] & 15), sizeof(word));
        char expected[7];
        snprintf(expected, sizeof(expected), "%06u", (ntohl(word) & 0x7fffffff) % 1000000);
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
#ifdef __linux__
    QRcode *code = QRcode_encodeString8bit(uri.UTF8String, 0, QR_ECLEVEL_M);
    if (!code) return nil;
    const int width = code->width;
    if (width < 21 || width > 177) {
        QRcode_free(code);
        return nil;
    }
    // A four-module quiet zone surrounds the symbol on both platforms.
    enum { Scale = 6, Border = 4 };
    const int side = (width + 2 * Border) * Scale;
    NSMutableData *pixels = [NSMutableData dataWithLength:side * side];
    unsigned char *gray = pixels.mutableBytes;
    memset(gray, 255, pixels.length);
    for (int y = 0; y < width; ++y) {
        for (int x = 0; x < width; ++x) {
            if (!(code->data[y * width + x] & 1)) continue;
            int origin = ((y + Border) * side + x + Border) * Scale;
            for (int i = 0; i < Scale; ++i) memset(gray + origin + i * side, 0, Scale);
        }
    }
    QRcode_free(code);
    png_image image = {.version = PNG_IMAGE_VERSION, .width = side, .height = side, .format = PNG_FORMAT_GRAY};
    png_alloc_size_t size = 0;
    if (!png_image_write_to_memory(&image, NULL, &size, 0, gray, 0, NULL)) return nil;
    NSMutableData *png = [NSMutableData dataWithLength:size];
    if (!png_image_write_to_memory(&image, png.mutableBytes, &size, 0, gray, 0, NULL)) return nil;
    png.length = size;
#else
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
#endif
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
