#!/usr/bin/env python3
"""Build a root-enabled ramdisk cpio for the iReader Smart X (first gen, MT8167, Android 7).

Input : ramdisk.gz  (the ROOTFS gzip payload exported by `boot_mtk_tool.py unpack`)
Output: ramdisk_patched.cpio  (feed to `boot_mtk_tool.py repack --ramdisk-cpio`)

Changes applied (v2, verified on hardware 2026-12-20):
  1. default.prop: ro.adb.secure=1 -> 0
  2. init.mt8167.usb.rc, block "#6.mtp" (on property:sys.usb.config=mtp):
       idProduct 2008            -> 201D
       functions ${sys.usb.config} -> functions mtp,adb
       after enable 1:           start adbd / setenforce 0
       (sys.usb.config itself is NOT changed -> no USB re-enumeration loop)
  3. add /adb_keys with the host adb public key (mode 0644 root:root)

Only Python standard library is required (Python 3.8+).
"""
import argparse
import os
import sys
import zlib

TARGET = "init.mt8167.usb.rc"
PROP = "default.prop"


def align4(n):
    return (n + 3) & ~3


def parse_newc(data):
    """Parse a newc cpio archive into entries (preserving headers) and trailing bytes."""
    pos = 0
    entries = []
    while True:
        if pos + 110 > len(data) or data[pos:pos + 6] not in (b"070701", b"070702"):
            raise ValueError(f"bad newc header at {pos}")
        raw = data[pos:pos + 110]
        vals = [int(raw[6 + 8 * i:6 + 8 * (i + 1)], 16) for i in range(13)]
        namesize, filesize = vals[11], vals[6]
        pos += 110
        name_field = data[pos:pos + namesize]
        if not name_field.endswith(b"\x00"):
            raise ValueError("cpio name is not NUL terminated")
        name = name_field[:-1].decode("utf-8")
        pos += namesize
        pad = pos
        pos = align4(pos)
        if any(data[pad:pos]):
            raise ValueError("non-zero cpio name padding")
        content = data[pos:pos + filesize]
        if len(content) != filesize:
            raise ValueError("truncated cpio entry")
        pos += filesize
        pad = pos
        pos = align4(pos)
        if any(data[pad:pos]):
            raise ValueError("non-zero cpio data padding")
        entries.append({"magic": raw[:6], "fields": vals, "name_field": name_field,
                        "name": name, "data": content})
        if name == "TRAILER!!!":
            break
    return entries, data[pos:]


def build_newc(entries, trailing):
    out = bytearray()
    for e in entries:
        vals = list(e["fields"])
        vals[6] = len(e["data"])
        if vals[11] != len(e["name_field"]):
            raise ValueError("namesize mismatch")
        out += e["magic"] + b"".join(f"{v:08x}".encode("ascii") for v in vals)
        out += e["name_field"]
        out += b"\x00" * (align4(len(out)) - len(out))
        out += e["data"]
        out += b"\x00" * (align4(len(out)) - len(out))
    return bytes(out + trailing)


def patch_rc(content, setenforce):
    """Rewrite the stock '#6.mtp' block into a hidden MTP+ADB configuration."""
    start = content.index(b"#6.mtp\non property:sys.usb.config=mtp\n")
    end = content.index(b"\n#7.mtp,acm", start)
    old = content[start:end]
    if old.count(b"idProduct 2008") != 1 or old.count(b"functions ${sys.usb.config}") != 1:
        raise ValueError("unexpected #6.mtp block layout")
    new = old.replace(b"idProduct 2008", b"idProduct 201D")
    new = new.replace(b"functions ${sys.usb.config}", b"functions mtp,adb")
    tail = b"    setprop sys.usb.state ${sys.usb.config}"
    if new.count(tail) != 1:
        raise ValueError("unexpected state line in #6.mtp block")
    extra = b"    start adbd\n"
    if setenforce:
        extra += b"    setenforce 0\n"
    new = new.replace(tail, extra + tail)
    return content[:start] + new + content[end:]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ramdisk-gz", required=True, help="stock ramdisk.gz exported by boot_mtk_tool.py unpack")
    ap.add_argument("--adb-key", help="host adb public key (~/.android/adbkey.pub) to embed as /adb_keys (strongly recommended)")
    ap.add_argument("--no-setenforce", action="store_true", help="do not add 'setenforce 0'")
    ap.add_argument("-o", "--out", required=True, help="output patched newc cpio path")
    args = ap.parse_args()

    raw = open(args.ramdisk_gz, "rb").read()
    try:
        cpio = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
    except zlib.error as e:
        raise SystemExit(f"ramdisk-gz is not a valid gzip stream: {e}")

    entries, trailing = parse_newc(cpio)
    names = [e["name"] for e in entries]
    for need in (PROP, TARGET):
        if names.count(need) != 1:
            raise SystemExit(f"expected exactly one '{need}' entry in ramdisk")
    if "adb_keys" in names:
        raise SystemExit("ramdisk already contains adb_keys; refusing to overwrite")

    changed = []
    for e in entries:
        if e["name"] == PROP:
            old = e["data"]
            if old.count(b"ro.adb.secure=1\n") != 1:
                raise SystemExit("ro.adb.secure=1 not found exactly once in default.prop")
            e["data"] = old.replace(b"ro.adb.secure=1\n", b"ro.adb.secure=0\n")
            changed.append(PROP)
        elif e["name"] == TARGET:
            old = e["data"]
            e["data"] = patch_rc(old, not args.no_setenforce)
            if e["data"] == old:
                raise SystemExit("init rc was not modified")
            changed.append(TARGET)

    if args.adb_key:
        key = open(os.path.expanduser(args.adb_key), "rb").read()
        if not key.strip():
            raise SystemExit("empty adb public key")
        if not key.endswith(b"\n"):
            key += b"\n"
        inos = [e["fields"][0] for e in entries if e["name"] != "TRAILER!!!"]
        name_field = b"adb_keys\x00"
        fields = [max(inos) + 1, 0o100644, 0, 0, 1, 0, len(key), 0, 0, 0, 0, len(name_field), 0]
        entry = {"magic": b"070701", "fields": fields, "name_field": name_field,
                 "name": "adb_keys", "data": key}
        idx = names.index("TRAILER!!!")
        entries.insert(idx, entry)
        changed.append("adb_keys (added)")

    out = build_newc(entries, trailing)
    # Self-check: parse the output back before writing it.
    check, trail2 = parse_newc(out)
    if trail2 != trailing or len(check) != len(entries):
        raise SystemExit("self-check failed")
    open(args.out, "wb").write(out)
    print(f"wrote {args.out} ({len(out)} bytes, {len(entries)} cpio entries)")
    for c in changed:
        print(f"  changed: {c}")


if __name__ == "__main__":
    main()
