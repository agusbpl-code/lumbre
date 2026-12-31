#define _POSIX_C_SOURCE 200809L
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/Xatom.h>
#include <X11/keysym.h>
#include <sys/ipc.h>
#include <sys/shm.h>
#include <X11/extensions/XShm.h>
#include <cairo/cairo.h>
#include "wayland_shim.h"

#define LUX_TOP_H 44
#define LUX_BOT_H 48
#define LUX_PROG_H 2
#define LUX_EDGE_TOP 48
#define LUX_EDGE_BOT 48
#define LUX_SIDEBAR_W 280
#define LUX_MAX_BTNS 128

typedef struct {
    int x, y, w, h;
    int ev;     /* Event type returned by poll_event (3=action, 8=sidebar row, 9=library row) */
    int action; /* Action code or payload (page number / book idx) */
} LuxBtn;

typedef struct {
    void *wl;
    Display *dpy;
    int screen;
    Window win;
    GC gc;
    Atom wm_delete;
    int32_t win_w;
    int32_t win_h;
    int depth;
    int32_t text_mode;
    int32_t mapped;

    /* Reusable Cairo ARGB32 (BGRA LE) software framebuffer (MIT-SHM or heap) */
    uint8_t *fb;
    size_t fb_cap;
    XShmSegmentInfo shminfo;
    XImage *shm_img;
    int shm_ok;
    int shm_w;
    int shm_h;
    int fb_is_shm;

    /* Last drawn page geometry for exact drag-to-highlight mapping */
    int32_t last_dst_x;
    int32_t last_dst_y;
    int32_t last_img_w;
    int32_t last_img_h;
    float last_crop4[4];
    int32_t last_theme;
    int32_t last_progress;
    int32_t last_show_top;
    int32_t last_show_bot;

    /* Hover & drag state */
    int32_t hover_top;
    int32_t hover_bot;
    int32_t dragging;
    int32_t drag_x0, drag_y0;
    int32_t drag_x1, drag_y1;

    /* Hitboxes for clickable top/bottom/sidebar/modal controls */
    LuxBtn btns[LUX_MAX_BTNS];
    int btn_count;

    /* Overlay state set via lux_x11_set_overlay */
    int32_t sidebar_open;
    int32_t sidebar_tab;
    char *sidebar_title;
    char *sidebar_lines;
    int32_t modal_mode;
    char *modal_title;
    char *modal_lines;
    int32_t is_playing;
    int32_t is_recording;
    int32_t sel_open;
    int32_t spread_mode;
    int32_t last_stage_w;
} LuxX11;

typedef struct {
    double r, g, b;
} Rgb;

static Rgb hex_rgb(uint32_t c) {
    Rgb out;
    out.r = ((c >> 16) & 0xffu) / 255.0;
    out.g = ((c >> 8) & 0xffu) / 255.0;
    out.b = (c & 0xffu) / 255.0;
    return out;
}

static void set_rgb(cairo_t *cr, uint32_t c) {
    Rgb rgb = hex_rgb(c);
    cairo_set_source_rgb(cr, rgb.r, rgb.g, rgb.b);
}

static void set_rgba(cairo_t *cr, uint32_t c, double a) {
    Rgb rgb = hex_rgb(c);
    cairo_set_source_rgba(cr, rgb.r, rgb.g, rgb.b, a);
}

static void rounded_rect(cairo_t *cr, double x, double y, double w, double h, double r) {
    if (r < 0.0) r = 0.0;
    if (r > w * 0.5) r = w * 0.5;
    if (r > h * 0.5) r = h * 0.5;
    const double pi = 3.14159265358979323846;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x + w - r, y + r, r, -pi * 0.5, 0.0);
    cairo_arc(cr, x + w - r, y + h - r, r, 0.0, pi * 0.5);
    cairo_arc(cr, x + r, y + h - r, r, pi * 0.5, pi);
    cairo_arc(cr, x + r, y + r, r, pi, pi * 1.5);
    cairo_close_path(cr);
}

static void add_btn_ev(LuxX11 *x, int bx, int by, int bw, int bh, int ev, int action) {
    if (x->btn_count >= LUX_MAX_BTNS) return;
    x->btns[x->btn_count].x = bx;
    x->btns[x->btn_count].y = by;
    x->btns[x->btn_count].w = bw;
    x->btns[x->btn_count].h = bh;
    x->btns[x->btn_count].ev = ev;
    x->btns[x->btn_count].action = action;
    x->btn_count++;
}

static void add_btn(LuxX11 *x, int bx, int by, int bw, int bh, int action) {
    add_btn_ev(x, bx, by, bw, bh, 3, action);
}

static char *lux_strdup(const char *s) {
    if (!s) return NULL;
    size_t n = strlen(s);
    char *p = (char *)malloc(n + 1);
    if (!p) return NULL;
    memcpy(p, s, n + 1);
    return p;
}

static size_t utf8_char_len(const char *s) {
    unsigned char c = (unsigned char)s[0];
    if (c == 0) return 0;
    if ((c & 0x80u) == 0) return 1;
    if ((c & 0xe0u) == 0xc0u && s[1]) return 2;
    if ((c & 0xf0u) == 0xe0u && s[1] && s[2]) return 3;
    if ((c & 0xf8u) == 0xf0u && s[1] && s[2] && s[3]) return 4;
    return 1;
}

static float clampf(float v, float lo, float hi) {
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

static void free_shm(LuxX11 *x) {
    if (!x) return;
    if (x->shm_ok) {
        if (x->dpy) {
            XShmDetach(x->dpy, &x->shminfo);
            XSync(x->dpy, False);
        }
        if (x->shminfo.shmaddr && x->shminfo.shmaddr != (char *)-1) {
            shmdt(x->shminfo.shmaddr);
        }
        x->shm_ok = 0;
    }
    if (x->shm_img) {
        x->shm_img->data = NULL;
        XDestroyImage(x->shm_img);
        x->shm_img = NULL;
    }
    x->shminfo.shmaddr = NULL;
    x->shminfo.shmid = -1;
    x->shm_w = 0;
    x->shm_h = 0;
    if (x->fb_is_shm) {
        x->fb = NULL;
        x->fb_cap = 0;
        x->fb_is_shm = 0;
    }
}

static int ensure_fb_for_size(LuxX11 *x, int32_t ww, int32_t wh) {
    if (ww <= 0 || wh <= 0) return 0;
    if (x->shm_ok && x->shm_img && x->shm_w == ww && x->shm_h == wh && x->fb != NULL) {
        return 1;
    }

    size_t need = (size_t)ww * (size_t)wh * 4;
    if (!x->fb_is_shm && x->fb != NULL && x->fb_cap >= need) {
        return 1;
    }

    /* Try zero-copy MIT-SHM first */
    if (x->dpy && XShmQueryExtension(x->dpy)) {
        free_shm(x);
        Visual *vis = DefaultVisual(x->dpy, x->screen);
        memset(&x->shminfo, 0, sizeof(x->shminfo));
        x->shminfo.shmid = -1;
        XImage *img = XShmCreateImage(
            x->dpy, vis, (unsigned int)x->depth, ZPixmap,
            NULL, &x->shminfo, (unsigned int)ww, (unsigned int)wh
        );
        if (img && img->bytes_per_line == ww * 4) {
            size_t shm_bytes = (size_t)img->bytes_per_line * (size_t)wh;
            int shmid = shmget(IPC_PRIVATE, shm_bytes, IPC_CREAT | 0600);
            if (shmid >= 0) {
                x->shminfo.shmid = shmid;
                void *addr = shmat(shmid, NULL, 0);
                if (addr != (void *)-1) {
                    x->shminfo.shmaddr = (char *)addr;
                    img->data = (char *)addr;
                    x->shminfo.readOnly = False;
                    if (XShmAttach(x->dpy, &x->shminfo)) {
                        XSync(x->dpy, False);
                        shmctl(shmid, IPC_RMID, NULL);
                        if (!x->fb_is_shm && x->fb) {
                            free(x->fb);
                        }
                        x->shm_img = img;
                        x->shm_ok = 1;
                        x->shm_w = ww;
                        x->shm_h = wh;
                        x->fb = (uint8_t *)addr;
                        x->fb_cap = shm_bytes;
                        x->fb_is_shm = 1;
                        return 1;
                    }
                    shmdt(addr);
                    x->shminfo.shmaddr = NULL;
                }
                shmctl(shmid, IPC_RMID, NULL);
                x->shminfo.shmid = -1;
            }
            img->data = NULL;
            XDestroyImage(img);
        } else if (img) {
            img->data = NULL;
            XDestroyImage(img);
        }
    }

    /* Fallback to heap framebuffer + XPutImage */
    if (x->fb_is_shm) {
        free_shm(x);
    }
    if (x->fb_cap >= need && x->fb != NULL) return 1;
    uint8_t *nb = (uint8_t *)realloc(x->fb, need);
    if (!nb) return 0;
    x->fb = nb;
    x->fb_cap = need;
    x->fb_is_shm = 0;
    return 1;
}

/* --- Crisp 1.5px stroke vector icons (matching Lux native/src/icons/) --- */

static void draw_icon_library(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_rectangle(cr, cx - 7, cy - 6, 3.5, 12);
    cairo_rectangle(cr, cx - 2, cy - 7, 3.5, 13);
    cairo_stroke(cr);
    cairo_move_to(cr, cx + 3.5, cy - 5);
    cairo_line_to(cr, cx + 7.5, cy + 5.5);
    cairo_stroke(cr);
}

static void draw_icon_crop(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_move_to(cr, cx - 4, cy - 7);
    cairo_line_to(cr, cx - 4, cy + 4);
    cairo_line_to(cr, cx + 7, cy + 4);
    cairo_stroke(cr);
    cairo_move_to(cr, cx - 7, cy - 4);
    cairo_line_to(cr, cx + 4, cy - 4);
    cairo_line_to(cr, cx + 4, cy + 7);
    cairo_stroke(cr);
}

static void draw_icon_theme(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_arc(cr, cx, cy, 4.5, 0.0, 6.2831853);
    cairo_stroke(cr);
    for (int i = 0; i < 8; i++) {
        double a = i * (6.2831853 / 8.0);
        cairo_move_to(cr, cx + cos(a) * 6.5, cy + sin(a) * 6.5);
        cairo_line_to(cr, cx + cos(a) * 8.2, cy + sin(a) * 8.2);
    }
    cairo_stroke(cr);
}

static void draw_icon_zoom(cairo_t *cr, double cx, double cy, int is_in, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_arc(cr, cx - 1.5, cy - 1.5, 5.5, 0.0, 6.2831853);
    cairo_stroke(cr);
    cairo_move_to(cr, cx + 2.6, cy + 2.6);
    cairo_line_to(cr, cx + 6.8, cy + 6.8);
    cairo_stroke(cr);
    cairo_move_to(cr, cx - 4.0, cy - 1.5);
    cairo_line_to(cr, cx + 1.0, cy - 1.5);
    cairo_stroke(cr);
    if (is_in) {
        cairo_move_to(cr, cx - 1.5, cy - 4.0);
        cairo_line_to(cr, cx - 1.5, cy + 1.0);
        cairo_stroke(cr);
    }
}

static void draw_icon_chevron(cairo_t *cr, double cx, double cy, int dir, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.6);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    double s = dir < 0 ? 1.0 : -1.0;
    cairo_move_to(cr, cx + s * 2.5, cy - 5.0);
    cairo_line_to(cr, cx - s * 2.5, cy);
    cairo_line_to(cr, cx + s * 2.5, cy + 5.0);
    cairo_stroke(cr);
}

static void draw_icon_play_btn(cairo_t *cr, double bx, double by, double bw, double bh, int is_playing, uint32_t accent, uint32_t accent_fg, uint32_t badge_bg, uint32_t border_col, uint32_t fg) {
    rounded_rect(cr, bx, by, bw, bh, 4.0);
    if (is_playing) {
        set_rgb(cr, accent);
        cairo_fill(cr);
    } else {
        set_rgb(cr, badge_bg);
        cairo_fill_preserve(cr);
        set_rgb(cr, border_col);
        cairo_set_line_width(cr, 1.0);
        cairo_stroke(cr);
    }
    double cx = bx + bw * 0.5;
    double cy = by + bh * 0.5;
    set_rgb(cr, is_playing ? accent_fg : fg);
    if (is_playing) {
        rounded_rect(cr, cx - 4.5, cy - 5.5, 3.0, 11.0, 0.8);
        cairo_fill(cr);
        rounded_rect(cr, cx + 1.5, cy - 5.5, 3.0, 11.0, 0.8);
        cairo_fill(cr);
    } else {
        cairo_move_to(cr, cx - 3.5, cy - 5.5);
        cairo_line_to(cr, cx + 5.5, cy);
        cairo_line_to(cr, cx - 3.5, cy + 5.5);
        cairo_close_path(cr);
        cairo_set_line_width(cr, 1.6);
        cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
        cairo_stroke(cr);
    }
}

static void draw_icon_spread(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    rounded_rect(cr, cx - 7.5, cy - 5.5, 15.0, 11.0, 1.6);
    cairo_stroke(cr);
    cairo_move_to(cr, cx, cy - 5.5);
    cairo_line_to(cr, cx, cy + 5.5);
    cairo_stroke(cr);
}

static void draw_icon_sidebar(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    rounded_rect(cr, cx - 7, cy - 6, 14, 12, 2.0);
    cairo_stroke(cr);
    cairo_move_to(cr, cx + 2.5, cy - 6);
    cairo_line_to(cr, cx + 2.5, cy + 6);
    cairo_stroke(cr);
}

static void draw_icon_chat(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    rounded_rect(cr, cx - 7, cy - 6, 14, 9.5, 2.0);
    cairo_stroke(cr);
    cairo_move_to(cr, cx - 3.5, cy + 3.5);
    cairo_line_to(cr, cx - 5.5, cy + 7);
    cairo_line_to(cr, cx + 0.5, cy + 3.5);
    cairo_stroke(cr);
    cairo_move_to(cr, cx - 4, cy - 2.0);
    cairo_line_to(cr, cx + 4, cy - 2.0);
    cairo_move_to(cr, cx - 4, cy + 0.8);
    cairo_line_to(cr, cx + 1.5, cy + 0.8);
    cairo_stroke(cr);
}

static void draw_icon_mic(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    rounded_rect(cr, cx - 2.8, cy - 6.8, 5.6, 8.8, 2.8);
    cairo_stroke(cr);
    cairo_arc(cr, cx, cy - 0.5, 5.5, 0.25, 3.14159 - 0.25);
    cairo_stroke(cr);
    cairo_move_to(cr, cx, cy + 5.0);
    cairo_line_to(cr, cx, cy + 7.5);
    cairo_stroke(cr);
}

static void draw_icon_send(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    cairo_move_to(cr, cx - 6.5, cy - 5.5);
    cairo_line_to(cr, cx + 6.5, cy);
    cairo_line_to(cr, cx - 6.5, cy + 5.5);
    cairo_line_to(cr, cx - 3.5, cy);
    cairo_close_path(cr);
    cairo_stroke(cr);
}

static void draw_icon_sliders(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.5);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_move_to(cr, cx - 7, cy - 4); cairo_line_to(cr, cx + 7, cy - 4);
    cairo_move_to(cr, cx - 7, cy);     cairo_line_to(cr, cx + 7, cy);
    cairo_move_to(cr, cx - 7, cy + 4); cairo_line_to(cr, cx + 7, cy + 4);
    cairo_stroke(cr);
    cairo_arc(cr, cx - 2.5, cy - 4, 1.8, 0, 6.2831853); cairo_fill(cr);
    cairo_arc(cr, cx + 2.5, cy, 1.8, 0, 6.2831853);     cairo_fill(cr);
    cairo_arc(cr, cx - 1.0, cy + 4, 1.8, 0, 6.2831853); cairo_fill(cr);
}

static void draw_icon_robot(cairo_t *cr, double cx, double cy, uint32_t col) {
    set_rgb(cr, col);
    cairo_set_line_width(cr, 1.25);
    cairo_set_line_cap(cr, CAIRO_LINE_CAP_ROUND);
    cairo_set_line_join(cr, CAIRO_LINE_JOIN_ROUND);
    /* Antenna stem + dot */
    cairo_move_to(cr, cx, cy - 3.6);
    cairo_line_to(cr, cx, cy - 5.4);
    cairo_stroke(cr);
    cairo_arc(cr, cx, cy - 6.0, 1.0, 0.0, 6.2831853);
    cairo_fill(cr);
    /* Rounded head */
    rounded_rect(cr, cx - 5.0, cy - 3.5, 10.0, 8.0, 2.2);
    cairo_stroke(cr);
    /* Two eyes */
    cairo_arc(cr, cx - 2.0, cy + 0.5, 1.0, 0.0, 6.2831853);
    cairo_fill(cr);
    cairo_arc(cr, cx + 2.0, cy + 0.5, 1.0, 0.0, 6.2831853);
    cairo_fill(cr);
}

/* Split "LEFT|RIGHT" or "A  |  B" helper without mutating caller string */
static void extract_page_token(const char *top_text, char *out_title, size_t title_cap, char *out_page, size_t page_cap) {
    out_title[0] = '\0';
    out_page[0] = '\0';
    if (!top_text) return;
    /* Expected format from main.blood: "ISLP.pdf  |  3 / 613  |  0%  |  100%  |  Oscuro..." */
    const char *sep = strstr(top_text, "  |  ");
    if (!sep) {
        strncpy(out_title, top_text, title_cap - 1);
        out_title[title_cap - 1] = '\0';
        return;
    }
    size_t tlen = (size_t)(sep - top_text);
    if (tlen >= title_cap) tlen = title_cap - 1;
    memcpy(out_title, top_text, tlen);
    out_title[tlen] = '\0';

    const char *pstart = sep + 5;
    const char *psep = strstr(pstart, "  |  ");
    size_t plen = psep ? (size_t)(psep - pstart) : strlen(pstart);
    size_t k = 0;
    for (size_t i = 0; i < plen && k + 1 < page_cap; i++) {
        if (pstart[i] != ' ') {
            out_page[k++] = pstart[i];
        }
    }
    out_page[k] = '\0';
}

/* Composite normalized canonical highlight rects onto the floating PDF sheet using Cairo */
static void draw_highlights_cairo(
    cairo_t *cr,
    const float *rects,
    int32_t count,
    int32_t dst_x,
    int32_t dst_y,
    int32_t img_w,
    int32_t img_h,
    const float *crop4,
    uint32_t fill_col,
    double fill_a,
    uint32_t line_col
) {
    if (!rects || count <= 0 || img_w <= 0 || img_h <= 0) return;
    float cx = crop4[0], cy = crop4[1], cw = crop4[2], ch = crop4[3];
    if (cw <= 0.001f || ch <= 0.001f) { cx = 0.0f; cy = 0.0f; cw = 1.0f; ch = 1.0f; }

    for (int32_t i = 0; i < count; i++) {
        float x0 = (rects[i * 4 + 0] - cx) / cw;
        float y0 = (rects[i * 4 + 1] - cy) / ch;
        float x1 = (rects[i * 4 + 2] - cx) / cw;
        float y1 = (rects[i * 4 + 3] - cy) / ch;
        if (x1 <= 0.0f || y1 <= 0.0f || x0 >= 1.0f || y0 >= 1.0f) continue;
        x0 = clampf(x0, 0.0f, 1.0f);
        y0 = clampf(y0, 0.0f, 1.0f);
        x1 = clampf(x1, 0.0f, 1.0f);
        y1 = clampf(y1, 0.0f, 1.0f);
        double rx = dst_x + x0 * img_w;
        double ry = dst_y + y0 * img_h;
        double rw = (x1 - x0) * img_w;
        double rh = (y1 - y0) * img_h;
        if (rw < 1.0 || rh < 1.0) continue;

        rounded_rect(cr, rx, ry, rw, rh, 2.0);
        set_rgba(cr, fill_col, fill_a);
        cairo_fill(cr);

        set_rgba(cr, line_col, 0.90);
        cairo_rectangle(cr, rx, ry + rh - 2.0, rw, 2.0);
        cairo_fill(cr);
    }
}

void *lux_x11_open(int32_t w, int32_t h, const char *title) {
    const char *backend = getenv("LUX_BACKEND");
    if (lux_wl_available() && !(backend && strcmp(backend, "x11") == 0)) {
        int32_t dw = w > 240 ? w : 960;
        int32_t dh = h > 200 ? h : 720;
        void *wl = lux_wl_open(dw, dh, title);
        if (wl) {
            LuxX11 *x = (LuxX11 *)calloc(1, sizeof(LuxX11));
            if (!x) {
                lux_wl_close(wl);
                return NULL;
            }
            x->wl = wl;
            x->win_w = dw;
            x->win_h = dh;
            lux_wl_get_size(wl, &x->win_w, &x->win_h);
            x->last_crop4[0] = 0.0f;
            x->last_crop4[1] = 0.0f;
            x->last_crop4[2] = 1.0f;
            x->last_crop4[3] = 1.0f;
            return x;
        }
    }

    Display *dpy = XOpenDisplay(NULL);
    if (!dpy) return NULL;

    LuxX11 *x = (LuxX11 *)calloc(1, sizeof(LuxX11));
    if (!x) {
        XCloseDisplay(dpy);
        return NULL;
    }

    x->dpy = dpy;
    x->screen = DefaultScreen(dpy);
    x->depth = DefaultDepth(dpy, x->screen);
    x->win_w = w > 240 ? w : 960;
    x->win_h = h > 200 ? h : 720;
    x->last_crop4[0] = 0.0f;
    x->last_crop4[1] = 0.0f;
    x->last_crop4[2] = 1.0f;
    x->last_crop4[3] = 1.0f;

    unsigned long bg = 0x1a1b26u;
    Window root = RootWindow(dpy, x->screen);
    x->win = XCreateSimpleWindow(
        dpy, root, 0, 0, (unsigned int)x->win_w, (unsigned int)x->win_h,
        0, bg, bg
    );
    x->gc = XCreateGC(dpy, x->win, 0, NULL);

    XSelectInput(
        dpy, x->win,
        ExposureMask | KeyPressMask | StructureNotifyMask |
        ButtonPressMask | ButtonReleaseMask | PointerMotionMask | LeaveWindowMask
    );

    if (title) XStoreName(dpy, x->win, title);
    XClassHint ch;
    ch.res_name = "lux";
    ch.res_class = "Lux";
    XSetClassHint(dpy, x->win, &ch);

    x->wm_delete = XInternAtom(dpy, "WM_DELETE_WINDOW", False);
    XSetWMProtocols(dpy, x->win, &x->wm_delete, 1);

    Atom pid_atom = XInternAtom(dpy, "_NET_WM_PID", False);
    uint32_t pid = (uint32_t)getpid();
    XChangeProperty(dpy, x->win, pid_atom, XA_CARDINAL, 32, PropModeReplace, (unsigned char *)&pid, 1);

    XFlush(dpy);
    return x;
}

static void draw_text_clipped(cairo_t *cr, const char *txt, double tx, double ty, double max_w, double clip_top, double clip_h) {
    if (!txt || !txt[0] || max_w <= 4.0) return;
    cairo_text_extents_t full_ext;
    cairo_text_extents(cr, txt, &full_ext);
    if (full_ext.width <= max_w) {
        cairo_save(cr);
        cairo_rectangle(cr, tx - 1.0, clip_top, max_w + 2.0, clip_h);
        cairo_clip(cr);
        cairo_move_to(cr, tx, ty);
        cairo_show_text(cr, txt);
        cairo_restore(cr);
        return;
    }

    static const char ellipsis[] = "\xE2\x80\xA6"; /* … */
    char buf[512];
    size_t len = 0;
    size_t best_len = 0;
    while (txt[len] && len + 8 < sizeof(buf)) {
        size_t cl = utf8_char_len(txt + len);
        if (cl == 0 || len + cl + 4 >= sizeof(buf)) break;
        memcpy(buf, txt, len + cl);
        memcpy(buf + len + cl, ellipsis, sizeof(ellipsis));
        cairo_text_extents_t ext;
        cairo_text_extents(cr, buf, &ext);
        if (ext.width > max_w) {
            break;
        }
        len += cl;
        best_len = len;
    }
    memcpy(buf, txt, best_len);
    memcpy(buf + best_len, ellipsis, sizeof(ellipsis));

    cairo_save(cr);
    cairo_rectangle(cr, tx - 1.0, clip_top, max_w + 2.0, clip_h);
    cairo_clip(cr);
    cairo_move_to(cr, tx, ty);
    cairo_show_text(cr, buf);
    cairo_restore(cr);
}

static void draw_sidebar(
    LuxX11 *x,
    cairo_t *cr,
    int32_t sx,
    int32_t sy,
    int32_t sw,
    int32_t sh,
    int32_t theme,
    uint32_t bar_line,
    uint32_t input_bg,
    uint32_t input_bd,
    uint32_t badge_bg,
    uint32_t fg,
    uint32_t muted,
    uint32_t accent
) {
    uint32_t side_bg = theme == 1 ? 0xefeadd : 0x1f2335u;
    int add_hits = (x->modal_mode == 0);

    set_rgb(cr, side_bg);
    cairo_rectangle(cr, sx, sy, sw, sh);
    cairo_fill(cr);

    /* Left hairline divider */
    set_rgb(cr, bar_line);
    cairo_rectangle(cr, sx, sy, 1, sh);
    cairo_fill(cr);

    /* 3 clickable top tab pills */
    const int tab_h = 34;
    const int pad = 8;
    const int pill_w = (sw - pad * 2 - 8) / 3;
    static const char *const tab_labels[3] = { "\xC3\x8Dndice", "Notas", "Agente" };
    static const int tab_actions[3] = { 20, 21, 22 };

    cairo_set_font_size(cr, 11.5);
    for (int t = 0; t < 3; t++) {
        int px = sx + pad + t * (pill_w + 4);
        int py = sy + 6;
        int ph = tab_h - 8;
        int active = (x->sidebar_tab == t);
        if (active) {
            rounded_rect(cr, px, py, pill_w, ph, 4.0);
            set_rgba(cr, accent, theme == 1 ? 0.14 : 0.16);
            cairo_fill(cr);
            set_rgb(cr, accent);
            cairo_rectangle(cr, px + 6, py + ph - 2, pill_w - 12, 2);
            cairo_fill(cr);
        }
        cairo_text_extents_t ext;
        cairo_text_extents(cr, tab_labels[t], &ext);
        set_rgb(cr, active ? accent : muted);
        cairo_move_to(cr, px + (pill_w - ext.width) * 0.5, py + ph * 0.5 + 4.0);
        cairo_show_text(cr, tab_labels[t]);
        if (add_hits) {
            add_btn_ev(x, px, py, pill_w, ph, 3, tab_actions[t]);
        }
    }

    int cur_y = sy + tab_h + 4;
    set_rgb(cr, bar_line);
    cairo_rectangle(cr, sx + 1, cur_y, sw - 1, 1);
    cairo_fill(cr);
    cur_y += 8;

    const char *stitle = (x->sidebar_title && x->sidebar_title[0]) ? x->sidebar_title : NULL;
    const char *slines = (x->sidebar_lines && x->sidebar_lines[0]) ? x->sidebar_lines : "";

    cairo_save(cr);
    cairo_rectangle(cr, sx + 1, sy + tab_h + 5, sw - 2, sh - tab_h - 6);
    cairo_clip(cr);

    if (x->sidebar_tab == 2) {
        /* Agente tab: accent header + wrapped multi-line UTF-8 text */
        const char *hdr = stitle ? stitle : "Lux Agente";
        rounded_rect(cr, sx + 12, cur_y + 2, 3.0, 16.0, 1.5);
        set_rgb(cr, accent);
        cairo_fill(cr);
        cairo_set_font_size(cr, 12.0);
        set_rgb(cr, accent);
        draw_text_clipped(cr, hdr, sx + 21, cur_y + 15.0, sw - 33, cur_y, 22);
        cur_y += 28;

        if (!slines[0]) {
            cairo_set_font_size(cr, 11.5);
            set_rgb(cr, muted);
            draw_text_clipped(cr, "Sin respuesta todav\xC3\xAD" "a.", sx + 14, cur_y + 14, sw - 28, cur_y, 20);
        } else {
            cairo_set_font_size(cr, 11.8);
            const double max_lw = sw - 28.0;
            const double line_h = 18.0;
            const char *p = slines;
            char linebuf[512];
            while (*p && cur_y + 16 < sy + sh - 8) {
                if (*p == '\n') {
                    cur_y += line_h * 0.65;
                    p++;
                    continue;
                }
                size_t len = 0;
                size_t last_sp = 0;
                while (p[len] && p[len] != '\n' && len + 4 < sizeof(linebuf)) {
                    size_t cl = utf8_char_len(p + len);
                    if (cl == 0) break;
                    if (p[len] == ' ') last_sp = len;
                    memcpy(linebuf, p, len + cl);
                    linebuf[len + cl] = '\0';
                    cairo_text_extents_t ext;
                    cairo_text_extents(cr, linebuf, &ext);
                    if (ext.width > max_lw && len > 0) {
                        if (last_sp > 0) len = last_sp;
                        break;
                    }
                    len += cl;
                }
                if (len == 0 && p[0]) len = utf8_char_len(p);
                memcpy(linebuf, p, len);
                linebuf[len] = '\0';
                set_rgb(cr, fg);
                cairo_move_to(cr, sx + 14, cur_y + 13.0);
                cairo_show_text(cr, linebuf);
                cur_y += line_h;
                p += len;
                while (*p == ' ') p++;
                if (*p == '\n') p++;
            }
        }
    } else {
        /* Tabs 0 (Índice) & 1 (Notas): newline-separated "<page>\t<label>" clickable rows */
        if (stitle) {
            cairo_set_font_size(cr, 11.0);
            set_rgb(cr, muted);
            draw_text_clipped(cr, stitle, sx + 14, cur_y + 12.0, sw - 28, cur_y, 18);
            cur_y += 22;
        }
        if (!slines[0]) {
            cairo_set_font_size(cr, 11.5);
            set_rgb(cr, muted);
            const char *empty_msg = x->sidebar_tab == 0 ? "Sin \xC3\xADndice disponible." : "Sin notas ni resaltados.";
            draw_text_clipped(cr, empty_msg, sx + 14, cur_y + 14, sw - 28, cur_y, 20);
        } else {
            const int row_h = 30;
            const char *p = slines;
            while (*p && cur_y + row_h <= sy + sh - 4) {
                const char *eol = strchr(p, '\n');
                size_t rlen = eol ? (size_t)(eol - p) : strlen(p);
                if (rlen > 0) {
                    const char *tab = (const char *)memchr(p, '\t', rlen);
                    int page_num = 0;
                    const char *lbl_p = p;
                    size_t lbl_len = rlen;
                    char page_tok[24] = "";
                    if (tab) {
                        size_t plen = (size_t)(tab - p);
                        if (plen >= sizeof(page_tok)) plen = sizeof(page_tok) - 1;
                        memcpy(page_tok, p, plen);
                        page_tok[plen] = '\0';
                        page_num = atoi(page_tok);
                        lbl_p = tab + 1;
                        lbl_len = rlen - (plen + 1);
                    }
                    char lbl_buf[256];
                    if (lbl_len >= sizeof(lbl_buf)) lbl_len = sizeof(lbl_buf) - 1;
                    memcpy(lbl_buf, lbl_p, lbl_len);
                    lbl_buf[lbl_len] = '\0';

                    int rx = sx + 8;
                    int rw = sw - 16;
                    rounded_rect(cr, rx, cur_y, rw, row_h - 3, 4.0);
                    set_rgb(cr, input_bg);
                    cairo_fill_preserve(cr);
                    set_rgba(cr, input_bd, 0.35);
                    cairo_set_line_width(cr, 1.0);
                    cairo_stroke(cr);

                    double text_max_w = rw - 16;
                    if (page_tok[0]) {
                        cairo_set_font_size(cr, 10.0);
                        cairo_text_extents_t pext;
                        cairo_text_extents(cr, page_tok, &pext);
                        int bw = (int)pext.width + 12;
                        if (bw < 28) bw = 28;
                        int bx = rx + rw - bw - 6;
                        int by = cur_y + 5;
                        rounded_rect(cr, bx, by, bw, row_h - 13, 3.0);
                        set_rgb(cr, badge_bg);
                        cairo_fill(cr);
                        set_rgb(cr, accent);
                        cairo_move_to(cr, bx + (bw - pext.width) * 0.5, by + (row_h - 13) * 0.5 + 3.5);
                        cairo_show_text(cr, page_tok);
                        text_max_w = bx - (rx + 10) - 6;
                    }

                    cairo_set_font_size(cr, 11.5);
                    set_rgb(cr, fg);
                    draw_text_clipped(cr, lbl_buf, rx + 8, cur_y + (row_h - 3) * 0.5 + 4.0, text_max_w, cur_y, row_h - 3);

                    if (add_hits && page_num > 0) {
                        add_btn_ev(x, rx, cur_y, rw, row_h - 3, 8, page_num);
                    }
                    cur_y += row_h;
                }
                if (!eol) break;
                p = eol + 1;
            }
        }
    }

    cairo_restore(cr);
}

static void draw_modal(
    LuxX11 *x,
    cairo_t *cr,
    int32_t ww,
    int32_t wh,
    int32_t theme,
    uint32_t bar_line,
    uint32_t input_bg,
    uint32_t badge_bg,
    uint32_t fg,
    uint32_t muted,
    uint32_t accent
) {
    /* Dimmed backdrop */
    cairo_set_source_rgba(cr, 10.0 / 255.0, 10.0 / 255.0, 16.0 / 255.0, 0.58);
    cairo_rectangle(cr, 0, 0, ww, wh);
    cairo_fill(cr);

    int cw = ww - 48;
    if (cw > 580) cw = 580;
    if (cw < 200) cw = 200;
    int max_ch = (x->modal_mode == 3 || x->modal_mode == 4) ? 500 : 420;
    int ch = wh - 48;
    if (ch > max_ch) ch = max_ch;
    if (ch < 160) ch = 160;
    int cx = (ww - cw) / 2;
    int cy = (wh - ch) / 2;

    uint32_t card_bg = theme == 1 ? 0xf8f5ecu : 0x24283bu;
    uint32_t card_bd = theme == 1 ? 0xc8bfa8u : 0x414868u;

    /* Soft shadow */
    for (int s = 12; s >= 1; s--) {
        set_rgba(cr, 0x000000u, 0.035);
        rounded_rect(cr, cx - s * 0.5, cy - s * 0.5 + 3.0, cw + s, ch + s, 10.0);
        cairo_fill(cr);
    }

    rounded_rect(cr, cx, cy, cw, ch, 8.0);
    set_rgb(cr, card_bg);
    cairo_fill_preserve(cr);
    set_rgb(cr, card_bd);
    cairo_set_line_width(cr, 1.0);
    cairo_stroke(cr);

    /* Title bar */
    const int th = 42;
    const char *mtitle = (x->modal_title && x->modal_title[0])
        ? x->modal_title
        : (x->modal_mode == 1 ? "Biblioteca"
            : (x->modal_mode == 3 ? "Configuraci\xC3\xB3n"
                : (x->modal_mode == 4 ? "Elegir modelo IA" : "Atajos de teclado")));
    cairo_set_font_size(cr, 13.5);
    set_rgb(cr, fg);
    draw_text_clipped(cr, mtitle, cx + 18, cy + th * 0.5 + 4.5, cw - 92, cy, th);

    /* Esc close pill */
    int ex = cx + cw - 56;
    int ey = cy + 10;
    int ew = 40;
    int eh = 22;
    rounded_rect(cr, ex, ey, ew, eh, 4.0);
    set_rgb(cr, badge_bg);
    cairo_fill_preserve(cr);
    set_rgb(cr, card_bd);
    cairo_set_line_width(cr, 1.0);
    cairo_stroke(cr);
    cairo_set_font_size(cr, 10.0);
    cairo_text_extents_t eext;
    cairo_text_extents(cr, "Esc", &eext);
    set_rgb(cr, muted);
    cairo_move_to(cr, ex + (ew - eext.width) * 0.5, ey + eh * 0.5 + 3.5);
    cairo_show_text(cr, "Esc");
    add_btn_ev(x, ex, ey, ew, eh, 3, 29);

    set_rgb(cr, bar_line);
    cairo_rectangle(cr, cx + 1, cy + th, cw - 2, 1);
    cairo_fill(cr);

    cairo_save(cr);
    cairo_rectangle(cr, cx + 1, cy + th + 1, cw - 2, ch - th - 2);
    cairo_clip(cr);

    int body_y = cy + th + 8;
    if (x->modal_mode == 1 || x->modal_mode == 3 || x->modal_mode == 4) {
        /* Library (1), Settings (3), or Model Picker (4): "<idx>\t<title>\t<badge>" rows */
        const char *mlines = (x->modal_lines && x->modal_lines[0]) ? x->modal_lines : "";
        if (!mlines[0]) {
            cairo_set_font_size(cr, 12.0);
            set_rgb(cr, muted);
            cairo_move_to(cr, cx + 18, body_y + 20);
            const char *empty_txt = x->modal_mode == 4 ? "No hay modelos local_cli disponibles."
                : (x->modal_mode == 3 ? "Sin opciones disponibles." : "No hay libros en la biblioteca.");
            cairo_show_text(cr, empty_txt);
        } else {
            const int row_h = (x->modal_mode == 3) ? 30 : 34;
            const int hdr_h = 22;
            const int row_ev = (x->modal_mode == 4) ? 11 : ((x->modal_mode == 3) ? 10 : 9);
            const char *p = mlines;
            int first_row = 1;
            while (*p && body_y + hdr_h <= cy + ch - 6) {
                const char *eol = strchr(p, '\n');
                size_t rlen = eol ? (size_t)(eol - p) : strlen(p);
                if (rlen > 0) {
                    const char *t1 = (const char *)memchr(p, '\t', rlen);
                    int idx_val = -1;
                    char title_buf[256] = "";
                    char page_buf[64] = "";
                    if (t1) {
                        size_t l1 = (size_t)(t1 - p);
                        char idx_buf[24];
                        if (l1 >= sizeof(idx_buf)) l1 = sizeof(idx_buf) - 1;
                        memcpy(idx_buf, p, l1);
                        idx_buf[l1] = '\0';
                        idx_val = atoi(idx_buf);

                        const char *rest = t1 + 1;
                        size_t rest_len = rlen - (l1 + 1);
                        const char *t2 = (const char *)memchr(rest, '\t', rest_len);
                        if (t2) {
                            size_t lt = (size_t)(t2 - rest);
                            if (lt >= sizeof(title_buf)) lt = sizeof(title_buf) - 1;
                            memcpy(title_buf, rest, lt);
                            title_buf[lt] = '\0';
                            size_t lp = rest_len - (lt + 1);
                            if (lp >= sizeof(page_buf)) lp = sizeof(page_buf) - 1;
                            memcpy(page_buf, t2 + 1, lp);
                            page_buf[lp] = '\0';
                        } else {
                            if (rest_len >= sizeof(title_buf)) rest_len = sizeof(title_buf) - 1;
                            memcpy(title_buf, rest, rest_len);
                            title_buf[rest_len] = '\0';
                        }
                    } else {
                        size_t lt = rlen < sizeof(title_buf) - 1 ? rlen : sizeof(title_buf) - 1;
                        memcpy(title_buf, p, lt);
                        title_buf[lt] = '\0';
                    }

                    int rx = cx + 14;
                    int rw = cw - 28;
                    if (idx_val < 0 && (x->modal_mode == 3 || x->modal_mode == 4)) {
                        /* Compact uppercase muted section header (non-clickable) */
                        if (!first_row) {
                            body_y += 4;
                            set_rgba(cr, bar_line, 0.75);
                            cairo_rectangle(cr, rx, body_y, rw, 1);
                            cairo_fill(cr);
                            body_y += 4;
                        }
                        cairo_set_font_size(cr, 9.5);
                        set_rgb(cr, muted);
                        draw_text_clipped(cr, title_buf, rx + 2, body_y + 13.0, rw - 4, body_y, hdr_h);
                        body_y += hdr_h;
                    } else {
                        if (body_y + row_h > cy + ch - 6) break;
                        rounded_rect(cr, rx, body_y, rw, row_h - 4, 4.0);
                        set_rgb(cr, input_bg);
                        cairo_fill_preserve(cr);
                        set_rgba(cr, card_bd, 0.45);
                        cairo_set_line_width(cr, 1.0);
                        cairo_stroke(cr);

                        double max_tw = rw - 24;
                        if (page_buf[0]) {
                            cairo_set_font_size(cr, 10.5);
                            cairo_text_extents_t pext;
                            cairo_text_extents(cr, page_buf, &pext);
                            int bw = (int)pext.width + 14;
                            if (bw < 38) bw = 38;
                            int bx = rx + rw - bw - 8;
                            int by = body_y + 4;
                            int bh = row_h - 12;
                            rounded_rect(cr, bx, by, bw, bh, 3.0);
                            set_rgb(cr, badge_bg);
                            cairo_fill(cr);
                            set_rgb(cr, accent);
                            cairo_move_to(cr, bx + (bw - pext.width) * 0.5, by + bh * 0.5 + 3.5);
                            cairo_show_text(cr, page_buf);
                            max_tw = bx - (rx + 12) - 8;
                        }

                        cairo_set_font_size(cr, (x->modal_mode == 3) ? 11.5 : 12.0);
                        set_rgb(cr, fg);
                        draw_text_clipped(cr, title_buf, rx + 12, body_y + (row_h - 4) * 0.5 + 4.0, max_tw, body_y, row_h - 4);

                        if (idx_val >= 0) {
                            add_btn_ev(x, rx, body_y, rw, row_h - 4, row_ev, idx_val);
                        }
                        body_y += row_h;
                    }
                    first_row = 0;
                }
                if (!eol) break;
                p = eol + 1;
            }
        }
    } else if (x->modal_mode == 2) {
        /* Help modal: crisp 2-column keyboard shortcut table */
        static const struct { const char *key; const char *desc; } shortcuts[] = {
            { "\xE2\x86\x90/\xE2\x86\x92/j/k", "p\xC3\xA1ginas" },
            { ":",           "ir a p\xC3\xA1g." },
            { "/",           "buscar FTS5" },
            { "n/N",         "coincidencia" },
            { "c",           "autocrop" },
            { "t",           "tema" },
            { "S",           "doble p\xC3\xA1g." },
            { "Ctrl+B",      "panel" },
            { "Ctrl+L",      "biblioteca" },
            { "a",           "agente Lux" },
            { "p",           "voz" },
            { "Z",           "foco" },
            { "q/Esc",       "salir" }
        };
        const int n = (int)(sizeof(shortcuts) / sizeof(shortcuts[0]));
        const int rows_per_col = (n + 1) / 2;
        const int col_w = (cw - 48) / 2;
        const int row_h = 34;

        for (int i = 0; i < n; i++) {
            int col = i / rows_per_col;
            int row = i % rows_per_col;
            int rx = cx + 18 + col * (col_w + 12);
            int ry = body_y + 4 + row * row_h;
            if (ry + row_h > cy + ch - 8) continue;

            cairo_set_font_size(cr, 11.0);
            cairo_text_extents_t kext;
            cairo_text_extents(cr, shortcuts[i].key, &kext);
            int kw = (int)kext.width + 14;
            if (kw < 44) kw = 44;

            rounded_rect(cr, rx, ry + 4, kw, 22, 4.0);
            set_rgb(cr, badge_bg);
            cairo_fill_preserve(cr);
            set_rgba(cr, card_bd, 0.7);
            cairo_set_line_width(cr, 1.0);
            cairo_stroke(cr);

            set_rgb(cr, accent);
            cairo_move_to(cr, rx + (kw - kext.width) * 0.5, ry + 19.0);
            cairo_show_text(cr, shortcuts[i].key);

            cairo_set_font_size(cr, 12.0);
            set_rgb(cr, fg);
            draw_text_clipped(cr, shortcuts[i].desc, rx + kw + 10, ry + 19.0, col_w - kw - 12, ry, 28);
        }
    }

    cairo_restore(cr);
}

void lux_x11_set_overlay(
    void *raw,
    int32_t sidebar_open,
    int32_t sidebar_tab,
    const char *sidebar_title,
    const char *sidebar_lines,
    int32_t modal_mode,
    const char *modal_title,
    const char *modal_lines,
    int32_t is_playing,
    int32_t spread_mode
) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x) return;
    x->sidebar_open = sidebar_open ? 1 : 0;
    x->sidebar_tab = (sidebar_tab >= 0 && sidebar_tab <= 2) ? sidebar_tab : 0;
    free(x->sidebar_title); x->sidebar_title = lux_strdup(sidebar_title);
    free(x->sidebar_lines); x->sidebar_lines = lux_strdup(sidebar_lines);
    x->modal_mode = modal_mode;
    free(x->modal_title); x->modal_title = lux_strdup(modal_title);
    free(x->modal_lines); x->modal_lines = lux_strdup(modal_lines);
    x->is_playing = (is_playing & 1) ? 1 : 0;
    x->is_recording = (is_playing & 2) ? 1 : 0;
    x->sel_open = (is_playing & 4) ? 1 : 0;
    x->spread_mode = spread_mode ? 1 : 0;
}

void lux_x11_close(void *raw) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x) return;
    free(x->sidebar_title);
    free(x->sidebar_lines);
    free(x->modal_title);
    free(x->modal_lines);
    if (x->wl) {
        lux_wl_close(x->wl);
        x->wl = NULL;
    }
    free_shm(x);
    if (!x->fb_is_shm && x->fb) free(x->fb);
    if (x->dpy) {
        if (x->gc) XFreeGC(x->dpy, x->gc);
        if (x->win) XDestroyWindow(x->dpy, x->win);
        XCloseDisplay(x->dpy);
    }
    free(x);
}

void lux_x11_set_title(void *raw, const char *title) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x || !title) return;
    if (x->wl) {
        lux_wl_set_title(x->wl, title);
        return;
    }
    if (!x->dpy || !x->win) return;
    XStoreName(x->dpy, x->win, title);
    XFlush(x->dpy);
}

void lux_x11_set_text_mode(void *raw, int32_t enabled) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x) return;
    x->text_mode = enabled ? 1 : 0;
    if (x->wl) {
        lux_wl_set_text_mode(x->wl, enabled);
    }
}

void lux_x11_get_size(void *raw, int32_t *out_w, int32_t *out_h) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x) return;
    if (x->wl) {
        lux_wl_get_size(x->wl, &x->win_w, &x->win_h);
    } else if (x->dpy && x->win) {
        Window root_ret;
        int rx_ret = 0, ry_ret = 0;
        unsigned int gw = 0, gh = 0, bw = 0, dep = 0;
        if (XGetGeometry(x->dpy, x->win, &root_ret, &rx_ret, &ry_ret, &gw, &gh, &bw, &dep)) {
            if ((int32_t)gw > 0 && (int32_t)gh > 0) {
                x->win_w = (int32_t)gw;
                x->win_h = (int32_t)gh;
            }
        }
    }
    if (out_w) *out_w = x->win_w;
    if (out_h) *out_h = x->win_h;
}

int32_t lux_x11_present_focus(
    void *raw,
    const uint8_t *bgra,
    int32_t img_w,
    int32_t img_h,
    const float *crop4,
    int32_t theme,
    int32_t progress_permille,
    int32_t show_top,
    const char *top_text,
    int32_t show_bottom,
    const char *bottom_text,
    const char *toast_text,
    const float *hl_rects,
    int32_t hl_count,
    const float *ann_rects,
    int32_t ann_count
) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x || (!x->wl && (!x->dpy || !x->win)) || x->win_w < 16 || x->win_h < 16) return 0;

    int32_t ww = x->win_w;
    int32_t wh = x->win_h;
    if (!ensure_fb_for_size(x, ww, wh)) return 0;

    /* Exact Lux Tokyo Night palette */
    uint32_t canvas_bg = theme == 1 ? 0xf5f2e9u : (theme == 2 ? 0x0e0e10u : 0x1a1b26u);
    uint32_t bar_bg    = theme == 1 ? 0xe9e4d6u : 0x24283bu;
    uint32_t bar_line  = theme == 1 ? 0xd4cbb6u : 0x2f3549u;
    uint32_t input_bg  = theme == 1 ? 0xf8f5ecu : 0x1f2335u;
    uint32_t input_bd  = theme == 1 ? 0xc8bfa8u : 0x414868u;
    uint32_t badge_bg  = theme == 1 ? 0xdfd7c5u : 0x292e42u;
    uint32_t fg        = theme == 1 ? 0x2c251au : 0xe6eaf5u;
    uint32_t muted     = theme == 1 ? 0x6f6452u : 0x9aa5ceu;
    uint32_t accent    = theme == 1 ? 0x8c6d1fu : 0x7aa2f7u;
    uint32_t accent_fg = theme == 1 ? 0xfdfaf2u : 0x1a1b26u;

    float c4[4] = {0.0f, 0.0f, 1.0f, 1.0f};
    if (crop4 && crop4[2] > 0.001f && crop4[3] > 0.001f) {
        c4[0] = crop4[0]; c4[1] = crop4[1]; c4[2] = crop4[2]; c4[3] = crop4[3];
    }

    int32_t top_off = show_top ? (LUX_TOP_H + LUX_PROG_H) : LUX_PROG_H;
    int32_t bot_off = show_bottom ? LUX_BOT_H : 0;
    int32_t side_w = x->sidebar_open ? LUX_SIDEBAR_W : 0;
    int32_t stage_w = ww - side_w;
    if (stage_w < 32) stage_w = 32;
    int32_t stage_h = wh - top_off - bot_off;
    if (stage_h < 32) stage_h = 32;

    int32_t dst_x = (stage_w - img_w) / 2;
    int32_t dst_y = top_off + (stage_h - img_h) / 2;
    if (dst_y < top_off + 12 && img_h < stage_h) dst_y = top_off + 12;

    x->last_dst_x = dst_x;
    x->last_dst_y = dst_y;
    x->last_img_w = img_w;
    x->last_img_h = img_h;
    x->last_stage_w = stage_w;
    memcpy(x->last_crop4, c4, sizeof(c4));
    x->last_theme = theme;
    x->last_progress = progress_permille;
    x->last_show_top = show_top;
    x->last_show_bot = show_bottom;
    x->btn_count = 0;
    int add_chrome_hits = (x->modal_mode == 0);

    cairo_surface_t *surf = cairo_image_surface_create_for_data(
        x->fb, CAIRO_FORMAT_ARGB32, ww, wh, ww * 4
    );
    cairo_t *cr = cairo_create(surf);

    /* 1. Canvas background */
    set_rgb(cr, canvas_bg);
    cairo_paint(cr);

    /* 2. Floating PDF sheet with 4 fast linear-gradient shadow strips + subtle corners */
    if (bgra && img_w > 0 && img_h > 0) {
        const double sh = 10.0;
        const double sa = theme == 1 ? 0.18 : 0.42;
        const double sa_side = sa * 0.72;
        const double sa_top = sa * 0.50;
        cairo_pattern_t *pat;

        /* Top strip */
        pat = cairo_pattern_create_linear(0, dst_y - sh, 0, dst_y);
        cairo_pattern_add_color_stop_rgba(pat, 0.0, 0.0, 0.0, 0.0, 0.0);
        cairo_pattern_add_color_stop_rgba(pat, 1.0, 0.0, 0.0, 0.0, sa_top);
        cairo_set_source(cr, pat);
        cairo_rectangle(cr, dst_x, dst_y - sh, img_w, sh);
        cairo_fill(cr);
        cairo_pattern_destroy(pat);

        /* Bottom strip */
        pat = cairo_pattern_create_linear(0, dst_y + img_h, 0, dst_y + img_h + sh);
        cairo_pattern_add_color_stop_rgba(pat, 0.0, 0.0, 0.0, 0.0, sa);
        cairo_pattern_add_color_stop_rgba(pat, 1.0, 0.0, 0.0, 0.0, 0.0);
        cairo_set_source(cr, pat);
        cairo_rectangle(cr, dst_x, dst_y + img_h, img_w, sh);
        cairo_fill(cr);
        cairo_pattern_destroy(pat);

        /* Left strip */
        pat = cairo_pattern_create_linear(dst_x - sh, 0, dst_x, 0);
        cairo_pattern_add_color_stop_rgba(pat, 0.0, 0.0, 0.0, 0.0, 0.0);
        cairo_pattern_add_color_stop_rgba(pat, 1.0, 0.0, 0.0, 0.0, sa_side);
        cairo_set_source(cr, pat);
        cairo_rectangle(cr, dst_x - sh, dst_y, sh, img_h);
        cairo_fill(cr);
        cairo_pattern_destroy(pat);

        /* Right strip */
        pat = cairo_pattern_create_linear(dst_x + img_w, 0, dst_x + img_w + sh, 0);
        cairo_pattern_add_color_stop_rgba(pat, 0.0, 0.0, 0.0, 0.0, sa_side);
        cairo_pattern_add_color_stop_rgba(pat, 1.0, 0.0, 0.0, 0.0, 0.0);
        cairo_set_source(cr, pat);
        cairo_rectangle(cr, dst_x + img_w, dst_y, sh, img_h);
        cairo_fill(cr);
        cairo_pattern_destroy(pat);

        /* Subtle rounded corners */
        const double cx_arr[4] = { (double)dst_x, (double)(dst_x + img_w), (double)dst_x, (double)(dst_x + img_w) };
        const double cy_arr[4] = { (double)dst_y, (double)dst_y, (double)(dst_y + img_h), (double)(dst_y + img_h) };
        const double ca_arr[4] = { sa_top, sa_top, sa_side, sa_side };
        const double rx_arr[4] = { (double)dst_x - sh, (double)(dst_x + img_w), (double)dst_x - sh, (double)(dst_x + img_w) };
        const double ry_arr[4] = { (double)dst_y - sh, (double)dst_y - sh, (double)(dst_y + img_h), (double)(dst_y + img_h) };
        for (int i = 0; i < 4; i++) {
            pat = cairo_pattern_create_radial(cx_arr[i], cy_arr[i], 0.0, cx_arr[i], cy_arr[i], sh);
            cairo_pattern_add_color_stop_rgba(pat, 0.0, 0.0, 0.0, 0.0, ca_arr[i]);
            cairo_pattern_add_color_stop_rgba(pat, 1.0, 0.0, 0.0, 0.0, 0.0);
            cairo_set_source(cr, pat);
            cairo_rectangle(cr, rx_arr[i], ry_arr[i], sh, sh);
            cairo_fill(cr);
            cairo_pattern_destroy(pat);
        }

        /* Blit page BGRA pixels cleanly onto fb (clipped to stage) */
        cairo_surface_flush(surf);
        int32_t sx0 = dst_x < 0 ? -dst_x : 0;
        int32_t sy0 = dst_y < top_off ? (top_off - dst_y) : 0;
        int32_t copy_w = img_w - sx0;
        if (dst_x + sx0 + copy_w > stage_w) copy_w = stage_w - (dst_x + sx0);
        int32_t max_y = wh - bot_off;
        int32_t copy_h = img_h - sy0;
        if (dst_y + sy0 + copy_h > max_y) copy_h = max_y - (dst_y + sy0);
        if (copy_w > 0 && copy_h > 0) {
            for (int32_t row = 0; row < copy_h; row++) {
                memcpy(
                    x->fb + ((size_t)(dst_y + sy0 + row) * (size_t)ww + (size_t)(dst_x + sx0)) * 4,
                    bgra + ((size_t)(sy0 + row) * (size_t)img_w + (size_t)sx0) * 4,
                    (size_t)copy_w * 4
                );
            }
        }
        cairo_surface_mark_dirty(surf);

        /* Subtle 1px sheet border */
        cairo_save(cr);
        cairo_rectangle(cr, 0, top_off, stage_w, stage_h);
        cairo_clip(cr);
        cairo_rectangle(cr, dst_x + 0.5, dst_y + 0.5, img_w - 1.0, img_h - 1.0);
        set_rgba(cr, theme == 1 ? 0xc2b8a3u : 0x3b4261u, 0.45);
        cairo_set_line_width(cr, 1.0);
        cairo_stroke(cr);

        /* 3. Translucent anti-aliased highlights (crop4-projected!) */
        draw_highlights_cairo(cr, ann_rects, ann_count, dst_x, dst_y, img_w, img_h, c4, 0x9ece6au, 0.26, 0x9ece6au);
        if (x->sel_open && hl_rects && hl_count > 0) {
            draw_highlights_cairo(cr, hl_rects, hl_count, dst_x, dst_y, img_w, img_h, c4, 0x7aa2f7u, 0.26, 0x7aa2f7u);
        } else {
            draw_highlights_cairo(cr, hl_rects, hl_count, dst_x, dst_y, img_w, img_h, c4, 0xffd60au, 0.28, 0xffd60au);
        }
        if (x->dragging) {
            int dx0 = x->drag_x0 < x->drag_x1 ? x->drag_x0 : x->drag_x1;
            int dy0 = x->drag_y0 < x->drag_y1 ? x->drag_y0 : x->drag_y1;
            int dw = abs(x->drag_x1 - x->drag_x0);
            int dh = abs(x->drag_y1 - x->drag_y0);
            if (dw > 2 && dh > 2) {
                set_rgba(cr, 0x7aa2f7u, 0.24);
                cairo_rectangle(cr, dx0, dy0, dw, dh);
                cairo_fill_preserve(cr);
                set_rgba(cr, 0x7aa2f7u, 0.85);
                cairo_set_line_width(cr, 1.0);
                cairo_stroke(cr);
            }
        }
        cairo_restore(cr);
    }

    /* Lazy Fontconfig: skip cold-init entirely in pure Focus Mode */
    if (show_top || show_bottom || (toast_text && toast_text[0]) || x->sidebar_open || x->modal_mode != 0 || x->sel_open) {
        cairo_select_font_face(cr, "Sans", CAIRO_FONT_SLANT_NORMAL, CAIRO_FONT_WEIGHT_NORMAL);
    }

    /* 3b. Right Study Sidebar (280px wide when sidebar_open != 0) */
    if (x->sidebar_open && ww > LUX_SIDEBAR_W + 40) {
        draw_sidebar(
            x, cr, ww - LUX_SIDEBAR_W, top_off, LUX_SIDEBAR_W, stage_h,
            theme, bar_line, input_bg, input_bd, badge_bg, fg, muted, accent
        );
    }

    /* 4. Full-width Lux Top Bar (44px) */
    if (show_top) {
        char title_tok[160];
        char page_tok[48];
        extract_page_token(top_text, title_tok, sizeof(title_tok), page_tok, sizeof(page_tok));

        set_rgb(cr, bar_bg);
        cairo_rectangle(cr, 0, 0, ww, LUX_TOP_H);
        cairo_fill(cr);

        set_rgb(cr, bar_line);
        cairo_rectangle(cr, 0, LUX_TOP_H - 1, ww, 1);
        cairo_fill(cr);

        double cy = LUX_TOP_H * 0.5;
        /* Left icon buttons: Library, Crop, Theme */
        draw_icon_library(cr, 24, cy, fg);
        if (add_chrome_hits) add_btn(x, 8, 6, 32, 32, 19); /* Ctrl+L Library */

        draw_icon_crop(cr, 58, cy, strstr(top_text ? top_text : "", "Crop") ? accent : fg);
        if (add_chrome_hits) add_btn(x, 42, 6, 32, 32, 8);

        draw_icon_theme(cr, 92, cy, fg);
        if (add_chrome_hits) add_btn(x, 76, 6, 32, 32, 14);

        /* Center title when window is wide enough */
        if (ww >= 680 && title_tok[0]) {
            cairo_set_font_size(cr, 12.5);
            cairo_text_extents_t ext;
            cairo_text_extents(cr, title_tok, &ext);
            set_rgb(cr, fg);
            cairo_move_to(cr, (ww - ext.width) * 0.5, cy + 4.5);
            cairo_show_text(cr, title_tok);
        }

        /* Right cluster: Zoom-, Zoom+, <, page, >, Spread, Play/Pause (accent), Sidebar */
        int rx = ww - 12;
        rx -= 30;
        draw_icon_sidebar(cr, rx + 15, cy, x->sidebar_open ? accent : fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 30, 32, 23); /* Ctrl+B Sidebar */

        rx -= 36;
        draw_icon_play_btn(cr, rx + 2, 6, 30, 32, x->is_playing, accent, accent_fg, badge_bg, input_bd, fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 34, 32, 17); /* Play/Pause */

        rx -= 32;
        draw_icon_spread(cr, rx + 15, cy, x->spread_mode ? accent : fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 30, 32, 18); /* Spread S */

        rx -= 30;
        draw_icon_chevron(cr, rx + 15, cy, 1, fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 28, 32, 1);

        /* Page counter (shows inline "Ir a: <typed>" pill when typing goto command) */
        int is_goto_inline = (x->text_mode && bottom_text && strncmp(bottom_text, ": ", 2) == 0);
        char goto_lbl[96];
        const char *plbl = page_tok[0] ? page_tok : "1/1";
        if (is_goto_inline) {
            snprintf(goto_lbl, sizeof(goto_lbl), "Ir a: %s", bottom_text + 2);
            plbl = goto_lbl;
        }
        cairo_set_font_size(cr, 11.5);
        cairo_text_extents_t pext;
        cairo_text_extents(cr, plbl, &pext);
        int pw_box = (int)pext.width + (is_goto_inline ? 22 : 18);
        if (pw_box < (is_goto_inline ? 64 : 44)) pw_box = is_goto_inline ? 64 : 44;
        rx -= pw_box;
        if (is_goto_inline) {
            rounded_rect(cr, rx + 1, 9, pw_box - 2, 26, 4.0);
            set_rgb(cr, badge_bg);
            cairo_fill_preserve(cr);
            set_rgb(cr, accent);
            cairo_set_line_width(cr, 1.5);
            cairo_stroke(cr);
        }
        set_rgb(cr, is_goto_inline ? accent : fg);
        cairo_move_to(cr, rx + (pw_box - pext.width) * 0.5, cy + 4.0);
        cairo_show_text(cr, plbl);
        if (add_chrome_hits) add_btn(x, rx, 6, pw_box, 32, 11); /* Click page counter -> IR A (:) */

        rx -= 28;
        draw_icon_chevron(cr, rx + 14, cy, -1, fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 28, 32, 2);

        rx -= 34;
        draw_icon_zoom(cr, rx + 16, cy, 1, fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 30, 32, 5);

        rx -= 32;
        draw_icon_zoom(cr, rx + 16, cy, 0, fg);
        if (add_chrome_hits) add_btn(x, rx, 6, 30, 32, 6);
    }

    /* 5. Signature Lux 2px progress bar directly below top bar (or top edge in pure Focus Mode) */
    int32_t prog_y = show_top ? LUX_TOP_H : 0;
    int32_t p_clamp = progress_permille < 0 ? 0 : (progress_permille > 1000 ? 1000 : progress_permille);
    set_rgb(cr, bar_line);
    cairo_rectangle(cr, 0, prog_y, ww, LUX_PROG_H);
    cairo_fill(cr);
    set_rgb(cr, accent);
    cairo_rectangle(cr, 0, prog_y, (ww * p_clamp) / 1000, LUX_PROG_H);
    cairo_fill(cr);

    /* 6. Toast / Agent reply card */
    if (toast_text && toast_text[0]) {
        cairo_set_font_size(cr, 12.5);
        int max_tw = ww - 80;
        if (max_tw > 620) max_tw = 620;
        if (max_tw < 220) max_tw = 220;

        /* Simple 1–4 line UTF-8 safe word wrap */
        char lines[4][128];
        int nlines = 0;
        const char *p = toast_text;
        while (*p && nlines < 4) {
            size_t len = 0;
            size_t last_sp = 0;
            while (p[len] && p[len] != '\n' && len + 4 < sizeof(lines[0])) {
                size_t cl = utf8_char_len(p + len);
                if (cl == 0 || len + cl >= sizeof(lines[0]) - 1) break;
                if (p[len] == ' ') last_sp = len;
                char tmp[128];
                memcpy(tmp, p, len + cl);
                tmp[len + cl] = '\0';
                cairo_text_extents_t ext;
                cairo_text_extents(cr, tmp, &ext);
                if (ext.width > max_tw - 28 && len > 0) {
                    if (last_sp > 0) len = last_sp;
                    break;
                }
                len += cl;
            }
            if (len == 0 && p[0]) len = utf8_char_len(p);
            if (len >= sizeof(lines[0])) len = sizeof(lines[0]) - 1;
            memcpy(lines[nlines], p, len);
            lines[nlines][len] = '\0';
            nlines++;
            p += len;
            while (*p == ' ' || *p == '\n') p++;
        }

        double tw = 0;
        for (int i = 0; i < nlines; i++) {
            cairo_text_extents_t ext;
            cairo_text_extents(cr, lines[i], &ext);
            if (ext.width > tw) tw = ext.width;
        }
        double card_w = tw + 34.0;
        double card_h = 18.0 + nlines * 19.0;
        double card_x = (ww - card_w) * 0.5;
        double card_y = wh - bot_off - card_h - 16.0;

        for (int s = 8; s >= 1; s--) {
            set_rgba(cr, 0x000000u, 0.045);
            rounded_rect(cr, card_x - s * 0.5, card_y - s * 0.5 + 2, card_w + s, card_h + s, 6.0);
            cairo_fill(cr);
        }
        rounded_rect(cr, card_x, card_y, card_w, card_h, 6.0);
        set_rgb(cr, bar_bg);
        cairo_fill_preserve(cr);
        set_rgb(cr, input_bd);
        cairo_set_line_width(cr, 1.0);
        cairo_stroke(cr);

        /* Left accent rail */
        rounded_rect(cr, card_x, card_y + 4, 3.0, card_h - 8, 1.5);
        set_rgb(cr, accent);
        cairo_fill(cr);

        set_rgb(cr, fg);
        for (int i = 0; i < nlines; i++) {
            cairo_move_to(cr, card_x + 16.0, card_y + 21.0 + i * 19.0);
            cairo_show_text(cr, lines[i]);
        }
    }

    /* 7. Full-width Lux Bottom Bar (48px) */
    if (show_bottom) {
        int by = wh - LUX_BOT_H;
        double bcy = by + LUX_BOT_H * 0.5;

        set_rgb(cr, bar_bg);
        cairo_rectangle(cr, 0, by, ww, LUX_BOT_H);
        cairo_fill(cr);
        set_rgb(cr, bar_line);
        cairo_rectangle(cr, 0, by, ww, 1);
        cairo_fill(cr);

        /* Left Vim mode badge */
        const char *mode_lbl = "NORMAL";
        const char *in_txt = bottom_text ? bottom_text : "";
        int is_input = 0;
        if (x->text_mode && strncmp(in_txt, "/ ", 2) == 0) {
            mode_lbl = "BUSCAR"; is_input = 1; in_txt += 2;
        } else if (x->text_mode && strncmp(in_txt, ": ", 2) == 0) {
            mode_lbl = "IR A"; is_input = 1; in_txt += 2;
        } else if (x->text_mode && strncmp(in_txt, "Lux AI: ", 8) == 0) {
            mode_lbl = "LUX AI"; is_input = 1; in_txt += 8;
        }

        cairo_set_font_size(cr, 10.0);
        cairo_text_extents_t mext;
        cairo_text_extents(cr, mode_lbl, &mext);
        int bw = (int)mext.width + 16;
        if (bw < 58) bw = 58;
        rounded_rect(cr, 10, by + 12, bw, 24, 4.0);
        set_rgb(cr, badge_bg);
        cairo_fill_preserve(cr);
        set_rgb(cr, is_input ? accent : 0x565f89u);
        cairo_set_line_width(cr, 1.0);
        cairo_stroke(cr);

        set_rgb(cr, is_input ? accent : fg);
        cairo_move_to(cr, 10 + (bw - mext.width) * 0.5, bcy + 3.5);
        cairo_show_text(cr, mode_lbl);

        /* Right icon buttons: Chat, Mic, Send, Sliders (matching real Lux!) */
        int right_w = 136;
        int ix = ww - right_w + 8;
        draw_icon_chat(cr, ix + 14, bcy, fg);
        if (add_chrome_hits) add_btn(x, ix, by + 8, 30, 32, 28); /* Open Agent panel + focus LUX AI */
        ix += 32;
        draw_icon_mic(cr, ix + 14, bcy, x->is_recording ? 0xf7768eu : muted);
        if (add_chrome_hits) add_btn(x, ix, by + 8, 30, 32, 26); /* Voice dictation toggle */
        ix += 32;
        draw_icon_send(cr, ix + 14, bcy, is_input ? accent : fg);
        if (add_chrome_hits) add_btn(x, ix, by + 8, 30, 32, 25); /* Send LUX AI prompt */
        ix += 32;
        draw_icon_sliders(cr, ix + 14, bcy, fg);
        if (add_chrome_hits) add_btn(x, ix, by + 8, 30, 32, 27); /* Open Settings modal */

        /* Wide rounded input box */
        int inp_x = 10 + bw + 8;
        int inp_w = ww - right_w - inp_x - 4;
        if (inp_w > 60) {
            rounded_rect(cr, inp_x, by + 8, inp_w, 32, 4.0);
            set_rgb(cr, input_bg);
            cairo_fill_preserve(cr);
            set_rgb(cr, is_input ? accent : input_bd);
            cairo_set_line_width(cr, is_input ? 1.5 : 1.0);
            cairo_stroke(cr);

            if (add_chrome_hits) add_btn(x, inp_x, by + 8, inp_w, 32, 16);

            cairo_save(cr);
            cairo_rectangle(cr, inp_x + 10, by + 8, inp_w - 20, 32);
            cairo_clip(cr);
            cairo_set_font_size(cr, 12.5);
            char clean_txt[1024];
            size_t clen = 0;
            size_t caret_byte = (size_t)-1;
            if (is_input && in_txt[0]) {
                for (size_t si = 0; in_txt[si] && clen + 1 < sizeof(clean_txt); si++) {
                    if (in_txt[si] == '\x1f') {
                        caret_byte = clen;
                    } else {
                        clean_txt[clen++] = in_txt[si];
                    }
                }
            }
            clean_txt[clen] = '\0';
            if (caret_byte == (size_t)-1) caret_byte = clen;

            double caret_x = 0.0;
            if (is_input && caret_byte > 0) {
                char pre[1024];
                size_t pn = caret_byte < sizeof(pre) - 1 ? caret_byte : sizeof(pre) - 1;
                memcpy(pre, clean_txt, pn);
                pre[pn] = '\0';
                cairo_text_extents_t pext;
                cairo_text_extents(cr, pre, &pext);
                caret_x = pext.x_advance;
            }
            double vis_w = (double)(inp_w - 28);
            double scroll_x = 0.0;
            if (is_input && vis_w > 10.0 && caret_x > vis_w) {
                scroll_x = caret_x - vis_w;
            }

            const char *disp = (clean_txt[0] || is_input) ? clean_txt : "Escribí una pregunta o comando…";
            set_rgb(cr, is_input ? fg : muted);
            cairo_move_to(cr, inp_x + 12 - scroll_x, bcy + 4.5);
            cairo_show_text(cr, disp);
            if (is_input) {
                set_rgb(cr, accent);
                cairo_rectangle(cr, inp_x + 13 + caret_x - scroll_x, bcy - 7, 1.5, 15);
                cairo_fill(cr);
            }
            cairo_restore(cr);
        }
    }

    /* 7b. Floating selection toolbar (local actions + robot agent presets) */
    if (x->sel_open && hl_rects && hl_count > 0 && img_w > 0 && img_h > 0) {
        double min_x = 1e9, min_y = 1e9, max_x = -1e9, max_y = -1e9;
        float cx_c = c4[0], cy_c = c4[1], cw_c = c4[2], ch_c = c4[3];
        if (cw_c <= 0.001f || ch_c <= 0.001f) { cx_c = 0.0f; cy_c = 0.0f; cw_c = 1.0f; ch_c = 1.0f; }
        int any_rect = 0;
        for (int32_t i = 0; i < hl_count; i++) {
            float x0 = clampf((hl_rects[i * 4 + 0] - cx_c) / cw_c, 0.0f, 1.0f);
            float y0 = clampf((hl_rects[i * 4 + 1] - cy_c) / ch_c, 0.0f, 1.0f);
            float x1 = clampf((hl_rects[i * 4 + 2] - cx_c) / cw_c, 0.0f, 1.0f);
            float y1 = clampf((hl_rects[i * 4 + 3] - cy_c) / ch_c, 0.0f, 1.0f);
            double rx0 = dst_x + x0 * img_w;
            double ry0 = dst_y + y0 * img_h;
            double rx1 = dst_x + x1 * img_w;
            double ry1 = dst_y + y1 * img_h;
            if (rx0 < min_x) min_x = rx0;
            if (ry0 < min_y) min_y = ry0;
            if (rx1 > max_x) max_x = rx1;
            if (ry1 > max_y) max_y = ry1;
            any_rect = 1;
        }
        if (any_rect) {
            static const char *const sel_labels[8] = {
                "Subrayar", "Copiar", "Definir", "Wiki",
                "Traducir", "En simple", "Deep", "Wiki"
            };
            double font_sz = 11.5;
            double pad_x = 10.0;
            double icon_w = 15.0;
            double sep_w = 9.0;
            double gap = 2.0;
            double outer_pad = 6.0;
            double btn_w[8];
            double total_w = 0.0;
            double max_tb_w = (double)(stage_w - 16);
            if (max_tb_w < 120.0) max_tb_w = 120.0;

            for (int attempt = 0; attempt < 3; attempt++) {
                cairo_set_font_size(cr, font_sz);
                total_w = outer_pad * 2.0 + sep_w + gap * 7.0;
                for (int i = 0; i < 8; i++) {
                    cairo_text_extents_t ext;
                    cairo_text_extents(cr, sel_labels[i], &ext);
                    double iw = (i >= 4) ? icon_w : 0.0;
                    btn_w[i] = pad_x * 2.0 + iw + ext.width;
                    total_w += btn_w[i];
                }
                if (total_w <= max_tb_w) break;
                font_sz -= 1.25;
                pad_x -= 2.5;
                if (pad_x < 4.0) pad_x = 4.0;
                icon_w = 12.0;
                sep_w = 5.0;
                gap = 1.0;
                outer_pad = 4.0;
            }

            double tb_h = 34.0;
            double tb_w = total_w;
            if (tb_w > max_tb_w) tb_w = max_tb_w;
            double mid_x = (min_x + max_x) * 0.5;
            double min_tx = 8.0;
            double max_tx = (double)(stage_w - 8) - tb_w;
            if ((double)img_w >= tb_w + 16.0) {
                double p_min = (double)dst_x + 8.0;
                double p_max = (double)(dst_x + img_w) - 8.0 - tb_w;
                if (p_min > min_tx) min_tx = p_min;
                if (p_max < max_tx) max_tx = p_max;
            }
            if (max_tx < min_tx) max_tx = min_tx;
            double tx = mid_x - tb_w * 0.5;
            if (tx < min_tx) tx = min_tx;
            if (tx > max_tx) tx = max_tx;

            double ty = min_y - 42.0;
            if (ty < (double)(top_off + 6)) {
                ty = max_y + 10.0;
            }
            if (ty + tb_h > (double)(wh - bot_off - 6)) {
                ty = (double)(wh - bot_off - 6) - tb_h;
            }
            if (ty < (double)(top_off + 6)) {
                ty = (double)(top_off + 6);
            }

            /* Soft shadow */
            for (int s = 8; s >= 1; s--) {
                set_rgba(cr, 0x000000u, 0.045);
                rounded_rect(cr, tx - s * 0.5, ty - s * 0.5 + 2.0, tb_w + s, tb_h + s, 6.0);
                cairo_fill(cr);
            }
            rounded_rect(cr, tx, ty, tb_w, tb_h, 6.0);
            set_rgb(cr, bar_bg);
            cairo_fill_preserve(cr);
            set_rgb(cr, input_bd);
            cairo_set_line_width(cr, 1.0);
            cairo_stroke(cr);

            cairo_set_font_size(cr, font_sz);
            double bx = tx + outer_pad;
            double b_top = ty + 4.0;
            double b_h = tb_h - 8.0;
            for (int i = 0; i < 8; i++) {
                if (i == 4) {
                    double sx_sep = bx + sep_w * 0.5;
                    set_rgb(cr, bar_line);
                    cairo_rectangle(cr, sx_sep, ty + 7.0, 1.0, tb_h - 14.0);
                    cairo_fill(cr);
                    bx += sep_w;
                }
                double bw_i = btn_w[i];
                rounded_rect(cr, bx, b_top, bw_i, b_h, 4.0);
                set_rgba(cr, (i >= 4) ? accent : fg, (i >= 4) ? (theme == 1 ? 0.10 : 0.12) : 0.05);
                cairo_fill(cr);

                cairo_text_extents_t ext;
                cairo_text_extents(cr, sel_labels[i], &ext);
                double content_w = ext.width + ((i >= 4) ? icon_w : 0.0);
                double cx_start = bx + (bw_i - content_w) * 0.5;
                if (i >= 4) {
                    draw_icon_robot(cr, cx_start + 5.5, ty + tb_h * 0.5, accent);
                    cx_start += icon_w;
                }
                set_rgb(cr, (i >= 4) ? accent : fg);
                cairo_move_to(cr, cx_start, ty + tb_h * 0.5 + 4.0);
                cairo_show_text(cr, sel_labels[i]);

                if (add_chrome_hits) {
                    add_btn_ev(x, (int)bx, (int)ty, (int)bw_i, (int)tb_h, 12, i);
                }
                bx += bw_i + gap;
            }
        }
    }

    /* 8. Centered Library (1), Help (2), Settings (3), or Model Picker (4) Modal */
    if (x->modal_mode == 1 || x->modal_mode == 2 || x->modal_mode == 3 || x->modal_mode == 4) {
        draw_modal(x, cr, ww, wh, theme, bar_line, input_bg, badge_bg, fg, muted, accent);
    }

    cairo_destroy(cr);
    cairo_surface_flush(surf);
    cairo_surface_destroy(surf);

    /* Present via native Wayland wl_shm, or MIT-SHM / XPutImage on X11 */
    if (x->wl) {
        return lux_wl_commit_argb(x->wl, x->fb, ww, wh);
    }
    if (!x->mapped) {
        XMapWindow(x->dpy, x->win);
        x->mapped = 1;
    }
    if (x->shm_ok && x->shm_img) {
        XShmPutImage(
            x->dpy, x->win, x->gc, x->shm_img,
            0, 0, 0, 0, (unsigned int)ww, (unsigned int)wh, False
        );
    } else {
        Visual *vis = DefaultVisual(x->dpy, x->screen);
        XImage *img = XCreateImage(
            x->dpy, vis, (unsigned int)x->depth, ZPixmap, 0,
            (char *)x->fb, (unsigned int)ww, (unsigned int)wh,
            32, ww * 4
        );
        if (!img) return 0;
        XPutImage(x->dpy, x->win, x->gc, img, 0, 0, 0, 0, (unsigned int)ww, (unsigned int)wh);
        img->data = NULL;
        XDestroyImage(img);
    }
    XSync(x->dpy, False);
    return 1;
}

static int32_t handle_left_press(LuxX11 *x, int mx, int my, int32_t *out_a) {
    for (int i = 0; i < x->btn_count; i++) {
        LuxBtn *b = &x->btns[i];
        if (mx >= b->x && mx <= b->x + b->w && my >= b->y && my <= b->y + b->h) {
            *out_a = b->action;
            return b->ev;
        }
    }
    if (x->modal_mode == 0 && mx < x->last_stage_w && x->last_img_w > 0 && x->last_img_h > 0) {
        x->dragging = 1;
        x->drag_x0 = x->drag_x1 = mx;
        x->drag_y0 = x->drag_y1 = my;
    }
    *out_a = 0;
    return 0;
}

static int32_t handle_left_release(
    LuxX11 *x, int mx, int my,
    int32_t *out_a, int32_t *out_b, int32_t *out_c, int32_t *out_d
) {
    *out_a = 0; *out_b = 0; *out_c = 0; *out_d = 0;
    if (!x->dragging) return 0;
    x->dragging = 0;
    x->drag_x1 = mx;
    x->drag_y1 = my;
    if (abs(x->drag_x1 - x->drag_x0) < 6 && abs(x->drag_y1 - x->drag_y0) < 6) return 1;
    if (x->last_img_w <= 0 || x->last_img_h <= 0) return 1;

    float nx0 = clampf((float)(x->drag_x0 - x->last_dst_x) / (float)x->last_img_w, 0.0f, 1.0f);
    float ny0 = clampf((float)(x->drag_y0 - x->last_dst_y) / (float)x->last_img_h, 0.0f, 1.0f);
    float nx1 = clampf((float)(x->drag_x1 - x->last_dst_x) / (float)x->last_img_w, 0.0f, 1.0f);
    float ny1 = clampf((float)(x->drag_y1 - x->last_dst_y) / (float)x->last_img_h, 0.0f, 1.0f);
    float cx = x->last_crop4[0], cy = x->last_crop4[1];
    float cw = x->last_crop4[2] > 0.001f ? x->last_crop4[2] : 1.0f;
    float ch = x->last_crop4[3] > 0.001f ? x->last_crop4[3] : 1.0f;
    *out_a = (int32_t)(clampf(cx + nx0 * cw, 0.0f, 1.0f) * 10000.0f + 0.5f);
    *out_b = (int32_t)(clampf(cy + ny0 * ch, 0.0f, 1.0f) * 10000.0f + 0.5f);
    *out_c = (int32_t)(clampf(cx + nx1 * cw, 0.0f, 1.0f) * 10000.0f + 0.5f);
    *out_d = (int32_t)(clampf(cy + ny1 * ch, 0.0f, 1.0f) * 10000.0f + 0.5f);
    return 6;
}

int32_t lux_x11_poll_event(void *raw, int32_t *out_a, int32_t *out_b, int32_t *out_c, int32_t *out_d) {
    LuxX11 *x = (LuxX11 *)raw;
    if (!x || !out_a || !out_b || !out_c || !out_d) return 4;
    *out_a = 0; *out_b = 0; *out_c = 0; *out_d = 0;

    if (x->wl) {
        int32_t ev = lux_wl_poll_event(x->wl, out_a, out_b, out_c, out_d);
        if (ev == 2) {
            x->win_w = *out_a;
            x->win_h = *out_b;
            return 2;
        }
        if (ev == LUX_WL_EV_BTN_PRESS) {
            int32_t mx = *out_a, my = *out_b;
            *out_b = 0;
            return handle_left_press(x, mx, my, out_a);
        }
        if (ev == LUX_WL_EV_BTN_RELEASE) {
            int32_t mx = *out_a, my = *out_b;
            return handle_left_release(x, mx, my, out_a, out_b, out_c, out_d);
        }
        if (ev == LUX_WL_EV_DRAG_MOTION) {
            if (x->dragging) {
                x->drag_x1 = *out_a;
                x->drag_y1 = *out_b;
                *out_a = 0; *out_b = 0;
                return 1;
            }
            *out_a = 0; *out_b = 0;
            return 0;
        }
        return ev;
    }

    if (!x->dpy) return 4;

    XEvent ev;
    XNextEvent(x->dpy, &ev);

    if (ev.type == Expose) {
        Window root_ret;
        int rx_ret = 0, ry_ret = 0;
        unsigned int gw = 0, gh = 0, bw = 0, dep = 0;
        if (XGetGeometry(x->dpy, x->win, &root_ret, &rx_ret, &ry_ret, &gw, &gh, &bw, &dep)) {
            if ((int32_t)gw > 0 && (int32_t)gh > 0 && ((int32_t)gw != x->win_w || (int32_t)gh != x->win_h)) {
                x->win_w = (int32_t)gw;
                x->win_h = (int32_t)gh;
                *out_a = x->win_w;
                *out_b = x->win_h;
                return 2;
            }
        }
        return ev.xexpose.count == 0 ? 1 : 0;
    }
    if (ev.type == ConfigureNotify) {
        /* Coalesce queued rapid animation resizes (e.g. Hyprland maximize/fullscreen) */
        XEvent next;
        while (XCheckTypedWindowEvent(x->dpy, x->win, ConfigureNotify, &next)) {
            ev = next;
        }
        int32_t nw = ev.xconfigure.width;
        int32_t nh = ev.xconfigure.height;
        if (nw > 0 && nh > 0 && (nw != x->win_w || nh != x->win_h)) {
            x->win_w = nw;
            x->win_h = nh;
            *out_a = nw;
            *out_b = nh;
            return 2;
        }
        return 0;
    }
    if (ev.type == LeaveNotify) {
        if (x->hover_top != 0 || x->hover_bot != 0) {
            x->hover_top = 0;
            x->hover_bot = 0;
            *out_a = 0;
            *out_b = 0;
            return 7;
        }
        return 0;
    }
    if (ev.type == ClientMessage) {
        return ((Atom)ev.xclient.data.l[0] == x->wm_delete) ? 4 : 0;
    }
    if (ev.type == MotionNotify) {
        if (ev.xmotion.x >= x->win_w || ev.xmotion.y >= x->win_h) {
            Window root_ret;
            int rx_ret = 0, ry_ret = 0;
            unsigned int gw = 0, gh = 0, bw = 0, dep = 0;
            if (XGetGeometry(x->dpy, x->win, &root_ret, &rx_ret, &ry_ret, &gw, &gh, &bw, &dep)) {
                if ((int32_t)gw > 0 && (int32_t)gh > 0 && ((int32_t)gw != x->win_w || (int32_t)gh != x->win_h)) {
                    x->win_w = (int32_t)gw;
                    x->win_h = (int32_t)gh;
                    *out_a = x->win_w;
                    *out_b = x->win_h;
                    return 2;
                }
            }
        }
        int my = ev.xmotion.y;
        int32_t nt = x->hover_top ? (my <= LUX_TOP_H + 20 ? 1 : 0) : (my <= LUX_EDGE_TOP ? 1 : 0);
        int32_t nb = x->hover_bot ? (my >= (x->win_h - LUX_BOT_H - 20) ? 1 : 0) : (my >= (x->win_h - LUX_EDGE_BOT) ? 1 : 0);
        if (x->dragging) {
            x->drag_x1 = ev.xmotion.x;
            x->drag_y1 = ev.xmotion.y;
            return 1;
        }
        if (nt != x->hover_top || nb != x->hover_bot) {
            x->hover_top = nt;
            x->hover_bot = nb;
            *out_a = nt;
            *out_b = nb;
            return 7;
        }
        return 0;
    }
    if (ev.type == ButtonPress) {
        if (ev.xbutton.button == Button4) { *out_a = 2; return 3; }
        if (ev.xbutton.button == Button5) { *out_a = 1; return 3; }
        if (ev.xbutton.button == Button1) {
            return handle_left_press(x, ev.xbutton.x, ev.xbutton.y, out_a);
        }
        return 0;
    }
    if (ev.type == ButtonRelease && ev.xbutton.button == Button1 && x->dragging) {
        return handle_left_release(x, ev.xbutton.x, ev.xbutton.y, out_a, out_b, out_c, out_d);
    }
    if (ev.type == KeyPress) {
        char buf[16];
        KeySym ks = 0;
        int len = XLookupString(&ev.xkey, buf, (int)sizeof(buf) - 1, &ks, NULL);
        int ctrl = (ev.xkey.state & ControlMask) != 0;
        if (x->text_mode) {
            if (ctrl && (ks == XK_BackSpace || ks == XK_w || ks == XK_W)) { *out_a = 23; return 5; }
            if (ctrl && ks == XK_Delete) { *out_a = 24; return 5; }
            if (ctrl && ks == XK_Left) { *out_a = 18; return 5; }
            if (ctrl && ks == XK_Right) { *out_a = 19; return 5; }
            if (ctrl && (ks == XK_v || ks == XK_V)) { *out_a = 22; return 5; }
            if (ctrl && (ks == XK_c || ks == XK_C)) { *out_a = 3; return 5; }
            if (ctrl && (ks == XK_u || ks == XK_U)) { *out_a = 21; return 5; }
            if (ks == XK_Home || (ctrl && (ks == XK_a || ks == XK_A))) { *out_a = 1; return 5; }
            if (ks == XK_End || (ctrl && (ks == XK_e || ks == XK_E))) { *out_a = 5; return 5; }
            if (ks == XK_Left) { *out_a = 2; return 5; }
            if (ks == XK_Right) { *out_a = 6; return 5; }
            if (ks == XK_Delete) { *out_a = 127; return 5; }
            if (ks == XK_Return || ks == XK_KP_Enter) { *out_a = 13; return 5; }
            if (ks == XK_BackSpace) { *out_a = 8; return 5; }
            if (ks == XK_Escape) { *out_a = 27; return 5; }
            if (len >= 1 && (unsigned char)buf[0] >= 32 && (unsigned char)buf[0] <= 126) {
                *out_a = (int32_t)(unsigned char)buf[0];
                return 5;
            }
            return 0;
        }
        int32_t code = 0;
        if (ctrl && (ks == XK_l || ks == XK_L)) code = 19;
        else if (ctrl && (ks == XK_b || ks == XK_B)) code = 23;
        else if (ks == XK_Next || ks == XK_Right || ks == XK_Down || ks == XK_space || ks == XK_j) code = 1;
        else if (ks == XK_Prior || ks == XK_Left || ks == XK_Up || ks == XK_k) code = 2;
        else if (ks == XK_Home || ks == XK_g) code = 3;
        else if (ks == XK_End || ks == XK_G) code = 4;
        else if (ks == XK_plus || ks == XK_equal || ks == XK_KP_Add) code = 5;
        else if (ks == XK_minus || ks == XK_KP_Subtract) code = 6;
        else if (ks == XK_0) code = 7;
        else if (ks == XK_c) code = 8;
        else if (ks == XK_Escape) code = 29;
        else if (ks == XK_q) code = 9;
        else if (ks == XK_slash) code = 10;
        else if (ks == XK_colon) code = 11;
        else if (ks == XK_n) code = 12;
        else if (ks == XK_N) code = 13;
        else if (ks == XK_t) code = 14;
        else if (ks == XK_z || ks == XK_Z) code = 15;
        else if (ks == XK_a) code = 16;
        else if (ks == XK_p || ks == XK_P) code = 17;
        else if (ks == XK_s || ks == XK_S) code = 18;
        else if (ks == XK_question) code = 24;
        if (code != 0) {
            *out_a = code;
            return 3;
        }
    }
    return 0;
}
