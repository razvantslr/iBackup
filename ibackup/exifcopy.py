"""Putting an EXIF block into a JPG that lost it, without touching its picture."""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import time

from . import exif
from .heic import Refused, patch_orientation

TMP_SUFFIX = ".fixpart"
MAX_APP1 = 65533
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
    return (insert if insert is not None else pos), has_exif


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
    Returns the date, which must be `taken`."""
    with open(jpg, "rb") as fh:
        data = fh.read()
    pos, has_exif = insert_point(data)
    if has_exif:
        raise Refused("the JPG has EXIF now")
    app1 = app1_for(tiff)
    new = data[:pos] + app1 + data[pos:]
    written, _ = exif.exif_datetime(exif.parse_tiff(exif.exif_from_jpeg(new)))
    if taken is None or written != taken:
        raise Refused(f"EXIF date in the new file would be {written}, expected {taken}")
    mtime = os.stat(jpg).st_mtime
    copy_aside(jpg, aside)
    write_atomic(jpg, new, mtime)
    with open(jpg, "rb") as fh:
        back = fh.read()
    if back != new:
        write_atomic(jpg, data, mtime)
        raise Refused("read-back differed from what was written; the original was put back")
    return written
