#include <stdint.h>
#include <stddef.h>

void pack_ycbcr_to_422_v2(const uint8_t *src, uint8_t *dst, size_t width, size_t height, int is_uyvy, int is_interlaced) {
    size_t half_height = height / 2;
    size_t row_stride_src = width * 3; // 3 байта на пиксель в исходном YCbCr 4:4:4
    size_t row_stride_dst = width * 2; // 2 байта на пиксель в выходном YCbCr 4:2:2

    for (size_t y = 0; y < height; y++) {
        size_t dst_y;
        
        if (is_interlaced) {
            if (y % 2 == 0) {
                // Четные строки (0, 2, 4...) идут в первую половину буфера подряд
                dst_y = y / 2;
            } else {
                // Нечетные строки (1, 3, 5...) идут во вторую половину буфера подряд
                dst_y = half_height + (y / 2);
            }
        } else {
            // Прогрессивная развертка — строки идут одна за другой
            dst_y = y;
        }

        const uint8_t *src_row = src + y * row_stride_src;
        uint8_t *dst_row = dst + dst_y * row_stride_dst;

        size_t pairs_per_row = width / 2;
        for (size_t i = 0; i < pairs_per_row; i++) {
            const uint8_t *p = src_row + i * 6;
            uint8_t *d = dst_row + i * 4;

            uint8_t cb = (uint8_t)(((uint16_t)p[1] + (uint16_t)p[4]) >> 1);
            uint8_t cr = (uint8_t)(((uint16_t)p[2] + (uint16_t)p[5]) >> 1);

            if (is_uyvy) {
                d[0] = cb;   d[1] = p[0];   d[2] = cr;   d[3] = p[3];
            } else {
                d[0] = cr;   d[1] = p[0];   d[2] = cb;   d[3] = p[3];
            }
        }
    }
}
