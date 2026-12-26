"""Putting an EXIF block into a JPG that lost it, without touching its picture."""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import time
import zlib

from . import exif
from .heic import Refused, patch_orientation

TMP_SUFFIX = ".fixpart"
MAX_APP1 = 65533
CHECK_LEN = len(" [00000000]")
CHUNK = 4 * 1024 * 1024


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def app1_for(tiff: bytes) -> bytes:
    payload = b"Exif\x00\x00" + patch_orientation(tiff)
    if len(payload) + 2 > MAX_APP1 + 2:
        raise Refused(f"EXIF block too large for one JPEG segment ({len(payload)} bytes)")
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def insert_point(data: bytes) -> tuple[int, bool]:
    """Where an APP1 goes (after SOI and any leading APP0), and whether an
    EXIF APP1 already exists before the image data."""
    if data[:2] != b"\xff\xd8":
        raise Refused("not a JPEG")
    pos, n, insert, has_exif = 2, len(data), None, False
    while pos + 4 <= n and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xDA, 0xD9):
            break
        (seg_len,) = struct.unpack_from(">H", data, pos + 2)
        if seg_len < 2:
            raise Refused("damaged JPEG segment")
        if marker != 0xE0 and insert is None:
            insert = pos
        if marker == 0xE1 and data[pos + 4:pos + 10] == b"Exif\x00\x00":
            has_exif = True
        pos += 2 + seg_len
    # The reader also finds EXIF behind fill bytes, where the walk above goes astray.
    has_exif = has_exif or exif.exif_from_jpeg(data) is not None
    return (insert if insert is not None else pos), has_exif


def without_estimate(data: bytes) -> bytes | None:
    """The JPG as it was before `fill-dates`, or None if its EXIF is not exactly
    what that wrote (someone may have corrected the date since)."""
    block = exif.exif_from_jpeg(data)
    tags = exif.parse_tiff(block or b"")
    if not exif.is_estimate(tags):
        return None
    how = tags["exif"][exif.TAG_USER_COMMENT][len(exif.ESTIMATE_MARK) + 2:-CHECK_LEN]
    if block != estimate_tiff(exif.exif_datetime(tags)[0], exif.exif_gps(tags),
                              how.decode("ascii", "replace")):
        return None
    app1 = b"\xff\xe1" + struct.pack(">H", len(block) + 8) + b"Exif\x00\x00" + block
    start = data.index(app1)
    return data[:start] + data[start + len(app1):]


def _ifd(entries: list, offset: int) -> bytes:
    """One little-endian IFD at `offset`; entries are (tag, type, count, raw value)."""
    fields, extra = b"", b""
    extra_at = offset + 2 + 12 * len(entries) + 4
    for tag, typ, count, raw in sorted(entries):
        if len(raw) > 4:
            pointer = struct.pack("<I", extra_at + len(extra))
            extra += raw + b"\x00" * (len(raw) % 2)
            raw = pointer
        fields += struct.pack("<HHI", tag, typ, count) + raw.ljust(4, b"\x00")
    return struct.pack("<H", len(entries)) + fields + b"\x00" * 4 + extra


def _dms(value: float) -> bytes:
    units = round(abs(value) * 3600 * 10000)
    return struct.pack("<6I", units // 36000000, 1, units // 600000 % 60, 1,
                       units % 600000, 10000)


def estimate_tiff(taken, gps, how: str) -> bytes:
    """An EXIF block with an estimated date and/or (lat, lon), marked as such."""
    stamp = b""
    if taken is not None:
        stamp = taken.strftime("%Y:%m:%d %H:%M:%S").encode("ascii") + b"\x00"
    # The checksum tells a date or position corrected in place from ours.
    check = zlib.crc32(stamp + (_dms(gps[0]) + _dms(gps[1]) if gps else b""))
    comment = exif.ESTIMATE_MARK + f": {how} [{check:08x}]".encode("ascii", "replace")
    details = [(0x9000, 7, 4, b"0232"),
               (exif.TAG_USER_COMMENT, 7, len(comment), comment)]
    if stamp:
        details.append((exif.TAG_DATETIME_ORIGINAL, 2, len(stamp), stamp))
    exif_at = 8 + 2 + 12 * (2 if gps else 1) + 4
    block = _ifd(details, exif_at)
    main, places = [(exif.TAG_EXIF_IFD, 4, 1, struct.pack("<I", exif_at))], b""
    if gps is not None:
        lat, lon = gps
        gps_at = exif_at + len(block)
        main.append((exif.TAG_GPS_IFD, 4, 1, struct.pack("<I", gps_at)))
        places = _ifd([(0, 1, 4, b"\x02\x03\x00\x00"),
                       (exif.GPS_LAT_REF, 2, 2, b"S\x00" if lat < 0 else b"N\x00"),
                       (exif.GPS_LAT, 5, 3, _dms(lat)),
                       (exif.GPS_LON_REF, 2, 2, b"W\x00" if lon < 0 else b"E\x00"),
                       (exif.GPS_LON, 5, 3, _dms(lon))], gps_at)
    return b"II" + struct.pack("<HI", 42, 8) + _ifd(main, 8) + block + places


def write_atomic(target: str, data: bytes, mtime: float) -> None:
    tmp = target + TMP_SUFFIX
    created = False
    try:
        with open(tmp, "xb") as fh:
            created = True
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.utime(tmp, (time.time(), mtime))
        os.replace(tmp, target)
    finally:
        if created and os.path.exists(tmp):
            os.remove(tmp)


def copy_aside(src: str, dst: str) -> None:
    """A verified copy of src at dst; an identical copy already there is fine."""
    if os.path.exists(dst):
        if sha256(dst) != sha256(src):
            raise Refused(f"{dst} exists with other content")
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + TMP_SUFFIX
    try:
        shutil.copyfile(src, tmp)
        st = os.stat(src)
        os.utime(tmp, (st.st_atime, st.st_mtime))
        with open(tmp, "rb+") as fh:
            os.fsync(fh.fileno())
        if sha256(tmp) != sha256(src):
            raise Refused(f"copy to {dst} does not match the original")
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def add_exif(jpg: str, tiff: bytes, taken, aside: str):
    """Put `tiff` (a HEIC's EXIF) into `jpg` with Orientation 1, after a verified
    copy of the JPG at `aside`. The image data stays byte for byte the same.
    An estimate from `fill-dates` is replaced; any other EXIF is refused.
    Returns the date, which must be `taken`."""
    if taken is None:
        raise Refused("no date to write")
    return _put_exif(jpg, tiff, taken, aside)


def add_estimate(jpg: str, taken, gps, how: str, aside: str) -> None:
    """Like add_exif, for an estimated date and/or (lat, lon)."""
    if taken is None and gps is None:
        raise Refused("nothing to write")
    tiff = estimate_tiff(taken, gps, how)
    found = exif.exif_gps(exif.parse_tiff(tiff))
    if (found is None) != (gps is None) or gps is not None and max(
            abs(a - b) for a, b in zip(found, gps)) > 1e-6:
        raise Refused(f"the position would be {found}, expected {gps}")
    _put_exif(jpg, tiff, taken, aside)


def _put_exif(jpg: str, tiff: bytes, taken, aside: str):
    with open(jpg, "rb") as fh:
        current = fh.read()
    data = without_estimate(current) or current
    pos, has_exif = insert_point(data)
    if has_exif:
        raise Refused("the JPG has EXIF now")
    app1 = app1_for(tiff)
    new = data[:pos] + app1 + data[pos:]
    written, _ = exif.exif_datetime(exif.parse_tiff(exif.exif_from_jpeg(new)))
    if written != taken:
        raise Refused(f"EXIF date in the new file would be {written}, expected {taken}")
    mtime = os.stat(jpg).st_mtime
    if data is current:
        copy_aside(jpg, aside)
    elif not os.path.exists(aside):
        os.makedirs(os.path.dirname(aside), exist_ok=True)
        write_atomic(aside, data, mtime)
    elif sha256(aside) != hashlib.sha256(data).hexdigest():
        raise Refused(f"{aside} exists with other content")
    write_atomic(jpg, new, mtime)
    with open(jpg, "rb") as fh:
        back = fh.read()
    if back != new:
        write_atomic(jpg, current, mtime)
        raise Refused("read-back differed from what was written; the original was put back")
    return written
