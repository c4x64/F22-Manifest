/*
 * hexpatcher.c — fixed-offset byte patcher for the F22 transplant.
 *
 * The manifest is compiled in. Every entry carries the bytes it expects to
 * find. If they differ, the patch fails; nothing is written blind.
 *
 * Build:
 *   cc -O2 -Wall -Wextra -o hexpatcher hexpatcher.c
 *
 * Run:
 *   ./hexpatcher --image system.img --list
 *   ./hexpatcher --image system.img --dry-run --report verify.json
 *   ./hexpatcher --image system.img --allow-fs-write --report apply.json
 *
 * Exit codes: 0 ok, 1 patch failure, 2 usage, 3 io.
 *
 * Rule: inside an ext4/erofs image a write may not change length, because
 * the filesystem stores block maps, checksums and inode sizes. Same-length
 * in-place replacement only. Longer or shorter content goes through
 * tools/f22_fileops.py (mount or extract+rebuild).
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "hex_manifest.h"

#define HP_VERSION "1.0.0"

typedef enum { FS_RAW = 0, FS_EXT4, FS_EROFS, FS_SPARSE } fs_kind_t;

typedef struct {
    const char *image;
    const char *report;
    bool        dry_run;
    bool        allow_fs_write;
    bool        list;
    bool        quiet;
} options_t;

typedef struct {
    unsigned total, applied, skipped, failed;
} stats_t;

static void logmsg(const options_t *o, const char *fmt, ...) {
    if (o->quiet) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stdout, fmt, ap);
    va_end(ap);
    fputc('\n', stdout);
}

static void errmsg(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fputs("hexpatcher: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

static const char *fs_name(fs_kind_t k) {
    switch (k) {
    case FS_EXT4:   return "ext4";
    case FS_EROFS:  return "erofs";
    case FS_SPARSE: return "sparse";
    default:        return "raw";
    }
}

static fs_kind_t detect_fs(int fd) {
    uint8_t b[1088];
    ssize_t n = pread(fd, b, sizeof b, 0);
    if (n < 4) return FS_RAW;
    if (n >= 1082 && b[1080] == 0x53 && b[1081] == 0xEF) return FS_EXT4;
    if (n >= 1028 && b[1024] == 0xE2 && b[1025] == 0xE1 &&
        b[1026] == 0xF5 && b[1027] == 0xE0) return FS_EROFS;
    if (b[0] == 0x3A && b[1] == 0xFF && b[2] == 0x26 && b[3] == 0xED)
        return FS_SPARSE;
    return FS_RAW;
}

static int read_at(int fd, uint64_t off, void *buf, size_t len) {
    uint8_t *p = buf;
    size_t left = len;
    while (left) {
        ssize_t n = pread(fd, p, left, (off_t)off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) { errno = EIO; return -1; }
        p += n; off += (uint64_t)n; left -= (size_t)n;
    }
    return 0;
}

static int write_at(int fd, uint64_t off, const void *buf, size_t len) {
    const uint8_t *p = buf;
    size_t left = len;
    while (left) {
        ssize_t n = pwrite(fd, p, left, (off_t)off);
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (n == 0) { errno = EIO; return -1; }
        p += n; off += (uint64_t)n; left -= (size_t)n;
    }
    return 0;
}

static void json_escape(FILE *f, const char *s) {
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') fputc('\\', f);
        if (c == '\n') { fputs("\\n", f); continue; }
        if (c < 0x20) { fprintf(f, "\\u%04x", c); continue; }
        fputc(c, f);
    }
}

static int run_patch(int fd, fs_kind_t fs, const HexPatch *p,
                     const options_t *o, FILE *rep, bool first_json) {
    const char *verdict = "fail";
    char detail[256] = "";

    if (p->payload_len != p->expect_len) {
        snprintf(detail, sizeof detail,
                 "length change refused (%zu -> %zu)",
                 p->expect_len, p->payload_len);
        goto out;
    }
    if (fs != FS_RAW && !o->allow_fs_write && !(p->flags & HP_FS_WRITE_OK)) {
        verdict = "skipped";
        snprintf(detail, sizeof detail, "filesystem write not authorized");
        goto out;
    }
    if (p->expect_len == 0) {
        snprintf(detail, sizeof detail, "empty patch");
        goto out;
    }

    uint8_t *cur = malloc(p->expect_len);
    if (!cur) {
        snprintf(detail, sizeof detail, "out of memory");
        goto out;
    }
    if (read_at(fd, p->offset, cur, p->expect_len) != 0) {
        snprintf(detail, sizeof detail, "read @ 0x%" PRIx64 ": %s",
                 p->offset, strerror(errno));
        free(cur);
        goto out;
    }
    if (memcmp(cur, p->expect, p->expect_len) != 0) {
        snprintf(detail, sizeof detail, "expected bytes not found @ 0x%" PRIx64,
                 p->offset);
        free(cur);
        goto out;
    }
    free(cur);

    if (o->dry_run) {
        verdict = "verified";
        goto out;
    }
    if (write_at(fd, p->offset, p->payload, p->payload_len) != 0) {
        snprintf(detail, sizeof detail, "write @ 0x%" PRIx64 ": %s",
                 p->offset, strerror(errno));
        goto out;
    }
    verdict = "applied";

out:
    if (rep) {
        if (!first_json) fputc(',', rep);
        fputs("\n  {\"id\":\"", rep);
        json_escape(rep, p->description);
        fprintf(rep, "\",\"offset\":\"0x%" PRIx64 "\",\"result\":\"%s\"",
                p->offset, verdict);
        if (detail[0]) {
            fputs(",\"detail\":\"", rep);
            json_escape(rep, detail);
            fputc('"', rep);
        }
        fputs("}", rep);
    }

    if (strcmp(verdict, "applied") == 0) logmsg(o, "applied  0x%08" PRIx64 "  %s",
                                                p->offset, p->description);
    else if (strcmp(verdict, "verified") == 0) logmsg(o, "verified 0x%08" PRIx64 "  %s",
                                                      p->offset, p->description);
    else if (strcmp(verdict, "skipped") == 0) logmsg(o, "skipped  0x%08" PRIx64 "  %s (%s)",
                                                     p->offset, p->description, detail);
    else errmsg("failed 0x%08" PRIx64 "  %s: %s", p->offset, p->description, detail);

    if (strcmp(verdict, "fail") == 0) return 1;
    return 0;
}

static void usage(void) {
    fputs(
        "usage: hexpatcher --image <file> [--dry-run] [--allow-fs-write]\n"
        "                   [--report <json>] [--list] [--quiet]\n"
        "  --image <file>      target image\n"
        "  --dry-run           verify expected bytes, write nothing\n"
        "  --allow-fs-write    permit same-length writes inside ext4/erofs\n"
        "  --report <json>     machine-readable result\n"
        "  --list              print the compiled manifest\n"
        "  --quiet             summary and errors only\n"
        "  --version           print version\n", stderr);
}

int main(int argc, char **argv) {
    options_t o = {0};
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--image") && i + 1 < argc) o.image = argv[++i];
        else if (!strcmp(argv[i], "--report") && i + 1 < argc) o.report = argv[++i];
        else if (!strcmp(argv[i], "--dry-run") || !strcmp(argv[i], "--verify-only")) o.dry_run = true;
        else if (!strcmp(argv[i], "--allow-fs-write")) o.allow_fs_write = true;
        else if (!strcmp(argv[i], "--list")) o.list = true;
        else if (!strcmp(argv[i], "--quiet")) o.quiet = true;
        else if (!strcmp(argv[i], "--version")) { puts("hexpatcher " HP_VERSION); return 0; }
        else { usage(); return 2; }
    }

    const size_t n_patches = sizeof f22_patches / sizeof f22_patches[0];

    if (o.list) {
        for (size_t i = 0; i < n_patches; i++) {
            const HexPatch *p = &f22_patches[i];
            printf("0x%08" PRIx64 "  %-4zu  %-4zu  %s%s\n",
                   p->offset, p->expect_len, p->payload_len, p->description,
                   (p->flags & HP_REQUIRED) ? "  [required]" : "");
        }
        printf("%zu patches\n", n_patches);
        return 0;
    }
    if (!o.image) { usage(); return 2; }

    int fd = open(o.image, O_RDWR);
    if (fd < 0) {
        errmsg("open %s: %s", o.image, strerror(errno));
        return 3;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0) {
        errmsg("%s is not a usable regular file", o.image);
        close(fd);
        return 3;
    }
    fs_kind_t fs = detect_fs(fd);
    logmsg(&o, "image   %s", o.image);
    logmsg(&o, "fs      %s", fs_name(fs));
    logmsg(&o, "size    %lld", (long long)st.st_size);
    logmsg(&o, "mode    %s", o.dry_run ? "verify" : "apply");

    FILE *rep = NULL;
    if (o.report) {
        rep = fopen(o.report, "w");
        if (!rep) {
            errmsg("report %s: %s", o.report, strerror(errno));
            close(fd);
            return 3;
        }
        fputs("{\"image\":\"", rep);
        json_escape(rep, o.image);
        fprintf(rep, "\",\"fs\":\"%s\",\"size\":%lld,\"patches\":[",
                fs_name(fs), (long long)st.st_size);
    }

    stats_t s = { .total = (unsigned)n_patches };
    bool first = true;
    int rc = 0;
    for (size_t i = 0; i < n_patches; i++) {
        const HexPatch *p = &f22_patches[i];
        if (p->offset > (uint64_t)st.st_size ||
            p->expect_len > (uint64_t)st.st_size - p->offset) {
            errmsg("patch outside image @ 0x%" PRIx64 ": %s", p->offset, p->description);
            s.failed++;
            rc = 1;
            continue;
        }
        int r = run_patch(fd, fs, p, &o, rep, first);
        first = false;
        if (r) { s.failed++; rc = 1; }
        else if (p->flags & HP_REQUIRED) {
            /* applied/verified counts; skipped required is not fatal here */
        }
    }
    if (!o.dry_run) fsync(fd);
    close(fd);

    if (rep) {
        fprintf(rep, "\n],\"total\":%u,\"failed\":%u}\n", s.total, s.failed);
        fclose(rep);
    }
    if (!o.quiet)
        printf("summary %u patches, %u failed\n", s.total, s.failed);
    return rc;
}
