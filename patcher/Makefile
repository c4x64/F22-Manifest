CC      ?= cc
CFLAGS  ?= -O2 -std=c11 -Wall -Wextra -Wpedantic
LDFLAGS ?=

BIN      = patcher
SRC      = patcher.c
HEADERS  = f22_manifest.h

all: $(BIN)

$(BIN): $(SRC) $(HEADERS)
	$(CC) $(CFLAGS) -o $@ $(SRC) $(LDFLAGS)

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
