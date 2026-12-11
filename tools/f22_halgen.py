#!/usr/bin/env python3
"""Build a donor-compatible VINTF compatibility matrix from the F22 vendor
manifest, and relax kernel / sepolicy requirements to what a 4.14 Samsung
BSP can satisfy.

Input : vendor VINTF directory pulled from the device (f22_device_pull.sh)
        and a donor compatibility_matrix*.xml from the ColorOS image
Output: patched matrix + JSON report.

Rules:
  * a matrix HAL interface the F22 vendor does not provide is dropped, so
    system_server does not abort waiting for a service that cannot exist,
  * every HAL interface the F22 vendor provides is added as optional,
  * <kernel> is rewritten to the running F22 kernel version with no CONFIG
    requirements,
  * <sepolicy> kernel-sepolicy-version is set to 0.

VINTF spellings handled:
  vendor manifest, HIDL    <name>android.hardware.health@2.0</name>
  vendor manifest, HIDL    <name>android.hardware.health</name>
                           <fqname>@2.1::IHealth/default</fqname>
  vendor manifest, AIDL    <name>android.hardware.biometrics.face</name>
                           <fqname>IFace/default</fqname>
  framework matrix         <version>1</version>
  framework matrix         <version>1-4</version>   (accepted range)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

XMLNS_RE = re.compile(r'\s+xmlns(?::[\w.-]+)?="[^"]*"')
FQNAME_RE = re.compile(r"^(?:@([^:]+)::)?([A-Za-z0-9_]+)/(\S+)$")
RANGE_RE = re.compile(r"^([\d.]+)\s*-\s*([\d.]+)$")


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def load_xml(path: Path) -> tuple[ET.Element, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'\sxmlns="([^"]+)"', text)
    ns = m.group(1) if m else ""
    return ET.fromstring(XMLNS_RE.sub("", text)), ns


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


def ver_tuple(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", s)) or (0,)


def ver_cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return (a > b) - (a < b)


def ver_matches(provided: str, required: str) -> bool:
    """A provided version satisfies a matrix requirement."""
    req = required.strip()
    if not req:
        return True
    pv = ver_tuple(provided)
    m = RANGE_RE.match(req)
    if m:
        lo, hi = ver_tuple(m.group(1)), ver_tuple(m.group(2))
        return ver_cmp(pv, lo) >= 0 and ver_cmp(pv, hi) <= 0
    return ver_cmp(pv, ver_tuple(req)) >= 0


def vendor_hals(roots: list[ET.Element]) -> tuple[dict, dict]:
    """(fmt, name, iface) -> set(versions), and -> set(instances)."""
    vers: dict[tuple, set[str]] = {}
    insts: dict[tuple, set[str]] = {}
    for r in roots:
        for hal in r.iter():
            if local(hal.tag) != "hal":
                continue
            fmt = hal.get("format", "hidl")
            name = (hal.findtext("name") or "").strip()
            hvers = [(v.text or "").strip() for v in hal.findall("version")]
            hvers = [v for v in hvers if v]
            if "@" in name:
                name, _, nv = name.partition("@")
                hvers.append(nv)
            name = name.strip()
            if not name:
                continue

            fqnames = [(f.text or "").strip() for f in hal.findall("fqname")]
            fqnames = [f for f in fqnames if f]
            if fqnames:
                for fq in fqnames:
                    m = FQNAME_RE.match(fq)
                    if not m:
                        continue
                    fver, iface, inst = m.group(1), m.group(2), m.group(3)
                    key = (fmt, name, iface)
                    for v in ([fver] if fver else hvers) or [""]:
                        vers.setdefault(key, set()).add(v)
                    insts.setdefault(key, set()).add(inst)
                continue

            for i in hal.findall("interface"):
                iface = (i.findtext("name") or "").strip()
                if not iface:
                    continue
                key = (fmt, name, iface)
                for v in hvers or [""]:
                    vers.setdefault(key, set()).add(v)
                for x in i.findall("instance"):
                    inst = (x.text or "").strip()
                    if inst:
                        insts.setdefault(key, set()).add(inst)
    return vers, insts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vendor-vintf", required=True, type=Path)
    ap.add_argument("--matrix", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--kernel", default="4.14.186")
    ap.add_argument("--report", type=Path)
    args = ap.parse_args()

    roots = parse_manifest_files(args.vendor_vintf)
    prov_vers, prov_insts = vendor_hals(roots)
    if not prov_vers:
        print("halgen: vendor manifest has no HAL entries", file=sys.stderr)
        return 1

    root, ns = load_xml(args.matrix)
    kept_ifaces = dropped_ifaces = removed_hals = added = 0
    matrix_has_hal = any(local(el.tag) == "hal" for el in root.iter())
    matrix_has_aidl = any(el.get("format") == "aidl"
                          for el in root.iter() if local(el.tag) == "hal")

    for parent in list(root.iter()):
        for hal in list(parent):
            if local(hal.tag) != "hal":
                continue
            fmt = hal.get("format", "hidl")
            name = (hal.findtext("name") or "").split("@")[0].strip()
            if not name:
                continue
            mvers = [(v.text or "").strip() for v in hal.findall("version")]

            ifaces = [i for i in hal.findall("interface")]
            if not ifaces:
                # No interface list: keep only if the name is provided at all.
                ok = any(k[0] == fmt and k[1] == name for k in prov_vers)
                if ok:
                    kept_ifaces += 1
                else:
                    parent.remove(hal)
                    removed_hals += 1
                continue

            alive = 0
            for i in ifaces:
                iface = (i.findtext("name") or "").strip()
                key = (fmt, name, iface)
                have = prov_vers.get(key, set())
                ok = False
                if have:
                    ok = any(ver_matches(p, r) for p in have for r in (mvers or [""]))
                if ok:
                    kept_ifaces += 1
                    alive += 1
                else:
                    hal.remove(i)
                    dropped_ifaces += 1
            if alive == 0:
                parent.remove(hal)
                removed_hals += 1

    existing = set()
    for hal in root.iter():
        if local(hal.tag) != "hal":
            continue
        fmt = hal.get("format", "hidl")
        name = (hal.findtext("name") or "").split("@")[0].strip()
        for i in hal.findall("interface"):
            iface = (i.findtext("name") or "").strip()
            if iface:
                existing.add((fmt, name, iface))

    for key in sorted(prov_vers) if matrix_has_hal else ():
        if key in existing:
            continue
        if key[0] == "aidl" and not matrix_has_aidl:
            continue
        fmt, name, iface = key
        hal = ET.SubElement(root, "hal")
        hal.set("format", fmt)
        hal.set("optional", "true")
        ET.SubElement(hal, "name").text = name
        for v in sorted(prov_vers[key], key=ver_tuple):
            ET.SubElement(hal, "version").text = v
        i = ET.SubElement(hal, "interface")
        ET.SubElement(i, "name").text = iface
        for inst in sorted(prov_insts.get(key, {"default"})):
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
        "vendor_interfaces": len(prov_vers),
        "matrix_interfaces_kept": kept_ifaces,
        "matrix_interfaces_dropped": dropped_ifaces,
        "matrix_hals_removed": removed_hals,
        "matrix_hals_added": added,
        "kernel": args.kernel,
        "matrix": str(args.matrix),
    }
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
