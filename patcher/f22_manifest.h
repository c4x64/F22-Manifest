/*
 * f22_manifest.h — patch map for the F22 transplant engine.
 *
 * A patch locates its target two ways:
 *
 *   scanned : pattern != NULL. delta is added to the match start.
 *             Use this for everything inside a shared library or binary
 *             whose file offset moves between donor builds.
 *
 *   fixed   : pattern == NULL. offset is absolute inside the image.
 *             Only valid for container offsets you have verified, and only
 *             on raw images (boot, dtbo, vbmeta ...).
 *
 * expect is checked before writing. If the bytes on disk differ the patch
 * fails instead of corrupting the image.
 *
 * Any write into an ext4/erofs filesystem image is refused unless the patch
 * carries F22_PATCH_RAW_OK. Files inside a filesystem (build.prop, VINTF
 * XML, HAL blobs) are handled by tools/f22_fileops.py through a mounted
 * working copy, where ext4 metadata stays consistent.
 */
#ifndef F22_MANIFEST_H
#define F22_MANIFEST_H

#include <stddef.h>
#include <stdint.h>

#define F22_PATCH_RAW_OK   (1u << 0)
#define F22_PATCH_REQUIRED (1u << 1)
#define F22_PATCH_UNIQUE   (1u << 2)

typedef struct {
    const char    *id;
    const char    *description;
    const uint8_t *pattern;       /* NULL => use offset                     */
    size_t         pattern_len;
    int64_t        delta;         /* payload lands at match + delta         */
    uint64_t       offset;        /* used when pattern == NULL              */
    const uint8_t *expect;        /* optional pre-write verification        */
    size_t         expect_len;
    const uint8_t *payload;
    size_t         payload_len;
    uint32_t       flags;
} F22Patch;

#define F22_B(s)     ((const uint8_t *)(s))
#define F22_LEN(s)   (sizeof(s) - 1u)

/* literal patch: pattern, delta, offset, expect, payload, flags */
#define F22_PATCH(_id, _desc, _pat, _delta, _off, _exp, _pay, _flags) \
    { (_id), (_desc), F22_B(_pat), F22_LEN(_pat), (_delta), (_off),   \
      F22_B(_exp), F22_LEN(_exp), F22_B(_pay), F22_LEN(_pay), (_flags) }

/* offset patch with explicit payload length (binary payloads) */
#define F22_PATCH_AT(_id, _desc, _off, _exp, _exp_len, _pay, _pay_len, _flags) \
    { (_id), (_desc), NULL, 0, 0, (_off), (_exp), (_exp_len), (_pay),         \
      (_pay_len), (_flags) }

#if defined(__has_include)
#  if __has_include("f22_manifest_generated.h")
#    include "f22_manifest_generated.h"
#    define F22_MANIFEST_FROM_GENERATED 1
#  endif
#endif

static const F22Patch f22_manifest[] = {
#ifdef F22_MANIFEST_FROM_GENERATED
    F22_GENERATED_PATCHES
#else
    /* No manifest was generated. The engine runs and reports an empty set;
     * generate one from config/f22.raw.json with tools/gen_manifest.py. */
    { 0 }
#endif
};

#endif /* F22_MANIFEST_H */
