CC      ?= cc
CFLAGS  ?= -O2 -std=c11 -Wall -Wextra -Wpedantic
LDFLAGS ?=

BIN      = patcher
SRC      = patcher.c
HEADERS  = f22_manifest.h

all: $(BIN) hexpatcher

$(BIN): $(SRC) $(HEADERS)
	$(CC) $(CFLAGS) -o $@ $(SRC) $(LDFLAGS)

hexpatcher: hexpatcher.c hex_manifest.h
	$(CC) -O2 -std=gnu11 -Wall -Wextra -o $@ hexpatcher.c

# Resolve fixed offsets for the current donor image and rebuild hexpatcher
# with the generated manifest. Needs config/f22.offsets.json.
hexmanifest: hexpatcher
	python3 ../tools/gen_hex_manifest.py \
		--image "$(IMAGE)" \
		--spec ../config/f22.offsets.json \
		--out f22_manifest_generated.h
	$(CC) -O2 -std=gnu11 -Wall -Wextra -DF22_MANIFEST_GENERATED \
		-o hexpatcher hexpatcher.c

# Generate a manifest from the JSON spec, then rebuild.
manifest: $(BIN)
	python3 ../tools/gen_manifest.py --spec ../config/f22.raw.json --out f22_manifest_generated.h
	$(MAKE) clean all

clean:
	rm -f $(BIN)

install: $(BIN)
	install -m 0755 $(BIN) /usr/local/bin/patcher

test: $(BIN)
	../tools/selftest.sh

.PHONY: all clean install manifest test
