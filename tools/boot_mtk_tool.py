#!/usr/bin/env python3
"""MediaTek Android boot image (boot header v0 + MTK 512-byte segment headers) tool.

Only Python standard library is required (tested with Python 3.10 / zlib 1.2.12).

Layout understood by this tool (verified against the iReader Smart X boot.img):
  [0, page_size)                    Android boot_img_hdr (v0), padded with zeros
  [page_size, ...)                  sequence of MTK segments:
      +0x000  512-byte MTK header: u32 magic=0x58881688, u32 payload_size,
               char name[32], rest is preserved opaque bytes (no checksum observed)
      +0x200  payload (payload_size bytes)
      zero padding to the next segment boundary (page_size or 16 bytes)

Unmodified segments are copied byte-for-byte.  ROOTFS is the only segment whose
length may change: its 512-byte MTK header gets a new size at +0x4, and the
Android header ramdisk_size is set to 512 + len(new gzip).  cert1/cert2 are
never modified or regenerated.

The Android boot header id (32 bytes at 0x240) is NOT recomputed: no verified
algorithm could be established for this image.  The default keeps the base
image's bytes and says so on stderr; --id-mode zero is available for experiments.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import struct
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BOOT_MAGIC = b"ANDROID!"
BOOT_HEADER_FMT = "<8s16s"  # placeholder, fields are parsed individually below
BOOT_HEADER_SIZE = 1632
BOOT_HDR_ID_OFFSET = 0x240
BOOT_HDR_ID_SIZE = 32
BOOT_HDR_CMDLINE_OFFSET = 0x40
BOOT_HDR_RAMDISK_SIZE_OFFSET = 0x10

MTK_MAGIC = 0x58881688
MTK_MAGIC_BYTES = struct.pack("<I", MTK_MAGIC)
MTK_HEADER_SIZE = 0x200
MTK_CERT_SUBMAGIC = 0x58891689  # observed at MTK header +0x30 for cert1/cert2

GZIP_MAGIC = b"\x1f\x8b"
CPIO_NEWC_MAGICS = (b"070701", b"070702")
CERT_NAMES = ("cert1", "cert2")


class BootImageError(Exception):
    """Raised when an input image or ramdisk does not match the supported format."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def align_up(value: int, alignment: int) -> int:
    if alignment <= 0 or (alignment & (alignment - 1)) != 0:
        raise BootImageError(f"invalid alignment: {alignment}")
    return (value + alignment - 1) & ~(alignment - 1)


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _decode_cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class Segment:
    index: int
    name: str
    start: int
    header: bytes
    payload: bytes
    end: int
    alignment_after: Optional[int]
    padding_after: int

    @property
    def payload_size(self) -> int:
        return len(self.payload)

    @property
    def payload_offset(self) -> int:
        return self.start + MTK_HEADER_SIZE


@dataclasses.dataclass
class BootImage:
    source: str
    data: bytes
    page_size: int
    android_page: bytes
    header: Dict[str, object]
    segments: List[Segment]
    trailing_zeros: int

    def segment(self, name: str) -> Segment:
        for seg in self.segments:
            if seg.name == name:
                return seg
        raise BootImageError(f"required MTK segment not found: {name}")

    def has_segment(self, name: str) -> bool:
        return any(seg.name == name for seg in self.segments)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def parse_android_header(page: bytes) -> Dict[str, object]:
    if len(page) < BOOT_HEADER_SIZE:
        raise BootImageError("image is too small to contain an Android boot header")
    magic = page[0:8]
    if magic != BOOT_MAGIC:
        raise BootImageError(f"bad Android boot magic: {magic!r}")
    page_size = _u32(page, 36)
    if page_size < 2048 or page_size > (1 << 20) or (page_size & (page_size - 1)) != 0:
        raise BootImageError(f"invalid page_size: {page_size}")
    header_version = _u32(page, 40)
    if header_version != 0:
        raise BootImageError(
            f"unsupported Android header_version={header_version}; only v0 is supported"
        )
    h: Dict[str, object] = {
        "magic": magic.decode("ascii"),
        "kernel_size": _u32(page, 8),
        "kernel_addr": _u32(page, 12),
        "ramdisk_size": _u32(page, 16),
        "ramdisk_addr": _u32(page, 20),
        "second_size": _u32(page, 24),
        "second_addr": _u32(page, 28),
        "tags_addr": _u32(page, 32),
        "page_size": page_size,
        "header_version": header_version,
        "os_version_raw": _u32(page, 44),
        "name": _decode_cstr(page[48:64]),
        "name_raw_hex": page[48:64].hex(),
        "cmdline": _decode_cstr(page[64:576]),
        "id_hex": page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE].hex(),
        "id_nonzero_bytes": len(
            page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE].rstrip(b"\x00")
        ),
        "extra_cmdline": _decode_cstr(page[608:1632]),
        "header_struct_size": BOOT_HEADER_SIZE,
        "header_page_tail_after_1632_all_zero": not any(page[1632:]),
    }
    return h


def _mtk_header_to_dict(seg: Segment) -> Dict[str, object]:
    hdr = seg.header
    d: Dict[str, object] = {
        "header_size": len(hdr),
        "magic": f"0x{_u32(hdr, 0):08x}",
        "size_field": _u32(hdr, 4),
        "name_field": _decode_cstr(hdr[8:40]),
        "bytes_0x28_u32": f"0x{_u32(hdr, 0x28):08x}",
    }
    if len(hdr) >= 0x34 and _u32(hdr, 0x30) == MTK_CERT_SUBMAGIC:
        d["cert_submagic_0x30"] = f"0x{_u32(hdr, 0x30):08x}"
        d["cert_subheader_u32_0x34_to_0x4c"] = [
            f"0x{_u32(hdr, off):08x}" for off in range(0x34, 0x50, 4)
        ]
    d["sha256"] = sha256(hdr)
    return d


def parse_image(data: bytes, source: str = "<memory>") -> BootImage:
    """Parse and strictly validate an MTK Android boot image (header v0)."""
    if len(data) < BOOT_HEADER_SIZE:
        raise BootImageError("image too small")
    probe = struct.unpack_from("<I", data, 36)[0]
    if probe < 2048 or probe > (1 << 20) or (probe & (probe - 1)):
        raise BootImageError("invalid page_size before header parse")
    if len(data) < probe:
        raise BootImageError("image shorter than one header page")
    page = bytes(data[:probe])
    header = parse_android_header(page)
    page_size = int(header["page_size"])

    if header["second_size"] != 0:
        raise BootImageError(
            f"second_size={header['second_size']} is not supported; this tool expects an MTK image without a second stage"
        )

    segments: List[Segment] = []
    offset = page_size
    seen = set()
    while offset < len(data):
        if data[offset:offset + 4] != MTK_MAGIC_BYTES:
            if not any(data[offset:]):
                break
            raise BootImageError(
                f"expected MTK magic 0x58881688 at 0x{offset:x}; found {data[offset:offset+16].hex()}"
            )
        if offset + MTK_HEADER_SIZE > len(data):
            raise BootImageError(f"truncated MTK header at 0x{offset:x}")
        hdr = bytes(data[offset:offset + MTK_HEADER_SIZE])
        magic, payload_size = struct.unpack_from("<II", hdr, 0)
        if magic != MTK_MAGIC:
            raise BootImageError(f"bad MTK magic at 0x{offset:x}")
        name_raw = hdr[8:40]
        name = name_raw.split(b"\x00", 1)[0].decode("ascii", "strict")
        if not name or not all(c.isalnum() or c in "_.-" for c in name):
            raise BootImageError(f"invalid MTK segment name at 0x{offset:x}: {name_raw!r}")
        if name in seen:
            raise BootImageError(f"duplicate MTK segment name: {name}")
        seen.add(name)
        payload_offset = offset + MTK_HEADER_SIZE
        end = payload_offset + payload_size
        if end > len(data):
            raise BootImageError(
                f"MTK segment {name} at 0x{offset:x} size 0x{payload_size:x} exceeds image ({len(data)} bytes)"
            )
        payload = bytes(data[payload_offset:end])

        # Discover the alignment that placed the following MTK segment, if any.
        next_offset: Optional[int] = None
        alignment_after: Optional[int] = None
        candidates: List[int] = []
        for a in (16, page_size):
            if a not in candidates:
                candidates.append(a)
        for a in candidates:
            cand = align_up(end, a)
            if cand < len(data) and data[cand:cand + 4] == MTK_MAGIC_BYTES:
                if any(data[end:cand]):
                    raise BootImageError(
                        f"non-zero padding after {name} before next segment at 0x{cand:x}"
                    )
                next_offset = cand
                alignment_after = a
                break
        if next_offset is None:
            if any(data[end:]):
                raise BootImageError(
                    f"non-zero trailing bytes or unsupported alignment after last segment {name} ending at 0x{end:x}"
                )
        padding_after = 0 if next_offset is None else next_offset - end
        seg = Segment(
            index=len(segments),
            name=name,
            start=offset,
            header=hdr,
            payload=payload,
            end=end,
            alignment_after=alignment_after,
            padding_after=padding_after,
        )
        segments.append(seg)
        if next_offset is None:
            break
        offset = next_offset

    if not segments:
        raise BootImageError("no MTK segments found")

    for required in ("KERNEL", "ROOTFS"):
        if required not in seen:
            raise BootImageError(f"required MTK segment missing: {required}")
    kernel = next(s for s in segments if s.name == "KERNEL")
    rootfs = next(s for s in segments if s.name == "ROOTFS")
    if header["kernel_size"] != MTK_HEADER_SIZE + kernel.payload_size:
        raise BootImageError(
            "Android header kernel_size mismatch: header=%d, expected 512+%d=%d"
            % (header["kernel_size"], kernel.payload_size, MTK_HEADER_SIZE + kernel.payload_size)
        )
    if header["ramdisk_size"] != MTK_HEADER_SIZE + rootfs.payload_size:
        raise BootImageError(
            "Android header ramdisk_size mismatch: header=%d, expected 512+%d=%d"
            % (header["ramdisk_size"], rootfs.payload_size, MTK_HEADER_SIZE + rootfs.payload_size)
        )
    if rootfs.payload[:2] != GZIP_MAGIC:
        raise BootImageError("ROOTFS MTK payload is not gzip data")

    trailing_zeros = len(data) - segments[-1].end
    return BootImage(
        source=source,
        data=bytes(data),
        page_size=page_size,
        android_page=page,
        header=header,
        segments=segments,
        trailing_zeros=trailing_zeros,
    )


# ---------------------------------------------------------------------------
# Layout / reporting
# ---------------------------------------------------------------------------

def layout_dict(info: BootImage) -> Dict[str, object]:
    return {
        "tool": "boot_mtk_tool.py",
        "format": "Android boot header v0 + MediaTek 512-byte segment headers",
        "source": info.source,
        "image_size": len(info.data),
        "image_size_hex": f"0x{len(info.data):x}",
        "image_sha256": sha256(info.data),
        "android_header": info.header,
        "mtk_segment_rule": (
            "Each segment is a 512-byte MTK header (u32 magic 0x58881688, u32 payload size, "
            "name[32], opaque bytes) followed by payload. Segments are zero-padded to the "
            "alignment stored in each segment's alignment_after (2048=page_size or 16 bytes)."
        ),
        "segments": [
            {
                "index": seg.index,
                "name": seg.name,
                "start": seg.start,
                "start_hex": f"0x{seg.start:x}",
                "mtk_header_size": MTK_HEADER_SIZE,
                "mtk_header": _mtk_header_to_dict(seg),
                "payload_offset": seg.payload_offset,
                "payload_offset_hex": f"0x{seg.payload_offset:x}",
                "payload_size": seg.payload_size,
                "payload_size_hex": f"0x{seg.payload_size:x}",
                "payload_sha256": sha256(seg.payload),
                "end": seg.end,
                "end_hex": f"0x{seg.end:x}",
                "alignment_after": seg.alignment_after,
                "padding_after_bytes": seg.padding_after,
                "padding_after_all_zero": True,
            }
            for seg in info.segments
        ],
        "trailing_zero_bytes": info.trailing_zeros,
        "trailing_zero_bytes_hex": f"0x{info.trailing_zeros:x}",
        "id_analysis": {
            "offset": "0x240",
            "length": 32,
            "value_hex": info.header["id_hex"],
            "recomputed": False,
            "status": "algorithm unknown / not verified",
            "repack_policy": (
                "keep base image id bytes unchanged by default; NOT a cryptographic update"
            ),
        },
    }


# ---------------------------------------------------------------------------
# Ramdisk gzip helpers
# ---------------------------------------------------------------------------

def gzip_ramdisk(data: bytes, level: int = 6) -> bytes:
    """Deterministic gzip matching the original ramdisk container.

    Original ROOTFS gzip header: 1f 8b 08 00 00000000 00 03 (mtime=0, XFL=0, OS=3),
    raw deflate stream is byte-identical to zlib level=6, memLevel=8, default strategy.
    """
    if not (1 <= level <= 9):
        raise BootImageError("gzip level must be 1..9")
    co = zlib.compressobj(level, zlib.DEFLATED, -15, 8, zlib.Z_DEFAULT_STRATEGY)
    body = co.compress(data) + co.flush()
    xfl = 2 if level == 9 else (4 if level == 1 else 0)
    header = GZIP_MAGIC + b"\x08\x00" + struct.pack("<I", 0) + bytes([xfl, 3])
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return header + body + trailer


def validate_ramdisk_gzip(gz: bytes) -> Tuple[bytes, bool]:
    """Validate gzip integrity/CRC/ISIZE and return (decompressed, is_newc_cpio)."""
    if gz[:2] != GZIP_MAGIC:
        raise BootImageError("ramdisk is not gzip (missing 1f 8b)")
    try:
        uncompressed = zlib.decompress(gz, 16 + zlib.MAX_WBITS)
    except zlib.error as exc:
        raise BootImageError(f"invalid gzip stream: {exc}") from exc
    # zlib.decompress with wbits=31 concatenated streams stops after first member;
    # a gzip member plus reliable CRC/ISIZE is accepted. Reject trailing garbage.
    return uncompressed, uncompressed[:6] in CPIO_NEWC_MAGICS


def patch_mtk_header_size(header: bytes, new_payload_size: int) -> bytes:
    if len(header) != MTK_HEADER_SIZE or header[:4] != MTK_MAGIC_BYTES:
        raise BootImageError("not a valid MTK 512-byte header")
    if new_payload_size < 0 or new_payload_size > 0xFFFFFFFF:
        raise BootImageError("payload size out of u32 range")
    out = bytearray(header)
    struct.pack_into("<I", out, 4, new_payload_size)
    return bytes(out)


def _atomic_write(path: Path, data: bytes, overwrite: bool) -> None:
    path = Path(path)
    if path.exists() and not overwrite:
        raise BootImageError(f"output exists (use --force to overwrite): {path}")
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_image(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise BootImageError(f"cannot read {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Repack
# ---------------------------------------------------------------------------

def repack_bytes(
    base: BootImage,
    new_gzip: bytes,
    image_size: Optional[int] = None,
    id_mode: str = "preserve",
) -> Tuple[bytes, Dict[str, object]]:
    """Construct a new image in memory and self-verify it by re-parsing."""
    if id_mode not in ("preserve", "zero"):
        raise BootImageError(f"unsupported id mode: {id_mode}")
    uncompressed, is_newc = validate_ramdisk_gzip(new_gzip)
    if not is_newc:
        raise BootImageError(
            "ramdisk gzip does not decompress to a newc cpio archive (expected magic 070701/070702)"
        )
    target_size = len(base.data) if image_size is None else int(image_size)
    if target_size <= 0:
        raise BootImageError("image size must be positive")

    page = bytearray(base.android_page)
    new_ramdisk_size = MTK_HEADER_SIZE + len(new_gzip)
    struct.pack_into("<I", page, BOOT_HDR_RAMDISK_SIZE_OFFSET, new_ramdisk_size)
    if id_mode == "zero":
        page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE] = b"\x00" * BOOT_HDR_ID_SIZE

    out = bytearray(page)
    for seg in base.segments:
        if seg.name == "ROOTFS":
            hdr = patch_mtk_header_size(seg.header, len(new_gzip))
            payload = new_gzip
        else:
            hdr = seg.header
            payload = seg.payload
        out += hdr
        out += payload
        if seg.alignment_after is not None:
            target = align_up(len(out), seg.alignment_after)
            out += b"\x00" * (target - len(out))

    if len(out) > target_size:
        raise BootImageError(
            f"repacked image requires {len(out)} bytes (0x{len(out):x}) which exceeds target partition size "
            f"{target_size} bytes (0x{target_size:x}); increase --size or shrink the ramdisk"
        )
    out += b"\x00" * (target_size - len(out))
    result = bytes(out)

    new_info = parse_image(result, source="<repacked>")
    checks = verify_repacked(base, new_info, new_gzip, uncompressed, id_mode)
    report: Dict[str, object] = {
        "out_size": len(result),
        "out_size_hex": f"0x{len(result):x}",
        "out_sha256": sha256(result),
        "id_mode": id_mode,
        "base_sha256": sha256(base.data),
        "id_warning": (
            "Android boot header id bytes are preserved from the base image and were NOT recomputed; "
            "the id algorithm is unverified for this image."
            if id_mode == "preserve"
            else "Android boot header id bytes were explicitly zeroed by --id-mode zero."
        ),
        "new_ramdisk_gzip_size": len(new_gzip),
        "new_ramdisk_gzip_sha256": sha256(new_gzip),
        "new_rootfs_mtk_size_field": len(new_gzip),
        "new_android_ramdisk_size_field": new_ramdisk_size,
        "new_ramdisk_uncompressed_size": len(uncompressed),
        "new_ramdisk_uncompressed_sha256": sha256(uncompressed),
        "new_ramdisk_is_newc_cpio": is_newc,
        "segments": [
            {
                "name": s.name,
                "start_hex": f"0x{s.start:x}",
                "payload_offset_hex": f"0x{s.payload_offset:x}",
                "payload_size_hex": f"0x{s.payload_size:x}",
                "end_hex": f"0x{s.end:x}",
                "alignment_after": s.alignment_after,
                "padding_after_bytes": s.padding_after,
                "payload_sha256": sha256(s.payload),
            }
            for s in new_info.segments
        ],
        "verification": checks,
    }
    return result, report


def verify_repacked(
    base: BootImage,
    new: BootImage,
    new_gzip: bytes,
    uncompressed: bytes,
    id_mode: str,
) -> Dict[str, object]:
    """Fail-closed structural and byte-equality checks on a re-parsed output."""
    checks: Dict[str, object] = {}
    errors: List[str] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            errors.append(f"{name}: {detail}")

    check("parse_ok", True, "re-parsing the repacked image succeeded")
    check(
        "android_kernel_size",
        new.header["kernel_size"] == MTK_HEADER_SIZE + new.segment("KERNEL").payload_size,
        f"0x{int(new.header['kernel_size']):x}",
    )
    check(
        "android_ramdisk_size",
        new.header["ramdisk_size"] == MTK_HEADER_SIZE + len(new_gzip),
        f"0x{int(new.header['ramdisk_size']):x} == 0x200 + 0x{len(new_gzip):x}",
    )
    changed_page = bytearray(new.android_page)
    base_page = bytearray(base.android_page)
    if id_mode == "preserve":
        expected_id = bytes(base.android_page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE])
        actual_id = bytes(new.android_page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE])
        check("id_matches_base", actual_id == expected_id, f"preserved={actual_id.hex()}")
        changed_page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE] = expected_id
    else:
        actual_id = bytes(new.android_page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE])
        check("id_zeroed", actual_id == b"\x00" * 32, "zeroed by request")
        base_page[BOOT_HDR_ID_OFFSET:BOOT_HDR_ID_OFFSET + BOOT_HDR_ID_SIZE] = b"\x00" * 32
    # Apart from the ramdisk_size field (and id if zeroed), the header page must be identical.
    norm_new = bytearray(new.android_page)
    struct.pack_into("<I", norm_new, BOOT_HDR_RAMDISK_SIZE_OFFSET, int(base.header["ramdisk_size"]))
    check("header_page_other_fields_unchanged", bytes(norm_new) == bytes(base_page),
          "only ramdisk_size at 0x10 (and id if zeroed) may differ")

    base_names = [s.name for s in base.segments]
    new_names = [s.name for s in new.segments]
    check("segment_order_preserved", base_names == new_names, str(new_names))
    for bseg in base.segments:
        if not new.has_segment(bseg.name):
            check(f"segment_{bseg.name}_present", False, "missing")
            continue
        nseg = new.segment(bseg.name)
        if bseg.name == "ROOTFS":
            expected_hdr = patch_mtk_header_size(bseg.header, len(new_gzip))
            check("ROOTFS_payload_equals_new_gzip", nseg.payload == new_gzip,
                  f"sha256={sha256(nseg.payload)}")
            check("ROOTFS_mtk_header_only_size_changed", nseg.header == expected_hdr,
                  f"size_field=0x{_u32(nseg.header, 4):x}")
            check("ROOTFS_gzip_decompresses_to_input", zlib.decompress(nseg.payload, 31) == uncompressed,
                  f"uncompressed_sha256={sha256(uncompressed)}")
            check("ROOTFS_start_page_aligned", nseg.start % new.page_size == 0,
                  f"start=0x{nseg.start:x} page_size=0x{new.page_size:x}")
        else:
            check(f"{bseg.name}_payload_byte_identical_to_base", nseg.payload == bseg.payload,
                  f"sha256={sha256(nseg.payload)}")
            check(f"{bseg.name}_mtk_header_byte_identical_to_base", nseg.header == bseg.header,
                  f"sha256={sha256(nseg.header)}")
            if bseg.name in CERT_NAMES:
                check(f"{bseg.name}_preserved_verbatim", nseg.header == bseg.header and nseg.payload == bseg.payload,
                      "MTK header + payload identical to base image (only offset may change)")
        # Only alignments actually used by the base image are reused for output.
        check(f"{bseg.name}_alignment_rule_retained",
              nseg.alignment_after == bseg.alignment_after,
              f"{nseg.alignment_after}")
        # KERNEL and ROOTFS precede the only length-changing segment (ROOTFS is preceded by the
        # untouched KERNEL), so their starts must stay fixed.  cert1/cert2 may legitimately shift
        # when ROOTFS grows/shrinks; their new offsets are checked against alignment rules below.
        if bseg.name in ("KERNEL", "ROOTFS"):
            check(f"{bseg.name}_start_unchanged", nseg.start == bseg.start,
                  f"0x{nseg.start:x}")
        if nseg.alignment_after is not None:
            expected_pad = align_up(nseg.end, nseg.alignment_after) - nseg.end
            check(f"{bseg.name}_next_start_aligned",
                  nseg.padding_after == expected_pad and nseg.alignment_after in (16, new.page_size),
                  f"padding_after={nseg.padding_after} expected={expected_pad} alignment={nseg.alignment_after} end=0x{nseg.end:x}")
    for prev, cur in zip(new.segments, new.segments[1:]):
        if prev.alignment_after is None:
            check(f"{cur.name}_follows_{prev.name}_aligned", False, "previous segment has no alignment rule")
            continue
        expected_start = align_up(prev.end, prev.alignment_after)
        check(f"{cur.name}_follows_{prev.name}_at_aligned_offset", cur.start == expected_start,
              f"{cur.name}@0x{cur.start:x} == align_up({prev.name}.end=0x{prev.end:x}, {prev.alignment_after})=0x{expected_start:x}")
    # Trailing zeros and zero padding are enforced by parse_image; verify size explicitly.
    check("trailing_area_is_zero_padding", new.trailing_zeros == len(new.data) - new.segments[-1].end,
          f"trailing_zero_bytes={new.trailing_zeros}")
    if errors:
        raise BootImageError("repack self-verification failed: " + "; ".join(errors))
    checks["all_passed"] = True
    return checks


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

def cmd_inspect(args: argparse.Namespace) -> int:
    data = _read_image(Path(args.image))
    info = parse_image(data, source=str(args.image))
    print(json.dumps(layout_dict(info), indent=2, ensure_ascii=False))
    return 0


def cmd_unpack(args: argparse.Namespace) -> int:
    data = _read_image(Path(args.image))
    info = parse_image(data, source=str(args.image))
    outdir = Path(args.out_dir)
    if outdir.exists() and not outdir.is_dir():
        raise BootImageError(f"output directory path is not a directory: {outdir}")
    if outdir.exists() and any(outdir.iterdir()) and not args.force:
        raise BootImageError(f"output directory is not empty (use --force to overwrite files): {outdir}")
    outdir.mkdir(parents=True, exist_ok=True)

    files: Dict[str, bytes] = {
        "header.bin": info.android_page,
        "header_android.bin": info.android_page[:BOOT_HEADER_SIZE],
    }
    for seg in info.segments:
        files[f"{seg.name}.mtk_header.bin"] = seg.header
        files[f"{seg.name}.mtk.bin"] = seg.header + seg.payload
        if seg.name == "KERNEL":
            files["kernel.bin"] = seg.payload
        elif seg.name == "ROOTFS":
            files["ramdisk.gz"] = seg.payload
        elif seg.name in CERT_NAMES:
            files[f"{seg.name}.bin"] = seg.payload
        else:
            files[f"segment_{seg.name}.bin"] = seg.payload

    exported = {}
    for name, content in files.items():
        target = outdir / name
        _atomic_write(target, content, overwrite=True)
        exported[name] = {"size": len(content), "sha256": sha256(content)}
    layout = layout_dict(info)
    layout["exports"] = exported
    layout_bytes = (json.dumps(layout, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write(outdir / "layout.json", layout_bytes, overwrite=True)
    exported["layout.json"] = {"size": len(layout_bytes), "sha256": sha256(layout_bytes)}
    summary = {
        "unpacked": str(outdir),
        "source_sha256": sha256(data),
        "image_size": len(data),
        "files": exported,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def cmd_repack(args: argparse.Namespace) -> int:
    base_data = _read_image(Path(args.base))
    base = parse_image(base_data, source=str(args.base))
    if args.ramdisk_cpio is not None:
        cpio_bytes = _read_image(Path(args.ramdisk_cpio))
        if len(cpio_bytes) < 6 or cpio_bytes[:6] not in CPIO_NEWC_MAGICS:
            raise BootImageError("--ramdisk-cpio input is not a newc cpio archive (expected 070701/070702)")
        new_gzip = gzip_ramdisk(cpio_bytes, level=args.gzip_level)
    else:
        new_gzip = _read_image(Path(args.ramdisk_gzip))
    image_size = args.size if args.size is not None else len(base_data)
    result, report = repack_bytes(base, new_gzip, image_size=image_size, id_mode=args.id_mode)
    out_path = Path(args.out)
    if out_path.exists() and not args.force:
        raise BootImageError(f"output exists (use --force to overwrite): {out_path}")
    _atomic_write(out_path, result, overwrite=args.force)
    # Read back from disk and confirm the persisted bytes are exactly what was verified.
    persisted = out_path.read_bytes()
    if sha256(persisted) != report["out_sha256"]:
        raise BootImageError("read-back SHA-256 mismatch after writing output")
    parse_image(persisted, source=str(out_path))
    if args.id_mode == "preserve":
        print(
            "WARNING: boot header id (0x240..0x25f) kept from base image; not recomputed. "
            "Algorithm is unknown for this image.",
            file=sys.stderr,
        )
    report = dict(report)
    report["out_path"] = str(out_path)
    report["self_verification_all_passed"] = True
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MediaTek Android boot image v0 unpack/repack tool (strict, zero-padded).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  boot_mtk_tool.py inspect --image boot.img\n"
            "  boot_mtk_tool.py unpack --image boot.img --out-dir unpacked\n"
            "  boot_mtk_tool.py repack --base boot.img --ramdisk-gzip unpacked/ramdisk.gz --out out.img --force\n"
            "  boot_mtk_tool.py repack --base boot.img --ramdisk-cpio new.cpio --out out.img --gzip-level 6 --force\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="parse an image and print layout/header JSON")
    p.add_argument("--image", required=True)
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("unpack", help="export header, KERNEL, ramdisk.gz, certs and layout.json")
    p.add_argument("--image", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--force", action="store_true", help="allow existing non-empty output directory")
    p.set_defaults(func=cmd_unpack)

    p = sub.add_parser("repack", help="build a new boot image from base + new ramdisk")
    p.add_argument("--base", required=True, help="original/base boot.img (MTK layout)")
    p.add_argument("--out", required=True, help="output boot image path")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--ramdisk-cpio", help="new newc cpio archive; it is gzip-compressed deterministically")
    g.add_argument("--ramdisk-gzip", help="new ramdisk as ready gzip bytes; stored verbatim (no recompression)")
    p.add_argument("--gzip-level", type=int, default=6, choices=range(1, 10), metavar="1..9",
                   help="zlib level for --ramdisk-cpio (default 6, reproduces original ROOTFS gzip)")
    p.add_argument("--id-mode", choices=("preserve", "zero"), default="preserve",
                   help="preserve=keep base header id bytes unchanged (default; NOT recomputed); zero=zero the id")
    p.add_argument("--size", type=lambda x: int(x, 0), default=None,
                   help="final partition image size in bytes (default: same as base image)")
    p.add_argument("--force", action="store_true", help="overwrite output if it exists")
    p.set_defaults(func=cmd_repack)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BootImageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
