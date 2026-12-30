#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include <wayland-cursor.h>
#include <xkbcommon/xkbcommon.h>

#include "wayland_shim.h"
#include "xdg-shell-client-protocol.h"

#define LUX_WL_EVENT_CAP 64
#define LUX_WL_EDGE_TOP 48
#define LUX_WL_EDGE_BOT 48
#define LUX_WL_TOP_H 44
#define LUX_WL_BOT_H 48
#define LUX_WL_BTN_LEFT 0x110u

typedef struct {
    int32_t type;
    int32_t a;
    int32_t b;
    int32_t c;
    int32_t d;
} LuxWlEvent;

typedef struct LuxShmBuf {
    struct wl_buffer *buffer;
    struct wl_shm_pool *pool;
    uint8_t *data;
    size_t size;
    int fd;
    struct LuxWl *owner;
    struct LuxShmBuf *next;
} LuxShmBuf;

typedef struct LuxWl {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_compositor *compositor;
    uint32_t compositor_ver;
    struct wl_shm *shm;
    struct xdg_wm_base *wm_base;
    struct wl_seat *seat;
    uint32_t seat_ver;
    struct wl_keyboard *keyboard;
    struct wl_pointer *pointer;

    struct wl_surface *surface;
    struct xdg_surface *xdg_surface;
    struct xdg_toplevel *xdg_toplevel;

    struct xkb_context *xkb_ctx;
    struct xkb_keymap *xkb_keymap;
    struct xkb_state *xkb_state;

    struct wl_cursor_theme *cursor_theme;
    struct wl_surface *cursor_surface;

    int32_t default_w;
    int32_t default_h;
    int32_t win_w;
    int32_t win_h;
    int32_t pending_w;
    int32_t pending_h;
    int32_t configured;
    int32_t closed;
    int32_t text_mode;

    int32_t rep_rate;
    int32_t rep_delay;
    int32_t rep_active;
    uint32_t rep_key;
    int32_t rep_a;
    int32_t rep_b;
    int32_t rep_c;
    int32_t rep_d;
    int64_t rep_next_ms;

    int32_t hover_top;
    int32_t hover_bot;
    int32_t ptr_x;
    int32_t ptr_y;
    int32_t btn_down;
    double scroll_accum;

    LuxShmBuf *buffers;

    LuxWlEvent queue[LUX_WL_EVENT_CAP];
    int q_head;
    int q_tail;
    int q_count;
} LuxWl;

static void push_event(LuxWl *w, int32_t type, int32_t a, int32_t b, int32_t c, int32_t d) {
    if (!w) return;
    if (w->q_count >= LUX_WL_EVENT_CAP) {
        w->q_head = (w->q_head + 1) % LUX_WL_EVENT_CAP;
        w->q_count--;
    }
    LuxWlEvent *ev = &w->queue[w->q_tail];
    ev->type = type;
    ev->a = a;
    ev->b = b;
    ev->c = c;
    ev->d = d;
    w->q_tail = (w->q_tail + 1) % LUX_WL_EVENT_CAP;
    w->q_count++;
}

static int pop_event(LuxWl *w, LuxWlEvent *out) {
    if (!w || !out || w->q_count <= 0) return 0;
    *out = w->queue[w->q_head];
    w->q_head = (w->q_head + 1) % LUX_WL_EVENT_CAP;
    w->q_count--;
    return 1;
}

static void shm_buf_destroy(LuxShmBuf *b) {
    if (!b) return;
    if (b->buffer) wl_buffer_destroy(b->buffer);
    if (b->pool) wl_shm_pool_destroy(b->pool);
    if (b->data && b->data != MAP_FAILED && b->size > 0) {
        munmap(b->data, b->size);
    }
    if (b->fd >= 0) close(b->fd);
    free(b);
}

static void shm_buf_release(void *data, struct wl_buffer *buffer) {
    (void)buffer;
    LuxShmBuf *b = (LuxShmBuf *)data;
    if (!b || !b->owner) return;
    LuxWl *w = b->owner;
    LuxShmBuf **pp = &w->buffers;
    while (*pp) {
        if (*pp == b) {
            *pp = b->next;
            break;
        }
        pp = &(*pp)->next;
    }
    shm_buf_destroy(b);
}

static const struct wl_buffer_listener g_buffer_listener = {
    .release = shm_buf_release,
};

/* --- xdg_wm_base / xdg_surface / xdg_toplevel --- */

static void wm_base_ping(void *data, struct xdg_wm_base *wm_base, uint32_t serial) {
    (void)data;
    xdg_wm_base_pong(wm_base, serial);
}

static const struct xdg_wm_base_listener g_wm_base_listener = {
    .ping = wm_base_ping,
};

static void xdg_surface_configure(void *data, struct xdg_surface *xdg_surface, uint32_t serial) {
    LuxWl *w = (LuxWl *)data;
    xdg_surface_ack_configure(xdg_surface, serial);
    if (!w) return;
    int32_t resized = 0;
    if (w->pending_w > 0 && w->pending_h > 0) {
        if (w->pending_w != w->win_w || w->pending_h != w->win_h) {
            w->win_w = w->pending_w;
            w->win_h = w->pending_h;
            resized = 1;
        }
        w->pending_w = 0;
        w->pending_h = 0;
    } else if (w->win_w <= 0 || w->win_h <= 0) {
        w->win_w = w->default_w > 0 ? w->default_w : 960;
        w->win_h = w->default_h > 0 ? w->default_h : 720;
        resized = 1;
    }
    if (w->configured) {
        if (resized) {
            push_event(w, 2, w->win_w, w->win_h, 0, 0);
        } else {
            push_event(w, 1, 0, 0, 0, 0);
        }
    }
    w->configured = 1;
}

static const struct xdg_surface_listener g_xdg_surface_listener = {
    .configure = xdg_surface_configure,
};

static void xdg_toplevel_configure(
    void *data,
    struct xdg_toplevel *toplevel,
    int32_t width,
    int32_t height,
    struct wl_array *states
) {
    (void)toplevel;
    (void)states;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    if (width > 0 && height > 0) {
        w->pending_w = width;
        w->pending_h = height;
    } else if (w->configured && (w->win_w <= 0 || w->win_h <= 0)) {
        w->pending_w = w->default_w > 0 ? w->default_w : 960;
        w->pending_h = w->default_h > 0 ? w->default_h : 720;
    }
}

static void xdg_toplevel_close(void *data, struct xdg_toplevel *toplevel) {
    (void)toplevel;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    w->closed = 1;
    push_event(w, 4, 0, 0, 0, 0);
}

static void xdg_toplevel_configure_bounds(
    void *data,
    struct xdg_toplevel *toplevel,
    int32_t width,
    int32_t height
) {
    (void)data;
    (void)toplevel;
    (void)width;
    (void)height;
}

static void xdg_toplevel_wm_capabilities(
    void *data,
    struct xdg_toplevel *toplevel,
    struct wl_array *capabilities
) {
    (void)data;
    (void)toplevel;
    (void)capabilities;
}

static const struct xdg_toplevel_listener g_xdg_toplevel_listener = {
    .configure = xdg_toplevel_configure,
    .close = xdg_toplevel_close,
    .configure_bounds = xdg_toplevel_configure_bounds,
    .wm_capabilities = xdg_toplevel_wm_capabilities,
};

/* --- wl_keyboard (xkbcommon) --- */

static void kbd_keymap(void *data, struct wl_keyboard *kbd, uint32_t format, int32_t fd, uint32_t size) {
    (void)kbd;
    LuxWl *w = (LuxWl *)data;
    if (!w || format != WL_KEYBOARD_KEYMAP_FORMAT_XKB_V1 || size == 0) {
        if (fd >= 0) close(fd);
        return;
    }
    char *map_str = (char *)mmap(NULL, size, PROT_READ, MAP_PRIVATE, fd, 0);
    if (map_str == MAP_FAILED) {
        close(fd);
        return;
    }
    if (!w->xkb_ctx) {
        w->xkb_ctx = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    }
    struct xkb_keymap *km = xkb_keymap_new_from_string(
        w->xkb_ctx, map_str, XKB_KEYMAP_FORMAT_TEXT_V1, XKB_KEYMAP_COMPILE_NO_FLAGS
    );
    munmap(map_str, size);
    close(fd);
    if (!km) return;

    struct xkb_state *st = xkb_state_new(km);
    if (!st) {
        xkb_keymap_unref(km);
        return;
    }
    if (w->xkb_state) xkb_state_unref(w->xkb_state);
    if (w->xkb_keymap) xkb_keymap_unref(w->xkb_keymap);
    w->xkb_keymap = km;
    w->xkb_state = st;
}

static void kbd_enter(
    void *data,
    struct wl_keyboard *kbd,
    uint32_t serial,
    struct wl_surface *surface,
    struct wl_array *keys
) {
    (void)data; (void)kbd; (void)serial; (void)surface; (void)keys;
}

static int64_t wl_now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (int64_t)ts.tv_sec * 1000 + (int64_t)(ts.tv_nsec / 1000000);
}

static void kbd_leave(
    void *data,
    struct wl_keyboard *kbd,
    uint32_t serial,
    struct wl_surface *surface
) {
    (void)kbd; (void)serial; (void)surface;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    w->rep_active = 0;
}

static void kbd_key(
    void *data,
    struct wl_keyboard *kbd,
    uint32_t serial,
    uint32_t time,
    uint32_t key,
    uint32_t state
) {
    (void)kbd; (void)serial; (void)time;
    LuxWl *w = (LuxWl *)data;
    if (!w || !w->xkb_state) return;
    if (state == WL_KEYBOARD_KEY_STATE_RELEASED) {
        if (w->rep_active && key == w->rep_key) {
            w->rep_active = 0;
        }
        return;
    }
    if (state != WL_KEYBOARD_KEY_STATE_PRESSED) return;

    xkb_keycode_t keycode = key + 8;
    xkb_keysym_t ks = xkb_state_key_get_one_sym(w->xkb_state, keycode);

    if (w->text_mode) {
        int ctrl = xkb_state_mod_name_is_active(w->xkb_state, XKB_MOD_NAME_CTRL, XKB_STATE_MODS_EFFECTIVE) > 0;
        int32_t ra = 0, rb = 0, rc = 0, rd = 0;
        int repeatable = 0;
        if (ctrl && (ks == XKB_KEY_BackSpace || ks == XKB_KEY_w || ks == XKB_KEY_W)) {
            ra = 23; repeatable = 1;
        } else if (ks == XKB_KEY_BackSpace) {
            ra = 8; repeatable = 1;
        } else if (ctrl && ks == XKB_KEY_Delete) {
            ra = 24; repeatable = 1;
        } else if (ks == XKB_KEY_Delete) {
            ra = 127; repeatable = 1;
        } else if (ctrl && ks == XKB_KEY_Left) {
            ra = 18; repeatable = 1;
        } else if (ctrl && ks == XKB_KEY_Right) {
            ra = 19; repeatable = 1;
        } else if (ks == XKB_KEY_Left) {
            ra = 2; repeatable = 1;
        } else if (ks == XKB_KEY_Right) {
            ra = 6; repeatable = 1;
        } else if (ks == XKB_KEY_Home || (ctrl && (ks == XKB_KEY_a || ks == XKB_KEY_A))) {
            ra = 1;
        } else if (ks == XKB_KEY_End || (ctrl && (ks == XKB_KEY_e || ks == XKB_KEY_E))) {
            ra = 5;
        } else if (ctrl && (ks == XKB_KEY_v || ks == XKB_KEY_V)) {
            ra = 22;
        } else if (ctrl && (ks == XKB_KEY_c || ks == XKB_KEY_C)) {
            ra = 3;
        } else if (ctrl && (ks == XKB_KEY_u || ks == XKB_KEY_U)) {
            ra = 21;
        } else if (ks == XKB_KEY_Return || ks == XKB_KEY_KP_Enter) {
            ra = 13;
        } else if (ks == XKB_KEY_Escape) {
            ra = 27;
        } else {
            char buf[16];
            int len = xkb_state_key_get_utf8(w->xkb_state, keycode, buf, sizeof(buf));
            if (len == 1 && (unsigned char)buf[0] >= 32 && (unsigned char)buf[0] <= 126) {
                ra = (int32_t)(unsigned char)buf[0];
                repeatable = 1;
            } else if (len >= 2 && len <= 4 && (unsigned char)buf[0] >= 0x80) {
                int32_t packed = 0;
                for (int i = 0; i < len; i++) {
                    packed |= ((int32_t)(unsigned char)buf[i]) << (i * 8);
                }
                ra = 30;
                rb = len;
                rc = packed;
                repeatable = 1;
            } else {
                w->rep_active = 0;
                return;
            }
        }
        push_event(w, 5, ra, rb, rc, rd);
        if (repeatable && w->rep_rate > 0) {
            int32_t delay = w->rep_delay > 0 ? w->rep_delay : 400;
            w->rep_active = 1;
            w->rep_key = key;
            w->rep_a = ra;
            w->rep_b = rb;
            w->rep_c = rc;
            w->rep_d = rd;
            w->rep_next_ms = wl_now_ms() + delay;
        } else {
            w->rep_active = 0;
        }
        return;
    }

    int32_t code = 0;
    int ctrl = xkb_state_mod_name_is_active(w->xkb_state, XKB_MOD_NAME_CTRL, XKB_STATE_MODS_EFFECTIVE) > 0;
    if (ctrl && (ks == XKB_KEY_l || ks == XKB_KEY_L)) code = 19;
    else if (ctrl && (ks == XKB_KEY_b || ks == XKB_KEY_B)) code = 23;
    else if (ks == XKB_KEY_Next || ks == XKB_KEY_Right || ks == XKB_KEY_Down || ks == XKB_KEY_space || ks == XKB_KEY_j) code = 1;
    else if (ks == XKB_KEY_Prior || ks == XKB_KEY_Left || ks == XKB_KEY_Up || ks == XKB_KEY_k) code = 2;
    else if (ks == XKB_KEY_Home || ks == XKB_KEY_g) code = 3;
    else if (ks == XKB_KEY_End || ks == XKB_KEY_G) code = 4;
    else if (ks == XKB_KEY_plus || ks == XKB_KEY_equal || ks == XKB_KEY_KP_Add) code = 5;
    else if (ks == XKB_KEY_minus || ks == XKB_KEY_KP_Subtract) code = 6;
    else if (ks == XKB_KEY_0) code = 7;
    else if (ks == XKB_KEY_c) code = 8;
    else if (ks == XKB_KEY_Escape) code = 29;
    else if (ks == XKB_KEY_q) code = 9;
    else if (ks == XKB_KEY_slash) code = 10;
    else if (ks == XKB_KEY_colon) code = 11;
    else if (ks == XKB_KEY_n) code = 12;
    else if (ks == XKB_KEY_N) code = 13;
    else if (ks == XKB_KEY_t) code = 14;
    else if (ks == XKB_KEY_z || ks == XKB_KEY_Z) code = 15;
    else if (ks == XKB_KEY_a) code = 16;
    else if (ks == XKB_KEY_p || ks == XKB_KEY_P) code = 17;
    else if (ks == XKB_KEY_s || ks == XKB_KEY_S) code = 18;
    else if (ks == XKB_KEY_question) code = 24;

    if (code != 0) {
        push_event(w, 3, code, 0, 0, 0);
    }
}

static void kbd_modifiers(
    void *data,
    struct wl_keyboard *kbd,
    uint32_t serial,
    uint32_t mods_depressed,
    uint32_t mods_latched,
    uint32_t mods_locked,
    uint32_t group
) {
    (void)kbd; (void)serial;
    LuxWl *w = (LuxWl *)data;
    if (!w || !w->xkb_state) return;
    xkb_state_update_mask(w->xkb_state, mods_depressed, mods_latched, mods_locked, 0, 0, group);
}

static void kbd_repeat_info(void *data, struct wl_keyboard *kbd, int32_t rate, int32_t delay) {
    (void)kbd;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    w->rep_rate = rate > 0 ? rate : 0;
    w->rep_delay = delay > 0 ? delay : 400;
    if (w->rep_rate == 0) {
        w->rep_active = 0;
    }
}

static const struct wl_keyboard_listener g_keyboard_listener = {
    .keymap = kbd_keymap,
    .enter = kbd_enter,
    .leave = kbd_leave,
    .key = kbd_key,
    .modifiers = kbd_modifiers,
    .repeat_info = kbd_repeat_info,
};

/* --- wl_pointer --- */

static void update_hover(LuxWl *w, int32_t y) {
    int32_t nt = w->hover_top ? (y <= LUX_WL_TOP_H + 20 ? 1 : 0) : (y <= LUX_WL_EDGE_TOP ? 1 : 0);
    int32_t nb = (w->win_h > 0)
        ? (w->hover_bot ? (y >= (w->win_h - LUX_WL_BOT_H - 20) ? 1 : 0) : (y >= (w->win_h - LUX_WL_EDGE_BOT) ? 1 : 0))
        : 0;
    if (nt != w->hover_top || nb != w->hover_bot) {
        w->hover_top = nt;
        w->hover_bot = nb;
        push_event(w, 7, nt, nb, 0, 0);
    }
}

static void ptr_enter(
    void *data,
    struct wl_pointer *ptr,
    uint32_t serial,
    struct wl_surface *surface,
    wl_fixed_t sx,
    wl_fixed_t sy
) {
    (void)surface;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    if (w->cursor_theme && w->cursor_surface) {
        struct wl_cursor *cur = wl_cursor_theme_get_cursor(w->cursor_theme, "left_ptr");
        if (cur && cur->image_count > 0 && cur->images[0]) {
            struct wl_cursor_image *img = cur->images[0];
            struct wl_buffer *buf = wl_cursor_image_get_buffer(img);
            if (buf) {
                wl_pointer_set_cursor(ptr, serial, w->cursor_surface, (int32_t)img->hotspot_x, (int32_t)img->hotspot_y);
                wl_surface_attach(w->cursor_surface, buf, 0, 0);
                wl_surface_damage(w->cursor_surface, 0, 0, (int32_t)img->width, (int32_t)img->height);
                wl_surface_commit(w->cursor_surface);
            }
        }
    }
    w->btn_down = 0;
    w->ptr_x = wl_fixed_to_int(sx);
    w->ptr_y = wl_fixed_to_int(sy);
    update_hover(w, w->ptr_y);
}

static void ptr_leave(
    void *data,
    struct wl_pointer *ptr,
    uint32_t serial,
    struct wl_surface *surface
) {
    (void)ptr; (void)serial; (void)surface;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    w->btn_down = 0;
    if (w->hover_top != 0 || w->hover_bot != 0) {
        w->hover_top = 0;
        w->hover_bot = 0;
        push_event(w, 7, 0, 0, 0, 0);
    }
}

static void ptr_motion(
    void *data,
    struct wl_pointer *ptr,
    uint32_t time,
    wl_fixed_t sx,
    wl_fixed_t sy
) {
    (void)ptr; (void)time;
    LuxWl *w = (LuxWl *)data;
    if (!w) return;
    w->ptr_x = wl_fixed_to_int(sx);
    w->ptr_y = wl_fixed_to_int(sy);
    if (w->btn_down) {
        /* Coalesce consecutive drag motion events at the tail of the queue */
        if (w->q_count > 0) {
            int last_idx = (w->q_tail - 1 + LUX_WL_EVENT_CAP) % LUX_WL_EVENT_CAP;
            if (w->queue[last_idx].type == LUX_WL_EV_DRAG_MOTION) {
                w->queue[last_idx].a = w->ptr_x;
                w->queue[last_idx].b = w->ptr_y;
                return;
            }
        }
        push_event(w, LUX_WL_EV_DRAG_MOTION, w->ptr_x, w->ptr_y, 0, 0);
        return;
    }
    update_hover(w, w->ptr_y);
}

static void ptr_button(
    void *data,
    struct wl_pointer *ptr,
    uint32_t serial,
    uint32_t time,
    uint32_t button,
    uint32_t state
) {
    (void)ptr; (void)serial; (void)time;
    LuxWl *w = (LuxWl *)data;
    if (!w || button != LUX_WL_BTN_LEFT) return;
    if (state == WL_POINTER_BUTTON_STATE_PRESSED) {
        w->btn_down = 1;
        push_event(w, LUX_WL_EV_BTN_PRESS, w->ptr_x, w->ptr_y, 0, 0);
    } else if (state == WL_POINTER_BUTTON_STATE_RELEASED) {
        w->btn_down = 0;
        push_event(w, LUX_WL_EV_BTN_RELEASE, w->ptr_x, w->ptr_y, 0, 0);
    }
}

static void ptr_axis(
    void *data,
    struct wl_pointer *ptr,
    uint32_t time,
    uint32_t axis,
    wl_fixed_t value
) {
    (void)ptr; (void)time;
    LuxWl *w = (LuxWl *)data;
    if (!w || axis != WL_POINTER_AXIS_VERTICAL_SCROLL) return;
    w->scroll_accum += wl_fixed_to_double(value);
    if (w->scroll_accum >= 15.0) {
        w->scroll_accum = 0.0;
        push_event(w, 3, 1, 0, 0, 0);
    } else if (w->scroll_accum <= -15.0) {
        w->scroll_accum = 0.0;
        push_event(w, 3, 2, 0, 0, 0);
    }
}

static void ptr_frame(void *data, struct wl_pointer *ptr) {
    (void)data; (void)ptr;
}

static void ptr_axis_source(void *data, struct wl_pointer *ptr, uint32_t axis_source) {
    (void)data; (void)ptr; (void)axis_source;
}

static void ptr_axis_stop(void *data, struct wl_pointer *ptr, uint32_t time, uint32_t axis) {
    (void)ptr; (void)time; (void)axis;
    LuxWl *w = (LuxWl *)data;
    if (w) w->scroll_accum = 0.0;
}

static void ptr_axis_discrete(void *data, struct wl_pointer *ptr, uint32_t axis, int32_t discrete) {
    (void)data; (void)ptr; (void)axis; (void)discrete;
}

static const struct wl_pointer_listener g_pointer_listener = {
    .enter = ptr_enter,
    .leave = ptr_leave,
    .motion = ptr_motion,
    .button = ptr_button,
    .axis = ptr_axis,
    .frame = ptr_frame,
    .axis_source = ptr_axis_source,
    .axis_stop = ptr_axis_stop,
    .axis_discrete = ptr_axis_discrete,
};

/* --- wl_seat --- */

static void seat_capabilities(void *data, struct wl_seat *seat, uint32_t caps) {
    LuxWl *w = (LuxWl *)data;
    if (!w) return;

    if ((caps & WL_SEAT_CAPABILITY_KEYBOARD) && !w->keyboard) {
        w->keyboard = wl_seat_get_keyboard(seat);
        if (w->keyboard) {
            wl_keyboard_add_listener(w->keyboard, &g_keyboard_listener, w);
        }
    } else if (!(caps & WL_SEAT_CAPABILITY_KEYBOARD) && w->keyboard) {
        wl_keyboard_destroy(w->keyboard);
        w->keyboard = NULL;
    }

    if ((caps & WL_SEAT_CAPABILITY_POINTER) && !w->pointer) {
        w->pointer = wl_seat_get_pointer(seat);
        if (w->pointer) {
            wl_pointer_add_listener(w->pointer, &g_pointer_listener, w);
        }
    } else if (!(caps & WL_SEAT_CAPABILITY_POINTER) && w->pointer) {
        wl_pointer_destroy(w->pointer);
        w->pointer = NULL;
    }
}

static void seat_name(void *data, struct wl_seat *seat, const char *name) {
    (void)data; (void)seat; (void)name;
}

static const struct wl_seat_listener g_seat_listener = {
    .capabilities = seat_capabilities,
    .name = seat_name,
};

/* --- wl_registry --- */

static void registry_global(
    void *data,
    struct wl_registry *registry,
    uint32_t name,
    const char *interface,
    uint32_t version
) {
    LuxWl *w = (LuxWl *)data;
    if (!w) return;

    if (strcmp(interface, wl_compositor_interface.name) == 0) {
        uint32_t v = version < 4 ? version : 4;
        w->compositor = (struct wl_compositor *)wl_registry_bind(registry, name, &wl_compositor_interface, v);
        w->compositor_ver = v;
    } else if (strcmp(interface, wl_shm_interface.name) == 0) {
        w->shm = (struct wl_shm *)wl_registry_bind(registry, name, &wl_shm_interface, 1);
    } else if (strcmp(interface, xdg_wm_base_interface.name) == 0) {
        uint32_t v = version < 1 ? version : 1;
        w->wm_base = (struct xdg_wm_base *)wl_registry_bind(registry, name, &xdg_wm_base_interface, v);
        if (w->wm_base) {
            xdg_wm_base_add_listener(w->wm_base, &g_wm_base_listener, w);
        }
    } else if (strcmp(interface, wl_seat_interface.name) == 0) {
        uint32_t v = version < 5 ? version : 5;
        w->seat = (struct wl_seat *)wl_registry_bind(registry, name, &wl_seat_interface, v);
        w->seat_ver = v;
        if (w->seat) {
            wl_seat_add_listener(w->seat, &g_seat_listener, w);
        }
    }
}

static void registry_global_remove(void *data, struct wl_registry *registry, uint32_t name) {
    (void)data; (void)registry; (void)name;
}

static const struct wl_registry_listener g_registry_listener = {
    .global = registry_global,
    .global_remove = registry_global_remove,
};

/* --- Public API --- */

int32_t lux_wl_available(void) {
    const char *env = getenv("WAYLAND_DISPLAY");
    return (env && env[0] != '\0') ? 1 : 0;
}

void lux_wl_close(void *raw) {
    LuxWl *w = (LuxWl *)raw;
    if (!w) return;

    while (w->buffers) {
        LuxShmBuf *b = w->buffers;
        w->buffers = b->next;
        shm_buf_destroy(b);
    }

    if (w->pointer) wl_pointer_destroy(w->pointer);
    if (w->keyboard) wl_keyboard_destroy(w->keyboard);
    if (w->seat) wl_seat_destroy(w->seat);
    if (w->cursor_surface) wl_surface_destroy(w->cursor_surface);
    if (w->cursor_theme) wl_cursor_theme_destroy(w->cursor_theme);
    if (w->xdg_toplevel) xdg_toplevel_destroy(w->xdg_toplevel);
    if (w->xdg_surface) xdg_surface_destroy(w->xdg_surface);
    if (w->surface) wl_surface_destroy(w->surface);
    if (w->wm_base) xdg_wm_base_destroy(w->wm_base);
    if (w->shm) wl_shm_destroy(w->shm);
    if (w->compositor) wl_compositor_destroy(w->compositor);
    if (w->registry) wl_registry_destroy(w->registry);

    if (w->xkb_state) xkb_state_unref(w->xkb_state);
    if (w->xkb_keymap) xkb_keymap_unref(w->xkb_keymap);
    if (w->xkb_ctx) xkb_context_unref(w->xkb_ctx);

    if (w->display) wl_display_disconnect(w->display);
    free(w);
}

void *lux_wl_open(int32_t w, int32_t h, const char *title) {
    if (w <= 0) w = 1280;
    if (h <= 0) h = 800;

    LuxWl *ctx = (LuxWl *)calloc(1, sizeof(LuxWl));
    if (!ctx) return NULL;
    ctx->default_w = w;
    ctx->default_h = h;
    ctx->rep_rate = 25;
    ctx->rep_delay = 400;
    ctx->win_w = w;
    ctx->win_h = h;

    ctx->display = wl_display_connect(NULL);
    if (!ctx->display) {
        free(ctx);
        return NULL;
    }

    ctx->xkb_ctx = xkb_context_new(XKB_CONTEXT_NO_FLAGS);
    ctx->registry = wl_display_get_registry(ctx->display);
    if (!ctx->registry) {
        lux_wl_close(ctx);
        return NULL;
    }
    wl_registry_add_listener(ctx->registry, &g_registry_listener, ctx);
    wl_display_roundtrip(ctx->display);

    if (!ctx->compositor || !ctx->shm || !ctx->wm_base) {
        lux_wl_close(ctx);
        return NULL;
    }

    ctx->cursor_theme = wl_cursor_theme_load(NULL, 24, ctx->shm);
    ctx->cursor_surface = wl_compositor_create_surface(ctx->compositor);

    ctx->surface = wl_compositor_create_surface(ctx->compositor);
    if (!ctx->surface) {
        lux_wl_close(ctx);
        return NULL;
    }

    ctx->xdg_surface = xdg_wm_base_get_xdg_surface(ctx->wm_base, ctx->surface);
    if (!ctx->xdg_surface) {
        lux_wl_close(ctx);
        return NULL;
    }
    xdg_surface_add_listener(ctx->xdg_surface, &g_xdg_surface_listener, ctx);

    ctx->xdg_toplevel = xdg_surface_get_toplevel(ctx->xdg_surface);
    if (!ctx->xdg_toplevel) {
        lux_wl_close(ctx);
        return NULL;
    }
    xdg_toplevel_add_listener(ctx->xdg_toplevel, &g_xdg_toplevel_listener, ctx);
    xdg_toplevel_set_app_id(ctx->xdg_toplevel, "lux");
    if (title && title[0] != '\0') {
        xdg_toplevel_set_title(ctx->xdg_toplevel, title);
    }

    wl_surface_commit(ctx->surface);
    while (!ctx->configured && !ctx->closed) {
        if (wl_display_dispatch(ctx->display) < 0) {
            lux_wl_close(ctx);
            return NULL;
        }
    }

    return ctx;
}

void lux_wl_set_title(void *raw, const char *title) {
    LuxWl *w = (LuxWl *)raw;
    if (!w || !w->xdg_toplevel || !title) return;
    xdg_toplevel_set_title(w->xdg_toplevel, title);
    if (w->display) wl_display_flush(w->display);
}

void lux_wl_set_text_mode(void *raw, int32_t enabled) {
    LuxWl *w = (LuxWl *)raw;
    if (!w) return;
    w->text_mode = enabled ? 1 : 0;
    if (!w->text_mode) {
        w->rep_active = 0;
    }
}

void lux_wl_get_size(void *raw, int32_t *out_w, int32_t *out_h) {
    LuxWl *w = (LuxWl *)raw;
    if (!w) return;
    if (out_w) *out_w = w->win_w;
    if (out_h) *out_h = w->win_h;
}

int32_t lux_wl_commit_argb(void *raw, const uint8_t *argb, int32_t w, int32_t h) {
    LuxWl *ctx = (LuxWl *)raw;
    if (!ctx || !ctx->display || !ctx->shm || !ctx->surface || !argb || w <= 0 || h <= 0) {
        return 0;
    }

    int32_t stride = w * 4;
    size_t size = (size_t)stride * (size_t)h;

    int fd = memfd_create("lux-blood-shm", MFD_CLOEXEC);
    if (fd < 0) return 0;

    int rc;
    do {
        rc = ftruncate(fd, (off_t)size);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) {
        close(fd);
        return 0;
    }

    uint8_t *data = (uint8_t *)mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (data == MAP_FAILED) {
        close(fd);
        return 0;
    }

    memcpy(data, argb, size);

    struct wl_shm_pool *pool = wl_shm_create_pool(ctx->shm, fd, (int32_t)size);
    if (!pool) {
        munmap(data, size);
        close(fd);
        return 0;
    }

    struct wl_buffer *buffer = wl_shm_pool_create_buffer(
        pool, 0, w, h, stride, WL_SHM_FORMAT_XRGB8888
    );
    if (!buffer) {
        wl_shm_pool_destroy(pool);
        munmap(data, size);
        close(fd);
        return 0;
    }

    LuxShmBuf *sb = (LuxShmBuf *)calloc(1, sizeof(LuxShmBuf));
    if (!sb) {
        wl_buffer_destroy(buffer);
        wl_shm_pool_destroy(pool);
        munmap(data, size);
        close(fd);
        return 0;
    }
    sb->buffer = buffer;
    sb->pool = pool;
    sb->data = data;
    sb->size = size;
    sb->fd = fd;
    sb->owner = ctx;
    sb->next = ctx->buffers;
    ctx->buffers = sb;

    wl_buffer_add_listener(buffer, &g_buffer_listener, sb);
    wl_surface_attach(ctx->surface, buffer, 0, 0);
    if (ctx->compositor_ver >= 4) {
        wl_surface_damage_buffer(ctx->surface, 0, 0, w, h);
    } else {
        wl_surface_damage(ctx->surface, 0, 0, w, h);
    }
    wl_surface_commit(ctx->surface);
    wl_display_flush(ctx->display);
    return 1;
}

int32_t lux_wl_poll_event(void *raw, int32_t *out_a, int32_t *out_b, int32_t *out_c, int32_t *out_d) {
    LuxWl *w = (LuxWl *)raw;
    if (!w || !w->display || !out_a || !out_b || !out_c || !out_d) return 4;
    *out_a = 0;
    *out_b = 0;
    *out_c = 0;
    *out_d = 0;

    LuxWlEvent ev;
    while (!pop_event(w, &ev)) {
        if (w->closed) return 4;
        if (w->rep_active && w->text_mode && w->rep_rate > 0) {
            while (wl_display_prepare_read(w->display) != 0) {
                if (wl_display_dispatch_pending(w->display) < 0) return 4;
                if (pop_event(w, &ev)) goto got_event;
                if (w->closed) return 4;
            }
            wl_display_flush(w->display);
            int64_t now = wl_now_ms();
            int timeout_ms = (int)(w->rep_next_ms - now);
            if (timeout_ms < 0) timeout_ms = 0;
            struct pollfd pfd;
            pfd.fd = wl_display_get_fd(w->display);
            pfd.events = POLLIN;
            pfd.revents = 0;
            int pr = poll(&pfd, 1, timeout_ms);
            if (pr > 0) {
                if (wl_display_read_events(w->display) < 0) return 4;
                if (wl_display_dispatch_pending(w->display) < 0) return 4;
            } else {
                wl_display_cancel_read(w->display);
                if (pr == 0 && w->rep_active && w->text_mode && w->rep_rate > 0) {
                    int64_t interval = 1000 / w->rep_rate;
                    if (interval < 15) interval = 15;
                    w->rep_next_ms = wl_now_ms() + interval;
                    push_event(w, 5, w->rep_a, w->rep_b, w->rep_c, w->rep_d);
                }
            }
        } else {
            if (wl_display_dispatch(w->display) < 0) return 4;
        }
    }
got_event:

    /* Coalesce consecutive resize/expose events for smooth Hyprland animations */
    if (ev.type == 2) {
        while (w->q_count > 0) {
            LuxWlEvent *next = &w->queue[w->q_head];
            if (next->type == 2) {
                LuxWlEvent tmp;
                pop_event(w, &tmp);
                ev = tmp;
            } else if (next->type == 1) {
                LuxWlEvent discard;
                pop_event(w, &discard);
            } else {
                break;
            }
        }
    }

    *out_a = ev.a;
    *out_b = ev.b;
    *out_c = ev.c;
    *out_d = ev.d;
    return ev.type;
}
