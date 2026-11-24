#include <stdint.h>
#include <stddef.h>

void pack_ycbcr_to_422(const uint8_t *src, uint8_t *dst, size_t num_pixels, int is_uyvy) {
    size_t pairs = num_pixels / 2;
    for (size_t i = 0; i < pairs; i++) {
        const uint8_t *p = src + i * 6;
        uint8_t *d = dst + i * 4;
        uint8_t cb = (uint8_t)(((uint16_t)p[1] + (uint16_t)p[4]) >> 1);
        uint8_t cr = (uint8_t)(((uint16_t)p[2] + (uint16_t)p[5]) >> 1);
        if (is_uyvy) {
            d[0] = cb;
            d[1] = p[0];
            d[2] = cr;
            d[3] = p[3];
        } else {
            d[0] = cr;
            d[1] = p[0];
            d[2] = cb;
            d[3] = p[3];
        }
    }
}
