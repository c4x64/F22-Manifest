/*
 * hex_manifest.h — compile-time patch table for hexpatcher.c.
 *
 * Every entry is fixed-offset. Offsets are never guessed: they are produced
 * by tools/gen_hex_manifest.py from debugfs output plus a byte check against
 * the exact donor image being patched.
 *
 * HP_PATCH(offset, expect, payload, description, flags)
 *   expect  bytes currently on disk (verified before write)
 *   payload bytes to write (same length as expect)
 *
 * F22_MANIFEST_GENERATED is defined by the Makefile when
 * f22_manifest_generated.h exists. The generator writes one HP_PATCH line
 * per hardware definition.
 */
#ifndef HEX_MANIFEST_H
#define HEX_MANIFEST_H

#include <stddef.h>
#include <stdint.h>

#define HP_FS_WRITE_OK (1u << 0)  /* permit write inside ext4/erofs      */
#define HP_REQUIRED    (1u << 1)  /* patch must verify or the run fails  */

typedef struct {
    uint64_t       offset;
    const uint8_t *expect;
    size_t         expect_len;
    const uint8_t *payload;
    size_t         payload_len;
    const char    *description;
    uint32_t       flags;
} HexPatch;

#define HP_B(s)   ((const uint8_t *)(s))
#define HP_LEN(s) (sizeof(s) - 1u)

#define HP_PATCH(_off, _exp, _pay, _desc, _flags) \
    { (_off), HP_B(_exp), HP_LEN(_exp), HP_B(_pay), HP_LEN(_pay), (_desc), (_flags) }

static const HexPatch f22_patches[] = {
#ifdef F22_MANIFEST_GENERATED
#include "f22_manifest_generated.h"
#endif
};

#endif
