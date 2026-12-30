#define _POSIX_C_SOURCE 200809L

#include <ctype.h>
#include <sqlite3.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct {
    sqlite3 *db;
    sqlite3_stmt *stmt_has_index;
    sqlite3_stmt *stmt_index_page;
    sqlite3_stmt *stmt_search_fts;
    sqlite3_stmt *stmt_load_page_annotations;
    sqlite3_stmt *stmt_save_highlight;
    sqlite3_stmt *stmt_count_book_annotations;
    sqlite3_stmt *stmt_find_book_by_source;
    sqlite3_stmt *stmt_save_progress;
    sqlite3_stmt *stmt_list_books;
    sqlite3_stmt *stmt_list_book_notes;
} LuxDb;

static float clamp01(float v) {
    if (!(v >= 0.0f)) {
        return 0.0f;
    }
    if (v > 1.0f) {
        return 1.0f;
    }
    return v;
}

static int json_extract_float(const char *json, const char *key, float *out_val) {
    if (!json || !key || !out_val) {
        return 0;
    }
    size_t key_len = strlen(key);
    const char *p = json;

    while ((p = strchr(p, '"')) != NULL) {
        p++;
        if (strncmp(p, key, key_len) == 0 && p[key_len] == '"') {
            const char *q = p + key_len + 1;
            while (*q && isspace((unsigned char)*q)) {
                q++;
            }
            if (*q != ':') {
                continue;
            }
            q++;
            while (*q && isspace((unsigned char)*q)) {
                q++;
            }
            char *end = NULL;
            float val = strtof(q, &end);
            if (end != q) {
                *out_val = val;
                return 1;
            }
            return 0;
        }
    }
    return 0;
}

static int parse_rect_json(const char *json, float *x0, float *y0, float *x1, float *y1) {
    float x = 0.0f, y = 0.0f, w = 0.0f, h = 0.0f;
    if (json_extract_float(json, "x", &x) &&
        json_extract_float(json, "y", &y) &&
        json_extract_float(json, "w", &w) &&
        json_extract_float(json, "h", &h)) {
        *x0 = clamp01(x);
        *y0 = clamp01(y);
        *x1 = clamp01(x + w);
        *y1 = clamp01(y + h);
        return 1;
    }

    float vx0 = 0.0f, vy0 = 0.0f, vx1 = 0.0f, vy1 = 0.0f;
    if (json_extract_float(json, "x0", &vx0) &&
        json_extract_float(json, "y0", &vy0) &&
        json_extract_float(json, "x1", &vx1) &&
        json_extract_float(json, "y1", &vy1)) {
        *x0 = clamp01(vx0);
        *y0 = clamp01(vy0);
        *x1 = clamp01(vx1);
        *y1 = clamp01(vy1);
        return 1;
    }

    return 0;
}

static char *quote_fts5_query(const char *query) {
    size_t len = strlen(query);
    size_t quotes = 0;
    for (size_t i = 0; i < len; i++) {
        if (query[i] == '"') {
            quotes++;
        }
    }

    char *out = (char *)malloc(len + quotes + 3);
    if (!out) {
        return NULL;
    }

    size_t pos = 0;
    out[pos++] = '"';
    for (size_t i = 0; i < len; i++) {
        if (query[i] == '"') {
            out[pos++] = '"';
        }
        out[pos++] = query[i];
    }
    out[pos++] = '"';
    out[pos] = '\0';
    return out;
}

void lux_db_close(void *raw) {
    if (!raw) {
        return;
    }
    LuxDb *ctx = (LuxDb *)raw;
    if (ctx->stmt_has_index) {
        sqlite3_finalize(ctx->stmt_has_index);
    }
    if (ctx->stmt_index_page) {
        sqlite3_finalize(ctx->stmt_index_page);
    }
    if (ctx->stmt_search_fts) {
        sqlite3_finalize(ctx->stmt_search_fts);
    }
    if (ctx->stmt_load_page_annotations) {
        sqlite3_finalize(ctx->stmt_load_page_annotations);
    }
    if (ctx->stmt_save_highlight) {
        sqlite3_finalize(ctx->stmt_save_highlight);
    }
    if (ctx->stmt_count_book_annotations) {
        sqlite3_finalize(ctx->stmt_count_book_annotations);
    }
    if (ctx->stmt_find_book_by_source) {
        sqlite3_finalize(ctx->stmt_find_book_by_source);
    }
    if (ctx->stmt_save_progress) {
        sqlite3_finalize(ctx->stmt_save_progress);
    }
    if (ctx->stmt_list_books) {
        sqlite3_finalize(ctx->stmt_list_books);
    }
    if (ctx->stmt_list_book_notes) {
        sqlite3_finalize(ctx->stmt_list_book_notes);
    }
    if (ctx->db) {
        sqlite3_close(ctx->db);
    }
    free(ctx);
}

void *lux_db_open(const char *db_path) {
    if (!db_path || db_path[0] == '\0') {
        return NULL;
    }

    LuxDb *ctx = (LuxDb *)calloc(1, sizeof(LuxDb));
    if (!ctx) {
        return NULL;
    }

    if (sqlite3_open(db_path, &ctx->db) != SQLITE_OK) {
        lux_db_close(ctx);
        return NULL;
    }

    static const char *const kInitSql =
        "PRAGMA journal_mode=WAL;"
        "PRAGMA synchronous=NORMAL;"
        "PRAGMA busy_timeout=3000;"
        "CREATE VIRTUAL TABLE IF NOT EXISTS fragments_fts USING fts5("
        "book_id UNINDEXED, fragment_idx UNINDEXED, page UNINDEXED, text, "
        "tokenize='unicode61 remove_diacritics 2');"
        "CREATE TABLE IF NOT EXISTS books ("
        "id TEXT PRIMARY KEY, book TEXT, pdf BLOB, position INTEGER DEFAULT 0, "
        "source TEXT, book_toc TEXT);"
        "CREATE TABLE IF NOT EXISTS annotations ("
        "id TEXT PRIMARY KEY, "
        "book_id TEXT NOT NULL, "
        "fragment_idx INTEGER NOT NULL, "
        "page INTEGER, "
        "quote TEXT NOT NULL, "
        "note TEXT NOT NULL DEFAULT '', "
        "color TEXT NOT NULL DEFAULT 'yellow', "
        "rect_json TEXT, "
        "source TEXT NOT NULL DEFAULT 'user', "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT);";

    if (sqlite3_exec(ctx->db, kInitSql, NULL, NULL, NULL) != SQLITE_OK) {
        lux_db_close(ctx);
        return NULL;
    }

    static const char *const kHasIndexSql =
        "SELECT 1 FROM fragments_fts WHERE book_id = ? LIMIT 1;";
    static const char *const kIndexPageSql =
        "INSERT INTO fragments_fts(book_id, fragment_idx, page, text) "
        "VALUES (?, ?, ?, ?);";
    static const char *const kSearchFtsSql =
        "SELECT DISTINCT page FROM fragments_fts "
        "WHERE book_id = ? AND fragments_fts MATCH ? "
        "ORDER BY CAST(page AS INTEGER) LIMIT ?;";
    static const char *const kLoadPageAnnotationsSql =
        "SELECT rect_json FROM annotations "
        "WHERE book_id = ? AND page = ? AND rect_json IS NOT NULL;";
    static const char *const kSaveHighlightSql =
        "INSERT INTO annotations "
        "(id, book_id, fragment_idx, page, quote, note, color, rect_json, source, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'user', ?, ?);";
    static const char *const kCountBookAnnotationsSql =
        "SELECT COUNT(*) FROM annotations WHERE book_id = ?;";
    static const char *const kFindBookBySourceSql =
        "SELECT id, COALESCE(position, 0) FROM books "
        "WHERE source = ?1 OR source LIKE '%/' || ?2 "
        "ORDER BY rowid DESC LIMIT 1;";
    static const char *const kSaveProgressSql =
        "UPDATE books SET position = ? WHERE id = ?;";
    static const char *const kListBooksSql =
        "SELECT id, COALESCE(source, ''), COALESCE(position, 0) FROM books "
        "WHERE id != 'demo' AND source IS NOT NULL AND source != '' "
        "ORDER BY rowid DESC LIMIT 32;";
    static const char *const kListBookNotesSql =
        "SELECT COALESCE(page, 1), COALESCE(quote, ''), COALESCE(note, '') "
        "FROM annotations WHERE book_id = ? "
        "ORDER BY page, created_at LIMIT 40;";

    if (sqlite3_prepare_v2(ctx->db, kHasIndexSql, -1, &ctx->stmt_has_index, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kIndexPageSql, -1, &ctx->stmt_index_page, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kSearchFtsSql, -1, &ctx->stmt_search_fts, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kLoadPageAnnotationsSql, -1, &ctx->stmt_load_page_annotations, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kSaveHighlightSql, -1, &ctx->stmt_save_highlight, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kCountBookAnnotationsSql, -1, &ctx->stmt_count_book_annotations, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kFindBookBySourceSql, -1, &ctx->stmt_find_book_by_source, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kSaveProgressSql, -1, &ctx->stmt_save_progress, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kListBooksSql, -1, &ctx->stmt_list_books, NULL) != SQLITE_OK ||
        sqlite3_prepare_v2(ctx->db, kListBookNotesSql, -1, &ctx->stmt_list_book_notes, NULL) != SQLITE_OK) {
        lux_db_close(ctx);
        return NULL;
    }

    return ctx;
}

int32_t lux_db_has_index(void *raw, const char *book_id) {
    if (!raw || !book_id) {
        return 0;
    }
    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_has_index;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int rc = sqlite3_step(stmt);
    sqlite3_reset(stmt);
    return (rc == SQLITE_ROW) ? 1 : 0;
}

int32_t lux_db_begin(void *raw) {
    if (!raw) {
        return 0;
    }
    LuxDb *ctx = (LuxDb *)raw;
    return (sqlite3_exec(ctx->db, "BEGIN IMMEDIATE;", NULL, NULL, NULL) == SQLITE_OK) ? 1 : 0;
}

int32_t lux_db_commit(void *raw) {
    if (!raw) {
        return 0;
    }
    LuxDb *ctx = (LuxDb *)raw;
    return (sqlite3_exec(ctx->db, "COMMIT;", NULL, NULL, NULL) == SQLITE_OK) ? 1 : 0;
}

int32_t lux_db_index_page(void *raw, const char *book_id, int32_t page_1based, const char *text) {
    if (!raw || !book_id || !text || page_1based <= 0) {
        return 0;
    }
    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_index_page;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 2, page_1based - 1) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 3, page_1based) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 4, text, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int rc = sqlite3_step(stmt);
    sqlite3_reset(stmt);
    return (rc == SQLITE_DONE) ? 1 : 0;
}

int32_t lux_db_search_fts(void *raw, const char *book_id, const char *query, int32_t *out_pages, int32_t max_hits) {
    if (!raw || !book_id || !query || query[0] == '\0' || !out_pages || max_hits <= 0) {
        return 0;
    }

    char *quoted = quote_fts5_query(query);
    if (!quoted) {
        return 0;
    }

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_search_fts;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 2, quoted, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 3, max_hits) != SQLITE_OK) {
        free(quoted);
        return 0;
    }

    int32_t count = 0;
    while (count < max_hits && sqlite3_step(stmt) == SQLITE_ROW) {
        out_pages[count++] = (int32_t)sqlite3_column_int(stmt, 0);
    }

    sqlite3_reset(stmt);
    free(quoted);
    return count;
}

int32_t lux_db_load_page_annotations(void *raw, const char *book_id, int32_t page_1based, float *out_rects, int32_t max_rects) {
    if (!raw || !book_id || page_1based <= 0 || !out_rects || max_rects <= 0) {
        return 0;
    }

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_load_page_annotations;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 2, page_1based) != SQLITE_OK) {
        return 0;
    }

    int32_t count = 0;
    while (count < max_rects && sqlite3_step(stmt) == SQLITE_ROW) {
        const unsigned char *rect_text = sqlite3_column_text(stmt, 0);
        if (!rect_text) {
            continue;
        }
        float x0 = 0.0f, y0 = 0.0f, x1 = 0.0f, y1 = 0.0f;
        if (parse_rect_json((const char *)rect_text, &x0, &y0, &x1, &y1)) {
            out_rects[count * 4 + 0] = x0;
            out_rects[count * 4 + 1] = y0;
            out_rects[count * 4 + 2] = x1;
            out_rects[count * 4 + 3] = y1;
            count++;
        }
    }

    sqlite3_reset(stmt);
    return count;
}

int32_t lux_db_save_highlight(void *raw, const char *book_id, int32_t page_1based, float x0, float y0, float x1, float y1, const char *quote, const char *note, const char *color) {
    if (!raw || !book_id || book_id[0] == '\0' || page_1based <= 0) {
        return 0;
    }

    float cx0 = clamp01(x0);
    float cy0 = clamp01(y0);
    float cx1 = clamp01(x1);
    float cy1 = clamp01(y1);
    float min_x = (cx0 <= cx1) ? cx0 : cx1;
    float max_x = (cx0 <= cx1) ? cx1 : cx0;
    float min_y = (cy0 <= cy1) ? cy0 : cy1;
    float max_y = (cy0 <= cy1) ? cy1 : cy0;
    float w = max_x - min_x;
    float h = max_y - min_y;

    const char *safe_quote = quote ? quote : "";
    const char *safe_note = note ? note : "";
    const char *safe_color = (color && color[0] != '\0') ? color : "yellow";

    struct timespec ts;
    int64_t epoch_ms = 0;
    time_t now = 0;
    if (clock_gettime(CLOCK_REALTIME, &ts) == 0) {
        epoch_ms = (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
        now = ts.tv_sec;
    } else {
        now = time(NULL);
        epoch_ms = (int64_t)now * 1000LL;
    }

    struct tm utc;
    if (!gmtime_r(&now, &utc)) {
        return 0;
    }

    char ts_buf[32];
    if (strftime(ts_buf, sizeof(ts_buf), "%Y-%m-%dT%H:%M:%SZ", &utc) == 0) {
        return 0;
    }

    static uint64_t hl_counter = 0;
    uint64_t seq = ++hl_counter;
    char id_buf[64];
    snprintf(id_buf, sizeof(id_buf), "hl_%lld_%llu", (long long)epoch_ms, (unsigned long long)seq);

    char rect_buf[128];
    snprintf(rect_buf, sizeof(rect_buf), "{\"x\":%.5f,\"y\":%.5f,\"w\":%.5f,\"h\":%.5f}",
             min_x, min_y, w, h);

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_save_highlight;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, id_buf, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 2, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 3, page_1based - 1) != SQLITE_OK ||
        sqlite3_bind_int(stmt, 4, page_1based) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 5, safe_quote, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 6, safe_note, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 7, safe_color, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 8, rect_buf, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 9, ts_buf, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 10, ts_buf, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int rc = sqlite3_step(stmt);
    sqlite3_reset(stmt);
    return (rc == SQLITE_DONE) ? 1 : 0;
}

int32_t lux_db_count_book_annotations(void *raw, const char *book_id) {
    if (!raw || !book_id) {
        return 0;
    }

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_count_book_annotations;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int32_t count = 0;
    if (sqlite3_step(stmt) == SQLITE_ROW) {
        count = (int32_t)sqlite3_column_int(stmt, 0);
        if (count < 0) {
            count = 0;
        }
    }

    sqlite3_reset(stmt);
    return count;
}

int32_t lux_db_find_book_by_source(void *raw, const char *path, uint8_t *out_id, size_t out_cap, int32_t *out_page) {
    if (!raw || !path || path[0] == '\0' || !out_id || out_cap == 0) {
        return 0;
    }

    const char *slash = strrchr(path, '/');
    const char *base = slash ? (slash + 1) : path;

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_find_book_by_source;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, path, -1, SQLITE_TRANSIENT) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 2, base, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int32_t found = 0;
    if (sqlite3_step(stmt) == SQLITE_ROW) {
        const unsigned char *id_text = sqlite3_column_text(stmt, 0);
        if (id_text && id_text[0] != '\0') {
            snprintf((char *)out_id, out_cap, "%s", (const char *)id_text);
            int32_t pos = (int32_t)sqlite3_column_int(stmt, 1);
            int32_t page = (pos >= 0 && pos < INT32_MAX) ? (pos + 1) : ((pos >= 0) ? INT32_MAX : 1);
            if (out_page) {
                *out_page = page;
            }
            found = 1;
        }
    }

    sqlite3_reset(stmt);
    return found;
}

int32_t lux_db_save_progress(void *raw, const char *book_id, int32_t page_1based) {
    if (!raw || !book_id || book_id[0] == '\0') {
        return 0;
    }

    int32_t pos = (page_1based > 0) ? (page_1based - 1) : 0;

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_save_progress;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_int(stmt, 1, pos) != SQLITE_OK ||
        sqlite3_bind_text(stmt, 2, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    int rc = sqlite3_step(stmt);
    sqlite3_reset(stmt);
    return (rc == SQLITE_DONE) ? 1 : 0;
}

int32_t lux_db_list_books(void *raw, uint8_t *out_utf8, size_t out_cap) {
    if (!raw || !out_utf8 || out_cap == 0) {
        return 0;
    }

    out_utf8[0] = '\0';

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_list_books;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);

    size_t used = 0;
    while (sqlite3_step(stmt) == SQLITE_ROW) {
        const unsigned char *id_text = sqlite3_column_text(stmt, 0);
        const unsigned char *src_text = sqlite3_column_text(stmt, 1);
        int32_t pos = (int32_t)sqlite3_column_int(stmt, 2);
        int32_t page = (pos >= 0 && pos < INT32_MAX) ? (pos + 1) : ((pos >= 0) ? INT32_MAX : 1);

        const char *id_str = id_text ? (const char *)id_text : "";
        const char *src_str = src_text ? (const char *)src_text : "";

        size_t avail = out_cap - used;
        int written = snprintf((char *)out_utf8 + used, avail, "%s\t%s\t%d\n", id_str, src_str, (int)page);
        if (written < 0 || (size_t)written >= avail) {
            out_utf8[used] = '\0';
            break;
        }
        used += (size_t)written;
    }

    sqlite3_reset(stmt);
    return (int32_t)used;
}

int32_t lux_db_list_book_notes(void *raw, const char *book_id, uint8_t *out_utf8, size_t out_cap) {
    if (!raw || !book_id || book_id[0] == '\0' || !out_utf8 || out_cap == 0) {
        return 0;
    }

    out_utf8[0] = '\0';

    LuxDb *ctx = (LuxDb *)raw;
    sqlite3_stmt *stmt = ctx->stmt_list_book_notes;

    sqlite3_reset(stmt);
    sqlite3_clear_bindings(stmt);
    if (sqlite3_bind_text(stmt, 1, book_id, -1, SQLITE_TRANSIENT) != SQLITE_OK) {
        return 0;
    }

    size_t used = 0;
    while (sqlite3_step(stmt) == SQLITE_ROW) {
        int32_t page = (int32_t)sqlite3_column_int(stmt, 0);
        if (page < 1) {
            page = 1;
        }
        const unsigned char *quote_text = sqlite3_column_text(stmt, 1);
        const unsigned char *note_text = sqlite3_column_text(stmt, 2);

        const char *quote = quote_text ? (const char *)quote_text : "";
        const char *note = note_text ? (const char *)note_text : "";
        const char *chosen = (note[0] != '\0') ? note : ((quote[0] != '\0') ? quote : "Resaltado");

        size_t avail = out_cap - used;
        int prefix_len = snprintf((char *)out_utf8 + used, avail, "%d\t", (int)page);
        if (prefix_len < 0 || (size_t)prefix_len >= avail) {
            out_utf8[used] = '\0';
            break;
        }

        size_t pos = used + (size_t)prefix_len;
        int overflow = 0;
        for (size_t i = 0; chosen[i] != '\0'; i++) {
            if (pos + 2 >= out_cap) {
                overflow = 1;
                break;
            }
            char ch = chosen[i];
            if (ch == '\n' || ch == '\t') {
                ch = ' ';
            }
            out_utf8[pos++] = (uint8_t)ch;
        }
        if (overflow || pos + 2 > out_cap) {
            out_utf8[used] = '\0';
            break;
        }
        out_utf8[pos++] = '\n';
        out_utf8[pos] = '\0';
        used = pos;
    }

    sqlite3_reset(stmt);
    return (int32_t)used;
}
