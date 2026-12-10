# F22-Manifest

Transplant engine for the Samsung Galaxy F22 (`SM-E225F`, MT6769 / Helio G80):
keep the F22 vendor, kernel, and device tree, replace the system layer with a
donor image, and verify every change before it is written.

- byte patch engine: `patcher/`
- file-level plan: `tools/f22_fileops.py`
- donor unpacking: `tools/f22_donor.sh`
- CI pipeline: `.github/workflows/patcher.yml`

Read [PATCHER.md](PATCHER.md) for the full design, the patch formats, and the
failure modes.

## Quick start

```bash
make -C patcher
bash tools/selftest.sh
```

```bash
bash tools/f22_donor.sh ./donor.zip work/donor
./patcher/patcher --image work/donor/system.img --dry-run
sudo python3 tools/f22_fileops.py --image work/donor/system.img \
    --spec config/f22.transplant.json --dry-run
```

## CI

`Actions -> F22 Transplant`. Give it a donor URL; it produces patched images,
checks them with `e2fsck` / `fsck.erofs`, and uploads a zip to Gofile.

## License

GPL-3.0, see [LICENSE](LICENSE).
