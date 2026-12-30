#ifndef LUX_WAYLAND_SHIM_H
#define LUX_WAYLAND_SHIM_H

#include <stdint.h>

#define LUX_WL_EV_BTN_PRESS   100
#define LUX_WL_EV_BTN_RELEASE 101
#define LUX_WL_EV_DRAG_MOTION 102

int32_t lux_wl_available(void);
void *lux_wl_open(int32_t w, int32_t h, const char *title);
void lux_wl_close(void *raw);
void lux_wl_set_title(void *raw, const char *title);
void lux_wl_set_text_mode(void *raw, int32_t enabled);
void lux_wl_get_size(void *raw, int32_t *out_w, int32_t *out_h);
int32_t lux_wl_commit_argb(void *raw, const uint8_t *argb, int32_t w, int32_t h);
int32_t lux_wl_poll_event(void *raw, int32_t *out_a, int32_t *out_b, int32_t *out_c, int32_t *out_d);

#endif
