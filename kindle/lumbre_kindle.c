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
#include <netdb.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>

typedef struct {
    char host[128];
    int port;
} HubEndpoint;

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

    char *colon = strchr(auth, ':');
    if (colon) {
        *colon = '\0';
        int port = atoi(colon + 1);
        if (port < 1 || port > 65535) return -1;
        out->port = port;
    } else {
        out->port = 8788;
    }
    if (strlen(auth) == 0) return -1;
    strncpy(out->host, auth, sizeof(out->host) - 1);
    out->host[sizeof(out->host) - 1] = '\0';
    return 0;
}

static int build_eink_page_path(char *buf, size_t cap, const char *book_id, int page, int scale) {
    if (!buf || cap == 0 || !book_id || page < 1 || scale < 200) return -1;
    int n = snprintf(buf, cap, "/books/%s/page/%d?format=eink&crop=1&scale=%d", book_id, page, scale);
    return (n > 0 && (size_t)n < cap) ? 0 : -1;
}

static int build_http_request(
    char *buf,
    size_t cap,
    const char *method,
    const char *path,
    const HubEndpoint *hub,
    const char *body
) {
    if (!buf || cap == 0 || !method || !path || !hub) return -1;
    size_t body_len = body ? strlen(body) : 0;
    int n;
    if (body_len > 0) {
        n = snprintf(
            buf, cap,
            "%s %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "User-Agent: lumbre-kindle4/0.1\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: %zu\r\n"
            "Connection: close\r\n\r\n%s",
            method, path, hub->host, hub->port, body_len, body
        );
    } else {
        n = snprintf(
            buf, cap,
            "%s %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "User-Agent: lumbre-kindle4/0.1\r\n"
            "Connection: close\r\n\r\n",
            method, path, hub->host, hub->port
        );
    }
    return (n > 0 && (size_t)n < cap) ? n : -1;
}

static int http_exchange(const HubEndpoint *hub, const char *method, const char *path, const char *body) {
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
        if (connect(fd, p->ai_addr, p->ai_addrlen) == 0) break;
        close(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    if (fd < 0) {
        fprintf(stderr, "No se pudo conectar a %s:%d\n", hub->host, hub->port);
        return -1;
    }

    char req[2048];
    int req_len = build_http_request(req, sizeof(req), method, path, hub, body);
    if (req_len < 0) {
        close(fd);
        return -1;
    }
    ssize_t sent = send(fd, req, (size_t)req_len, 0);
    if (sent != req_len) {
        close(fd);
        return -1;
    }

    char buf[4096];
    ssize_t r;
    while ((r = recv(fd, buf, sizeof(buf) - 1, 0)) > 0) {
        buf[r] = '\0';
        fputs(buf, stdout);
    }
    close(fd);
    return 0;
}

static int run_selftest(void) {
    HubEndpoint hub;
    if (parse_hub_url("http://192.168.1.10:8788", &hub) != 0) return 1;
    if (strcmp(hub.host, "192.168.1.10") != 0 || hub.port != 8788) return 2;

    if (parse_hub_url("http://lumbre.local", &hub) != 0 || hub.port != 8788) return 3;
    if (parse_hub_url("https://bad.example", &hub) == 0) return 4;
    if (parse_hub_url("http://host:99999", &hub) == 0) return 5;

    char path[256];
    if (build_eink_page_path(path, sizeof(path), "demo", 5, 800) != 0) return 6;
    if (strcmp(path, "/books/demo/page/5?format=eink&crop=1&scale=800") != 0) return 7;

    char req[1024];
    int n = build_http_request(req, sizeof(req), "POST", "/api/sync/state", &hub, "{\"book_id\":\"demo\",\"page\":5}");
    if (n <= 0 || strstr(req, "POST /api/sync/state HTTP/1.1") == NULL) return 8;
    if (strstr(req, "Content-Length: 27") == NULL) return 9;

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
        fprintf(stderr, "  %s <http://hub:8788> sync <book_id> <page>\n", argv[0]);
        return 2;
    }

    HubEndpoint hub;
    if (parse_hub_url(argv[1], &hub) != 0) {
        fprintf(stderr, "URL inválida: %s\n", argv[1]);
        return 2;
    }

    if (strcmp(argv[2], "status") == 0) {
        return http_exchange(&hub, "GET", "/api/status", NULL) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "queue") == 0) {
        return http_exchange(&hub, "GET", "/api/devices/kindle/queue?status=pending", NULL) == 0 ? 0 : 1;
    }
    if (strcmp(argv[2], "sync") == 0 && argc >= 5) {
        char body[256];
        snprintf(body, sizeof(body),
                 "{\"book_id\":\"%s\",\"device_id\":\"kindle\",\"position\":0,\"page\":%d}",
                 argv[3], atoi(argv[4]));
        return http_exchange(&hub, "POST", "/api/sync/state", body) == 0 ? 0 : 1;
    }
    fprintf(stderr, "Comando desconocido: %s\n", argv[2]);
    return 2;
}
