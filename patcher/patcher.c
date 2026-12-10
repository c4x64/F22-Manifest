/*
 * patcher.c — byte-level patch engine for the F22 transplant pipeline.
 *
 * Usage:
 *   patcher --image <file> [options]
 *
 * Options:
 *   --manifest <path>   load a generated manifest header before compiling
 *                       (compile-time only; this flag prints a reminder)
 *   --dry-run           locate and verify, write nothing
 *   --verify-only       same as --dry-run
 *   --allow-fs-write    permit F22_PATCH_RAW_OK writes into ext4/erofs
 *   --list              print the compiled manifest and exit
 *   --report <path>     write a JSON report
 *   --quiet             only errors and the summary
 *   --version           print version
 *
 * Exit codes:
 *   0  every patch applied or skipped by policy
 *   1  at least one patch failed
 *   2  usage error
 *   3  image could not be opened or mapped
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
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include "f22_manifest.h"

#define PATCHER_VERSION "1.0.0"

typedef enum {
    FS_RAW = 0,
    FS_EXT4,
    FS_EROFS,
    FS_SPARSE
} fs_kind_t;

typedef struct {
    const char *image;
    const char *report;
    bool        dry_run;
    bool        allow_fs_write;
    bool        list;
    bool        quiet;
} options;

typedef struct {
    unsigned total;
    unsigned applied;
    unsigned skipped;
    unsigned failed;
} stats;

static void die(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fputs("patcher: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

static const char *fs_name(fs_kind_t kind) {
    switch (kind) {
    case FS_EXT4:   return "ext4";
    case FS_EROFS:  return "erofs";
    case FS_SPARSE: return "sparse";
    default:        return "raw";
    }
}

static fs_kind_t detect_fs(const uint8_t *buf, size_t size) {
    if (size >= 1088) {
        /* ext4 superblock magic lives at 1024 + 0x38 = 1080, little endian 0xEF53 */
        if (buf[1080] == 0x53 && buf[1081] == 0xEF)
            return FS_EXT4;
    }
    if (size >= 1028) {
        /* erofs superblock magic at 1024, 0xE0F5E1E2 little endian */
        if (buf[1024] == 0xE2 && buf[1025] == 0xE1 &&
            buf[1026] == 0xF5 && buf[1027] == 0xE0)
            return FS_EROFS;
    }
    if (size >= 4 &&
        buf[0] == 0x3A && buf[1] == 0xFF && buf[2] == 0x26 && buf[3] == 0xED)
        return FS_SPARSE;

    return FS_RAW;
}

static void *map_image(const char *path, size_t *out_size, bool writable) {
    int fd = open(path, writable ? O_RDWR : O_RDONLY);
    if (fd < 0) {
        die("open %s: %s", path, strerror(errno));
        return NULL;
    }

    struct stat st;
    if (fstat(fd, &st) != 0) {
        die("stat %s: %s", path, strerror(errno));
        close(fd);
        return NULL;
    }
    if (!S_ISREG(st.st_mode)) {
        die("%s is not a regular file", path);
        close(fd);
        return NULL;
    }
    if (st.st_size <= 0) {
        die("%s is empty", path);
        close(fd);
        return NULL;
    }

    void *base = mmap(NULL, (size_t)st.st_size,
                      writable ? PROT_READ | PROT_WRITE : PROT_READ,
                      MAP_SHARED, fd, 0);
    close(fd);
    if (base == MAP_FAILED) {
        die("mmap %s: %s", path, strerror(errno));
        return NULL;
    }

    *out_size = (size_t)st.st_size;
    return base;
}

/* Count pattern occurrences, return first match offset in *first.
 * Stops counting at limit to keep a pathological pattern bounded. */
static size_t scan_pattern(const uint8_t *buf, size_t size,
                           const uint8_t *needle, size_t nlen,
                           size_t *first) {
    size_t count = 0;
    *first = 0;

    if (nlen == 0 || nlen > size)
        return 0;

    const uint8_t *p = buf;
    size_t remaining = size;

    while (remaining >= nlen) {
        const uint8_t *hit = memmem(p, remaining, needle, nlen);
        if (hit == NULL)
            break;
        if (count == 0)
            *first = (size_t)(hit - buf);
        count++;
        if (count > 64) /* enough to know it is not unique */
            break;
        size_t adv = (size_t)(hit - p) + 1;
        p += adv;
        remaining -= adv;
    }

    return count;
}

static void json_escape(FILE *fp, const char *s) {
    for (; s != NULL && *s != '\0'; s++) {
        unsigned char c = (unsigned char)*s;
        switch (c) {
        case '"':  fputs("\\\"", fp); break;
        case '\\': fputs("\\\\", fp); break;
        case '\n': fputs("\\n", fp); break;
        case '\r': fputs("\\r", fp); break;
        case '\t': fputs("\\t", fp); break;
        default:
            if (c < 0x20)
                fprintf(fp, "\\u%04x", c);
            else
                fputc(c, fp);
        }
    }
}

typedef struct {
    FILE  *fp;
    bool   first;
} report;

static void report_open(report *r, const char *path) {
    r->fp = NULL;
    r->first = true;
    if (path == NULL)
        return;
    r->fp = fopen(path, "w");
    if (r->fp == NULL) {
        die("report %s: %s", path, strerror(errno));
        return;
    }
    fputs("{\"patches\":[", r->fp);
}

static void report_entry(report *r, const char *image, fs_kind_t fs,
                         const F22Patch *p, const char *result,
                         uint64_t at, size_t matches, const char *detail) {
    if (r->fp == NULL)
        return;
    if (!r->first)
        fputc(',', r->fp);
    r->first = false;

    fprintf(r->fp, "{\"id\":\"");
    json_escape(r->fp, p->id ? p->id : "");
    fputs("\",\"description\":\"", r->fp);
    json_escape(r->fp, p->description ? p->description : "");
    fprintf(r->fp,
            "\",\"result\":\"%s\",\"at\":\"0x%08" PRIx64 "\","
            "\"matches\":%zu,\"payload\":%zu,\"image\":\"",
            result, at, matches, p->payload_len);
    json_escape(r->fp, image);
    fprintf(r->fp, "\",\"fs\":\"%s\"", fs_name(fs));
    if (detail != NULL) {
        fputs(",\"detail\":\"", r->fp);
        json_escape(r->fp, detail);
        fputc('"', r->fp);
    }
    fputc('}', r->fp);
}

static void report_close(report *r, const stats *st) {
    if (r->fp == NULL)
        return;
    fprintf(r->fp,
            "],\"summary\":{\"total\":%u,\"applied\":%u,\"skipped\":%u,"
            "\"failed\":%u}}\n",
            st->total, st->applied, st->skipped, st->failed);
    fclose(r->fp);
    r->fp = NULL;
}

static bool patch_apply(const options *opt, fs_kind_t fs,
                        uint8_t *base, size_t size,
                        const F22Patch *p, uint64_t *at,
                        size_t *matches, const char **result,
                        const char **detail) {
    *at = 0;
    *matches = 0;
    *result = "failed";
    *detail = NULL;

    if (p->payload == NULL || p->payload_len == 0) {
        *detail = "empty payload";
        return false;
    }
    if (p->payload_len > SIZE_MAX) {
        *detail = "payload too large";
        return false;
    }

    bool has_pattern = p->pattern != NULL && p->pattern_len > 0;
    uint64_t start = 0;

    if (has_pattern) {
        size_t first = 0;
        *matches = scan_pattern(base, size, p->pattern, p->pattern_len, &first);
        if (*matches == 0) {
            *result = "skipped";
            *detail = "pattern not present";
            return true;
        }
        if ((p->flags & F22_PATCH_UNIQUE) && *matches > 1) {
            *detail = "pattern is not unique";
            return false;
        }
        if (p->delta < 0 && (uint64_t)(-p->delta) > first) {
            *detail = "negative delta before image start";
            return false;
        }
        start = (uint64_t)((int64_t)first + p->delta);
    } else {
        start = p->offset;
        *matches = 1;
    }

    if (start > size || (uint64_t)p->payload_len > (uint64_t)size - start) {
        *detail = "write runs past end of image";
        return false;
    }

    *at = start;

    if (p->expect != NULL && p->expect_len > 0) {
        if (p->expect_len > size - (size_t)start) {
            *detail = "expect runs past end of image";
            return false;
        }
        if (memcmp(base + start, p->expect, p->expect_len) != 0) {
            *detail = "bytes on disk do not match expect";
            return false;
        }
    }

    if (fs != FS_RAW && !(p->flags & F22_PATCH_RAW_OK)) {
        *result = "skipped";
        *detail = "filesystem image, raw write not allowed";
        return true;
    }

    if (opt->dry_run) {
        *result = "verified";
        return true;
    }

    memcpy(base + start, p->payload, p->payload_len);
    *result = "applied";
    return true;
}

static void print_manifest(void) {
    printf("id\tdescription\tmode\tlocation\n");
    for (size_t i = 0; i < sizeof(f22_manifest) / sizeof(f22_manifest[0]); i++) {
        const F22Patch *p = &f22_manifest[i];
        if (p->id == NULL)
            continue;
        if (p->pattern != NULL) {
            printf("%s\t%s\tscan+%" PRId64 "\tpattern %zu bytes\n",
                   p->id, p->description, p->delta, p->pattern_len);
        } else {
            printf("%s\t%s\tfixed\t0x%08" PRIx64 "\n",
                   p->id, p->description, p->offset);
        }
    }
}

static void usage(FILE *fp) {
    fputs("usage: patcher --image <file> [--dry-run] [--report <json>]\n"
          "               [--allow-fs-write] [--list] [--quiet]\n", fp);
}

static int parse_args(int argc, char **argv, options *opt) {
    memset(opt, 0, sizeof(*opt));
    opt->quiet = false;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (strcmp(a, "--image") == 0 && i + 1 < argc) {
            opt->image = argv[++i];
        } else if (strcmp(a, "--report") == 0 && i + 1 < argc) {
            opt->report = argv[++i];
        } else if (strcmp(a, "--manifest") == 0 && i + 1 < argc) {
            i++; /* compile-time; accepted so scripts can pass it */
        } else if (strcmp(a, "--dry-run") == 0 ||
                   strcmp(a, "--verify-only") == 0) {
            opt->dry_run = true;
        } else if (strcmp(a, "--allow-fs-write") == 0) {
            opt->allow_fs_write = true;
        } else if (strcmp(a, "--list") == 0) {
            opt->list = true;
        } else if (strcmp(a, "--quiet") == 0) {
            opt->quiet = true;
        } else if (strcmp(a, "--version") == 0) {
            puts(PATCHER_VERSION);
            exit(0);
        } else if (strcmp(a, "--help") == 0 || strcmp(a, "-h") == 0) {
            usage(stdout);
            exit(0);
        } else {
            die("unknown argument: %s", a);
            usage(stderr);
            return -1;
        }
    }

    if (!opt->list && opt->image == NULL) {
        usage(stderr);
        return -1;
    }
    return 0;
}

int main(int argc, char **argv) {
    options opt;
    if (parse_args(argc, argv, &opt) != 0)
        return 2;

    if (opt.list) {
        print_manifest();
        return 0;
    }

    size_t size = 0;
    uint8_t *base = map_image(opt.image,
                              &size,
                              !opt.dry_run);
    if (base == NULL)
        return 3;

    fs_kind_t fs = detect_fs(base, size);
    stats st = { 0, 0, 0, 0 };
    report rep;

    report_open(&rep, opt.report);

    if (!opt.quiet) {
        printf("patcher %s\nimage   %s\nsize    %zu\nfs      %s\nmode    %s\n",
               PATCHER_VERSION, opt.image, size, fs_name(fs),
               opt.dry_run ? "verify" : "apply");
    }

    if (fs != FS_RAW && !opt.allow_fs_write && !opt.quiet) {
        printf("note    raw patches into %s are skipped (use fileops)\n",
               fs_name(fs));
    }

    bool abort_run = false;

    for (size_t i = 0; i < sizeof(f22_manifest) / sizeof(f22_manifest[0]); i++) {
        const F22Patch *p = &f22_manifest[i];
        if (p->id == NULL)
            continue;

        st.total++;

        const char *result = "failed";
        const char *detail = NULL;
        uint64_t at = 0;
        size_t matches = 0;

        bool ok = patch_apply(&opt, fs, base, size, p, &at,
                              &matches, &result, &detail);

        if (ok && strcmp(result, "skipped") == 0)
            st.skipped++;
        else if (ok)
            st.applied++;
        else
            st.failed++;

        report_entry(&rep, opt.image, fs, p, result, at, matches, detail);

        if (!opt.quiet || !ok) {
            printf("%-8s %-32s at=0x%08" PRIx64 " matches=%zu%s%s\n",
                   result, p->id, at, matches,
                   detail ? "  " : "", detail ? detail : "");
        }

        if (!ok && (p->flags & F22_PATCH_REQUIRED)) {
            abort_run = true;
            break;
        }
    }

    if (!opt.dry_run && st.applied > 0 && msync(base, size, MS_SYNC) != 0)
        die("msync: %s", strerror(errno));

    munmap(base, size);

    printf("summary total=%u applied=%u skipped=%u failed=%u\n",
           st.total, st.applied, st.skipped, st.failed);

    report_close(&rep, &st);

    if (abort_run) {
        die("a required patch failed, stopping");
        return 1;
    }

    return st.failed > 0 ? 1 : 0;
}
