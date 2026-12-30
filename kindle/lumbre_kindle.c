/*
 * lumbre_kindle.c — Minimal C99 native client prototype for Kindle 4 (armv7l, 256 MB RAM).
 * Zero external dependencies: POSIX sockets + libc only.
 *
 * Build (host):
 *   gcc -std=c99 -O2 -Wall -Wextra -Werror kindle/lumbre_kindle.c -o lumbre_kindle
 * Cross-compile (Kindle 4):
 *   arm-linux-gnueabi-gcc -std=c99 -Os -Wall -Wextra -Werror -static kindle/lumbre_kindle.c -o lumbre_kindle
 */

#define _POSIX_C_SOURCE 200112L

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <limits.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define SOCKET_TIMEOUT_SEC 8
#define HTTP_MAX_HEADER_BYTES 16384

typedef struct {
    char host[128];
    int port;
} HubEndpoint;

static int parse_strict_long(const char *s, long min_val, long max_val, long *out) {
    if (!s || !out || s[0] == '\0' || !isdigit((unsigned char)s[0])) return -1;
    errno = 0;
    char *end = NULL;
    long val = strtol(s, &end, 10);
    if (errno == ERANGE || end == s || *end != '\0' || val < min_val || val > max_val) {
        return -1;
    }
    *out = val;
    return 0;
}

static int parse_hub_url(const char *url, HubEndpoint *out) {
    if (!url || !out) return -1;
    const char *prefix = "http://";
    size_t plen = strlen(prefix);
    if (strncmp(url, prefix, plen) != 0) return -1;

    const char *start = url + plen;
    const char *slash = strchr(start, '/');
    size_t auth_len = slash ? (size_t)(slash - start) : strlen(start);
    if (auth_len == 0 || auth_len >= sizeof(out->host)) return -1;

    char auth[128];
    memcpy(auth, start, auth_len);
    auth[auth_len] = '\0';

    for (size_t i = 0; i < auth_len; i++) {
        unsigned char c = (unsigned char)auth[i];
        if (c < 32 || c == 127 || isspace(c)) return -1;
    }

    char *colon = strchr(auth, ':');
    if (colon) {
        *colon = '\0';
        long port = 0;
        if (parse_strict_long(colon + 1, 1, 65535, &port) != 0) return -1;
        out->port = (int)port;
    } else {
        out->port = 8788;
    }
    if (strlen(auth) == 0) return -1;
    strncpy(out->host, auth, sizeof(out->host) - 1);
    out->host[sizeof(out->host) - 1] = '\0';
    return 0;
}

static int is_valid_book_id(const char *book_id) {
    if (!book_id || book_id[0] == '\0') return 0;
    if (strstr(book_id, "..") != NULL) return 0;
    for (const char *p = book_id; *p != '\0'; p++) {
        unsigned char c = (unsigned char)*p;
        if (!(isalnum(c) || c == '-' || c == '_' || c == '.')) {
            return 0;
        }
    }
    return 1;
}

static int is_valid_item_id(const char *item_id) {
    if (!item_id || item_id[0] == '\0') return 0;
    size_t len = 0;
    for (const char *p = item_id; *p != '\0'; p++) {
        unsigned char c = (unsigned char)*p;
        if (++len > 64) return 0;
        if (!(isalnum(c) || c == '-' || c == '_')) {
            return 0;
        }
    }
    return 1;
}

static int is_valid_queue_status(const char *status) {
    if (!status) return 0;
    return strcmp(status, "delivered") == 0 ||
           strcmp(status, "downloaded") == 0 ||
           strcmp(status, "failed") == 0 ||
           strcmp(status, "cancelled") == 0;
}

static int is_valid_iso_ts(const char *ts) {
    if (!ts || ts[0] == '\0') return 0;
    size_t len = strlen(ts);
    if (len > 32) return 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)ts[i];
        if (!(isdigit(c) || c == '-' || c == ':' || c == 'T' || c == 'Z' || c == '+' || c == '.')) {
            return 0;
        }
    }
    return 1;
}

static int is_valid_hub_token(const char *tok) {
    if (!tok || tok[0] == '\0') return 0;
    size_t len = 0;
    for (const char *p = tok; *p != '\0'; p++) {
        unsigned char c = (unsigned char)*p;
        if (++len > 256) return 0;
        if (c < 0x21 || c > 0x7e) return 0;
    }
    return 1;
}

static int format_utc_now(char *buf, size_t cap) {
    if (!buf || cap < 21) return -1;
    time_t now = time(NULL);
    if (now == (time_t)-1) return -1;
    struct tm *tm_utc = gmtime(&now);
    if (!tm_utc) return -1;
    return strftime(buf, cap, "%Y-%m-%dT%H:%M:%SZ", tm_utc) == 20 ? 0 : -1;
}

static int build_eink_page_path(char *buf, size_t cap, const char *book_id, int page, int scale) {
    if (!buf || cap == 0 || !is_valid_book_id(book_id) || page < 1 || scale < 200) return -1;
    int n = snprintf(buf, cap, "/books/%s/page/%d?format=eink&crop=1&scale=%d", book_id, page, scale);
    return (n > 0 && (size_t)n < cap) ? 0 : -1;
}

static int build_pull_path(char *buf, size_t cap, const char *book_id) {
    if (!buf || cap == 0 || !is_valid_book_id(book_id)) return -1;
    int n = snprintf(buf, cap, "/api/sync/state?book_id=%s", book_id);
    return (n > 0 && (size_t)n < cap) ? 0 : -1;
}

static int build_sync_body(
    char *buf,
    size_t cap,
    const char *book_id,
    int page,
    int position,
    const char *updated_at
) {
    if (!buf || cap == 0 || !is_valid_book_id(book_id) || page < 0 || position < 0) return -1;
    char ts_buf[32];
    const char *ts = updated_at;
    if (!ts || ts[0] == '\0') {
        if (format_utc_now(ts_buf, sizeof(ts_buf)) != 0) return -1;
        ts = ts_buf;
    } else if (!is_valid_iso_ts(ts)) {
        return -1;
    }
    int n = snprintf(
        buf,
        cap,
        "{\"book_id\":\"%s\",\"device_id\":\"kindle\",\"position\":%d,\"page\":%d,\"updated_at\":\"%s\"}",
        book_id,
        position,
        page,
        ts
    );
    if (n < 0 || (size_t)n >= cap) return -1;
    return n;
}

static int build_ack_body(char *buf, size_t cap, const char *item_id, const char *status) {
    if (!buf || cap == 0 || !is_valid_item_id(item_id) || !is_valid_queue_status(status)) {
        return -1;
    }
    int n = snprintf(
        buf,
        cap,
        "{\"item_id\":\"%s\",\"status\":\"%s\"}",
        item_id,
        status
    );
    if (n < 0 || (size_t)n >= cap) return -1;
    return n;
}

static int build_http_request(
    char *buf,
    size_t cap,
    const char *method,
    const char *path,
    const HubEndpoint *hub,
    const char *body,
    const char *auth_token
) {
    if (!buf || cap == 0 || !method || !path || !hub) return -1;
    char auth_hdr[300];
    auth_hdr[0] = '\0';
    if (auth_token && auth_token[0] != '\0') {
        if (!is_valid_hub_token(auth_token)) return -1;
        int an = snprintf(auth_hdr, sizeof(auth_hdr), "Authorization: Bearer %s\r\n", auth_token);
        if (an < 0 || (size_t)an >= sizeof(auth_hdr)) return -1;
    }
    size_t body_len = body ? strlen(body) : 0;
    int n;
    if (body_len > 0) {
        n = snprintf(
            buf, cap,
            "%s %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "User-Agent: lumbre-kindle4/0.1\r\n"
            "%s"
            "Content-Type: application/json\r\n"
            "Content-Length: %zu\r\n"
            "Connection: close\r\n\r\n%s",
            method, path, hub->host, hub->port, auth_hdr, body_len, body
        );
    } else {
        n = snprintf(
            buf, cap,
            "%s %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "User-Agent: lumbre-kindle4/0.1\r\n"
            "%s"
            "Connection: close\r\n\r\n",
            method, path, hub->host, hub->port, auth_hdr
        );
    }
    return (n > 0 && (size_t)n < cap) ? n : -1;
}

static int split_http_response(
    const char *buf,
    size_t len,
    int *out_status,
    size_t *out_body_offset
) {
    if (!buf || !out_status || !out_body_offset || len < 16) return -1;

    /* Find "\r\n\r\n" header terminator safely without assuming NUL termination. */
    size_t sep_pos = 0;
    int found = 0;
    for (size_t i = 0; i + 3 < len; i++) {
        if (buf[i] == '\r' && buf[i + 1] == '\n' && buf[i + 2] == '\r' && buf[i + 3] == '\n') {
            sep_pos = i;
            found = 1;
            break;
        }
    }
    if (!found) return -1;

    /* Strict HTTP/1.x status line: "HTTP/1.x DDD( |\r)" */
    if (sep_pos < 12) return -1;
    if (memcmp(buf, "HTTP/1.", 7) != 0) return -1;
    if (buf[7] != '0' && buf[7] != '1') return -1;
    if (buf[8] != ' ') return -1;
    if (!isdigit((unsigned char)buf[9]) ||
        !isdigit((unsigned char)buf[10]) ||
        !isdigit((unsigned char)buf[11])) {
        return -1;
    }
    if (buf[12] != ' ' && buf[12] != '\r') return -1;

    int status = (buf[9] - '0') * 100 + (buf[10] - '0') * 10 + (buf[11] - '0');
    if (status < 100 || status > 599) return -1;

    *out_status = status;
    *out_body_offset = sep_pos + 4;
    return 0;
}

static int ascii_casecmp_n(const char *a, const char *b, size_t n) {
    for (size_t i = 0; i < n; i++) {
        unsigned char ca = (unsigned char)tolower((unsigned char)a[i]);
        unsigned char cb = (unsigned char)tolower((unsigned char)b[i]);
        if (ca != cb) return (int)ca - (int)cb;
    }
    return 0;
}

static void trim_ows(const char **p, size_t *len) {
    while (*len > 0 && ((*p)[0] == ' ' || (*p)[0] == '\t')) {
        (*p)++;
        (*len)--;
    }
    while (*len > 0 && ((*p)[*len - 1] == ' ' || (*p)[*len - 1] == '\t')) {
        (*len)--;
    }
}

static int parse_strict_ull(const char *s, size_t len, unsigned long long *out) {
    if (!s || !out || len == 0) return -1;
    unsigned long long val = 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (!isdigit(c)) return -1;
        unsigned long long d = (unsigned long long)(c - '0');
        if (val > (ULLONG_MAX - d) / 10ULL) return -1;
        val = val * 10ULL + d;
    }
    *out = val;
    return 0;
}

static int header_value_has_chunked(const char *val, size_t len) {
    size_t pos = 0;
    while (pos < len) {
        size_t comma = pos;
        while (comma < len && val[comma] != ',') comma++;
        const char *tok = val + pos;
        size_t tok_len = comma - pos;
        trim_ows(&tok, &tok_len);
        if (tok_len == 7 && ascii_casecmp_n(tok, "chunked", 7) == 0) {
            return 1;
        }
        pos = (comma < len) ? comma + 1 : len;
    }
    return 0;
}

static int parse_content_length(
    const char *hdr,
    size_t hdr_len,
    int *out_has_length,
    unsigned long long *out_length,
    int *out_is_chunked
) {
    if (!hdr || !out_has_length || !out_length || !out_is_chunked) return -1;
    int has_length = 0;
    unsigned long long length = 0;
    int is_chunked = 0;

    size_t pos = 0;
    size_t line_idx = 0;
    while (pos < hdr_len) {
        size_t line_end = pos;
        while (line_end < hdr_len && hdr[line_end] != '\r' && hdr[line_end] != '\n') {
            line_end++;
        }
        const char *line = hdr + pos;
        size_t line_len = line_end - pos;

        /* Advance past CRLF / LF line ending. */
        if (line_end < hdr_len) {
            if (hdr[line_end] == '\r' && line_end + 1 < hdr_len && hdr[line_end + 1] == '\n') {
                pos = line_end + 2;
            } else {
                pos = line_end + 1;
            }
        } else {
            pos = hdr_len;
        }

        /* Empty line marks end of HTTP headers. */
        if (line_len == 0) break;

        if (line_idx == 0 && line_len >= 5 && memcmp(line, "HTTP/", 5) == 0) {
            line_idx++;
            continue;
        }
        line_idx++;

        const char *colon = memchr(line, ':', line_len);
        if (!colon) continue;
        size_t name_len = (size_t)(colon - line);
        const char *val = colon + 1;
        size_t val_len = line_len - name_len - 1;
        trim_ows(&val, &val_len);

        if (name_len == 14 && ascii_casecmp_n(line, "content-length", 14) == 0) {
            unsigned long long parsed = 0;
            if (parse_strict_ull(val, val_len, &parsed) != 0) {
                return -1;
            }
            if (has_length && parsed != length) {
                return -1;
            }
            has_length = 1;
            length = parsed;
        } else if (name_len == 17 && ascii_casecmp_n(line, "transfer-encoding", 17) == 0) {
            if (header_value_has_chunked(val, val_len)) {
                is_chunked = 1;
            }
        }
    }

    *out_has_length = has_length;
    *out_length = length;
    *out_is_chunked = is_chunked;
    return 0;
}

static int send_all(int fd, const char *data, size_t len) {
    size_t sent_total = 0;
    while (sent_total < len) {
        ssize_t n = send(fd, data + sent_total, len - sent_total, 0);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        sent_total += (size_t)n;
    }
    return 0;
}

static int http_exchange(
    const HubEndpoint *hub,
    const char *method,
    const char *path,
    const char *body,
    const char *out_path,
    const char *auth_token
) {
    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", hub->port);

    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;

    struct addrinfo *res = NULL;
    if (getaddrinfo(hub->host, port_str, &hints, &res) != 0) {
        fprintf(stderr, "No se pudo resolver %s:%d\n", hub->host, hub->port);
        return -1;
    }

    int fd = -1;
    for (struct addrinfo *p = res; p != NULL; p = p->ai_next) {
        fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) continue;
        struct timeval tv;
        tv.tv_sec = SOCKET_TIMEOUT_SEC;
        tv.tv_usec = 0;
        if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv)) != 0 ||
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv)) != 0) {
            close(fd);
            fd = -1;
            continue;
        }
        if (connect(fd, p->ai_addr, p->ai_addrlen) == 0) {
            int nodelay = 1;
            (void)setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
            break;
        }
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0) {
        fprintf(stderr, "No se pudo conectar a %s:%d\n", hub->host, hub->port);
        return -1;
    }

    char req[2048];
    int req_len = build_http_request(req, sizeof(req), method, path, hub, body, auth_token);
    if (req_len < 0) {
        close(fd);
        return -1;
    }
    if (send_all(fd, req, (size_t)req_len) != 0) {
        close(fd);
        return -1;
    }

    char hdr_buf[HTTP_MAX_HEADER_BYTES];
    size_t hdr_len = 0;
    int status = 0;
    size_t body_offset = 0;
    int headers_done = 0;

    while (!headers_done) {
        if (hdr_len >= sizeof(hdr_buf)) {
            fprintf(stderr, "Cabeceras HTTP demasiado grandes\n");
            close(fd);
            return -1;
        }
        ssize_t r = recv(fd, hdr_buf + hdr_len, sizeof(hdr_buf) - hdr_len, 0);
        if (r < 0) {
            if (errno == EINTR) continue;
            close(fd);
            return -1;
        }
        if (r == 0) {
            fprintf(stderr, "Respuesta HTTP incompleta\n");
            close(fd);
            return -1;
        }
        hdr_len += (size_t)r;
        if (split_http_response(hdr_buf, hdr_len, &status, &body_offset) == 0) {
            headers_done = 1;
        }
    }

    if (status < 200 || status >= 300) {
        if (status == 401) {
            fprintf(stderr, "HTTP error 401: autorización requerida (verificá LUMBRE_HUB_TOKEN)\n");
        } else {
            fprintf(stderr, "HTTP error %d\n", status);
        }
        close(fd);
        return -1;
    }

    int has_length = 0;
    unsigned long long content_length = 0;
    int is_chunked = 0;
    if (parse_content_length(hdr_buf, body_offset, &has_length, &content_length, &is_chunked) != 0) {
        fprintf(stderr, "Cabecera Content-Length inválida\n");
        close(fd);
        return -1;
    }
    if (is_chunked) {
        fprintf(stderr, "Transfer-Encoding: chunked no soportado\n");
        close(fd);
        return -1;
    }

    size_t initial = (body_offset < hdr_len) ? (hdr_len - body_offset) : 0;
    if (has_length && (unsigned long long)initial > content_length) {
        fprintf(stderr, "Cuerpo HTTP excede Content-Length (%zu/%llu bytes)\n",
                initial, content_length);
        close(fd);
        return -1;
    }

    FILE *out = stdout;
    int close_out = 0;
    char *tmp_path = NULL;
    if (out_path && out_path[0] != '\0') {
        size_t out_len = strlen(out_path);
        tmp_path = malloc(out_len + 5);
        if (!tmp_path) {
            fprintf(stderr, "Sin memoria para ruta temporal\n");
            close(fd);
            return -1;
        }
        memcpy(tmp_path, out_path, out_len);
        memcpy(tmp_path + out_len, ".tmp", 5);

        out = fopen(tmp_path, "wb");
        if (!out) {
            fprintf(stderr, "No se pudo abrir salida temporal: %s\n", tmp_path);
            free(tmp_path);
            close(fd);
            return -1;
        }
        close_out = 1;
    }

    int rc = 0;
    unsigned long long received_bytes = 0;
    if (initial > 0) {
        if (fwrite(hdr_buf + body_offset, 1, initial, out) != initial) {
            rc = -1;
        } else {
            received_bytes = (unsigned long long)initial;
        }
    }

    char buf[4096];
    while (rc == 0 && (!has_length || received_bytes < content_length)) {
        size_t to_read = sizeof(buf);
        if (has_length) {
            unsigned long long remaining = content_length - received_bytes;
            if (remaining < (unsigned long long)to_read) {
                to_read = (size_t)remaining;
            }
        }
        ssize_t r = recv(fd, buf, to_read, 0);
        if (r < 0) {
            if (errno == EINTR) continue;
            rc = -1;
            break;
        }
        if (r == 0) break;
        if (fwrite(buf, 1, (size_t)r, out) != (size_t)r) {
            rc = -1;
            break;
        }
        received_bytes += (unsigned long long)r;
    }

    close(fd);

    if (rc == 0 && has_length && received_bytes != content_length) {
        fprintf(stderr, "Respuesta HTTP truncada (%llu/%llu bytes)\n",
                received_bytes, content_length);
        rc = -1;
    }

    if (close_out) {
        if (fclose(out) != 0) rc = -1;
        if (rc == 0) {
            if (rename(tmp_path, out_path) != 0) {
                fprintf(stderr, "No se pudo renombrar %s -> %s\n", tmp_path, out_path);
                rc = -1;
            }
        }
        if (rc != 0) {
            (void)unlink(tmp_path);
        }
        free(tmp_path);
    } else {
        if (fflush(out) != 0) rc = -1;
    }
    return rc;
}

static int run_selftest(void) {
    HubEndpoint hub;
    if (parse_hub_url("http://192.168.1.10:8788", &hub) != 0) return 1;
    if (strcmp(hub.host, "192.168.1.10") != 0 || hub.port != 8788) return 2;

    if (parse_hub_url("http://lumbre.local", &hub) != 0 || hub.port != 8788) return 3;
    if (parse_hub_url("https://bad.example", &hub) == 0) return 4;
    if (parse_hub_url("http://host:99999", &hub) == 0) return 5;
    if (parse_hub_url("http://host:8788abc", &hub) == 0) return 10;
    if (parse_hub_url("http://host:abc", &hub) == 0) return 11;
    if (parse_hub_url("http://host:0", &hub) == 0) return 12;
    if (parse_hub_url("http://host:-80", &hub) == 0) return 13;
    if (parse_hub_url("http://host:65536", &hub) == 0) return 14;
    if (parse_hub_url("http://host:", &hub) == 0) return 15;
    if (parse_hub_url("http://host: 80", &hub) == 0) return 16;
    if (parse_hub_url("http://host:+80", &hub) == 0) return 17;
    if (parse_hub_url("http://host:999999999999999999999", &hub) == 0) return 18;
    if (parse_hub_url("http://host:1", &hub) != 0 || hub.port != 1) return 19;
    if (parse_hub_url("http://host:65535", &hub) != 0 || hub.port != 65535) return 20;
    if (parse_hub_url("http://host\r\nX-Injected: 1:8788", &hub) == 0) return 91;
    if (parse_hub_url("http://host\nfoo", &hub) == 0) return 92;
    if (parse_hub_url("http://host\rfoo", &hub) == 0) return 93;
    if (parse_hub_url("http://bad host:8788", &hub) == 0) return 94;
    if (parse_hub_url("http://bad\thost:8788", &hub) == 0) return 95;
    if (parse_hub_url("http://bad\x01host:8788", &hub) == 0) return 96;
    if (parse_hub_url("http://bad\x7fhost:8788", &hub) == 0) return 97;

    if (!is_valid_book_id("demo") || !is_valid_book_id("book_01-final.v2")) return 21;
    if (is_valid_book_id("") || is_valid_book_id("a\"b") || is_valid_book_id("a/b") ||
        is_valid_book_id("a\\b") || is_valid_book_id("../etc") || is_valid_book_id("a b") ||
        is_valid_book_id("a?x=1")) {
        return 22;
    }

    char path[256];
    if (build_eink_page_path(path, sizeof(path), "demo", 5, 800) != 0) return 6;
    if (strcmp(path, "/books/demo/page/5?format=eink&crop=1&scale=800") != 0) return 7;
    if (build_eink_page_path(path, sizeof(path), "../bad", 5, 800) == 0) return 23;
    char tiny[16];
    if (build_eink_page_path(tiny, sizeof(tiny), "demo", 5, 800) == 0) return 24;

    char sync_body[256];
    if (build_sync_body(sync_body, sizeof(sync_body), "demo", 5, 42, "2026-12-29T12:34:56Z") <= 0) return 25;
    if (strcmp(sync_body, "{\"book_id\":\"demo\",\"device_id\":\"kindle\",\"position\":42,\"page\":5,\"updated_at\":\"2026-12-29T12:34:56Z\"}") != 0) return 26;
    if (build_sync_body(sync_body, sizeof(sync_body), "bad\"id", 5, 0, "2026-12-29T12:34:56Z") >= 0) return 27;
    if (build_sync_body(tiny, sizeof(tiny), "demo", 5, 0, "2026-12-29T12:34:56Z") >= 0) return 28;
    if (build_sync_body(sync_body, sizeof(sync_body), "demo", 5, -1, "2026-12-29T12:34:56Z") >= 0) return 38;
    if (build_sync_body(sync_body, sizeof(sync_body), "demo", 5, 0, "bad\"ts") >= 0) return 39;
    if (build_sync_body(sync_body, sizeof(sync_body), "demo", 3, 0, NULL) <= 0) return 40;
    if (strstr(sync_body, "\"position\":0,\"page\":3,\"updated_at\":\"") == NULL) return 41;
    if (strstr(sync_body, "Z\"}") == NULL) return 42;

    if (build_pull_path(path, sizeof(path), "demo") != 0) return 43;
    if (strcmp(path, "/api/sync/state?book_id=demo") != 0) return 44;
    if (build_pull_path(path, sizeof(path), "../bad") == 0) return 45;

    if (!is_valid_item_id("0123456789abcdef0123456789abcdef")) return 46;
    if (!is_valid_item_id("item_01-ok")) return 47;
    if (is_valid_item_id("") || is_valid_item_id("a\"b") || is_valid_item_id("a/b") ||
        is_valid_item_id("a b") || is_valid_item_id("a.b")) {
        return 48;
    }
    char over64[66];
    memset(over64, 'a', 65);
    over64[65] = '\0';
    if (is_valid_item_id(over64)) return 49;
    over64[64] = '\0';
    if (!is_valid_item_id(over64)) return 50;

    if (!is_valid_queue_status("delivered") || !is_valid_queue_status("downloaded") ||
        !is_valid_queue_status("failed") || !is_valid_queue_status("cancelled")) {
        return 51;
    }
    if (is_valid_queue_status("") || is_valid_queue_status("pending") ||
        is_valid_queue_status("unknown") || is_valid_queue_status("delivered\"")) {
        return 52;
    }

    char ack_body[128];
    if (build_ack_body(ack_body, sizeof(ack_body), "0123456789abcdef0123456789abcdef", "downloaded") <= 0) return 53;
    if (strcmp(ack_body, "{\"item_id\":\"0123456789abcdef0123456789abcdef\",\"status\":\"downloaded\"}") != 0) return 54;
    if (build_ack_body(ack_body, sizeof(ack_body), "bad/id", "downloaded") >= 0) return 55;
    if (build_ack_body(ack_body, sizeof(ack_body), "abc123", "pending") >= 0) return 56;
    if (build_ack_body(tiny, sizeof(tiny), "abc123", "delivered") >= 0) return 57;

    if (!is_valid_hub_token("tok_01-ABC.xyz~")) return 98;
    if (!is_valid_hub_token("a")) return 99;
    char tok256[258];
    memset(tok256, 'x', 256);
    tok256[256] = '\0';
    if (!is_valid_hub_token(tok256)) return 100;
    tok256[256] = 'y';
    tok256[257] = '\0';
    if (is_valid_hub_token(tok256)) return 101;
    if (is_valid_hub_token(NULL) || is_valid_hub_token("") || is_valid_hub_token("bad tok") ||
        is_valid_hub_token("bad\ttok") || is_valid_hub_token("bad\rtok") ||
        is_valid_hub_token("bad\ntok") || is_valid_hub_token("bad\x01tok") ||
        is_valid_hub_token("bad\x7ftok") || is_valid_hub_token("bad\x80tok")) {
        return 102;
    }

    char req[1024];
    int n = build_http_request(req, sizeof(req), "POST", "/api/sync/state", &hub, "{\"book_id\":\"demo\",\"page\":5}", NULL);
    if (n <= 0 || strstr(req, "POST /api/sync/state HTTP/1.1") == NULL) return 8;
    if (strstr(req, "Content-Length: 27") == NULL) return 9;
    if (strstr(req, "Authorization:") != NULL) return 103;

    n = build_http_request(req, sizeof(req), "GET", "/api/status", &hub, NULL, "");
    if (n <= 0 || strstr(req, "GET /api/status HTTP/1.1") == NULL) return 104;
    if (strstr(req, "Authorization:") != NULL) return 105;

    n = build_http_request(req, sizeof(req), "GET", "/api/status", &hub, NULL, "secret-token-123");
    if (n <= 0 || strstr(req, "Authorization: Bearer secret-token-123\r\n") == NULL) return 106;

    n = build_http_request(req, sizeof(req), "POST", "/api/sync/state", &hub, "{\"book_id\":\"demo\",\"page\":5}", "secret-token-123");
    if (n <= 0 || strstr(req, "Authorization: Bearer secret-token-123\r\n") == NULL) return 107;
    if (strstr(req, "Content-Length: 27") == NULL) return 108;

    if (build_http_request(req, sizeof(req), "GET", "/api/status", &hub, NULL, "bad\r\nX-Injected: 1") >= 0) return 109;

    /* HTTP header/body splitting tests (including binary body with NUL byte). */
    const char bin_resp[] = "HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n\x89PNG";
    int status = 0;
    size_t body_off = 0;
    if (split_http_response(bin_resp, sizeof(bin_resp) - 1, &status, &body_off) != 0) return 29;
    if (status != 200 || memcmp(bin_resp + body_off, "\x89PNG", 4) != 0) return 30;

    const char nul_resp[] = "HTTP/1.0 201 Created\r\n\r\nA\0B";
    if (split_http_response(nul_resp, sizeof(nul_resp) - 1, &status, &body_off) != 0) return 31;
    if (status != 201 || (sizeof(nul_resp) - 1 - body_off) != 3) return 32;

    const char err_resp[] = "HTTP/1.1 404 Not Found\r\n\r\nmissing";
    if (split_http_response(err_resp, sizeof(err_resp) - 1, &status, &body_off) != 0) return 33;
    if (status != 404) return 34;

    const char no_sep[] = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n";
    if (split_http_response(no_sep, sizeof(no_sep) - 1, &status, &body_off) == 0) return 35;

    const char bad_ver[] = "HTTP/2.0 200 OK\r\n\r\n";
    if (split_http_response(bad_ver, sizeof(bad_ver) - 1, &status, &body_off) == 0) return 36;

    const char bad_code[] = "HTTP/1.1 20X OK\r\n\r\n";
    if (split_http_response(bad_code, sizeof(bad_code) - 1, &status, &body_off) == 0) return 37;

    /* Content-Length & Transfer-Encoding parsing tests. */
    int has_len = 0;
    unsigned long long clen = 0;
    int is_chunked = 0;

    const char cl_valid[] = "HTTP/1.1 200 OK\r\nContent-Length: 42\r\n\r\n";
    if (parse_content_length(cl_valid, sizeof(cl_valid) - 1, &has_len, &clen, &is_chunked) != 0) return 58;
    if (!has_len || clen != 42 || is_chunked) return 59;

    const char cl_zero[] = "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n";
    if (parse_content_length(cl_zero, sizeof(cl_zero) - 1, &has_len, &clen, &is_chunked) != 0) return 60;
    if (!has_len || clen != 0 || is_chunked) return 61;

    const char cl_missing[] = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\n";
    if (parse_content_length(cl_missing, sizeof(cl_missing) - 1, &has_len, &clen, &is_chunked) != 0) return 62;
    if (has_len || clen != 0 || is_chunked) return 63;

    const char cl_lower[] = "HTTP/1.1 200 OK\r\ncontent-length:\t 1234 \r\n\r\n";
    if (parse_content_length(cl_lower, sizeof(cl_lower) - 1, &has_len, &clen, &is_chunked) != 0) return 64;
    if (!has_len || clen != 1234 || is_chunked) return 65;

    const char cl_upper[] = "HTTP/1.1 200 OK\r\nCONTENT-LENGTH: 99\r\n\r\n";
    if (parse_content_length(cl_upper, sizeof(cl_upper) - 1, &has_len, &clen, &is_chunked) != 0) return 66;
    if (!has_len || clen != 99 || is_chunked) return 67;

    const char cl_mixed[] = "HTTP/1.1 200 OK\r\ncOnTeNt-LeNgTh: 7\r\n\r\n";
    if (parse_content_length(cl_mixed, sizeof(cl_mixed) - 1, &has_len, &clen, &is_chunked) != 0) return 68;
    if (!has_len || clen != 7 || is_chunked) return 69;

    const char cl_empty[] = "HTTP/1.1 200 OK\r\nContent-Length: \r\n\r\n";
    if (parse_content_length(cl_empty, sizeof(cl_empty) - 1, &has_len, &clen, &is_chunked) == 0) return 70;

    const char cl_alpha[] = "HTTP/1.1 200 OK\r\nContent-Length: 12abc\r\n\r\n";
    if (parse_content_length(cl_alpha, sizeof(cl_alpha) - 1, &has_len, &clen, &is_chunked) == 0) return 71;

    const char cl_neg[] = "HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\n";
    if (parse_content_length(cl_neg, sizeof(cl_neg) - 1, &has_len, &clen, &is_chunked) == 0) return 72;

    const char cl_plus[] = "HTTP/1.1 200 OK\r\nContent-Length: +5\r\n\r\n";
    if (parse_content_length(cl_plus, sizeof(cl_plus) - 1, &has_len, &clen, &is_chunked) == 0) return 73;

    const char cl_space[] = "HTTP/1.1 200 OK\r\nContent-Length: 1 2\r\n\r\n";
    if (parse_content_length(cl_space, sizeof(cl_space) - 1, &has_len, &clen, &is_chunked) == 0) return 74;

    const char cl_comma[] = "HTTP/1.1 200 OK\r\nContent-Length: 4, 4\r\n\r\n";
    if (parse_content_length(cl_comma, sizeof(cl_comma) - 1, &has_len, &clen, &is_chunked) == 0) return 75;

    const char cl_overflow[] = "HTTP/1.1 200 OK\r\nContent-Length: 99999999999999999999999999\r\n\r\n";
    if (parse_content_length(cl_overflow, sizeof(cl_overflow) - 1, &has_len, &clen, &is_chunked) == 0) return 76;

    const char cl_ull_over[] = "HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551616\r\n\r\n";
    if (parse_content_length(cl_ull_over, sizeof(cl_ull_over) - 1, &has_len, &clen, &is_chunked) == 0) return 77;

    const char cl_ull_max[] = "HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551615\r\n\r\n";
    if (parse_content_length(cl_ull_max, sizeof(cl_ull_max) - 1, &has_len, &clen, &is_chunked) != 0) return 78;
    if (!has_len || clen != ULLONG_MAX || is_chunked) return 79;

    const char cl_dup_same[] = "HTTP/1.1 200 OK\r\nContent-Length: 8\r\ncontent-length: 8\r\n\r\n";
    if (parse_content_length(cl_dup_same, sizeof(cl_dup_same) - 1, &has_len, &clen, &is_chunked) != 0) return 80;
    if (!has_len || clen != 8) return 81;

    const char cl_dup_diff[] = "HTTP/1.1 200 OK\r\nContent-Length: 8\r\nContent-Length: 9\r\n\r\n";
    if (parse_content_length(cl_dup_diff, sizeof(cl_dup_diff) - 1, &has_len, &clen, &is_chunked) == 0) return 82;

    const char te_chunked[] = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
    if (parse_content_length(te_chunked, sizeof(te_chunked) - 1, &has_len, &clen, &is_chunked) != 0) return 83;
    if (!is_chunked || has_len) return 84;

    const char te_case[] = "HTTP/1.1 200 OK\r\ntRaNsFeR-eNcOdInG:  gzip, CHUNKED \r\n\r\n";
    if (parse_content_length(te_case, sizeof(te_case) - 1, &has_len, &clen, &is_chunked) != 0) return 85;
    if (!is_chunked) return 86;

    const char te_other[] = "HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, unchunked\r\nContent-Length: 5\r\n\r\n";
    if (parse_content_length(te_other, sizeof(te_other) - 1, &has_len, &clen, &is_chunked) != 0) return 87;
    if (is_chunked || !has_len || clen != 5) return 88;

    const char te_both[] = "HTTP/1.1 200 OK\r\nContent-Length: 10\r\nTransfer-Encoding: chunked\r\n\r\n";
    if (parse_content_length(te_both, sizeof(te_both) - 1, &has_len, &clen, &is_chunked) != 0) return 89;
    if (!is_chunked) return 90;

    printf("lumbre_kindle selftest: OK\n");
    return 0;
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--selftest") == 0) {
        return run_selftest();
    }
    if (argc < 3) {
        fprintf(stderr, "Uso:\n");
        fprintf(stderr, "  %s --selftest\n", argv[0]);
        fprintf(stderr, "  %s <http://hub:8788> status|queue\n", argv[0]);
        fprintf(stderr, "  %s <http://hub:8788> pull <book_id>\n", argv[0]);
        fprintf(stderr, "  %s <http://hub:8788> ack <item_id> <delivered|downloaded|failed|cancelled>\n", argv[0]);
        fprintf(stderr, "  %s <http://hub:8788> sync <book_id> <page> [position]\n", argv[0]);
        fprintf(stderr, "  %s <http://hub:8788> page <book_id> <page> [scale] [out_file]\n", argv[0]);
        return 2;
    }

    HubEndpoint hub;
    if (parse_hub_url(argv[1], &hub) != 0) {
        fprintf(stderr, "URL inválida: %s\n", argv[1]);
        return 2;
    }

    const char *auth_token = getenv("LUMBRE_HUB_TOKEN");
    if (auth_token && auth_token[0] != '\0' && !is_valid_hub_token(auth_token)) {
        fprintf(stderr, "LUMBRE_HUB_TOKEN inválido (ASCII imprimible sin espacios, máx. 256 bytes)\n");
        return 2;
    }
    if (auth_token && auth_token[0] == '\0') {
        auth_token = NULL;
    }

    if (strcmp(argv[2], "status") == 0) {
        return http_exchange(&hub, "GET", "/api/status", NULL, NULL, auth_token) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "queue") == 0) {
        return http_exchange(&hub, "GET", "/api/devices/kindle/queue?status=pending", NULL, NULL, auth_token) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "pull") == 0) {
        if (argc < 4) {
            fprintf(stderr, "Uso: %s <http://hub:8788> pull <book_id>\n", argv[0]);
            return 2;
        }
        char path[256];
        if (build_pull_path(path, sizeof(path), argv[3]) != 0) {
            fprintf(stderr, "book_id inválido: %s\n", argv[3]);
            return 2;
        }
        return http_exchange(&hub, "GET", path, NULL, NULL, auth_token) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "ack") == 0) {
        if (argc < 5) {
            fprintf(stderr, "Uso: %s <http://hub:8788> ack <item_id> <delivered|downloaded|failed|cancelled>\n", argv[0]);
            return 2;
        }
        char body[256];
        if (build_ack_body(body, sizeof(body), argv[3], argv[4]) < 0) {
            fprintf(stderr, "item_id o status inválido: %s %s\n", argv[3], argv[4]);
            return 2;
        }
        return http_exchange(&hub, "POST", "/api/devices/kindle/queue", body, NULL, auth_token) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "sync") == 0) {
        if (argc < 5) {
            fprintf(stderr, "Uso: %s <http://hub:8788> sync <book_id> <page> [position]\n", argv[0]);
            return 2;
        }
        long page = 0;
        long position = 0;
        if (parse_strict_long(argv[4], 0, INT_MAX, &page) != 0) {
            fprintf(stderr, "Página inválida: %s\n", argv[4]);
            return 2;
        }
        if (argc >= 6 && parse_strict_long(argv[5], 0, INT_MAX, &position) != 0) {
            fprintf(stderr, "Posición inválida: %s\n", argv[5]);
            return 2;
        }
        char body[256];
        if (build_sync_body(body, sizeof(body), argv[3], (int)page, (int)position, NULL) < 0) {
            fprintf(stderr, "book_id inválido o payload excede límite: %s\n", argv[3]);
            return 2;
        }
        return http_exchange(&hub, "POST", "/api/sync/state", body, NULL, auth_token) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "page") == 0) {
        if (argc < 5) {
            fprintf(stderr, "Uso: %s <http://hub:8788> page <book_id> <page> [scale] [out_file]\n", argv[0]);
            return 2;
        }
        long page = 0;
        long scale = 800;
        if (parse_strict_long(argv[4], 1, INT_MAX, &page) != 0) {
            fprintf(stderr, "Página inválida: %s\n", argv[4]);
            return 2;
        }
        if (argc >= 6 && parse_strict_long(argv[5], 200, 10000, &scale) != 0) {
            fprintf(stderr, "Escala inválida: %s\n", argv[5]);
            return 2;
        }
        const char *out_file = (argc >= 7) ? argv[6] : NULL;
        char path[256];
        if (build_eink_page_path(path, sizeof(path), argv[3], (int)page, (int)scale) != 0) {
            fprintf(stderr, "book_id o ruta inválida: %s\n", argv[3]);
            return 2;
        }
        return http_exchange(&hub, "GET", path, NULL, out_file, auth_token) == 0 ? 0 : 1;
    }
    fprintf(stderr, "Comando desconocido: %s\n", argv[2]);
    return 2;
}
