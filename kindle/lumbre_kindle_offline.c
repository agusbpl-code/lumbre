/*
 * lumbre_kindle_offline.c — Zero-dependency C99 100% offline reader prototype
 * for Kindle 4 (Freescale i.MX508 armv7l, Linux 2.6.31, 256 MB RAM, 600x800 E-Ink Pearl).
 *
 * Features:
 *   - Local /dev/fb0 8-bit grayscale framebuffer helper with mxcfb_update_data ioctl
 *     (guarded cleanly by #ifdef __linux__) plus software buffer mode for x86_64 testing.
 *   - PGM (P5) / raw grayscale page loader & aspect-preserving centered fit blit.
 *   - 16-level (4-bit) E-Ink Pearl quantization matching Lumbre's eink4 format.
 *   - Partial (GC16 / DU) and periodic full-refresh (GC16) ghosting mitigation.
 *   - Atomic local reading progress persistence (~/.lumbre_kindle_state via .tmp + rename).
 *   - Built-in --selftest verifying blit, 4-bit quantization, refresh modes, and state I/O.
 *
 * Build (host):
 *   gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle_offline.c -o lumbre_kindle_offline
 * Cross-compile (Kindle 4, armv7l Linux 2.6.31):
 *   arm-linux-gnueabi-gcc -std=c99 -Os -Wall -Wextra -Werror -static \
 *     kindle/lumbre_kindle_offline.c -o lumbre_kindle_offline
 */

#define _XOPEN_SOURCE 600

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#ifdef __linux__
#include <linux/fb.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#endif

#define KINDLE4_WIDTH  600
#define KINDLE4_HEIGHT 800
#define FULL_REFRESH_INTERVAL 10
#define MAX_IMAGE_DIM 8192
#define MAX_IMAGE_BYTES (32u * 1024u * 1024u)

/* Freescale i.MX508 EPDC constants (Kindle 4, Linux 2.6.31 mxcfb ABI). */
#define LUMBRE_WAVEFORM_MODE_DU   1u
#define LUMBRE_WAVEFORM_MODE_GC16 2u
#define LUMBRE_UPDATE_MODE_PARTIAL 0u
#define LUMBRE_UPDATE_MODE_FULL    1u
#define LUMBRE_TEMP_USE_AMBIENT    0x1000

#ifdef __linux__
struct lumbre_mxcfb_rect {
    uint32_t top;
    uint32_t left;
    uint32_t width;
    uint32_t height;
};

struct lumbre_mxcfb_alt_buffer_data {
    uint32_t phys_addr;
    uint32_t width;
    uint32_t height;
    struct lumbre_mxcfb_rect alt_update_region;
};

struct lumbre_mxcfb_update_data {
    struct lumbre_mxcfb_rect update_region;
    uint32_t waveform_mode;
    uint32_t update_mode;
    uint32_t update_marker;
    int temp;
    unsigned int flags;
    struct lumbre_mxcfb_alt_buffer_data alt_buffer_data;
};

#ifndef MXCFB_SEND_UPDATE
#define MXCFB_SEND_UPDATE _IOW('F', 0x2E, struct lumbre_mxcfb_update_data)
#endif
#endif /* __linux__ */

typedef struct {
    int width;
    int height;
    int stride;
    int bpp;
    uint8_t *pixels;
    size_t map_len;
    int fd;
    int is_hardware;
    uint32_t marker;
    uint32_t last_waveform;
    uint32_t last_update_mode;
    int last_x;
    int last_y;
    int last_w;
    int last_h;
} FbSurface;

typedef struct {
    int width;
    int height;
    uint8_t *pixels;
} GrayImage;

typedef struct {
    char book_id[128];
    int page;
    int total_pages;
    int turns_since_full;
} ReadingState;

/* Quantize 8-bit grayscale [0..255] to 16 evenly spaced E-Ink Pearl levels (0, 17, ..., 255). */
static uint8_t eink_quantize_4bit(uint8_t px) {
    unsigned int level = ((unsigned int)px + 8u) / 17u;
    if (level > 15u) level = 15u;
    return (uint8_t)(level * 17u);
}

static int is_valid_book_id(const char *book_id) {
    if (!book_id || book_id[0] == '\0') return 0;
    if (strlen(book_id) >= 128) return 0;
    if (strstr(book_id, "..") != NULL) return 0;
    for (const char *p = book_id; *p != '\0'; p++) {
        unsigned char c = (unsigned char)*p;
        if (!(isalnum(c) || c == '-' || c == '_' || c == '.')) {
            return 0;
        }
    }
    return 1;
}

static int parse_strict_int(const char *s, int min_val, int max_val, int *out) {
    if (!s || !out || s[0] == '\0') return -1;
    if (!isdigit((unsigned char)s[0])) return -1;
    errno = 0;
    char *end = NULL;
    long val = strtol(s, &end, 10);
    if (errno == ERANGE || end == s || *end != '\0') return -1;
    if (val < (long)min_val || val > (long)max_val) return -1;
    *out = (int)val;
    return 0;
}

/* ---------- Framebuffer helpers ---------- */

static int fb_init_software(FbSurface *fb, int width, int height) {
    if (!fb || width <= 0 || height <= 0 || width > MAX_IMAGE_DIM || height > MAX_IMAGE_DIM) {
        return -1;
    }
    memset(fb, 0, sizeof(*fb));
    size_t sz = (size_t)width * (size_t)height;
    fb->pixels = (uint8_t *)malloc(sz);
    if (!fb->pixels) return -1;
    memset(fb->pixels, 255, sz);
    fb->width = width;
    fb->height = height;
    fb->stride = width;
    fb->bpp = 8;
    fb->map_len = sz;
    fb->fd = -1;
    fb->is_hardware = 0;
    fb->marker = 1;
    return 0;
}

#ifdef __linux__
static int fb_open_hardware(FbSurface *fb, const char *dev_path) {
    if (!fb || !dev_path) return -1;
    memset(fb, 0, sizeof(*fb));
    fb->fd = open(dev_path, O_RDWR);
    if (fb->fd < 0) return -1;

    struct fb_var_screeninfo vinfo;
    struct fb_fix_screeninfo finfo;
    if (ioctl(fb->fd, FBIOGET_VSCREENINFO, &vinfo) != 0 ||
        ioctl(fb->fd, FBIOGET_FSCREENINFO, &finfo) != 0) {
        close(fb->fd);
        fb->fd = -1;
        return -1;
    }
    if (vinfo.bits_per_pixel != 8 || vinfo.xres == 0 || vinfo.yres == 0 || finfo.smem_len == 0) {
        close(fb->fd);
        fb->fd = -1;
        return -1;
    }

    void *mapped = mmap(NULL, finfo.smem_len, PROT_READ | PROT_WRITE, MAP_SHARED, fb->fd, 0);
    if (mapped == MAP_FAILED) {
        close(fb->fd);
        fb->fd = -1;
        return -1;
    }

    fb->width = (int)vinfo.xres;
    fb->height = (int)vinfo.yres;
    fb->stride = (int)finfo.line_length;
    fb->bpp = (int)vinfo.bits_per_pixel;
    fb->pixels = (uint8_t *)mapped;
    fb->map_len = (size_t)finfo.smem_len;
    fb->is_hardware = 1;
    fb->marker = 1;
    return 0;
}
#else
static int fb_open_hardware(FbSurface *fb, const char *dev_path) {
    (void)fb;
    (void)dev_path;
    return -1;
}
#endif

static void fb_close(FbSurface *fb) {
    if (!fb) return;
    if (fb->is_hardware) {
#ifdef __linux__
        if (fb->pixels && fb->map_len > 0) {
            (void)munmap(fb->pixels, fb->map_len);
        }
        if (fb->fd >= 0) {
            (void)close(fb->fd);
        }
#endif
    } else {
        free(fb->pixels);
    }
    memset(fb, 0, sizeof(*fb));
    fb->fd = -1;
}

static void select_eink_mode(
    int turns_since_full,
    int force_full,
    int fast_du,
    uint32_t *out_waveform,
    uint32_t *out_update_mode
) {
    if (force_full || turns_since_full >= FULL_REFRESH_INTERVAL) {
        *out_waveform = LUMBRE_WAVEFORM_MODE_GC16;
        *out_update_mode = LUMBRE_UPDATE_MODE_FULL;
    } else if (fast_du) {
        *out_waveform = LUMBRE_WAVEFORM_MODE_DU;
        *out_update_mode = LUMBRE_UPDATE_MODE_PARTIAL;
    } else {
        *out_waveform = LUMBRE_WAVEFORM_MODE_GC16;
        *out_update_mode = LUMBRE_UPDATE_MODE_PARTIAL;
    }
}

static int fb_trigger_update(
    FbSurface *fb,
    int x,
    int y,
    int w,
    int h,
    int turns_since_full,
    int force_full,
    int fast_du
) {
    if (!fb || !fb->pixels) return -1;
    if (x < 0) x = 0;
    if (y < 0) y = 0;
    if (x >= fb->width || y >= fb->height) return -1;
    if (w <= 0 || x + w > fb->width) w = fb->width - x;
    if (h <= 0 || y + h > fb->height) h = fb->height - y;

    uint32_t waveform = LUMBRE_WAVEFORM_MODE_GC16;
    uint32_t mode = LUMBRE_UPDATE_MODE_PARTIAL;
    select_eink_mode(turns_since_full, force_full, fast_du, &waveform, &mode);

    fb->last_waveform = waveform;
    fb->last_update_mode = mode;
    fb->last_x = x;
    fb->last_y = y;
    fb->last_w = w;
    fb->last_h = h;
    fb->marker++;

#ifdef __linux__
    if (fb->is_hardware && fb->fd >= 0) {
        struct lumbre_mxcfb_update_data upd;
        memset(&upd, 0, sizeof(upd));
        upd.update_region.top = (uint32_t)y;
        upd.update_region.left = (uint32_t)x;
        upd.update_region.width = (uint32_t)w;
        upd.update_region.height = (uint32_t)h;
        upd.waveform_mode = waveform;
        upd.update_mode = mode;
        upd.update_marker = fb->marker;
        upd.temp = LUMBRE_TEMP_USE_AMBIENT;
        upd.flags = 0;
        if (ioctl(fb->fd, MXCFB_SEND_UPDATE, &upd) != 0) {
            return -1;
        }
    }
#endif
    return 0;
}

/* ---------- PGM (P5) & Raw Grayscale loader ---------- */

static void gray_image_free(GrayImage *img) {
    if (!img) return;
    free(img->pixels);
    img->pixels = NULL;
    img->width = 0;
    img->height = 0;
}

static int pgm_skip_ws_and_comments(const uint8_t *data, size_t len, size_t *pos) {
    while (*pos < len) {
        uint8_t c = data[*pos];
        if (isspace(c)) {
            (*pos)++;
        } else if (c == '#') {
            while (*pos < len && data[*pos] != '\n') (*pos)++;
        } else {
            break;
        }
    }
    return *pos < len ? 0 : -1;
}

static int pgm_read_uint(const uint8_t *data, size_t len, size_t *pos, int *out) {
    if (pgm_skip_ws_and_comments(data, len, pos) != 0) return -1;
    if (!isdigit(data[*pos])) return -1;
    unsigned long val = 0;
    while (*pos < len && isdigit(data[*pos])) {
        val = val * 10ul + (unsigned long)(data[*pos] - '0');
        if (val > 65535ul) return -1;
        (*pos)++;
    }
    *out = (int)val;
    return 0;
}

static int gray_image_load_pgm_buf(const uint8_t *data, size_t len, GrayImage *out) {
    if (!data || !out || len < 7) return -1;
    memset(out, 0, sizeof(*out));
    if (data[0] != 'P' || data[1] != '5' || !isspace(data[2])) return -1;

    size_t pos = 2;
    int width = 0, height = 0, maxval = 0;
    if (pgm_read_uint(data, len, &pos, &width) != 0 ||
        pgm_read_uint(data, len, &pos, &height) != 0 ||
        pgm_read_uint(data, len, &pos, &maxval) != 0) {
        return -1;
    }
    if (width <= 0 || height <= 0 || width > MAX_IMAGE_DIM || height > MAX_IMAGE_DIM) {
        return -1;
    }
    if (maxval <= 0 || maxval > 255) return -1;
    if (pos >= len || !isspace(data[pos])) return -1;
    pos++; /* exactly one whitespace byte separates header from binary raster */

    size_t npix = (size_t)width * (size_t)height;
    if (npix > MAX_IMAGE_BYTES || len - pos < npix) return -1;

    uint8_t *buf = (uint8_t *)malloc(npix);
    if (!buf) return -1;
    if (maxval == 255) {
        memcpy(buf, data + pos, npix);
    } else {
        for (size_t i = 0; i < npix; i++) {
            unsigned int v = (unsigned int)data[pos + i];
            if (v > (unsigned int)maxval) v = (unsigned int)maxval;
            buf[i] = (uint8_t)((v * 255u + (unsigned int)(maxval / 2)) / (unsigned int)maxval);
        }
    }
    out->width = width;
    out->height = height;
    out->pixels = buf;
    return 0;
}

static int gray_image_load_pgm_file(const char *path, GrayImage *out) {
    if (!path || !out) return -1;
    FILE *fp = fopen(path, "rb");
    if (!fp) return -1;
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        return -1;
    }
    long fsz = ftell(fp);
    if (fsz <= 0 || (unsigned long)fsz > MAX_IMAGE_BYTES + 4096ul) {
        fclose(fp);
        return -1;
    }
    if (fseek(fp, 0, SEEK_SET) != 0) {
        fclose(fp);
        return -1;
    }
    size_t sz = (size_t)fsz;
    uint8_t *raw = (uint8_t *)malloc(sz);
    if (!raw) {
        fclose(fp);
        return -1;
    }
    size_t nread = fread(raw, 1, sz, fp);
    fclose(fp);
    if (nread != sz) {
        free(raw);
        return -1;
    }
    int rc = gray_image_load_pgm_buf(raw, sz, out);
    free(raw);
    return rc;
}

static int gray_image_load_raw_file(const char *path, int width, int height, GrayImage *out) {
    if (!path || !out || width <= 0 || height <= 0 || width > MAX_IMAGE_DIM || height > MAX_IMAGE_DIM) {
        return -1;
    }
    memset(out, 0, sizeof(*out));
    size_t npix = (size_t)width * (size_t)height;
    if (npix > MAX_IMAGE_BYTES) return -1;

    FILE *fp = fopen(path, "rb");
    if (!fp) return -1;
    uint8_t *buf = (uint8_t *)malloc(npix);
    if (!buf) {
        fclose(fp);
        return -1;
    }
    size_t nread = fread(buf, 1, npix, fp);
    fclose(fp);
    if (nread != npix) {
        free(buf);
        return -1;
    }
    out->width = width;
    out->height = height;
    out->pixels = buf;
    return 0;
}

/* Aspect-preserving fit blit, centered on framebuffer with optional 4-bit E-Ink quantization. */
static int fb_blit_gray_fit(FbSurface *fb, const GrayImage *img, int quantize4, uint8_t bg_gray) {
    if (!fb || !fb->pixels || !img || !img->pixels || img->width <= 0 || img->height <= 0) {
        return -1;
    }

    uint8_t bg = quantize4 ? eink_quantize_4bit(bg_gray) : bg_gray;
    for (int y = 0; y < fb->height; y++) {
        memset(fb->pixels + (size_t)y * (size_t)fb->stride, bg, (size_t)fb->width);
    }

    /* Integer aspect-preserving target dimensions (never exceeds fb bounds). */
    long long lhs = (long long)img->width * (long long)fb->height;
    long long rhs = (long long)img->height * (long long)fb->width;
    int dst_w = fb->width;
    int dst_h = fb->height;
    if (lhs >= rhs) {
        dst_w = fb->width;
        dst_h = (int)(((long long)img->height * (long long)fb->width) / (long long)img->width);
    } else {
        dst_h = fb->height;
        dst_w = (int)(((long long)img->width * (long long)fb->height) / (long long)img->height);
    }
    if (dst_w < 1) dst_w = 1;
    if (dst_h < 1) dst_h = 1;
    if (dst_w > fb->width) dst_w = fb->width;
    if (dst_h > fb->height) dst_h = fb->height;

    int off_x = (fb->width - dst_w) / 2;
    int off_y = (fb->height - dst_h) / 2;

    for (int dy = 0; dy < dst_h; dy++) {
        int sy = (int)(((long long)dy * (long long)img->height) / (long long)dst_h);
        if (sy >= img->height) sy = img->height - 1;
        const uint8_t *src_row = img->pixels + (size_t)sy * (size_t)img->width;
        uint8_t *dst_row = fb->pixels + (size_t)(off_y + dy) * (size_t)fb->stride + (size_t)off_x;
        for (int dx = 0; dx < dst_w; dx++) {
            int sx = (int)(((long long)dx * (long long)img->width) / (long long)dst_w);
            if (sx >= img->width) sx = img->width - 1;
            uint8_t v = src_row[sx];
            dst_row[dx] = quantize4 ? eink_quantize_4bit(v) : v;
        }
    }
    return 0;
}

/* ---------- Atomic state persistence ---------- */

static int resolve_default_state_path(char *buf, size_t cap) {
    if (!buf || cap < 32) return -1;
    const char *env_path = getenv("LUMBRE_KINDLE_STATE");
    if (env_path && env_path[0] != '\0') {
        int n = snprintf(buf, cap, "%s", env_path);
        return (n > 0 && (size_t)n < cap) ? 0 : -1;
    }
    const char *home = getenv("HOME");
    if (home && home[0] != '\0') {
        int n = snprintf(buf, cap, "%s/.lumbre_kindle_state", home);
        return (n > 0 && (size_t)n < cap) ? 0 : -1;
    }
    int n = snprintf(buf, cap, ".lumbre_kindle_state");
    return (n > 0 && (size_t)n < cap) ? 0 : -1;
}

static int state_save_atomic(const char *path, const ReadingState *st) {
    if (!path || !st || !is_valid_book_id(st->book_id)) return -1;
    if (st->page < 0 || st->total_pages < 0 || st->turns_since_full < 0) return -1;

    size_t plen = strlen(path);
    if (plen == 0 || plen > 1000) return -1;
    char tmp_path[1024];
    int n = snprintf(tmp_path, sizeof(tmp_path), "%s.tmp", path);
    if (n < 0 || (size_t)n >= sizeof(tmp_path)) return -1;

    FILE *fp = fopen(tmp_path, "wb");
    if (!fp) return -1;

    int wrote = fprintf(
        fp,
        "book_id=%s\npage=%d\ntotal_pages=%d\nturns=%d\n",
        st->book_id,
        st->page,
        st->total_pages,
        st->turns_since_full
    );
    if (wrote < 0 || fflush(fp) != 0 || fsync(fileno(fp)) != 0) {
        fclose(fp);
        (void)unlink(tmp_path);
        return -1;
    }
    if (fclose(fp) != 0) {
        (void)unlink(tmp_path);
        return -1;
    }
    if (rename(tmp_path, path) != 0) {
        (void)unlink(tmp_path);
        return -1;
    }
    return 0;
}

static int state_load(const char *path, ReadingState *out) {
    if (!path || !out) return -1;
    memset(out, 0, sizeof(*out));
    FILE *fp = fopen(path, "rb");
    if (!fp) return -1;

    char line[256];
    int saw_book = 0;
    while (fgets(line, sizeof(line), fp) != NULL) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        if (strncmp(line, "book_id=", 8) == 0) {
            const char *val = line + 8;
            if (!is_valid_book_id(val)) {
                fclose(fp);
                return -1;
            }
            strncpy(out->book_id, val, sizeof(out->book_id) - 1);
            out->book_id[sizeof(out->book_id) - 1] = '\0';
            saw_book = 1;
        } else if (strncmp(line, "page=", 5) == 0) {
            if (parse_strict_int(line + 5, 0, INT_MAX, &out->page) != 0) {
                fclose(fp);
                return -1;
            }
        } else if (strncmp(line, "total_pages=", 12) == 0) {
            if (parse_strict_int(line + 12, 0, INT_MAX, &out->total_pages) != 0) {
                fclose(fp);
                return -1;
            }
        } else if (strncmp(line, "turns=", 6) == 0) {
            if (parse_strict_int(line + 6, 0, INT_MAX, &out->turns_since_full) != 0) {
                fclose(fp);
                return -1;
            }
        }
    }
    fclose(fp);
    return saw_book ? 0 : -1;
}

/* ---------- Self-test ---------- */

static int run_selftest(void) {
    /* 1. Verify 4-bit E-Ink Pearl quantization produces exactly 16 monotonic levels. */
    uint8_t seen[256];
    memset(seen, 0, sizeof(seen));
    uint8_t prev = 0;
    int distinct = 0;
    for (int v = 0; v < 256; v++) {
        uint8_t q = eink_quantize_4bit((uint8_t)v);
        uint8_t expected = (uint8_t)((((unsigned int)v + 8u) / 17u) * 17u);
        if (q != expected) return 10;
        if (v > 0 && q < prev) return 11;
        if (q % 17u != 0u) return 12;
        if (!seen[q]) {
            seen[q] = 1;
            distinct++;
        }
        prev = q;
    }
    if (distinct != 16 || eink_quantize_4bit(0) != 0 || eink_quantize_4bit(255) != 255) {
        return 13;
    }

    /* 2. Verify PGM P5 parsing (with comment + 200x100 wide image -> letterboxed inside 600x800). */
    const int iw = 200;
    const int ih = 100;
    const char hdr[] = "P5\n# Lumbre offline selftest\n200 100\n255\n";
    size_t hdr_len = sizeof(hdr) - 1;
    size_t total_len = hdr_len + (size_t)iw * (size_t)ih;
    uint8_t *pgm = (uint8_t *)malloc(total_len);
    if (!pgm) return 20;
    memcpy(pgm, hdr, hdr_len);
    for (int y = 0; y < ih; y++) {
        for (int x = 0; x < iw; x++) {
            /* Horizontal gradient 0..255 with dark border */
            pgm[hdr_len + (size_t)y * (size_t)iw + (size_t)x] = (uint8_t)((x * 255) / (iw - 1));
        }
    }

    GrayImage img;
    if (gray_image_load_pgm_buf(pgm, total_len, &img) != 0) {
        free(pgm);
        return 21;
    }
    free(pgm);
    if (img.width != iw || img.height != ih) {
        gray_image_free(&img);
        return 22;
    }

    FbSurface fb;
    if (fb_init_software(&fb, KINDLE4_WIDTH, KINDLE4_HEIGHT) != 0) {
        gray_image_free(&img);
        return 23;
    }
    if (fb_blit_gray_fit(&fb, &img, 1, 255) != 0) {
        fb_close(&fb);
        gray_image_free(&img);
        return 24;
    }
    gray_image_free(&img);

    /* Scaled 200x100 into 600x800 => 600x300 centered at y=[250..549]. */
    if (fb.pixels[0] != 255 || fb.pixels[(size_t)249 * (size_t)fb.stride + 300] != 255) {
        fb_close(&fb);
        return 25;
    }
    if (fb.pixels[(size_t)550 * (size_t)fb.stride + 300] != 255) {
        fb_close(&fb);
        return 26;
    }
    /* Inside image row y=400: left edge near 0, right edge near 255, all quantized to multiples of 17. */
    if (fb.pixels[(size_t)400 * (size_t)fb.stride + 0] != 0) {
        fb_close(&fb);
        return 27;
    }
    if (fb.pixels[(size_t)400 * (size_t)fb.stride + 599] != 255) {
        fb_close(&fb);
        return 28;
    }
    for (int x = 0; x < fb.width; x++) {
        if (fb.pixels[(size_t)400 * (size_t)fb.stride + (size_t)x] % 17u != 0u) {
            fb_close(&fb);
            return 29;
        }
    }

    /* 3. Verify refresh mode selection: GC16 partial, DU fast partial, GC16 full on 10th turn. */
    if (fb_trigger_update(&fb, 0, 0, 600, 800, 1, 0, 0) != 0 ||
        fb.last_waveform != LUMBRE_WAVEFORM_MODE_GC16 ||
        fb.last_update_mode != LUMBRE_UPDATE_MODE_PARTIAL) {
        fb_close(&fb);
        return 30;
    }
    if (fb_trigger_update(&fb, 0, 0, 600, 800, 2, 0, 1) != 0 ||
        fb.last_waveform != LUMBRE_WAVEFORM_MODE_DU ||
        fb.last_update_mode != LUMBRE_UPDATE_MODE_PARTIAL) {
        fb_close(&fb);
        return 31;
    }
    if (fb_trigger_update(&fb, 0, 0, 600, 800, FULL_REFRESH_INTERVAL, 0, 0) != 0 ||
        fb.last_waveform != LUMBRE_WAVEFORM_MODE_GC16 ||
        fb.last_update_mode != LUMBRE_UPDATE_MODE_FULL) {
        fb_close(&fb);
        return 32;
    }
    fb_close(&fb);

    /* 4. Verify atomic state persistence round-trip (.tmp renamed, bad book_id rejected). */
    char tmpl[] = "/tmp/lumbre_k4_state_XXXXXX";
    int tfd = mkstemp(tmpl);
    if (tfd < 0) return 40;
    close(tfd);

    ReadingState orig;
    memset(&orig, 0, sizeof(orig));
    strcpy(orig.book_id, "islp-2023.pdf");
    orig.page = 154;
    orig.total_pages = 613;
    orig.turns_since_full = 7;

    if (state_save_atomic(tmpl, &orig) != 0) {
        (void)unlink(tmpl);
        return 41;
    }
    char tmp_check[128];
    snprintf(tmp_check, sizeof(tmp_check), "%s.tmp", tmpl);
    if (access(tmp_check, F_OK) == 0) {
        (void)unlink(tmp_check);
        (void)unlink(tmpl);
        return 42;
    }

    ReadingState loaded;
    if (state_load(tmpl, &loaded) != 0) {
        (void)unlink(tmpl);
        return 43;
    }
    (void)unlink(tmpl);

    if (strcmp(loaded.book_id, orig.book_id) != 0 ||
        loaded.page != orig.page ||
        loaded.total_pages != orig.total_pages ||
        loaded.turns_since_full != orig.turns_since_full) {
        return 44;
    }

    /* Path traversal book_id must fail validation. */
    ReadingState bad;
    memset(&bad, 0, sizeof(bad));
    strcpy(bad.book_id, "../evil");
    bad.page = 1;
    if (state_save_atomic(tmpl, &bad) == 0) return 45;

    printf("lumbre_kindle_offline selftest: OK (fb=600x800, 16-level E-Ink, GC16/DU/FULL, atomic state)\n");
    return 0;
}

/* ---------- CLI ---------- */

static void usage(const char *prog) {
    fprintf(stderr, "Uso:\n");
    fprintf(stderr, "  %s --selftest\n", prog);
    fprintf(stderr, "  %s show <page.pgm|page.raw:WxH> [fb_dev|sim] [book_id] [page] [fast_du]\n", prog);
    fprintf(stderr, "  %s state-get [state_file]\n", prog);
    fprintf(stderr, "  %s state-set <book_id> <page> [total_pages] [state_file]\n", prog);
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--selftest") == 0) {
        return run_selftest();
    }
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }

    if (strcmp(argv[1], "state-get") == 0) {
        char path[512];
        if (argc >= 3) {
            int n = snprintf(path, sizeof(path), "%s", argv[2]);
            if (n <= 0 || (size_t)n >= sizeof(path)) return 2;
        } else if (resolve_default_state_path(path, sizeof(path)) != 0) {
            return 1;
        }
        ReadingState st;
        if (state_load(path, &st) != 0) {
            fprintf(stderr, "No se pudo leer el estado en %s\n", path);
            return 1;
        }
        printf("book_id=%s page=%d total_pages=%d turns=%d\n",
               st.book_id, st.page, st.total_pages, st.turns_since_full);
        return 0;
    }

    if (strcmp(argv[1], "state-set") == 0) {
        if (argc < 4) {
            usage(argv[0]);
            return 2;
        }
        ReadingState st;
        memset(&st, 0, sizeof(st));
        if (!is_valid_book_id(argv[2])) {
            fprintf(stderr, "book_id inválido: %s\n", argv[2]);
            return 2;
        }
        strncpy(st.book_id, argv[2], sizeof(st.book_id) - 1);
        if (parse_strict_int(argv[3], 0, INT_MAX, &st.page) != 0) {
            fprintf(stderr, "Página inválida: %s\n", argv[3]);
            return 2;
        }
        if (argc >= 5 && parse_strict_int(argv[4], 0, INT_MAX, &st.total_pages) != 0) {
            fprintf(stderr, "total_pages inválido: %s\n", argv[4]);
            return 2;
        }
        char path[512];
        if (argc >= 6) {
            int n = snprintf(path, sizeof(path), "%s", argv[5]);
            if (n <= 0 || (size_t)n >= sizeof(path)) return 2;
        } else if (resolve_default_state_path(path, sizeof(path)) != 0) {
            return 1;
        }
        if (state_save_atomic(path, &st) != 0) {
            fprintf(stderr, "Error guardando estado en %s\n", path);
            return 1;
        }
        return 0;
    }

    if (strcmp(argv[1], "show") == 0) {
        if (argc < 3) {
            usage(argv[0]);
            return 2;
        }
        const char *img_arg = argv[2];
        const char *fb_arg = (argc >= 4) ? argv[3] : "/dev/fb0";
        const char *book_id = (argc >= 5) ? argv[4] : NULL;
        int page = 0;
        if (argc >= 6 && parse_strict_int(argv[5], 0, INT_MAX, &page) != 0) {
            fprintf(stderr, "Página inválida: %s\n", argv[5]);
            return 2;
        }
        int fast_du = 0;
        if (argc >= 7 && parse_strict_int(argv[6], 0, 1, &fast_du) != 0) {
            fprintf(stderr, "fast_du inválido (0 o 1): %s\n", argv[6]);
            return 2;
        }

        GrayImage img;
        const char *colon = strrchr(img_arg, ':');
        if (colon && strchr(colon + 1, 'x')) {
            char raw_path[512];
            size_t len = (size_t)(colon - img_arg);
            if (len == 0 || len >= sizeof(raw_path)) return 2;
            memcpy(raw_path, img_arg, len);
            raw_path[len] = '\0';
            int w = 0, h = 0;
            if (sscanf(colon + 1, "%dx%d", &w, &h) != 2) {
                fprintf(stderr, "Dimensiones raw inválidas: %s\n", colon + 1);
                return 2;
            }
            if (gray_image_load_raw_file(raw_path, w, h, &img) != 0) {
                fprintf(stderr, "No se pudo cargar raw grayscale: %s\n", raw_path);
                return 1;
            }
        } else {
            if (gray_image_load_pgm_file(img_arg, &img) != 0) {
                fprintf(stderr, "No se pudo cargar PGM (P5): %s\n", img_arg);
                return 1;
            }
        }

        FbSurface fb;
        int use_sim = (strcmp(fb_arg, "sim") == 0);
        int ok = use_sim
            ? fb_init_software(&fb, KINDLE4_WIDTH, KINDLE4_HEIGHT)
            : fb_open_hardware(&fb, fb_arg);
        if (ok != 0) {
            fprintf(stderr, "No se pudo abrir framebuffer (%s)\n", fb_arg);
            gray_image_free(&img);
            return 1;
        }

        char state_path[512];
        ReadingState st;
        memset(&st, 0, sizeof(st));
        if (resolve_default_state_path(state_path, sizeof(state_path)) == 0) {
            (void)state_load(state_path, &st);
        }
        int turns = st.turns_since_full + 1;

        if (fb_blit_gray_fit(&fb, &img, 1, 255) != 0 ||
            fb_trigger_update(&fb, 0, 0, fb.width, fb.height, turns, 0, fast_du) != 0) {
            fprintf(stderr, "Error renderizando en framebuffer\n");
            fb_close(&fb);
            gray_image_free(&img);
            return 1;
        }

        if (book_id && is_valid_book_id(book_id) && state_path[0] != '\0') {
            strncpy(st.book_id, book_id, sizeof(st.book_id) - 1);
            st.page = page;
            st.turns_since_full = (fb.last_update_mode == LUMBRE_UPDATE_MODE_FULL) ? 0 : turns;
            (void)state_save_atomic(state_path, &st);
        }

        printf("rendered %dx%d -> %s (%s, %s)\n",
               img.width,
               img.height,
               use_sim ? "sim:600x800" : fb_arg,
               fb.last_waveform == LUMBRE_WAVEFORM_MODE_DU ? "DU" : "GC16",
               fb.last_update_mode == LUMBRE_UPDATE_MODE_FULL ? "FULL" : "PARTIAL");

        fb_close(&fb);
        gray_image_free(&img);
        return 0;
    }

    usage(argv[0]);
    return 2;
}
