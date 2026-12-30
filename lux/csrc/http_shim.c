#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0
#endif

#define LUX_HTTP_ASK_TIMEOUT_MS   45000
#define LUX_HTTP_SPEAK_TIMEOUT_MS 30000
#define LUX_HTTP_PING_MAX_BYTES   4096
#define LUX_HTTP_ASK_MAX_BYTES    (1024 * 1024)
#define LUX_HTTP_SPEAK_MAX_BYTES  (16 * 1024 * 1024)
#define LUX_HTTP_REC_MAX_BYTES    (2 * 1024 * 1024)
static pid_t g_audio_pid = -1;
static char g_audio_path[256] = {0};
static pid_t g_rec_pid = -1;
static char g_rec_path[256] = {0};

static int64_t now_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (int64_t)ts.tv_sec * 1000 + (int64_t)(ts.tv_nsec / 1000000);
}

static int remaining_ms(int64_t deadline_ms) {
    int64_t diff = deadline_ms - now_ms();
    if (diff <= 0) {
        return 0;
    }
    if (diff > 600000) {
        return 600000;
    }
    return (int)diff;
}

static int set_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) {
        return -1;
    }
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static int connect_with_timeout(const char *host, int32_t port, int64_t deadline_ms) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535) {
        return -1;
    }

    char port_str[16];
    snprintf(port_str, sizeof(port_str), "%d", (int)port);

    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;

    struct addrinfo *res = NULL;
    if (getaddrinfo(host, port_str, &hints, &res) != 0) {
        return -1;
    }

    int connected_fd = -1;
    for (struct addrinfo *p = res; p != NULL; p = p->ai_next) {
        int rem = remaining_ms(deadline_ms);
        if (rem <= 0) {
            break;
        }

        int fd = socket(p->ai_family, p->ai_socktype, p->ai_protocol);
        if (fd < 0) {
            continue;
        }
        if (set_nonblocking(fd) < 0) {
            close(fd);
            continue;
        }

        int rc = connect(fd, p->ai_addr, p->ai_addrlen);
        if (rc == 0) {
            connected_fd = fd;
            break;
        }
        if (errno != EINPROGRESS) {
            close(fd);
            continue;
        }

        for (;;) {
            rem = remaining_ms(deadline_ms);
            if (rem <= 0) {
                close(fd);
                fd = -1;
                break;
            }
            struct pollfd pfd;
            pfd.fd = fd;
            pfd.events = POLLOUT;
            pfd.revents = 0;

            int prc = poll(&pfd, 1, rem);
            if (prc < 0 && errno == EINTR) {
                continue;
            }
            if (prc <= 0) {
                close(fd);
                fd = -1;
                break;
            }
            int so_err = 0;
            socklen_t len = sizeof(so_err);
            if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &so_err, &len) < 0 || so_err != 0) {
                close(fd);
                fd = -1;
                break;
            }
            connected_fd = fd;
            break;
        }

        if (connected_fd >= 0) {
            break;
        }
    }

    freeaddrinfo(res);
    return connected_fd;
}

static int send_all(int fd, const uint8_t *buf, size_t len, int64_t deadline_ms) {
    size_t sent = 0;
    while (sent < len) {
        int rem = remaining_ms(deadline_ms);
        if (rem <= 0) {
            return -1;
        }
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;

        int prc = poll(&pfd, 1, rem);
        if (prc < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (prc == 0) {
            return -1;
        }

        ssize_t n = send(fd, buf + sent, len - sent, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static int recv_all(int fd, uint8_t **out_buf, size_t *out_len, size_t max_bytes, int64_t deadline_ms) {
    size_t cap = 4096;
    if (cap > max_bytes) {
        cap = max_bytes;
    }
    uint8_t *buf = (uint8_t *)malloc(cap + 1);
    if (!buf) {
        return -1;
    }

    size_t len = 0;
    int status = 0;
    for (;;) {
        int rem = remaining_ms(deadline_ms);
        if (rem <= 0) {
            status = -1;
            break;
        }
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int prc = poll(&pfd, 1, rem);
        if (prc < 0) {
            if (errno == EINTR) {
                continue;
            }
            status = -1;
            break;
        }
        if (prc == 0) {
            status = -1;
            break;
        }

        if (len == cap) {
            if (cap >= max_bytes) {
                break;
            }
            size_t new_cap = cap * 2;
            if (new_cap > max_bytes) {
                new_cap = max_bytes;
            }
            uint8_t *tmp = (uint8_t *)realloc(buf, new_cap + 1);
            if (!tmp) {
                status = -1;
                break;
            }
            buf = tmp;
            cap = new_cap;
        }

        ssize_t n = recv(fd, buf + len, cap - len, 0);
        if (n < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            status = -1;
            break;
        }
        if (n == 0) {
            break;
        }
        len += (size_t)n;
    }

    if (status < 0) {
        free(buf);
        return -1;
    }
    buf[len] = '\0';
    *out_buf = buf;
    *out_len = len;
    return 0;
}

static int parse_http_status(const char *resp, size_t len) {
    if (len < 12) {
        return -1;
    }
    if (strncmp(resp, "HTTP/1.", 7) != 0) {
        return -1;
    }
    if (resp[7] != '0' && resp[7] != '1') {
        return -1;
    }
    if (resp[8] != ' ') {
        return -1;
    }
    const char *p = resp + 9;
    while ((size_t)(p - resp) < len && *p == ' ') {
        p++;
    }
    if ((size_t)(p - resp) + 3 > len) {
        return -1;
    }
    if (!isdigit((unsigned char)p[0]) ||
        !isdigit((unsigned char)p[1]) ||
        !isdigit((unsigned char)p[2])) {
        return -1;
    }
    return (p[0] - '0') * 100 + (p[1] - '0') * 10 + (p[2] - '0');
}

static int header_is_chunked(const char *headers, size_t hdr_len) {
    const char *needle = "transfer-encoding:";
    size_t nlen = strlen(needle);
    for (size_t i = 0; i + nlen <= hdr_len; i++) {
        if (i > 0 && headers[i - 1] != '\n') {
            continue;
        }
        size_t j = 0;
        while (j < nlen && tolower((unsigned char)headers[i + j]) == needle[j]) {
            j++;
        }
        if (j == nlen) {
            const char *val = headers + i + nlen;
            const char *end = headers + hdr_len;
            while (val < end && (*val == ' ' || *val == '\t')) {
                val++;
            }
            while (val < end && *val != '\r' && *val != '\n') {
                if (end - val >= 7 &&
                    tolower((unsigned char)val[0]) == 'c' &&
                    tolower((unsigned char)val[1]) == 'h' &&
                    tolower((unsigned char)val[2]) == 'u' &&
                    tolower((unsigned char)val[3]) == 'n' &&
                    tolower((unsigned char)val[4]) == 'k' &&
                    tolower((unsigned char)val[5]) == 'e' &&
                    tolower((unsigned char)val[6]) == 'd') {
                    return 1;
                }
                val++;
            }
        }
    }
    return 0;
}

static int decode_chunked_body(const char *src, size_t src_len, char **out_body, size_t *out_len) {
    char *dst = (char *)malloc(src_len + 1);
    if (!dst) {
        return -1;
    }
    size_t pos = 0;
    size_t dlen = 0;
    while (pos < src_len) {
        size_t line_end = pos;
        while (line_end + 1 < src_len && !(src[line_end] == '\r' && src[line_end + 1] == '\n')) {
            line_end++;
        }
        if (line_end + 1 >= src_len) {
            free(dst);
            return -1;
        }
        size_t chunk_size = 0;
        size_t k = pos;
        while (k < line_end && src[k] != ';') {
            char c = src[k];
            unsigned int v;
            if (c >= '0' && c <= '9') {
                v = (unsigned int)(c - '0');
            } else if (c >= 'a' && c <= 'f') {
                v = (unsigned int)(c - 'a' + 10);
            } else if (c >= 'A' && c <= 'F') {
                v = (unsigned int)(c - 'A' + 10);
            } else if (c == ' ' || c == '\t') {
                k++;
                continue;
            } else {
                free(dst);
                return -1;
            }
            chunk_size = (chunk_size << 4) | v;
            k++;
        }
        pos = line_end + 2;
        if (chunk_size == 0) {
            break;
        }
        if (pos + chunk_size > src_len) {
            free(dst);
            return -1;
        }
        memcpy(dst + dlen, src + pos, chunk_size);
        dlen += chunk_size;
        pos += chunk_size;
        if (pos + 2 <= src_len && src[pos] == '\r' && src[pos + 1] == '\n') {
            pos += 2;
        }
    }
    dst[dlen] = '\0';
    *out_body = dst;
    *out_len = dlen;
    return 0;
}

static size_t json_escaped_len(const char *s) {
    size_t len = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; p++) {
        switch (*p) {
            case '"':
            case '\\':
            case '\b':
            case '\f':
            case '\n':
            case '\r':
            case '\t':
                len += 2;
                break;
            default:
                len += (*p < 0x20) ? 6 : 1;
                break;
        }
    }
    return len;
}

static size_t write_json_escaped(char *dst, const char *s) {
    size_t pos = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; p++) {
        switch (*p) {
            case '"':  dst[pos++] = '\\'; dst[pos++] = '"';  break;
            case '\\': dst[pos++] = '\\'; dst[pos++] = '\\'; break;
            case '\b': dst[pos++] = '\\'; dst[pos++] = 'b';  break;
            case '\f': dst[pos++] = '\\'; dst[pos++] = 'f';  break;
            case '\n': dst[pos++] = '\\'; dst[pos++] = 'n';  break;
            case '\r': dst[pos++] = '\\'; dst[pos++] = 'r';  break;
            case '\t': dst[pos++] = '\\'; dst[pos++] = 't';  break;
            default:
                if (*p < 0x20) {
                    static const char hex[] = "0123456789abcdef";
                    dst[pos++] = '\\';
                    dst[pos++] = 'u';
                    dst[pos++] = '0';
                    dst[pos++] = '0';
                    dst[pos++] = hex[(*p >> 4) & 0x0f];
                    dst[pos++] = hex[*p & 0x0f];
                } else {
                    dst[pos++] = (char)*p;
                }
                break;
        }
    }
    return pos;
}

static int parse_hex4(const char *p, uint32_t *out) {
    uint32_t val = 0;
    for (int i = 0; i < 4; i++) {
        char c = p[i];
        val <<= 4;
        if (c >= '0' && c <= '9') {
            val |= (uint32_t)(c - '0');
        } else if (c >= 'a' && c <= 'f') {
            val |= (uint32_t)(c - 'a' + 10);
        } else if (c >= 'A' && c <= 'F') {
            val |= (uint32_t)(c - 'A' + 10);
        } else {
            return -1;
        }
    }
    *out = val;
    return 0;
}

static size_t encode_utf8(uint32_t cp, uint8_t *out, size_t avail) {
    if (cp <= 0x7f) {
        if (avail < 1) return 0;
        out[0] = (uint8_t)cp;
        return 1;
    }
    if (cp <= 0x7ff) {
        if (avail < 2) return 0;
        out[0] = (uint8_t)(0xc0 | (cp >> 6));
        out[1] = (uint8_t)(0x80 | (cp & 0x3f));
        return 2;
    }
    if (cp <= 0xffff) {
        if (avail < 3) return 0;
        out[0] = (uint8_t)(0xe0 | (cp >> 12));
        out[1] = (uint8_t)(0x80 | ((cp >> 6) & 0x3f));
        out[2] = (uint8_t)(0x80 | (cp & 0x3f));
        return 3;
    }
    if (cp <= 0x10ffff) {
        if (avail < 4) return 0;
        out[0] = (uint8_t)(0xf0 | (cp >> 18));
        out[1] = (uint8_t)(0x80 | ((cp >> 12) & 0x3f));
        out[2] = (uint8_t)(0x80 | ((cp >> 6) & 0x3f));
        out[3] = (uint8_t)(0x80 | (cp & 0x3f));
        return 4;
    }
    return 0;
}

static int32_t extract_json_string_field(
    const char *json,
    size_t json_len,
    const char *key,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!json || !key || !out_utf8 || out_cap == 0) {
        return -1;
    }

    size_t key_len = strlen(key);
    int depth = 0;
    size_t i = 0;

    while (i < json_len) {
        char c = json[i];
        if (c == '{' || c == '[') {
            depth++;
            i++;
            continue;
        }
        if (c == '}' || c == ']') {
            if (depth > 0) depth--;
            i++;
            continue;
        }
        if (c != '"') {
            i++;
            continue;
        }

        size_t str_start = i + 1;
        size_t j = str_start;
        while (j < json_len) {
            if (json[j] == '\\') {
                j += 2;
                continue;
            }
            if (json[j] == '"') {
                break;
            }
            j++;
        }
        if (j >= json_len) {
            return -1;
        }

        size_t str_len = j - str_start;
        i = j + 1;

        if (depth == 1 && str_len == key_len && memcmp(json + str_start, key, key_len) == 0) {
            while (i < json_len && isspace((unsigned char)json[i])) {
                i++;
            }
            if (i >= json_len || json[i] != ':') {
                continue;
            }
            i++;
            while (i < json_len && isspace((unsigned char)json[i])) {
                i++;
            }
            if (i >= json_len || json[i] != '"') {
                return -1;
            }
            i++;

            size_t out_pos = 0;
            size_t max_write = out_cap - 1;
            while (i < json_len) {
                char ch = json[i++];
                if (ch == '"') {
                    out_utf8[out_pos] = '\0';
                    return (int32_t)out_pos;
                }
                if (ch == '\\') {
                    if (i >= json_len) {
                        out_utf8[out_pos] = '\0';
                        return -1;
                    }
                    char esc = json[i++];
                    char decoded;
                    switch (esc) {
                        case '"':  decoded = '"';  break;
                        case '\\': decoded = '\\'; break;
                        case '/':  decoded = '/';  break;
                        case 'b':  decoded = '\b'; break;
                        case 'f':  decoded = '\f'; break;
                        case 'n':  decoded = '\n'; break;
                        case 'r':  decoded = '\r'; break;
                        case 't':  decoded = '\t'; break;
                        case 'u': {
                            if (i + 4 > json_len) {
                                out_utf8[out_pos] = '\0';
                                return -1;
                            }
                            uint32_t cp = 0;
                            if (parse_hex4(json + i, &cp) < 0) {
                                out_utf8[out_pos] = '\0';
                                return -1;
                            }
                            i += 4;
                            if (cp >= 0xd800 && cp <= 0xdbff &&
                                i + 6 <= json_len &&
                                json[i] == '\\' && json[i + 1] == 'u') {
                                uint32_t low = 0;
                                if (parse_hex4(json + i + 2, &low) == 0 &&
                                    low >= 0xdc00 && low <= 0xdfff) {
                                    cp = 0x10000 + (((cp - 0xd800) << 10) | (low - 0xdc00));
                                    i += 6;
                                }
                            }
                            size_t wrote = encode_utf8(cp, out_utf8 + out_pos, max_write - out_pos);
                            if (wrote == 0) {
                                out_utf8[out_pos] = '\0';
                                return (int32_t)out_pos;
                            }
                            out_pos += wrote;
                            continue;
                        }
                        default:
                            decoded = esc;
                            break;
                    }
                    if (out_pos < max_write) {
                        out_utf8[out_pos++] = (uint8_t)decoded;
                    }
                } else {
                    if (out_pos < max_write) {
                        out_utf8[out_pos++] = (uint8_t)ch;
                    }
                }
            }
            out_utf8[out_pos] = '\0';
            return -1;
        }
    }

    out_utf8[0] = '\0';
    return -1;
}

int32_t lux_http_ping(const char *host, int32_t port, int32_t timeout_ms) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535) {
        return 0;
    }
    if (timeout_ms <= 0) {
        timeout_ms = 1000;
    }

    int64_t deadline_ms = now_ms() + timeout_ms;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        return 0;
    }

    char req[512];
    int req_len = snprintf(
        req,
        sizeof(req),
        "GET /api/status HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port
    );
    if (req_len <= 0 || (size_t)req_len >= sizeof(req)) {
        close(fd);
        return 0;
    }

    int ok = 0;
    if (send_all(fd, (const uint8_t *)req, (size_t)req_len, deadline_ms) == 0) {
        uint8_t *resp = NULL;
        size_t resp_len = 0;
        if (recv_all(fd, &resp, &resp_len, LUX_HTTP_PING_MAX_BYTES, deadline_ms) == 0) {
            if (parse_http_status((const char *)resp, resp_len) == 200) {
                ok = 1;
            }
            free(resp);
        }
    }

    close(fd);
    return ok;
}

int32_t lux_http_ask_with_context(
    const char *host,
    int32_t port,
    const char *book_id,
    int32_t page_1based,
    const char *prompt,
    const char *page_text,
    const char *title,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 ||
        !prompt || prompt[0] == '\0' || !out_utf8 || out_cap == 0) {
        return -1;
    }
    out_utf8[0] = '\0';
    const char *bid = (book_id && book_id[0] != '\0') ? book_id : "local";

    int32_t position = (page_1based > 0) ? (page_1based - 1) : 0;
    char pos_str[24];
    snprintf(pos_str, sizeof(pos_str), "%d", (int)position);

    size_t id_esc_len = json_escaped_len(bid);
    size_t q_esc_len = json_escaped_len(prompt);
    size_t pt_esc_len = (page_text && page_text[0] != '\0') ? json_escaped_len(page_text) : 0;
    size_t tl_esc_len = (title && title[0] != '\0') ? json_escaped_len(title) : 0;
    size_t body_cap = id_esc_len + q_esc_len + pt_esc_len + tl_esc_len + strlen(pos_str) + 96;
    char *body = (char *)malloc(body_cap);
    if (!body) {
        return -1;
    }

    size_t bpos = 0;
    memcpy(body + bpos, "{\"id\":\"", 7);
    bpos += 7;
    bpos += write_json_escaped(body + bpos, bid);
    memcpy(body + bpos, "\",\"position\":", 13);
    bpos += 13;
    size_t pos_len = strlen(pos_str);
    memcpy(body + bpos, pos_str, pos_len);
    bpos += pos_len;
    memcpy(body + bpos, ",\"question\":\"", 13);
    bpos += 13;
    bpos += write_json_escaped(body + bpos, prompt);
    body[bpos++] = '"';
    if (page_text && page_text[0] != '\0') {
        memcpy(body + bpos, ",\"page_text\":\"", 14);
        bpos += 14;
        bpos += write_json_escaped(body + bpos, page_text);
        body[bpos++] = '"';
    }
    if (title && title[0] != '\0') {
        memcpy(body + bpos, ",\"title\":\"", 10);
        bpos += 10;
        bpos += write_json_escaped(body + bpos, title);
        body[bpos++] = '"';
    }
    body[bpos++] = '}';
    body[bpos] = '\0';

    size_t hdr_cap = strlen(host) + 256;
    char *hdr = (char *)malloc(hdr_cap);
    if (!hdr) {
        free(body);
        return -1;
    }
    int hdr_len = snprintf(
        hdr,
        hdr_cap,
        "POST /ask HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %zu\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port,
        (int)port,
        bpos
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= hdr_cap) {
        free(hdr);
        free(body);
        return -1;
    }

    int64_t deadline_ms = now_ms() + LUX_HTTP_ASK_TIMEOUT_MS;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        free(hdr);
        free(body);
        return -2;
    }

    int send_rc = send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    if (send_rc == 0) {
        send_rc = send_all(fd, (const uint8_t *)body, bpos, deadline_ms);
    }
    free(hdr);
    free(body);

    if (send_rc < 0) {
        close(fd);
        return -3;
    }

    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, LUX_HTTP_ASK_MAX_BYTES, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        return -3;
    }

    int status = parse_http_status((const char *)resp, resp_len);
    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        return -4;
    }

    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;

    char *decoded = NULL;
    const char *json_ptr = resp_body;
    size_t json_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &json_len) < 0) {
            free(resp);
            return -4;
        }
        json_ptr = decoded;
    }

    if (status != 200) {
        extract_json_string_field(json_ptr, json_len, "error", out_utf8, out_cap);
        free(decoded);
        free(resp);
        return -4;
    }

    int32_t answer_len = extract_json_string_field(json_ptr, json_len, "answer", out_utf8, out_cap);
    free(decoded);
    free(resp);
    if (answer_len < 0) {
        return -5;
    }
    return answer_len;
}

int32_t lux_http_ask(
    const char *host,
    int32_t port,
    const char *book_id,
    int32_t page_1based,
    const char *prompt,
    uint8_t *out_utf8,
    size_t out_cap
) {
    return lux_http_ask_with_context(host, port, book_id, page_1based, prompt, NULL, NULL, out_utf8, out_cap);
}

int32_t lux_http_default_port(void) {
    const char *env = getenv("LECTOR_SERVER_PORT");
    if (!env || env[0] == '\0') {
        return 8788;
    }
    char *end = NULL;
    errno = 0;
    long val = strtol(env, &end, 10);
    if (errno != 0 || end == env || *end != '\0' || val < 1 || val > 65535) {
        return 8788;
    }
    return (int32_t)val;
}

static void close_extra_fds(int keep_fd);

static void unlink_audio_file(void) {
    if (g_audio_path[0] != '\0') {
        unlink(g_audio_path);
        g_audio_path[0] = '\0';
    }
}

void lux_http_stop_audio(void) {
    if (g_audio_pid > 0) {
        pid_t pid = g_audio_pid;
        g_audio_pid = -1;

        int st = 0;
        pid_t r = waitpid(pid, &st, WNOHANG);
        if (r != pid && !(r < 0 && errno == ECHILD)) {
            kill(-pid, SIGTERM);
            kill(pid, SIGTERM);
            struct timespec ts;
            ts.tv_sec = 0;
            ts.tv_nsec = 10 * 1000 * 1000;
            int reaped = 0;
            for (int i = 0; i < 20; i++) {
                r = waitpid(pid, &st, WNOHANG);
                if (r == pid || (r < 0 && errno == ECHILD)) {
                    reaped = 1;
                    break;
                }
                nanosleep(&ts, NULL);
            }
            if (!reaped) {
                kill(-pid, SIGKILL);
                kill(pid, SIGKILL);
                while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {
                }
            }
        }
    } else {
        g_audio_pid = -1;
    }

    unlink_audio_file();
}

int32_t lux_http_is_playing(void) {
    if (g_audio_pid <= 0) {
        return 0;
    }
    int st = 0;
    pid_t r = waitpid(g_audio_pid, &st, WNOHANG);
    if (r == 0) {
        return 1;
    }
    g_audio_pid = -1;
    unlink_audio_file();
    return 0;
}

static int write_temp_audio(const uint8_t *data, size_t len, char *out_path, size_t out_cap) {
    if (!out_path || out_cap < 32) {
        return -1;
    }
    const char *rt = getenv("XDG_RUNTIME_DIR");
    const char *dir = "/tmp";
    if (rt && rt[0] == '/' && strlen(rt) < out_cap - 24) {
        dir = rt;
    }
    int pn = snprintf(out_path, out_cap, "%s/lux-tts-XXXXXX", dir);
    if (pn < 0 || (size_t)pn >= out_cap) {
        out_path[0] = '\0';
        return -1;
    }
    int fd = mkstemp(out_path);
    if (fd < 0) {
        out_path[0] = '\0';
        return -1;
    }
    size_t written = 0;
    while (written < len) {
        ssize_t n = write(fd, data + written, len - written);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            close(fd);
            unlink(out_path);
            out_path[0] = '\0';
            return -1;
        }
        if (n == 0) {
            close(fd);
            unlink(out_path);
            out_path[0] = '\0';
            return -1;
        }
        written += (size_t)n;
    }
    if (close(fd) < 0) {
        unlink(out_path);
        out_path[0] = '\0';
        return -1;
    }
    return 0;
}

static volatile sig_atomic_t g_tts_stop = 0;

static void on_tts_term(int sig) {
    (void)sig;
    g_tts_stop = 1;
}

static size_t tts_utf8_len(const char *s) {
    unsigned char c = (unsigned char)s[0];
    if (c < 0x80) return c ? 1 : 0;
    if ((c & 0xE0) == 0xC0) return (s[1] != '\0') ? 2 : 1;
    if ((c & 0xF0) == 0xE0) return (s[1] && s[2]) ? 3 : 1;
    if ((c & 0xF8) == 0xF0) return (s[1] && s[2] && s[3]) ? 4 : 1;
    return 1;
}

static size_t next_speak_chunk(const char *text, size_t *pos, size_t max_bytes) {
    size_t i = *pos;
    while (text[i] == ' ' || text[i] == '\t' || text[i] == '\r' || text[i] == '\n') {
        i++;
    }
    *pos = i;
    if (text[i] == '\0') {
        return 0;
    }

    size_t start = i;
    size_t last_sent = 0;
    size_t last_space = 0;
    while (text[i] != '\0' && (i - start) < max_bytes) {
        size_t cl = tts_utf8_len(text + i);
        if (cl == 0 || (i - start) + cl > max_bytes) {
            break;
        }
        char ch = text[i];
        char nx = text[i + cl];
        if ((ch == '.' || ch == '!' || ch == '?' || ch == '\n') &&
            (nx == ' ' || nx == '\n' || nx == '\r' || nx == '\0') &&
            (i - start) >= 40) {
            last_sent = (i - start) + cl;
        }
        if ((ch == ' ' || ch == '\t' || ch == '\n') && (i - start) >= 40) {
            last_space = i - start;
        }
        i += cl;
    }

    if (text[i] == '\0') {
        return i - start;
    }
    if (last_sent > 0) {
        return last_sent;
    }
    if (last_space > 0) {
        return last_space;
    }
    return (i > start) ? (i - start) : tts_utf8_len(text + start);
}

static int fetch_speak_wav(
    const char *host,
    int32_t port,
    const char *text_slice,
    size_t text_len,
    uint8_t **out_audio,
    size_t *out_len
) {
    *out_audio = NULL;
    *out_len = 0;
    if (!host || !text_slice || text_len == 0) {
        return 0;
    }
    char *chunk = (char *)malloc(text_len + 1);
    if (!chunk) {
        return 0;
    }
    memcpy(chunk, text_slice, text_len);
    chunk[text_len] = '\0';

    size_t t_esc_len = json_escaped_len(chunk);
    size_t body_cap = t_esc_len + 16;
    char *body = (char *)malloc(body_cap);
    if (!body) {
        free(chunk);
        return 0;
    }
    size_t bpos = 0;
    memcpy(body + bpos, "{\"text\": \"", 10);
    bpos += 10;
    bpos += write_json_escaped(body + bpos, chunk);
    memcpy(body + bpos, "\"}", 2);
    bpos += 2;
    body[bpos] = '\0';
    free(chunk);

    size_t hdr_cap = strlen(host) + 256;
    char *hdr = (char *)malloc(hdr_cap);
    if (!hdr) {
        free(body);
        return 0;
    }
    int hdr_len = snprintf(
        hdr,
        hdr_cap,
        "POST /speak HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %zu\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port,
        (int)port,
        bpos
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= hdr_cap) {
        free(hdr);
        free(body);
        return 0;
    }

    int64_t deadline_ms = now_ms() + 25000;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        free(hdr);
        free(body);
        return 0;
    }
    int send_rc = send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    if (send_rc == 0) {
        send_rc = send_all(fd, (const uint8_t *)body, bpos, deadline_ms);
    }
    free(hdr);
    free(body);
    if (send_rc < 0) {
        close(fd);
        return 0;
    }

    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, LUX_HTTP_SPEAK_MAX_BYTES, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        return 0;
    }
    if (parse_http_status((const char *)resp, resp_len) != 200) {
        free(resp);
        return 0;
    }
    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        return 0;
    }
    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;

    char *decoded = NULL;
    const uint8_t *audio_ptr = (const uint8_t *)resp_body;
    size_t audio_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &audio_len) < 0) {
            free(resp);
            return 0;
        }
        audio_ptr = (const uint8_t *)decoded;
    }
    if (audio_len <= 100) {
        free(decoded);
        free(resp);
        return 0;
    }
    uint8_t *out = (uint8_t *)malloc(audio_len);
    if (!out) {
        free(decoded);
        free(resp);
        return 0;
    }
    memcpy(out, audio_ptr, audio_len);
    free(decoded);
    free(resp);
    *out_audio = out;
    *out_len = audio_len;
    return 1;
}

static pid_t spawn_audio_player(const char *path) {
    pid_t pid = fork();
    if (pid < 0) {
        return -1;
    }
    if (pid == 0) {
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) {
                close(devnull);
            }
        }
        close_extra_fds(-1);
        execlp("pw-play", "pw-play", path, (char *)NULL);
        execlp("paplay", "paplay", path, (char *)NULL);
        execlp("ffplay", "ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
               path, (char *)NULL);
        execlp("aplay", "aplay", path, (char *)NULL);
        _exit(127);
    }
    return pid;
}

int32_t lux_http_speak_text(const char *host, int32_t port, const char *text) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 ||
        !text || text[0] == '\0') {
        return 0;
    }

    lux_http_stop_audio();

    size_t pos = 0;
    size_t first_len = next_speak_chunk(text, &pos, 260);
    if (first_len == 0) {
        return 0;
    }
    size_t first_start = pos;
    pos += first_len;

    uint8_t *first_audio = NULL;
    size_t first_audio_len = 0;
    if (!fetch_speak_wav(host, port, text + first_start, first_len, &first_audio, &first_audio_len)) {
        return 0;
    }

    int wrote = write_temp_audio(first_audio, first_audio_len, g_audio_path, sizeof(g_audio_path));
    free(first_audio);
    if (wrote < 0) {
        return 0;
    }

    size_t peek_pos = pos;
    int has_more = (next_speak_chunk(text, &peek_pos, 280) > 0);
    if (!has_more) {
        pid_t pid = spawn_audio_player(g_audio_path);
        if (pid < 0) {
            unlink_audio_file();
            return 0;
        }
        struct timespec ts;
        ts.tv_sec = 0;
        ts.tv_nsec = 20 * 1000 * 1000;
        nanosleep(&ts, NULL);
        int st = 0;
        pid_t r = waitpid(pid, &st, WNOHANG);
        if (r == pid && (!WIFEXITED(st) || WEXITSTATUS(st) != 0)) {
            unlink_audio_file();
            return 0;
        }
        g_audio_pid = (r == 0) ? pid : -1;
        if (r != 0) {
            unlink_audio_file();
        }
        return 1;
    }

    /* Stream remaining chunks in a dedicated process group with 1-chunk prefetch */
    char *rest_copy = strdup(text + pos);
    if (!rest_copy) {
        unlink_audio_file();
        return 0;
    }
    char first_path[256];
    strncpy(first_path, g_audio_path, sizeof(first_path) - 1);
    first_path[sizeof(first_path) - 1] = '\0';

    pid_t worker = fork();
    if (worker < 0) {
        free(rest_copy);
        unlink_audio_file();
        return 0;
    }
    if (worker == 0) {
        setsid();
        signal(SIGTERM, on_tts_term);
        signal(SIGINT, on_tts_term);
        close_extra_fds(-1);

        char cur_path[256];
        strncpy(cur_path, first_path, sizeof(cur_path) - 1);
        cur_path[sizeof(cur_path) - 1] = '\0';
        size_t rpos = 0;

        while (!g_tts_stop && cur_path[0] != '\0') {
            pid_t player = spawn_audio_player(cur_path);

            /* Prefetch next chunk while current chunk plays */
            char next_path[256];
            next_path[0] = '\0';
            if (!g_tts_stop) {
                size_t nlen = next_speak_chunk(rest_copy, &rpos, 280);
                if (nlen > 0) {
                    size_t nstart = rpos;
                    rpos += nlen;
                    uint8_t *naudio = NULL;
                    size_t naudio_len = 0;
                    if (fetch_speak_wav(host, port, rest_copy + nstart, nlen, &naudio, &naudio_len)) {
                        write_temp_audio(naudio, naudio_len, next_path, sizeof(next_path));
                        free(naudio);
                    }
                }
            }

            if (player > 0) {
                int pst = 0;
                while (!g_tts_stop) {
                    pid_t wr = waitpid(player, &pst, WNOHANG);
                    if (wr == player || (wr < 0 && errno == ECHILD)) {
                        break;
                    }
                    struct timespec nap;
                    nap.tv_sec = 0;
                    nap.tv_nsec = 25 * 1000 * 1000;
                    nanosleep(&nap, NULL);
                }
                if (g_tts_stop) {
                    kill(player, SIGTERM);
                    waitpid(player, &pst, 0);
                }
            }

            unlink(cur_path);
            if (g_tts_stop) {
                if (next_path[0] != '\0') {
                    unlink(next_path);
                }
                break;
            }
            strncpy(cur_path, next_path, sizeof(cur_path) - 1);
            cur_path[sizeof(cur_path) - 1] = '\0';
        }
        free(rest_copy);
        _exit(0);
    }

    free(rest_copy);
    g_audio_pid = worker;
    return 1;
}

/* --- Dictation (microphone capture -> POST /transcribe/pcm) --- */

static void unlink_rec_file(void) {
    if (g_rec_path[0] != '\0') {
        unlink(g_rec_path);
        g_rec_path[0] = '\0';
    }
}

static void stop_rec_pid(int sig_first) {
    if (g_rec_pid <= 0) {
        g_rec_pid = -1;
        return;
    }
    pid_t pid = g_rec_pid;
    g_rec_pid = -1;
    int st = 0;
    pid_t r = waitpid(pid, &st, WNOHANG);
    if (r == pid || (r < 0 && errno == ECHILD)) {
        return;
    }
    kill(pid, sig_first);
    struct timespec ts;
    ts.tv_sec = 0;
    ts.tv_nsec = 10 * 1000 * 1000;
    for (int i = 0; i < 40; i++) {
        r = waitpid(pid, &st, WNOHANG);
        if (r == pid || (r < 0 && errno == ECHILD)) {
            return;
        }
        nanosleep(&ts, NULL);
    }
    kill(pid, SIGTERM);
    for (int i = 0; i < 15; i++) {
        r = waitpid(pid, &st, WNOHANG);
        if (r == pid || (r < 0 && errno == ECHILD)) {
            return;
        }
        nanosleep(&ts, NULL);
    }
    kill(pid, SIGKILL);
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {
    }
}

void lux_http_rec_cancel(void) {
    stop_rec_pid(SIGTERM);
    unlink_rec_file();
}

int32_t lux_http_rec_is_active(void) {
    if (g_rec_pid <= 0) {
        return 0;
    }
    int st = 0;
    pid_t r = waitpid(g_rec_pid, &st, WNOHANG);
    if (r == 0) {
        return 1;
    }
    g_rec_pid = -1;
    return 0;
}

static void close_extra_fds(int keep_fd) {
    for (int fd = 3; fd <= 64; fd++) {
        if (fd != keep_fd) {
            close(fd);
        }
    }
}

int32_t lux_http_rec_start(void) {
    lux_http_rec_cancel();
    const char *rt = getenv("XDG_RUNTIME_DIR");
    const char *dir = "/tmp";
    if (rt && rt[0] == '/' && strlen(rt) < sizeof(g_rec_path) - 24) {
        dir = rt;
    }
    int pn = snprintf(g_rec_path, sizeof(g_rec_path), "%s/lux-rec-XXXXXX", dir);
    if (pn < 0 || (size_t)pn >= sizeof(g_rec_path)) {
        g_rec_path[0] = '\0';
        return 0;
    }
    int fd = mkstemp(g_rec_path);
    if (fd < 0) {
        g_rec_path[0] = '\0';
        return 0;
    }
    close(fd);

    pid_t pid = fork();
    if (pid < 0) {
        unlink_rec_file();
        return 0;
    }
    if (pid == 0) {
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) {
                close(devnull);
            }
        }
        close_extra_fds(-1);
        execlp("pw-record", "pw-record", "--format=s16", "--rate=16000", "--channels=1", "--raw",
               g_rec_path, (char *)NULL);
        execlp("arecord", "arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "raw",
               g_rec_path, (char *)NULL);
        execlp("parecord", "parecord", "--format=s16le", "--rate=16000", "--channels=1", "--raw",
               g_rec_path, (char *)NULL);
        _exit(127);
    }

    struct timespec ts;
    ts.tv_sec = 0;
    ts.tv_nsec = 30 * 1000 * 1000;
    nanosleep(&ts, NULL);
    int st = 0;
    pid_t r = waitpid(pid, &st, WNOHANG);
    if (r == pid || (r < 0 && errno == ECHILD)) {
        unlink_rec_file();
        return 0;
    }

    g_rec_pid = pid;
    return 1;
}

int32_t lux_http_rec_stop_and_transcribe(
    const char *host,
    int32_t port,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!out_utf8 || out_cap == 0) {
        lux_http_rec_cancel();
        return -1;
    }
    out_utf8[0] = '\0';
    char path[256];
    strncpy(path, g_rec_path, sizeof(path) - 1);
    path[sizeof(path) - 1] = '\0';

    stop_rec_pid(SIGINT);
    g_rec_path[0] = '\0';

    if (path[0] == '\0' || !host || host[0] == '\0' || port <= 0 || port > 65535) {
        if (path[0] != '\0') unlink(path);
        return -1;
    }

    int fd_in = open(path, O_RDONLY);
    if (fd_in < 0) {
        unlink(path);
        return -1;
    }
    uint8_t *pcm = (uint8_t *)malloc(LUX_HTTP_REC_MAX_BYTES);
    if (!pcm) {
        close(fd_in);
        unlink(path);
        return -1;
    }
    size_t pcm_len = 0;
    while (pcm_len < LUX_HTTP_REC_MAX_BYTES) {
        ssize_t n = read(fd_in, pcm + pcm_len, LUX_HTTP_REC_MAX_BYTES - pcm_len);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        pcm_len += (size_t)n;
    }
    close(fd_in);
    unlink(path);

    if (pcm_len % 2 != 0) pcm_len--;
    if (pcm_len < 1600) {
        free(pcm);
        return 0;
    }

    char hdr[384];
    int hdr_len = snprintf(
        hdr,
        sizeof(hdr),
        "POST /transcribe/pcm HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Content-Type: application/octet-stream\r\n"
        "Content-Length: %zu\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port,
        (int)port,
        pcm_len
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= sizeof(hdr)) {
        free(pcm);
        return -1;
    }

    int64_t deadline_ms = now_ms() + 30000;
    int sfd = connect_with_timeout(host, port, deadline_ms);
    if (sfd < 0) {
        free(pcm);
        snprintf((char *)out_utf8, out_cap, "lux-server offline (no se pudo conectar para transcribir)");
        return -2;
    }

    int send_rc = send_all(sfd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    if (send_rc == 0) {
        send_rc = send_all(sfd, pcm, pcm_len, deadline_ms);
    }
    free(pcm);
    if (send_rc < 0) {
        close(sfd);
        snprintf((char *)out_utf8, out_cap, "Error de red al enviar el audio al servidor");
        return -3;
    }

    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(sfd, &resp, &resp_len, 256 * 1024, deadline_ms);
    close(sfd);
    if (recv_rc < 0) {
        snprintf((char *)out_utf8, out_cap, "Error de red al recibir la transcripción");
        return -3;
    }

    int status = parse_http_status((const char *)resp, resp_len);
    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        snprintf((char *)out_utf8, out_cap, "Respuesta HTTP inválida del servidor");
        return -4;
    }
    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;
    char *decoded = NULL;
    const char *json_ptr = resp_body;
    size_t json_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &json_len) < 0) {
            free(resp);
            snprintf((char *)out_utf8, out_cap, "Error al decodificar la respuesta HTTP");
            return -4;
        }
        json_ptr = decoded;
    }

    if (status != 200) {
        int32_t err_len = extract_json_string_field(json_ptr, json_len, "error", out_utf8, out_cap);
        if (err_len <= 0 || out_utf8[0] == '\0') {
            snprintf((char *)out_utf8, out_cap, "Error HTTP %d del servidor al transcribir", status);
        }
        free(decoded);
        free(resp);
        return -4;
    }
    int32_t text_len = extract_json_string_field(json_ptr, json_len, "text", out_utf8, out_cap);
    free(decoded);
    free(resp);
    return text_len;
}

/* --- Config summary / provider setter --- */

int32_t lux_http_get_config_summary(
    const char *host,
    int32_t port,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 || !out_utf8 || out_cap < 16) {
        return -1;
    }
    out_utf8[0] = '\0';

    char hdr[320];
    int hdr_len = snprintf(
        hdr,
        sizeof(hdr),
        "GET /config HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port,
        (int)port
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= sizeof(hdr)) {
        return -1;
    }

    int64_t deadline_ms = now_ms() + 3000;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        return -2;
    }
    int send_rc = send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    if (send_rc < 0) {
        close(fd);
        return -3;
    }
    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, 256 * 1024, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        return -3;
    }
    if (parse_http_status((const char *)resp, resp_len) != 200) {
        free(resp);
        return -4;
    }
    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        return -4;
    }
    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;
    char *decoded = NULL;
    const char *json_ptr = resp_body;
    size_t json_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &json_len) < 0) {
            free(resp);
            return -4;
        }
        json_ptr = decoded;
    }

    uint8_t prov[64] = {0};
    uint8_t model[128] = {0};
    uint8_t stt[64] = {0};
    extract_json_string_field(json_ptr, json_len, "provider", prov, sizeof(prov));
    extract_json_string_field(json_ptr, json_len, "model", model, sizeof(model));
    extract_json_string_field(json_ptr, json_len, "stt_backend", stt, sizeof(stt));
    free(decoded);
    free(resp);

    int n = snprintf((char *)out_utf8, out_cap, "%s\t%s\t%s", (char *)prov, (char *)model, (char *)stt);
    if (n < 0 || (size_t)n >= out_cap) {
        out_utf8[0] = '\0';
        return -1;
    }
    return (int32_t)n;
}

int32_t lux_http_set_provider(
    const char *host,
    int32_t port,
    const char *provider,
    const char *model
) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 || !provider || provider[0] == '\0') {
        return 0;
    }
    char body[512];
    size_t bpos = 0;
    size_t p_esc = json_escaped_len(provider);
    size_t m_esc = (model && model[0] != '\0') ? json_escaped_len(model) : 0;
    if (p_esc + m_esc + 48 >= sizeof(body)) {
        return 0;
    }
    memcpy(body + bpos, "{\"provider\":\"", 13);
    bpos += 13;
    bpos += write_json_escaped(body + bpos, provider);
    body[bpos++] = '"';
    if (model && model[0] != '\0') {
        memcpy(body + bpos, ",\"model\":\"", 10);
        bpos += 10;
        bpos += write_json_escaped(body + bpos, model);
        body[bpos++] = '"';
    }
    body[bpos++] = '}';
    body[bpos] = '\0';

    char hdr[384];
    int hdr_len = snprintf(
        hdr,
        sizeof(hdr),
        "POST /config HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %zu\r\n"
        "Connection: close\r\n"
        "\r\n",
        host,
        (int)port,
        (int)port,
        bpos
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= sizeof(hdr)) {
        return 0;
    }

    int64_t deadline_ms = now_ms() + 3000;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        return 0;
    }
    int send_rc = send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    if (send_rc == 0) {
        send_rc = send_all(fd, (const uint8_t *)body, bpos, deadline_ms);
    }
    if (send_rc < 0) {
        close(fd);
        return 0;
    }
    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, 65536, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        return 0;
    }
    int ok = (parse_http_status((const char *)resp, resp_len) == 200) ? 1 : 0;
    free(resp);
    return ok;
}

int32_t lux_http_get_provider_models(
    const char *host,
    int32_t port,
    const char *provider,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 ||
        !provider || provider[0] == '\0' || !out_utf8 || out_cap < 4) {
        return -1;
    }
    for (size_t k = 0; provider[k] != '\0'; k++) {
        unsigned char c = (unsigned char)provider[k];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '_')) {
            return -1;
        }
    }
    out_utf8[0] = '\0';

    char hdr[384];
    int hdr_len = snprintf(
        hdr,
        sizeof(hdr),
        "GET /models/%s HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Connection: close\r\n"
        "\r\n",
        provider,
        host,
        (int)port,
        (int)port
    );
    if (hdr_len <= 0 || (size_t)hdr_len >= sizeof(hdr)) {
        return -1;
    }

    int64_t deadline_ms = now_ms() + 8000;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        return -2;
    }
    if (send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms) < 0) {
        close(fd);
        return -3;
    }
    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, 256 * 1024, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        return -3;
    }
    if (parse_http_status((const char *)resp, resp_len) != 200) {
        free(resp);
        return -4;
    }

    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        return -4;
    }
    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;
    char *decoded = NULL;
    const char *json_ptr = resp_body;
    size_t json_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &json_len) < 0) {
            free(resp);
            return -4;
        }
        json_ptr = decoded;
    }

    /* Find first '[' starting the JSON array of model strings */
    size_t i = 0;
    while (i < json_len && json_ptr[i] != '[') {
        i++;
    }
    if (i >= json_len) {
        free(decoded);
        free(resp);
        return 0;
    }
    i++; /* skip '[' */

    size_t out_pos = 0;
    size_t max_write = out_cap - 1;
    while (i < json_len) {
        while (i < json_len && isspace((unsigned char)json_ptr[i])) i++;
        if (i >= json_len || json_ptr[i] == ']') break;
        if (json_ptr[i] == ',') {
            i++;
            continue;
        }
        if (json_ptr[i] != '"') {
            i++;
            continue;
        }
        i++; /* skip opening '"' */
        size_t item_start = out_pos;
        while (i < json_len) {
            char ch = json_ptr[i++];
            if (ch == '"') break;
            if (ch == '\\' && i < json_len) {
                char esc = json_ptr[i++];
                if (esc == 'n' || esc == 'r' || esc == 't') ch = ' ';
                else ch = esc;
            }
            if (ch == '\n' || ch == '\r' || ch == '\t') ch = ' ';
            if (out_pos < max_write) {
                out_utf8[out_pos++] = (uint8_t)ch;
            }
        }
        if (out_pos > item_start && out_pos < max_write) {
            out_utf8[out_pos++] = '\n';
        }
    }
    if (out_pos > 0 && out_utf8[out_pos - 1] == '\n') {
        out_pos--;
    }
    out_utf8[out_pos] = '\0';

    free(decoded);
    free(resp);
    return (int32_t)out_pos;
}

int32_t lux_http_get_local_cli_models(
    const char *host,
    int32_t port,
    uint8_t *out_utf8,
    size_t out_cap
) {
    return lux_http_get_provider_models(host, port, "local_cli", out_utf8, out_cap);
}

/* --- Wayland clipboard helpers (wl-paste / wl-copy) --- */

int32_t lux_http_clipboard_paste(uint8_t *out_utf8, size_t out_cap) {
    if (!out_utf8 || out_cap < 2) {
        return -1;
    }
    out_utf8[0] = '\0';

    int pfd[2];
    if (pipe(pfd) != 0) {
        return -1;
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(pfd[0]);
        close(pfd[1]);
        return -1;
    }
    if (pid == 0) {
        close(pfd[0]);
        dup2(pfd[1], STDOUT_FILENO);
        if (pfd[1] > STDERR_FILENO) close(pfd[1]);
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) close(devnull);
        }
        close_extra_fds(-1);
        execlp("wl-paste", "wl-paste", "--no-newline", (char *)NULL);
        _exit(127);
    }

    close(pfd[1]);
    size_t out_pos = 0;
    size_t max_write = out_cap - 1;
    while (out_pos < max_write) {
        ssize_t n = read(pfd[0], out_utf8 + out_pos, max_write - out_pos);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        out_pos += (size_t)n;
    }
    close(pfd[0]);
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {
    }
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        out_utf8[0] = '\0';
        return 0;
    }
    for (size_t i = 0; i < out_pos; i++) {
        if (out_utf8[i] == '\n' || out_utf8[i] == '\r' || out_utf8[i] == '\t') {
            out_utf8[i] = ' ';
        }
    }
    out_utf8[out_pos] = '\0';
    return (int32_t)out_pos;
}

int32_t lux_http_clipboard_copy(const char *text) {
    if (!text) {
        return 0;
    }
    size_t len = strlen(text);
    int pfd[2];
    if (pipe(pfd) != 0) {
        return 0;
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(pfd[0]);
        close(pfd[1]);
        return 0;
    }
    if (pid == 0) {
        close(pfd[1]);
        dup2(pfd[0], STDIN_FILENO);
        if (pfd[0] > STDERR_FILENO) close(pfd[0]);
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > STDERR_FILENO) close(devnull);
        }
        close_extra_fds(-1);
        execlp("wl-copy", "wl-copy", (char *)NULL);
        _exit(127);
    }

    close(pfd[0]);
    size_t written = 0;
    while (written < len) {
        ssize_t n = write(pfd[1], text + written, len - written);
        if (n < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (n == 0) break;
        written += (size_t)n;
    }
    close(pfd[1]);
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) {
    }
    return (WIFEXITED(st) && WEXITSTATUS(st) == 0) ? 1 : 0;
}

/* --- Local deterministic lookup: GET /lookup/<define|wiki>?q=<encoded> --- */

static size_t url_encode_utf8(const char *src, char *dst, size_t dst_cap) {
    static const char hex[] = "0123456789ABCDEF";
    size_t pos = 0;
    if (!src || !dst || dst_cap == 0) {
        return 0;
    }
    for (const unsigned char *p = (const unsigned char *)src; *p != '\0'; p++) {
        unsigned char c = *p;
        int unreserved = (c >= 'A' && c <= 'Z') ||
                         (c >= 'a' && c <= 'z') ||
                         (c >= '0' && c <= '9') ||
                         c == '-' || c == '_' || c == '.' || c == '~';
        if (unreserved) {
            if (pos + 1 >= dst_cap) break;
            dst[pos++] = (char)c;
        } else {
            if (pos + 3 >= dst_cap) break;
            dst[pos++] = '%';
            dst[pos++] = hex[(c >> 4) & 0x0fu];
            dst[pos++] = hex[c & 0x0fu];
        }
    }
    dst[pos] = '\0';
    return pos;
}

int32_t lux_http_lookup(
    const char *host,
    int32_t port,
    const char *kind,
    const char *query,
    uint8_t *out_utf8,
    size_t out_cap
) {
    if (!out_utf8 || out_cap == 0) {
        return -1;
    }
    out_utf8[0] = '\0';
    if (!host || host[0] == '\0' || port <= 0 || port > 65535 ||
        !kind || !query || query[0] == '\0') {
        snprintf((char *)out_utf8, out_cap, "Consulta vacía o parámetros inválidos");
        return -1;
    }
    int is_define = (strcmp(kind, "define") == 0);
    int is_wiki = (strcmp(kind, "wiki") == 0);
    if (!is_define && !is_wiki) {
        snprintf((char *)out_utf8, out_cap, "Tipo de búsqueda no soportado: %s", kind);
        return -1;
    }

    size_t q_enc_cap = strlen(query) * 3 + 4;
    char *q_enc = (char *)malloc(q_enc_cap);
    if (!q_enc) {
        return -1;
    }
    url_encode_utf8(query, q_enc, q_enc_cap);

    size_t hdr_cap = strlen(host) + strlen(kind) + strlen(q_enc) + 256;
    char *hdr = (char *)malloc(hdr_cap);
    if (!hdr) {
        free(q_enc);
        return -1;
    }
    int hdr_len = snprintf(
        hdr,
        hdr_cap,
        "GET /lookup/%s?q=%s HTTP/1.1\r\n"
        "Host: %s:%d\r\n"
        "Origin: http://127.0.0.1:%d\r\n"
        "Connection: close\r\n"
        "\r\n",
        kind,
        q_enc,
        host,
        (int)port,
        (int)port
    );
    free(q_enc);
    if (hdr_len <= 0 || (size_t)hdr_len >= hdr_cap) {
        free(hdr);
        return -1;
    }

    int64_t deadline_ms = now_ms() + 12000;
    int fd = connect_with_timeout(host, port, deadline_ms);
    if (fd < 0) {
        free(hdr);
        snprintf((char *)out_utf8, out_cap, "lux-server offline (no se pudo conectar en %s:%d)", host, (int)port);
        return -2;
    }

    int send_rc = send_all(fd, (const uint8_t *)hdr, (size_t)hdr_len, deadline_ms);
    free(hdr);
    if (send_rc < 0) {
        close(fd);
        snprintf((char *)out_utf8, out_cap, "Error de red al consultar /lookup/%s", kind);
        return -3;
    }

    uint8_t *resp = NULL;
    size_t resp_len = 0;
    int recv_rc = recv_all(fd, &resp, &resp_len, 256 * 1024, deadline_ms);
    close(fd);
    if (recv_rc < 0) {
        snprintf((char *)out_utf8, out_cap, "Error de red al recibir respuesta de /lookup/%s", kind);
        return -3;
    }

    int status = parse_http_status((const char *)resp, resp_len);
    const char *resp_str = (const char *)resp;
    const char *sep = strstr(resp_str, "\r\n\r\n");
    if (!sep) {
        free(resp);
        snprintf((char *)out_utf8, out_cap, "Respuesta HTTP inválida del servidor");
        return -4;
    }

    size_t resp_hdr_len = (size_t)(sep - resp_str);
    const char *resp_body = sep + 4;
    size_t resp_body_len = resp_len - resp_hdr_len - 4;
    char *decoded = NULL;
    const char *json_ptr = resp_body;
    size_t json_len = resp_body_len;
    if (header_is_chunked(resp_str, resp_hdr_len)) {
        if (decode_chunked_body(resp_body, resp_body_len, &decoded, &json_len) < 0) {
            free(resp);
            snprintf((char *)out_utf8, out_cap, "Error al decodificar respuesta HTTP");
            return -4;
        }
        json_ptr = decoded;
    }

    if (status != 200) {
        int32_t err_len = extract_json_string_field(json_ptr, json_len, "error", out_utf8, out_cap);
        if (err_len <= 0 || out_utf8[0] == '\0') {
            snprintf((char *)out_utf8, out_cap, "Error HTTP %d al consultar /lookup/%s", status, kind);
        }
        free(decoded);
        free(resp);
        return -4;
    }

    int32_t out_len = -1;
    if (is_wiki) {
        uint8_t title_buf[512] = {0};
        uint8_t *extract_buf = (uint8_t *)malloc(out_cap);
        if (extract_buf) {
            extract_buf[0] = '\0';
            int32_t tlen = extract_json_string_field(json_ptr, json_len, "title", title_buf, sizeof(title_buf));
            int32_t elen = extract_json_string_field(json_ptr, json_len, "extract", extract_buf, out_cap);
            if (tlen > 0 && title_buf[0] != '\0' && elen > 0 && extract_buf[0] != '\0') {
                size_t max_w = out_cap - 1;
                size_t pos = 0;
                size_t copy_t = (size_t)tlen < max_w ? (size_t)tlen : max_w;
                memcpy(out_utf8, title_buf, copy_t);
                pos += copy_t;
                if (pos + 2 < max_w) {
                    out_utf8[pos++] = '\n';
                    out_utf8[pos++] = '\n';
                    size_t avail = max_w - pos;
                    size_t copy_e = (size_t)elen < avail ? (size_t)elen : avail;
                    memcpy(out_utf8 + pos, extract_buf, copy_e);
                    pos += copy_e;
                }
                out_utf8[pos] = '\0';
                out_len = (int32_t)pos;
            }
            free(extract_buf);
        }
    }

    if (out_len < 0) {
        static const char *const fields[4] = { "definition", "extract", "hint", "error" };
        for (int f = 0; f < 4; f++) {
            int32_t flen = extract_json_string_field(json_ptr, json_len, fields[f], out_utf8, out_cap);
            if (flen > 0 && out_utf8[0] != '\0') {
                out_len = flen;
                break;
            }
        }
    }

    free(decoded);
    free(resp);

    if (out_len < 0) {
        int n = snprintf((char *)out_utf8, out_cap, "Sin resultados para '%s'", query);
        return (n > 0 && (size_t)n < out_cap) ? (int32_t)n : 0;
    }
    return out_len;
}
