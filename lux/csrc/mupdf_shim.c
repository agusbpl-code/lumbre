#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <mupdf/fitz.h>

typedef struct {
    fz_context *ctx;
    fz_document *doc;
    int32_t page_count;
    char *path;

    pthread_mutex_t pf_mu;
    pthread_cond_t pf_cv;
    pthread_t pf_thread;
    int pf_started;
    int pf_stop;

    int pf_has_req;
    int32_t pf_req_page;
    int32_t pf_req_h;
    int32_t pf_req_crop;
    int32_t pf_req_theme;

    int pf_ready;
    int32_t pf_res_page;
    int32_t pf_res_h;
    int32_t pf_res_crop;
    int32_t pf_res_theme;
    int32_t pf_res_w;
    int32_t pf_res_h_px;
    int32_t pf_res_bytes;
    float pf_res_crop4[4];
    uint8_t *pf_res_buf;
    size_t pf_res_cap;
} LuxMuPdf;

static char *dup_cstr(const char *s) {
    size_t len = strlen(s);
    char *copy = (char *)malloc(len + 1);
    if (!copy) {
        return NULL;
    }
    memcpy(copy, s, len + 1);
    return copy;
}

static void compute_scaled_size(
    fz_context *ctx,
    fz_document *doc,
    int32_t page_1based,
    int32_t target_h,
    float *out_scale,
    int32_t *out_w,
    int32_t *out_h
) {
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    fz_var(page);
    fz_try(ctx) {
        page = fz_load_page(ctx, doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bh = bounds.y1 - bounds.y0;
        if (bh < 1.0f) bh = 1.0f;
        float scale = (float)target_h / bh;
        fz_matrix ctm = fz_scale(scale, scale);
        fz_irect bbox = fz_round_rect(fz_transform_rect(bounds, ctm));
        int32_t w = bbox.x1 - bbox.x0;
        int32_t h = bbox.y1 - bbox.y0;
        if (w < 1) w = 1;
        if (h < 1) h = 1;
        *out_scale = scale;
        *out_w = w;
        *out_h = h;
    }
    fz_always(ctx) {
        fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        fz_rethrow(ctx);
    }
}

static void lux_silent_warn(void *user, const char *message) {
    (void)user;
    (void)message;
}

static void lux_configure_warnings(fz_context *ctx) {
    const char *dbg = getenv("LUX_DEBUG");
    if (!dbg || dbg[0] == '\0' || dbg[0] == '0') {
        fz_set_warning_callback(ctx, lux_silent_warn, NULL);
    }
}

void *lux_mupdf_open(const char *path, int32_t *out_pages) {
    if (!path || !out_pages) {
        return NULL;
    }
    *out_pages = 0;

    fz_context *ctx = fz_new_context(NULL, NULL, 8 << 20);
    if (!ctx) {
        return NULL;
    }
    lux_configure_warnings(ctx);

    LuxMuPdf *handle = (LuxMuPdf *)calloc(1, sizeof(LuxMuPdf));
    if (!handle) {
        fz_drop_context(ctx);
        return NULL;
    }
    handle->ctx = ctx;
    handle->path = dup_cstr(path);
    if (!handle->path) {
        fz_drop_context(ctx);
        free(handle);
        return NULL;
    }
    if (pthread_mutex_init(&handle->pf_mu, NULL) != 0) {
        free(handle->path);
        fz_drop_context(ctx);
        free(handle);
        return NULL;
    }
    if (pthread_cond_init(&handle->pf_cv, NULL) != 0) {
        pthread_mutex_destroy(&handle->pf_mu);
        free(handle->path);
        fz_drop_context(ctx);
        free(handle);
        return NULL;
    }

    fz_try(ctx) {
        fz_register_document_handlers(ctx);
        handle->doc = fz_open_document(ctx, path);
        handle->page_count = (int32_t)fz_count_pages(ctx, handle->doc);
        *out_pages = handle->page_count;
    }
    fz_catch(ctx) {
        if (handle->doc) {
            fz_drop_document(ctx, handle->doc);
        }
        pthread_cond_destroy(&handle->pf_cv);
        pthread_mutex_destroy(&handle->pf_mu);
        free(handle->path);
        fz_drop_context(ctx);
        free(handle);
        return NULL;
    }

    return handle;
}

void lux_mupdf_close(void *raw) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle) {
        return;
    }
    if (handle->pf_started) {
        pthread_mutex_lock(&handle->pf_mu);
        handle->pf_stop = 1;
        pthread_cond_signal(&handle->pf_cv);
        pthread_mutex_unlock(&handle->pf_mu);
        pthread_join(handle->pf_thread, NULL);
    }
    pthread_cond_destroy(&handle->pf_cv);
    pthread_mutex_destroy(&handle->pf_mu);
    free(handle->pf_res_buf);
    free(handle->path);
    if (handle->ctx) {
        if (handle->doc) {
            fz_drop_document(handle->ctx, handle->doc);
        }
        fz_drop_context(handle->ctx);
    }
    free(handle);
}

int32_t lux_mupdf_page_dims(
    void *raw,
    int32_t page_1based,
    int32_t target_h,
    int32_t *out_w,
    int32_t *out_h
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_w || !out_h) {
        return -1;
    }
    if (page_1based < 1 || page_1based > handle->page_count || target_h < 16) {
        return -2;
    }

    float scale = 1.0f;
    int32_t w = 0;
    int32_t h = 0;
    fz_try(handle->ctx) {
        compute_scaled_size(handle->ctx, handle->doc, page_1based, target_h, &scale, &w, &h);
    }
    fz_catch(handle->ctx) {
        return -3;
    }
    *out_w = w;
    *out_h = h;
    int64_t bytes = (int64_t)w * (int64_t)h * 4;
    if (bytes <= 0 || bytes > INT32_MAX) {
        return -4;
    }
    return (int32_t)bytes;
}

static float clamp01(float v) {
    if (v < 0.0f) return 0.0f;
    if (v > 1.0f) return 1.0f;
    return v;
}

static int32_t render_page_with_ctx(
    fz_context *ctx,
    fz_document *doc,
    int32_t page_count,
    int32_t page_1based,
    int32_t target_h,
    int32_t autocrop,
    int32_t theme,
    uint8_t *out_buf,
    size_t out_cap,
    int32_t *out_w,
    int32_t *out_h,
    float *out_crop4
) {
    if (!ctx || !doc || !out_buf || !out_w || !out_h) {
        return -1;
    }
    if (page_1based < 1 || page_1based > page_count || target_h < 16) {
        return -2;
    }
    if (out_crop4) {
        out_crop4[0] = 0.0f;
        out_crop4[1] = 0.0f;
        out_crop4[2] = 1.0f;
        out_crop4[3] = 1.0f;
    }

    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    fz_pixmap *pix = NULL;
    fz_device *dev = NULL;
    int32_t result = -3;
    float crop_x = 0.0f;
    float crop_y = 0.0f;
    float crop_wn = 1.0f;
    float crop_hn = 1.0f;

    fz_var(page);
    fz_var(pix);
    fz_var(dev);
    fz_var(result);
    fz_var(crop_x);
    fz_var(crop_y);
    fz_var(crop_wn);
    fz_var(crop_hn);

    fz_try(ctx) {
        page = fz_load_page(ctx, doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bh = bounds.y1 - bounds.y0;
        if (bh < 1.0f) bh = 1.0f;
        float scale = (float)target_h / bh;
        fz_matrix ctm = fz_scale(scale, scale);
        fz_irect bbox = fz_round_rect(fz_transform_rect(bounds, ctm));
        int32_t w = bbox.x1 - bbox.x0;
        int32_t h = bbox.y1 - bbox.y0;
        if (w < 1 || h < 1) {
            fz_throw(ctx, FZ_ERROR_GENERIC, "invalid page bbox");
        }
        size_t need = (size_t)w * (size_t)h * 4;
        if (out_cap < need) {
            result = -5;
        } else {
            pix = fz_new_pixmap_with_bbox(ctx, fz_device_bgr(ctx), bbox, NULL, 1);
            fz_clear_pixmap_with_value(ctx, pix, 0xff);
            dev = fz_new_draw_device(ctx, ctm, pix);
            fz_run_page(ctx, page, dev, fz_identity, NULL);
            fz_close_device(ctx, dev);
            fz_drop_device(ctx, dev);
            dev = NULL;

            unsigned char *samples = fz_pixmap_samples(ctx, pix);
            int stride = fz_pixmap_stride(ctx, pix);
            for (int32_t y = 0; y < h; y++) {
                memcpy(out_buf + (size_t)y * (size_t)w * 4, samples + (size_t)y * (size_t)stride, (size_t)w * 4);
            }

            int32_t out_width = w;
            int32_t out_height = h;
            if (autocrop != 0) {
                int32_t min_x = w;
                int32_t min_y = h;
                int32_t max_x = -1;
                int32_t max_y = -1;
                for (int32_t y = 0; y < h; y++) {
                    const uint8_t *row = out_buf + (size_t)y * (size_t)w * 4;
                    for (int32_t x = 0; x < w; x++) {
                        uint8_t b = row[(size_t)x * 4 + 0];
                        uint8_t g = row[(size_t)x * 4 + 1];
                        uint8_t r = row[(size_t)x * 4 + 2];
                        uint8_t min_rgb = r < g ? r : g;
                        if (b < min_rgb) min_rgb = b;
                        if (min_rgb < 245) {
                            if (x < min_x) min_x = x;
                            if (x > max_x) max_x = x;
                            if (y < min_y) min_y = y;
                            if (y > max_y) max_y = y;
                        }
                    }
                }
                if (max_x >= min_x && max_y >= min_y) {
                    const int32_t pad = 12;
                    int32_t x0 = min_x - pad;
                    int32_t y0 = min_y - pad;
                    int32_t x1 = max_x + 1 + pad;
                    int32_t y1 = max_y + 1 + pad;
                    if (x0 < 0) x0 = 0;
                    if (y0 < 0) y0 = 0;
                    if (x1 > w) x1 = w;
                    if (y1 > h) y1 = h;
                    int32_t cw = x1 - x0;
                    int32_t ch = y1 - y0;
                    if (cw > 0 && ch > 0 && (x0 > 0 || y0 > 0 || cw != w || ch != h)) {
                        size_t row_bytes = (size_t)cw * 4;
                        for (int32_t y = 0; y < ch; y++) {
                            const uint8_t *src = out_buf + (size_t)(y0 + y) * (size_t)w * 4 + (size_t)x0 * 4;
                            uint8_t *dst = out_buf + (size_t)y * row_bytes;
                            memmove(dst, src, row_bytes);
                        }
                        out_width = cw;
                        out_height = ch;
                        crop_x = (float)x0 / (float)w;
                        crop_y = (float)y0 / (float)h;
                        crop_wn = (float)cw / (float)w;
                        crop_hn = (float)ch / (float)h;
                    }
                }
            }

            size_t total_pixels = (size_t)out_width * (size_t)out_height;
            if (theme == 1) {
                /* Sepia warm paper tint (BGRA order: [0]=B, [1]=G, [2]=R, [3]=A) */
                for (size_t i = 0; i < total_pixels; i++) {
                    uint8_t *p = out_buf + i * 4;
                    p[0] = (uint8_t)(((uint32_t)p[0] * 214u) / 255u);
                    p[1] = (uint8_t)(((uint32_t)p[1] * 237u) / 255u);
                    p[2] = (uint8_t)(((uint32_t)p[2] * 247u) / 255u);
                }
            } else if (theme == 2) {
                /* Night soft dark inversion: #ffffff -> #141418, #000000 -> #e6e6e9 */
                for (size_t i = 0; i < total_pixels; i++) {
                    uint8_t *p = out_buf + i * 4;
                    p[0] = (uint8_t)(24u + (((uint32_t)(255u - p[0]) * 209u) / 255u));
                    p[1] = (uint8_t)(20u + (((uint32_t)(255u - p[1]) * 210u) / 255u));
                    p[2] = (uint8_t)(20u + (((uint32_t)(255u - p[2]) * 210u) / 255u));
                }
            }

            if (out_crop4) {
                out_crop4[0] = crop_x;
                out_crop4[1] = crop_y;
                out_crop4[2] = crop_wn;
                out_crop4[3] = crop_hn;
            }
            *out_w = out_width;
            *out_h = out_height;
            result = (int32_t)(total_pixels * 4);
        }
    }
    fz_always(ctx) {
        if (dev) fz_drop_device(ctx, dev);
        if (pix) fz_drop_pixmap(ctx, pix);
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        return -3;
    }

    return result;
}

int32_t lux_mupdf_render_bgra(
    void *raw,
    int32_t page_1based,
    int32_t target_h,
    int32_t autocrop,
    int32_t theme,
    uint8_t *out_buf,
    size_t out_cap,
    int32_t *out_w,
    int32_t *out_h,
    float *out_crop4
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_buf || !out_w || !out_h) {
        return -1;
    }
    return render_page_with_ctx(
        handle->ctx,
        handle->doc,
        handle->page_count,
        page_1based,
        target_h,
        autocrop,
        theme,
        out_buf,
        out_cap,
        out_w,
        out_h,
        out_crop4
    );
}

static size_t compute_render_bytes(
    fz_context *ctx,
    fz_document *doc,
    int32_t page_1based,
    int32_t target_h
) {
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    size_t need = 0;
    fz_var(page);
    fz_var(need);
    fz_try(ctx) {
        page = fz_load_page(ctx, doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bh = bounds.y1 - bounds.y0;
        if (bh < 1.0f) bh = 1.0f;
        float scale = (float)target_h / bh;
        fz_matrix ctm = fz_scale(scale, scale);
        fz_irect bbox = fz_round_rect(fz_transform_rect(bounds, ctm));
        int32_t w = bbox.x1 - bbox.x0;
        int32_t h = bbox.y1 - bbox.y0;
        if (w > 0 && h > 0) {
            int64_t bytes = (int64_t)w * (int64_t)h * 4;
            if (bytes > 0 && bytes <= INT32_MAX) {
                need = (size_t)bytes;
            }
        }
    }
    fz_always(ctx) {
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        need = 0;
    }
    return need;
}

static int worker_open_doc(
    const char *path,
    fz_context **out_ctx,
    fz_document **out_doc,
    int32_t *out_pages
) {
    fz_context *ctx = fz_new_context(NULL, NULL, 4 << 20);
    if (!ctx) {
        return 0;
    }
    lux_configure_warnings(ctx);
    fz_document *doc = NULL;
    int32_t pages = 0;
    fz_var(doc);
    fz_var(pages);
    fz_try(ctx) {
        fz_register_document_handlers(ctx);
        doc = fz_open_document(ctx, path);
        pages = (int32_t)fz_count_pages(ctx, doc);
    }
    fz_catch(ctx) {
        if (doc) {
            fz_drop_document(ctx, doc);
        }
        fz_drop_context(ctx);
        return 0;
    }
    *out_ctx = ctx;
    *out_doc = doc;
    *out_pages = pages;
    return 1;
}

static void *prefetch_worker(void *arg) {
    LuxMuPdf *handle = (LuxMuPdf *)arg;
    fz_context *wctx = NULL;
    fz_document *wdoc = NULL;
    int32_t wpages = 0;
    uint8_t *work_buf = NULL;
    size_t work_cap = 0;

    for (;;) {
        pthread_mutex_lock(&handle->pf_mu);
        while (!handle->pf_stop && !handle->pf_has_req) {
            pthread_cond_wait(&handle->pf_cv, &handle->pf_mu);
        }
        if (handle->pf_stop) {
            pthread_mutex_unlock(&handle->pf_mu);
            break;
        }
        int32_t page = handle->pf_req_page;
        int32_t target_h = handle->pf_req_h;
        int32_t autocrop = handle->pf_req_crop;
        int32_t theme = handle->pf_req_theme;
        handle->pf_has_req = 0;

        if (handle->pf_ready &&
            handle->pf_res_page == page &&
            handle->pf_res_h == target_h &&
            handle->pf_res_crop == autocrop &&
            handle->pf_res_theme == theme) {
            pthread_mutex_unlock(&handle->pf_mu);
            continue;
        }
        pthread_mutex_unlock(&handle->pf_mu);

        if (!wctx && !worker_open_doc(handle->path, &wctx, &wdoc, &wpages)) {
            continue;
        }

        size_t need = compute_render_bytes(wctx, wdoc, page, target_h);
        if (need == 0) {
            continue;
        }
        if (work_cap < need) {
            uint8_t *nb = (uint8_t *)realloc(work_buf, need);
            if (!nb) {
                continue;
            }
            work_buf = nb;
            work_cap = need;
        }

        int32_t rw = 0;
        int32_t rh = 0;
        float crop4[4] = {0.0f, 0.0f, 1.0f, 1.0f};
        int32_t bytes = render_page_with_ctx(
            wctx,
            wdoc,
            wpages,
            page,
            target_h,
            autocrop,
            theme,
            work_buf,
            work_cap,
            &rw,
            &rh,
            crop4
        );
        fz_empty_store(wctx);
        if (bytes > 0) {
            pthread_mutex_lock(&handle->pf_mu);
            if (!handle->pf_stop && !handle->pf_has_req) {
                uint8_t *prev_buf = handle->pf_res_buf;
                size_t prev_cap = handle->pf_res_cap;
                handle->pf_res_buf = work_buf;
                handle->pf_res_cap = work_cap;
                work_buf = prev_buf;
                work_cap = prev_cap;

                handle->pf_res_page = page;
                handle->pf_res_h = target_h;
                handle->pf_res_crop = autocrop;
                handle->pf_res_theme = theme;
                handle->pf_res_w = rw;
                handle->pf_res_h_px = rh;
                handle->pf_res_bytes = bytes;
                handle->pf_res_crop4[0] = crop4[0];
                handle->pf_res_crop4[1] = crop4[1];
                handle->pf_res_crop4[2] = crop4[2];
                handle->pf_res_crop4[3] = crop4[3];
                handle->pf_ready = 1;
            }
            pthread_mutex_unlock(&handle->pf_mu);
        }
    }

    free(work_buf);
    if (wctx) {
        if (wdoc) {
            fz_drop_document(wctx, wdoc);
        }
        fz_drop_context(wctx);
    }
    return NULL;
}

void lux_mupdf_prefetch(
    void *raw,
    int32_t page_1based,
    int32_t target_h,
    int32_t autocrop,
    int32_t theme
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->path) {
        return;
    }
    if (page_1based < 1 || page_1based > handle->page_count || target_h < 16) {
        return;
    }

    pthread_mutex_lock(&handle->pf_mu);
    if (handle->pf_stop) {
        pthread_mutex_unlock(&handle->pf_mu);
        return;
    }
    if (handle->pf_ready &&
        handle->pf_res_page == page_1based &&
        handle->pf_res_h == target_h &&
        handle->pf_res_crop == autocrop &&
        handle->pf_res_theme == theme) {
        pthread_mutex_unlock(&handle->pf_mu);
        return;
    }
    if (!handle->pf_started) {
        if (pthread_create(&handle->pf_thread, NULL, prefetch_worker, handle) != 0) {
            pthread_mutex_unlock(&handle->pf_mu);
            return;
        }
        handle->pf_started = 1;
    }
    handle->pf_req_page = page_1based;
    handle->pf_req_h = target_h;
    handle->pf_req_crop = autocrop;
    handle->pf_req_theme = theme;
    handle->pf_has_req = 1;
    pthread_cond_signal(&handle->pf_cv);
    pthread_mutex_unlock(&handle->pf_mu);
}

int32_t lux_mupdf_take_prefetched(
    void *raw,
    int32_t page_1based,
    int32_t target_h,
    int32_t autocrop,
    int32_t theme,
    uint8_t *out_buf,
    size_t out_cap,
    int32_t *out_w,
    int32_t *out_h,
    float *out_crop4
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !out_buf || !out_w || !out_h) {
        return 0;
    }

    int32_t bytes = 0;
    pthread_mutex_lock(&handle->pf_mu);
    if (handle->pf_ready &&
        handle->pf_res_buf &&
        handle->pf_res_bytes > 0 &&
        handle->pf_res_page == page_1based &&
        handle->pf_res_h == target_h &&
        handle->pf_res_crop == autocrop &&
        handle->pf_res_theme == theme &&
        out_cap >= (size_t)handle->pf_res_bytes) {
        bytes = handle->pf_res_bytes;
        memcpy(out_buf, handle->pf_res_buf, (size_t)bytes);
        *out_w = handle->pf_res_w;
        *out_h = handle->pf_res_h_px;
        if (out_crop4) {
            out_crop4[0] = handle->pf_res_crop4[0];
            out_crop4[1] = handle->pf_res_crop4[1];
            out_crop4[2] = handle->pf_res_crop4[2];
            out_crop4[3] = handle->pf_res_crop4[3];
        }
        handle->pf_ready = 0;
    }
    pthread_mutex_unlock(&handle->pf_mu);
    return bytes;
}

int32_t lux_mupdf_extract_page_text(
    void *raw,
    int32_t page_1based,
    uint8_t *out_utf8,
    size_t out_cap
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_utf8 || out_cap == 0) {
        return -1;
    }
    if (page_1based < 1 || page_1based > handle->page_count) {
        return -2;
    }

    fz_context *ctx = handle->ctx;
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    fz_stext_page *stext = NULL;
    fz_buffer *buf = NULL;
    int32_t result = -3;

    fz_var(page);
    fz_var(stext);
    fz_var(buf);
    fz_var(result);

    fz_try(ctx) {
        page = fz_load_page(ctx, handle->doc, page_idx);
        stext = fz_new_stext_page_from_page(ctx, page, NULL);
        buf = fz_new_buffer_from_stext_page(ctx, stext);

        unsigned char *data = NULL;
        size_t len = fz_buffer_storage(ctx, buf, &data);
        size_t max_copy = out_cap - 1;
        size_t copy_len = len <= max_copy ? len : max_copy;

        /* Avoid truncating in the middle of a multi-byte UTF-8 sequence. */
        if (copy_len < len && data) {
            while (copy_len > 0 && (data[copy_len] & 0xC0) == 0x80) {
                copy_len--;
            }
        }
        if (copy_len > (size_t)INT32_MAX) {
            copy_len = (size_t)INT32_MAX;
        }
        if (copy_len > 0 && data) {
            memcpy(out_utf8, data, copy_len);
        }
        out_utf8[copy_len] = '\0';
        result = (int32_t)copy_len;
    }
    fz_always(ctx) {
        if (buf) fz_drop_buffer(ctx, buf);
        if (stext) fz_drop_stext_page(ctx, stext);
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        out_utf8[0] = '\0';
        return -3;
    }

    return result;
}

int32_t lux_mupdf_search_page_rects(
    void *raw,
    int32_t page_1based,
    const char *needle,
    float *out_rects,
    int32_t max_rects
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !needle || !out_rects || max_rects <= 0) {
        return -1;
    }
    if (page_1based < 1 || page_1based > handle->page_count) {
        return -2;
    }
    if (needle[0] == '\0') {
        return 0;
    }

    fz_context *ctx = handle->ctx;
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    int *hit_mark = (int *)calloc((size_t)max_rects, sizeof(int));
    fz_quad *quads = (fz_quad *)malloc((size_t)max_rects * sizeof(fz_quad));
    int32_t result = -3;

    if (!hit_mark || !quads) {
        free(hit_mark);
        free(quads);
        return -4;
    }

    fz_var(page);
    fz_var(result);

    fz_try(ctx) {
        page = fz_load_page(ctx, handle->doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bw = bounds.x1 - bounds.x0;
        float bh = bounds.y1 - bounds.y0;
        if (bw < 1.0f) bw = 1.0f;
        if (bh < 1.0f) bh = 1.0f;

        int count = fz_search_page(ctx, page, needle, hit_mark, quads, max_rects);
        if (count < 0) count = 0;
        if (count > max_rects) count = max_rects;

        for (int i = 0; i < count; i++) {
            fz_rect r = fz_rect_from_quad(quads[i]);
            out_rects[i * 4 + 0] = clamp01((r.x0 - bounds.x0) / bw);
            out_rects[i * 4 + 1] = clamp01((r.y0 - bounds.y0) / bh);
            out_rects[i * 4 + 2] = clamp01((r.x1 - bounds.x0) / bw);
            out_rects[i * 4 + 3] = clamp01((r.y1 - bounds.y0) / bh);
        }
        result = (int32_t)count;
    }
    fz_always(ctx) {
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        free(hit_mark);
        free(quads);
        return -3;
    }

    free(hit_mark);
    free(quads);
    return result;
}

typedef struct {
    fz_stext_line *line;
    int32_t c;
    float x0, y0, x1, y1;
} LuxCharBox;

static size_t encode_utf8_cp(uint32_t cp, uint8_t *out, size_t avail) {
    if (cp <= 0x7fu) {
        if (avail < 1) return 0;
        out[0] = (uint8_t)cp;
        return 1;
    }
    if (cp <= 0x7ffu) {
        if (avail < 2) return 0;
        out[0] = (uint8_t)(0xc0u | (cp >> 6));
        out[1] = (uint8_t)(0x80u | (cp & 0x3fu));
        return 2;
    }
    if (cp <= 0xffffu) {
        if (avail < 3) return 0;
        out[0] = (uint8_t)(0xe0u | (cp >> 12));
        out[1] = (uint8_t)(0x80u | ((cp >> 6) & 0x3fu));
        out[2] = (uint8_t)(0x80u | (cp & 0x3fu));
        return 3;
    }
    if (cp <= 0x10ffffu) {
        if (avail < 4) return 0;
        out[0] = (uint8_t)(0xf0u | (cp >> 18));
        out[1] = (uint8_t)(0x80u | ((cp >> 12) & 0x3fu));
        out[2] = (uint8_t)(0x80u | ((cp >> 6) & 0x3fu));
        out[3] = (uint8_t)(0x80u | (cp & 0x3fu));
        return 4;
    }
    return 0;
}

static int is_unicode_ws(int32_t c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == 0x00A0;
}

static float char_dist_sq(const LuxCharBox *cb, float px, float py) {
    float cx = (cb->x0 + cb->x1) * 0.5f;
    float cy = (cb->y0 + cb->y1) * 0.5f;
    float dx = px - cx;
    float dy = py - cy;
    /* Slightly favor same-line match so slightly off-line drags pick the right line */
    return dx * dx + dy * dy * 4.0f;
}

int32_t lux_mupdf_select_line_rects(
    void *raw,
    int32_t page_1based,
    float nx0,
    float ny0,
    float nx1,
    float ny1,
    float *out_rects,
    int32_t max_rects
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_rects || max_rects <= 0) {
        return 0;
    }
    if (page_1based < 1 || page_1based > handle->page_count) {
        return 0;
    }

    fz_context *ctx = handle->ctx;
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    fz_stext_page *stext = NULL;
    LuxCharBox *chars = NULL;
    int32_t count = 0;

    fz_var(page);
    fz_var(stext);
    fz_var(chars);
    fz_var(count);

    fz_try(ctx) {
        page = fz_load_page(ctx, handle->doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bw = bounds.x1 - bounds.x0;
        float bh = bounds.y1 - bounds.y0;
        if (bw < 1.0f) bw = 1.0f;
        if (bh < 1.0f) bh = 1.0f;

        stext = fz_new_stext_page_from_page(ctx, page, NULL);

        size_t cap = 1024;
        size_t nchars = 0;
        chars = (LuxCharBox *)malloc(cap * sizeof(LuxCharBox));
        if (chars) {
            for (fz_stext_block *blk = stext->first_block; blk; blk = blk->next) {
                if (blk->type != FZ_STEXT_BLOCK_TEXT) continue;
                for (fz_stext_line *ln = blk->u.t.first_line; ln; ln = ln->next) {
                    for (fz_stext_char *ch = ln->first_char; ch; ch = ch->next) {
                        fz_rect r = fz_rect_from_quad(ch->quad);
                        if (r.x1 <= r.x0 || r.y1 <= r.y0) continue;
                        if (nchars >= cap) {
                            size_t ncap = cap * 2;
                            LuxCharBox *tmp = (LuxCharBox *)realloc(chars, ncap * sizeof(LuxCharBox));
                            if (!tmp) break;
                            chars = tmp;
                            cap = ncap;
                        }
                        chars[nchars].line = ln;
                        chars[nchars].c = ch->c;
                        chars[nchars].x0 = r.x0;
                        chars[nchars].y0 = r.y0;
                        chars[nchars].x1 = r.x1;
                        chars[nchars].y1 = r.y1;
                        nchars++;
                    }
                }
            }
        }

        if (nchars > 0) {
            float sx0 = bounds.x0 + clamp01(nx0) * bw;
            float sy0 = bounds.y0 + clamp01(ny0) * bh;
            float sx1 = bounds.x0 + clamp01(nx1) * bw;
            float sy1 = bounds.y0 + clamp01(ny1) * bh;

            size_t i0 = 0;
            size_t i1 = 0;
            float best0 = char_dist_sq(&chars[0], sx0, sy0);
            float best1 = char_dist_sq(&chars[0], sx1, sy1);
            for (size_t i = 1; i < nchars; i++) {
                float d0 = char_dist_sq(&chars[i], sx0, sy0);
                if (d0 < best0) {
                    best0 = d0;
                    i0 = i;
                }
                float d1 = char_dist_sq(&chars[i], sx1, sy1);
                if (d1 < best1) {
                    best1 = d1;
                    i1 = i;
                }
            }

            size_t lo = i0 <= i1 ? i0 : i1;
            size_t hi = i0 <= i1 ? i1 : i0;

            /* Group lo..hi into linear per-line strips */
            fz_stext_line *cur_line = NULL;
            for (size_t i = lo; i <= hi; i++) {
                const LuxCharBox *cb = &chars[i];
                if (count > 0 && cb->line == cur_line) {
                    float *dst = out_rects + (size_t)(count - 1) * 4;
                    if (cb->x0 < dst[0]) dst[0] = cb->x0;
                    if (cb->y0 < dst[1]) dst[1] = cb->y0;
                    if (cb->x1 > dst[2]) dst[2] = cb->x1;
                    if (cb->y1 > dst[3]) dst[3] = cb->y1;
                } else {
                    if (count >= max_rects) break;
                    cur_line = cb->line;
                    float *dst = out_rects + (size_t)count * 4;
                    dst[0] = cb->x0;
                    dst[1] = cb->y0;
                    dst[2] = cb->x1;
                    dst[3] = cb->y1;
                    count++;
                }
            }

            /* De-overlap vertically adjacent strips */
            for (int32_t i = 1; i < count; i++) {
                float *prev = out_rects + (size_t)(i - 1) * 4;
                float *cur = out_rects + (size_t)i * 4;
                if (cur[1] < prev[3] && cur[0] < prev[2] && cur[2] > prev[0]) {
                    float mid = (prev[3] + cur[1]) * 0.5f;
                    if (mid > prev[1] && mid < cur[3]) {
                        prev[3] = mid;
                        cur[1] = mid;
                    }
                }
            }

            /* Normalize to [0..1] */
            for (int32_t i = 0; i < count; i++) {
                float *r = out_rects + (size_t)i * 4;
                r[0] = clamp01((r[0] - bounds.x0) / bw);
                r[1] = clamp01((r[1] - bounds.y0) / bh);
                r[2] = clamp01((r[2] - bounds.x0) / bw);
                r[3] = clamp01((r[3] - bounds.y0) / bh);
            }
        }
    }
    fz_always(ctx) {
        if (stext) fz_drop_stext_page(ctx, stext);
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        count = 0;
    }

    free(chars);
    return count;
}

int32_t lux_mupdf_select_text(
    void *raw,
    int32_t page_1based,
    float nx0,
    float ny0,
    float nx1,
    float ny1,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!out_utf8 || out_cap == 0) {
        return 0;
    }
    out_utf8[0] = '\0';

    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc) {
        return 0;
    }
    if (page_1based < 1 || page_1based > handle->page_count) {
        return 0;
    }

    fz_context *ctx = handle->ctx;
    int32_t page_idx = page_1based - 1;
    fz_page *page = NULL;
    fz_stext_page *stext = NULL;
    LuxCharBox *chars = NULL;
    int32_t out_len = 0;

    fz_var(page);
    fz_var(stext);
    fz_var(chars);
    fz_var(out_len);

    fz_try(ctx) {
        page = fz_load_page(ctx, handle->doc, page_idx);
        fz_rect bounds = fz_bound_page(ctx, page);
        float bw = bounds.x1 - bounds.x0;
        float bh = bounds.y1 - bounds.y0;
        if (bw < 1.0f) bw = 1.0f;
        if (bh < 1.0f) bh = 1.0f;

        stext = fz_new_stext_page_from_page(ctx, page, NULL);

        size_t cap = 1024;
        size_t nchars = 0;
        chars = (LuxCharBox *)malloc(cap * sizeof(LuxCharBox));
        if (chars) {
            for (fz_stext_block *blk = stext->first_block; blk; blk = blk->next) {
                if (blk->type != FZ_STEXT_BLOCK_TEXT) continue;
                for (fz_stext_line *ln = blk->u.t.first_line; ln; ln = ln->next) {
                    for (fz_stext_char *ch = ln->first_char; ch; ch = ch->next) {
                        fz_rect r = fz_rect_from_quad(ch->quad);
                        if (r.x1 <= r.x0 || r.y1 <= r.y0) continue;
                        if (nchars >= cap) {
                            size_t ncap = cap * 2;
                            LuxCharBox *tmp = (LuxCharBox *)realloc(chars, ncap * sizeof(LuxCharBox));
                            if (!tmp) break;
                            chars = tmp;
                            cap = ncap;
                        }
                        chars[nchars].line = ln;
                        chars[nchars].c = ch->c;
                        chars[nchars].x0 = r.x0;
                        chars[nchars].y0 = r.y0;
                        chars[nchars].x1 = r.x1;
                        chars[nchars].y1 = r.y1;
                        nchars++;
                    }
                }
            }
        }

        if (nchars > 0) {
            float sx0 = bounds.x0 + clamp01(nx0) * bw;
            float sy0 = bounds.y0 + clamp01(ny0) * bh;
            float sx1 = bounds.x0 + clamp01(nx1) * bw;
            float sy1 = bounds.y0 + clamp01(ny1) * bh;

            size_t i0 = 0;
            size_t i1 = 0;
            float best0 = char_dist_sq(&chars[0], sx0, sy0);
            float best1 = char_dist_sq(&chars[0], sx1, sy1);
            for (size_t i = 1; i < nchars; i++) {
                float d0 = char_dist_sq(&chars[i], sx0, sy0);
                if (d0 < best0) {
                    best0 = d0;
                    i0 = i;
                }
                float d1 = char_dist_sq(&chars[i], sx1, sy1);
                if (d1 < best1) {
                    best1 = d1;
                    i1 = i;
                }
            }

            size_t lo = i0 <= i1 ? i0 : i1;
            size_t hi = i0 <= i1 ? i1 : i0;

            size_t pos = 0;
            size_t max_write = out_cap - 1;
            int last_ws = 1;
            fz_stext_line *cur_line = NULL;
            for (size_t i = lo; i <= hi; i++) {
                const LuxCharBox *cb = &chars[i];
                if (cur_line && cb->line != cur_line) {
                    if (!last_ws && pos < max_write) {
                        out_utf8[pos++] = ' ';
                        last_ws = 1;
                    }
                }
                cur_line = cb->line;
                int32_t cp = cb->c;
                if (cp <= 0 || (cp >= 0xD800 && cp <= 0xDFFF)) {
                    continue;
                }
                if (is_unicode_ws(cp)) {
                    if (!last_ws && pos < max_write) {
                        out_utf8[pos++] = ' ';
                        last_ws = 1;
                    }
                    continue;
                }
                size_t wrote = encode_utf8_cp((uint32_t)cp, out_utf8 + pos, max_write - pos);
                if (wrote == 0) {
                    break;
                }
                pos += wrote;
                last_ws = 0;
            }
            while (pos > 0 && out_utf8[pos - 1] == ' ') {
                pos--;
            }
            out_utf8[pos] = '\0';
            if (pos > (size_t)INT32_MAX) {
                pos = (size_t)INT32_MAX;
            }
            out_len = (int32_t)pos;
        }
    }
    fz_always(ctx) {
        if (stext) fz_drop_stext_page(ctx, stext);
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        out_utf8[0] = '\0';
        out_len = 0;
    }

    free(chars);
    return out_len;
}

extern int32_t lux_db_begin(void *raw);
extern int32_t lux_db_index_page(void *raw, const char *book_id, int32_t page_1based, const char *text);
extern int32_t lux_db_commit(void *raw);

typedef struct {
    const char *path;
    int32_t start_idx;
    int32_t end_idx;
    char **texts;
} FtsIndexTask;

static char *extract_page_to_heap(fz_context *ctx, fz_document *doc, int32_t idx) {
    fz_page *page = NULL;
    fz_stext_page *stext = NULL;
    fz_buffer *buf = NULL;
    char *copy = NULL;
    fz_var(page);
    fz_var(stext);
    fz_var(buf);
    fz_var(copy);

    fz_try(ctx) {
        page = fz_load_page(ctx, doc, idx);
        stext = fz_new_stext_page_from_page(ctx, page, NULL);
        buf = fz_new_buffer_from_stext_page(ctx, stext);

        unsigned char *data = NULL;
        size_t len = fz_buffer_storage(ctx, buf, &data);
        if (len > 0 && data) {
            copy = (char *)malloc(len + 1);
            if (copy) {
                memcpy(copy, data, len);
                copy[len] = '\0';
            }
        }
    }
    fz_always(ctx) {
        if (buf) fz_drop_buffer(ctx, buf);
        if (stext) fz_drop_stext_page(ctx, stext);
        if (page) fz_drop_page(ctx, page);
    }
    fz_catch(ctx) {
        free(copy);
        copy = NULL;
    }
    return copy;
}

static void *fts_index_worker(void *arg) {
    FtsIndexTask *task = (FtsIndexTask *)arg;
    fz_context *ctx = fz_new_context(NULL, NULL, 4 << 20);
    if (!ctx) {
        return NULL;
    }
    lux_configure_warnings(ctx);

    fz_document *doc = NULL;
    fz_var(doc);
    fz_try(ctx) {
        fz_register_document_handlers(ctx);
        doc = fz_open_document(ctx, task->path);
    }
    fz_catch(ctx) {
        if (doc) {
            fz_drop_document(ctx, doc);
        }
        fz_drop_context(ctx);
        return NULL;
    }

    for (int32_t idx = task->start_idx; idx < task->end_idx; idx++) {
        task->texts[idx] = extract_page_to_heap(ctx, doc, idx);
    }

    fz_drop_document(ctx, doc);
    fz_drop_context(ctx);
    return NULL;
}

int32_t lux_mupdf_index_book_fts_parallel(
    void *mupdf_raw,
    void *db_raw,
    const char *book_id,
    int32_t num_threads
) {
    LuxMuPdf *handle = (LuxMuPdf *)mupdf_raw;
    if (!handle || !handle->path || !db_raw || !book_id) {
        return -1;
    }
    int32_t page_count = handle->page_count;
    if (page_count <= 0) {
        return 0;
    }

    if (num_threads <= 0) {
        num_threads = 4;
    }
    if (num_threads < 1) {
        num_threads = 1;
    }
    if (num_threads > 8) {
        num_threads = 8;
    }
    if (num_threads > page_count) {
        num_threads = page_count;
    }

    char **texts = (char **)calloc((size_t)page_count, sizeof(char *));
    if (!texts) {
        return -2;
    }

    FtsIndexTask tasks[8];
    pthread_t threads[8];
    int started[8] = {0};

    int32_t base = page_count / num_threads;
    int32_t rem = page_count % num_threads;
    int32_t cursor = 0;

    for (int32_t i = 0; i < num_threads; i++) {
        int32_t slice = base + (i < rem ? 1 : 0);
        tasks[i].path = handle->path;
        tasks[i].start_idx = cursor;
        tasks[i].end_idx = cursor + slice;
        tasks[i].texts = texts;
        cursor += slice;

        if (pthread_create(&threads[i], NULL, fts_index_worker, &tasks[i]) == 0) {
            started[i] = 1;
        } else {
            fts_index_worker(&tasks[i]);
        }
    }

    for (int32_t i = 0; i < num_threads; i++) {
        if (started[i]) {
            pthread_join(threads[i], NULL);
        }
    }

    int32_t indexed = 0;
    int32_t begin_rc = lux_db_begin(db_raw);
    if (begin_rc < 0) {
        for (int32_t i = 0; i < page_count; i++) {
            free(texts[i]);
        }
        free(texts);
        return -3;
    }

    for (int32_t p = 1; p <= page_count; p++) {
        char *text = texts[p - 1];
        if (text && text[0] != '\0') {
            if (lux_db_index_page(db_raw, book_id, p, text) >= 0) {
                indexed++;
            }
        }
    }

    int32_t commit_rc = lux_db_commit(db_raw);

    for (int32_t i = 0; i < page_count; i++) {
        free(texts[i]);
    }
    free(texts);

    if (commit_rc < 0) {
        return -4;
    }
    return indexed;
}

int32_t lux_mupdf_layout(void *raw, float w, float h, float font_pt) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc) {
        return -1;
    }
    if (w < 1.0f || h < 1.0f || font_pt < 1.0f) {
        return -2;
    }

    int32_t pages = -3;
    fz_var(pages);
    fz_try(handle->ctx) {
        fz_layout_document(handle->ctx, handle->doc, w, h, font_pt);
        pages = (int32_t)fz_count_pages(handle->ctx, handle->doc);
        handle->page_count = pages;
    }
    fz_catch(handle->ctx) {
        return -3;
    }
    return pages;
}

static int32_t resolve_outline_page_1based(
    fz_context *ctx,
    fz_document *doc,
    int32_t page_count,
    const fz_outline *item
) {
    int page_idx = -1;
    fz_var(page_idx);
    fz_try(ctx) {
        if (item->page.chapter >= 0 && item->page.page >= 0) {
            page_idx = fz_page_number_from_location(ctx, doc, item->page);
        } else if (item->uri && item->uri[0] != '\0') {
            fz_location loc = fz_resolve_link(ctx, doc, item->uri, NULL, NULL);
            if (loc.chapter >= 0 && loc.page >= 0) {
                page_idx = fz_page_number_from_location(ctx, doc, loc);
            }
        }
    }
    fz_catch(ctx) {
        page_idx = -1;
    }
    if (page_idx < 0 || (page_count > 0 && page_idx >= page_count)) {
        return -1;
    }
    return (int32_t)(page_idx + 1);
}

static int append_toc_entry(
    uint8_t *out_utf8,
    size_t out_cap,
    size_t *pos,
    int32_t page_1based,
    const char *title
) {
    if (*pos + 1 >= out_cap) {
        return 0;
    }
    size_t avail = out_cap - 1 - *pos;
    char prefix[32];
    int prefix_len = snprintf(prefix, sizeof(prefix), "%d\t", (int)page_1based);
    if (prefix_len <= 0 || (size_t)prefix_len >= sizeof(prefix)) {
        return 0;
    }
    size_t raw_title_len = title ? strlen(title) : 0;
    size_t need = (size_t)prefix_len + raw_title_len + 1;
    if (need > avail) {
        return 0;
    }
    memcpy(out_utf8 + *pos, prefix, (size_t)prefix_len);
    *pos += (size_t)prefix_len;
    for (size_t i = 0; i < raw_title_len; i++) {
        unsigned char c = (unsigned char)title[i];
        if (c == '\n' || c == '\r' || c == '\t') {
            out_utf8[(*pos)++] = ' ';
        } else {
            out_utf8[(*pos)++] = c;
        }
    }
    out_utf8[(*pos)++] = '\n';
    return 1;
}

int32_t lux_mupdf_get_toc(void *raw, uint8_t *out_utf8, size_t out_cap) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_utf8 || out_cap == 0) {
        return -1;
    }
    out_utf8[0] = '\0';

    fz_context *ctx = handle->ctx;
    fz_outline *outline = NULL;
    size_t pos = 0;
    int count = 0;
    const int max_entries = 64;
    int failed = 0;

    fz_var(outline);
    fz_var(pos);
    fz_var(count);
    fz_var(failed);

    fz_try(ctx) {
        outline = fz_load_outline(ctx, handle->doc);
        for (fz_outline *top = outline; top && count < max_entries; top = top->next) {
            int32_t p = resolve_outline_page_1based(ctx, handle->doc, handle->page_count, top);
            if (p > 0) {
                const char *title = (top->title && top->title[0] != '\0') ? top->title : "Section";
                if (!append_toc_entry(out_utf8, out_cap, &pos, p, title)) {
                    break;
                }
                count++;
            }
            for (fz_outline *sub = top->down; sub && count < max_entries; sub = sub->next) {
                int32_t sp = resolve_outline_page_1based(ctx, handle->doc, handle->page_count, sub);
                if (sp > 0) {
                    const char *stitle = (sub->title && sub->title[0] != '\0') ? sub->title : "Section";
                    if (!append_toc_entry(out_utf8, out_cap, &pos, sp, stitle)) {
                        count = max_entries;
                        break;
                    }
                    count++;
                }
            }
        }
    }
    fz_always(ctx) {
        if (outline) {
            fz_drop_outline(ctx, outline);
        }
    }
    fz_catch(ctx) {
        failed = 1;
    }

    if (failed) {
        out_utf8[0] = '\0';
        return -3;
    }
    out_utf8[pos] = '\0';
    if (pos > (size_t)INT32_MAX) {
        return -4;
    }
    return (int32_t)pos;
}

static void theme_bg_and_spine_bgra(int32_t theme, uint8_t bg[4], uint8_t spine[4]) {
    if (theme == 1) {
        /* Sepia background & divider #c8beaa */
        bg[0] = 214u; bg[1] = 237u; bg[2] = 247u; bg[3] = 255u;
        spine[0] = 0xaau; spine[1] = 0xbeu; spine[2] = 0xc8u; spine[3] = 255u;
    } else if (theme == 2) {
        /* Night background #141418 & divider #2a2a32 */
        bg[0] = 24u; bg[1] = 20u; bg[2] = 20u; bg[3] = 255u;
        spine[0] = 0x32u; spine[1] = 0x2au; spine[2] = 0x2au; spine[3] = 255u;
    } else {
        /* Light/original background #ffffff & divider #d0d0d5 */
        bg[0] = 255u; bg[1] = 255u; bg[2] = 255u; bg[3] = 255u;
        spine[0] = 0xd5u; spine[1] = 0xd0u; spine[2] = 0xd0u; spine[3] = 255u;
    }
}

int32_t lux_mupdf_render_spread_bgra(
    void *raw,
    int32_t page_1based,
    int32_t target_h,
    int32_t autocrop,
    int32_t theme,
    uint8_t *out_buf,
    size_t out_cap,
    int32_t *out_w,
    int32_t *out_h
) {
    LuxMuPdf *handle = (LuxMuPdf *)raw;
    if (!handle || !handle->ctx || !handle->doc || !out_buf || !out_w || !out_h) {
        return -1;
    }
    if (page_1based < 1 || page_1based > handle->page_count || target_h < 16) {
        return -2;
    }

    int has_right = (page_1based + 1 <= handle->page_count);
    size_t left_cap = compute_render_bytes(handle->ctx, handle->doc, page_1based, target_h);
    if (left_cap == 0) {
        return -3;
    }

    uint8_t *left_buf = (uint8_t *)malloc(left_cap);
    if (!left_buf) {
        return -4;
    }

    int32_t lw = 0;
    int32_t lh = 0;
    int32_t left_bytes = render_page_with_ctx(
        handle->ctx,
        handle->doc,
        handle->page_count,
        page_1based,
        target_h,
        autocrop,
        theme,
        left_buf,
        left_cap,
        &lw,
        &lh,
        NULL
    );
    if (left_bytes <= 0 || lw <= 0 || lh <= 0) {
        free(left_buf);
        return left_bytes < 0 ? left_bytes : -3;
    }

    if (!has_right) {
        int64_t total_bytes = (int64_t)lw * (int64_t)lh * 4;
        if (total_bytes <= 0 || total_bytes > INT32_MAX) {
            free(left_buf);
            return -4;
        }
        if (out_cap < (size_t)total_bytes) {
            free(left_buf);
            return -5;
        }
        memcpy(out_buf, left_buf, (size_t)total_bytes);
        *out_w = lw;
        *out_h = lh;
        free(left_buf);
        return (int32_t)total_bytes;
    }

    size_t right_cap = compute_render_bytes(handle->ctx, handle->doc, page_1based + 1, target_h);
    if (right_cap == 0) {
        free(left_buf);
        return -3;
    }
    uint8_t *right_buf = (uint8_t *)malloc(right_cap);
    if (!right_buf) {
        free(left_buf);
        return -4;
    }

    int32_t rw = 0;
    int32_t rh = 0;
    int32_t right_bytes = render_page_with_ctx(
        handle->ctx,
        handle->doc,
        handle->page_count,
        page_1based + 1,
        target_h,
        autocrop,
        theme,
        right_buf,
        right_cap,
        &rw,
        &rh,
        NULL
    );
    if (right_bytes <= 0 || rw <= 0 || rh <= 0) {
        free(right_buf);
        free(left_buf);
        return right_bytes < 0 ? right_bytes : -3;
    }

    const int32_t divider_w = 2;
    int64_t total_w64 = (int64_t)lw + (int64_t)divider_w + (int64_t)rw;
    int32_t total_h = lh >= rh ? lh : rh;
    int64_t total_bytes = total_w64 * (int64_t)total_h * 4;
    if (total_w64 <= 0 || total_w64 > INT32_MAX || total_h <= 0 || total_bytes <= 0 || total_bytes > INT32_MAX) {
        free(right_buf);
        free(left_buf);
        return -4;
    }
    if (out_cap < (size_t)total_bytes) {
        free(right_buf);
        free(left_buf);
        return -5;
    }

    int32_t total_w = (int32_t)total_w64;
    uint8_t bg[4];
    uint8_t spine[4];
    theme_bg_and_spine_bgra(theme, bg, spine);

    size_t total_pixels = (size_t)total_w * (size_t)total_h;
    for (size_t i = 0; i < total_pixels; i++) {
        uint8_t *dst = out_buf + i * 4;
        dst[0] = bg[0];
        dst[1] = bg[1];
        dst[2] = bg[2];
        dst[3] = bg[3];
    }

    int32_t left_y0 = (total_h - lh) / 2;
    size_t left_row_bytes = (size_t)lw * 4;
    for (int32_t y = 0; y < lh; y++) {
        uint8_t *dst = out_buf + (size_t)(left_y0 + y) * (size_t)total_w * 4;
        const uint8_t *src = left_buf + (size_t)y * left_row_bytes;
        memcpy(dst, src, left_row_bytes);
    }

    for (int32_t y = 0; y < total_h; y++) {
        uint8_t *dst = out_buf + ((size_t)y * (size_t)total_w + (size_t)lw) * 4;
        dst[0] = spine[0];
        dst[1] = spine[1];
        dst[2] = spine[2];
        dst[3] = spine[3];
        dst[4] = spine[0];
        dst[5] = spine[1];
        dst[6] = spine[2];
        dst[7] = spine[3];
    }

    int32_t right_y0 = (total_h - rh) / 2;
    size_t right_row_bytes = (size_t)rw * 4;
    size_t right_x_off = (size_t)(lw + divider_w) * 4;
    for (int32_t y = 0; y < rh; y++) {
        uint8_t *dst = out_buf + (size_t)(right_y0 + y) * (size_t)total_w * 4 + right_x_off;
        const uint8_t *src = right_buf + (size_t)y * right_row_bytes;
        memcpy(dst, src, right_row_bytes);
    }

    free(right_buf);
    free(left_buf);
    *out_w = total_w;
    *out_h = total_h;
    return (int32_t)total_bytes;
}
