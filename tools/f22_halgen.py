#!/usr/bin/env python3
"""Build a donor-compatible VINTF compatibility matrix from the F22 vendor
manifest, and relax kernel / sepolicy requirements to what a 4.14 Samsung
BSP can satisfy.

Input : vendor VINTF directory pulled from the device (f22_device_pull.sh)
        and the donor system image's compatibility_matrix.xml
Output: patched matrix + JSON report.

Rules:
  * a matrix HAL the F22 vendor does not provide is dropped, so
    system_server does not abort looking for a missing instance,
  * every HAL the F22 vendor provides is present (optional),
  * <kernel> is rewritten to the running F22 kernel version with no CONFIG
    requirements,
  * <sepolicy> kernel-sepolicy-version is set to 0.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

XMLNS_RE = re.compile(r'\s+xmlns(?::[\w.-]+)?="[^"]*"')


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def load_xml(path: Path) -> tuple[ET.Element, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'\sxmlns="([^"]+)"', text)
    ns = m.group(1) if m else ""
    stripped = XMLNS_RE.sub("", text)
    return ET.fromstring(stripped), ns


def parse_manifest_files(root: Path) -> list[ET.Element]:
    files: list[Path] = []
    mdir = root / "etc/vintf/manifest"
    main = root / "etc/vintf/manifest.xml"
    if mdir.is_dir():
        files.extend(sorted(mdir.glob("*.xml")))
    if main.is_file():
        files.append(main)
    out = []
    for f in files:
        try:
            out.append(load_xml(f)[0])
        except ET.ParseError:
            continue
    return out


def vendor_hal_instances(roots: list[ET.Element]) -> dict[tuple, set[str]]:
    hals: dict[tuple, set[str]] = {}
    for r in roots:
        for hal in r.iter():
            if local(hal.tag) != "hal":
                continue
            fmt = hal.get("format", "hidl")
            name = (hal.findtext("name") or "").split("@")[0]
            fq = (hal.findtext("fqname") or "").strip()
            if fq and not name:
                m = re.match(r"([^@]+)@([^:]+)::([^/]+)/(\S+)", fq)
                if m:
                    hals.setdefault((fmt, m.group(1), m.group(2), m.group(3)),
                                    set()).add(m.group(4))
                continue
            if not name:
                continue
            vers = [(v.text or "").strip() for v in hal.findall("version")]
            interfaces = hal.findall("interface")
            if not interfaces:
                continue
            for i in interfaces:
                iface = (i.findtext("name") or "").strip()
                if not iface:
                    continue
                insts = {(x.text or "").strip() for x in i.findall("instance")}
                insts.discard("")
                for ver in vers or [""]:
                    hals.setdefault((fmt, name, ver, iface), set()).update(insts)
    return hals


def hal_key(hal: ET.Element) -> tuple | None:
    fmt = hal.get("format", "hidl")
    fq = hal.findtext("fqname")
    if fq:
        m = re.match(r"([^@]+)@([^:]+)::([^/]+)/(\S+)", fq.strip())
        return (fmt, m.group(1), m.group(2), m.group(3)) if m else None
    name = (hal.findtext("name") or "").split("@")[0]
    vers = [(v.text or "").strip() for v in hal.findall("version")]
    ifaces = [(i.findtext("name") or "").strip() for i in hal.findall("interface")]
    ifaces = [i for i in ifaces if i]
    if not name or not ifaces:
        return None
    return (fmt, name, vers[0] if vers else "", ifaces[0])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vendor-vintf", required=True, type=Path)
    ap.add_argument("--matrix", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--kernel", default="4.14.186")
    ap.add_argument("--report", type=Path)
    args = ap.parse_args()

    roots = parse_manifest_files(args.vendor_vintf)
    provided_map = vendor_hal_instances(roots)
    if not provided_map:
        print("halgen: vendor manifest has no HAL entries", file=sys.stderr)
        return 1
    provided = set(provided_map)

    root, ns = load_xml(args.matrix)

    added = removed = kept = 0

    for parent in list(root.iter()):
        for hal in list(parent):
            if local(hal.tag) != "hal":
                continue
            key = hal_key(hal)
            if key is None:
                continue
            if key in provided:
                kept += 1
                continue
            parent.remove(hal)
            removed += 1
            print(f"halgen: dropped HAL not in F22 vendor: {key}")

    existing = set()
    for hal in root.iter():
        if local(hal.tag) == "hal":
            k = hal_key(hal)
            if k:
                existing.add(k)

    for key in sorted(provided):
        if key in existing:
            continue
        fmt, name, ver, iface = key
        hal = ET.SubElement(root, "hal")
        hal.set("format", fmt)
        hal.set("optional", "true")
        ET.SubElement(hal, "name").text = name
        v = ET.SubElement(hal, "version")
        v.text = ver
        i = ET.SubElement(hal, "interface")
        ET.SubElement(i, "name").text = iface
        for inst in sorted(provided_map[key]) or ["default"]:
            ET.SubElement(i, "instance").text = inst
        added += 1

    for el in root.iter():
        if local(el.tag) == "kernel":
            el.attrib.clear()
            el.set("version", args.kernel)
            for child in list(el):
                el.remove(child)
        if local(el.tag) == "sepolicy":
            for child in el.iter():
                if local(child.tag) == "kernel-sepolicy-version":
                    child.text = "0"

    if ns:
        root.set("xmlns", ns)
    try:
        ET.indent(root)
    except AttributeError:
        pass

    args.out.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(args.out, encoding="utf-8", xml_declaration=True)

    report = {
        "vendor_hals": len(provided),
        "matrix_kept": kept,
        "matrix_removed": removed,
        "matrix_added": added,
        "kernel": args.kernel,
        "out": str(args.out),
    }
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
