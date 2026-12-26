"""HEIC to JPG, and telling whether a HEIC and a JPG show the same picture.

Needs Pillow and pillow-heif, imported only when used: the rest of iBackup runs
without them.
"""
from __future__ import annotations

import io
import struct
from functools import lru_cache
from pathlib import Path

from . import exif, isobmff

HEIC_EXT = {".heic", ".heif"}
QUALITY = 95
SUBSAMPLING_420 = 2
THUMB = 32
SAME_PICTURE_MAX = 6.0   # mean absolute RGB difference of 32x32 thumbnails
SAME_CELL_MAX = 30       # largest difference of one cell: a local edit
# Two edits of one photo can differ by a small spot or a slight tint. Measured on the
# same edit converted twice: mean 0.2, largest 4, in blocks of 8 x 8 pixels.
SAME_EDIT_MEAN = 0.6
SAME_EDIT_MAX = 8
# EXIF Orientation -> the Pillow transpose that shows the picture upright
UPRIGHT = {2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM", 5: "TRANSPOSE",
           6: "ROTATE_270", 7: "TRANSVERSE", 8: "ROTATE_90"}


class HeicUnavailable(RuntimeError):
    """Pillow or pillow-heif is not installed."""


class Refused(Exception):
    """A check failed; the file is left as it is."""


@lru_cache(maxsize=1)
def load_heif():
    try:
        import pillow_heif
        from PIL import Image
    except ImportError as exc:
        raise HeicUnavailable(
            f"{exc.name} is missing. Run: pip install pillow pillow-heif") from exc
    pillow_heif.register_heif_opener()
    return pillow_heif, Image


def content_kind(path) -> str | None:
    """'heif', 'jpeg', 'png' or None, from the content and not the name."""
    path = Path(path)
    with path.open("rb") as fh:
        head = fh.read(8)
        if head[:2] == b"\xff\xd8":
            return "jpeg"
        if head == b"\x89PNG\r\n\x1a\n":
            return "png"
        kind = isobmff.container_kind(fh, path.stat().st_size)
    return "heif" if kind == "heif" else None


def patch_orientation(tiff: bytes) -> bytes:
    """The TIFF block with IFD0's Orientation (0x0112) set to 1, if present."""
    if len(tiff) < 8 or tiff[:2] not in (b"II", b"MM"):
        raise Refused("EXIF block has no TIFF header")
    end = "<" if tiff[:2] == b"II" else ">"
    (ifd,) = struct.unpack_from(end + "I", tiff, 4)
    if ifd + 2 > len(tiff):
        raise Refused("EXIF IFD0 offset outside the block")
    (count,) = struct.unpack_from(end + "H", tiff, ifd)
    out = bytearray(tiff)
    for i in range(count):
        entry = ifd + 2 + 12 * i
        if entry + 12 > len(tiff):
            raise Refused("EXIF IFD0 runs past the block")
        tag, typ, n = struct.unpack_from(end + "HHI", tiff, entry)
        if tag == 0x0112 and n == 1 and typ in (3, 4):
            struct.pack_into(end + ("H" if typ == 3 else "I"), out, entry + 8, 1)
    out = bytes(out)
    if exif.parse_tiff(out).get("ifd0", {}).get(0x0112, 1) != 1:
        raise Refused("EXIF Orientation could not be set to 1")
    return out


def heic_meta(pillow_heif, path: str) -> dict:
    """Displayed size, EXIF TIFF block and date of a HEIC, without decoding pixels."""
    heif = pillow_heif.open_heif(path)
    raw = heif.info.get("exif") or b""
    tiff = raw[6:] if raw.startswith(b"Exif\x00\x00") else raw
    taken = None
    if tiff:
        taken, _source = exif.exif_datetime(exif.parse_tiff(tiff))
    return {"size": tuple(heif.size), "tiff": tiff or None, "taken": taken}


def thumbnail(Image, path: str, orientation: int = 1):
    with Image.open(path) as img:
        img.draft("RGB", (THUMB * 8, THUMB * 8))
        small = img.convert("RGB").resize((THUMB, THUMB), Image.Resampling.BOX)
    if orientation in UPRIGHT:
        small = small.transpose(Image.Transpose[UPRIGHT[orientation]])
    return small


def picture_difference(Image, heic: str, jpg: str, orientation: int = 1) -> tuple:
    """(mean, largest cell, mean with the JPG upside down) for the pictures as
    displayed: pillow-heif gives upright pixels, orientation is the JPG's."""
    a, b = thumbnail(Image, heic), thumbnail(Image, jpg, orientation)
    pixels = a.tobytes()
    diffs = [abs(x - y) for x, y in zip(pixels, b.tobytes())]
    turned = [abs(x - y) for x, y in zip(pixels, b.transpose(Image.Transpose.ROTATE_180).tobytes())]
    return sum(diffs) / len(diffs), max(diffs), sum(turned) / len(turned)


def convert_bytes(Image, src: str, meta: dict) -> bytes:
    with Image.open(src) as img:
        img.load()
        if img.size != meta["size"]:
            raise Refused(f"decoded size {img.size} differs from {meta['size']}")
        icc = img.info.get("icc_profile")
        rgb = img.convert("RGB") if img.mode != "RGB" else img
        out = io.BytesIO()
        kwargs = {"quality": QUALITY, "subsampling": SUBSAMPLING_420}
        if meta["tiff"]:
            kwargs["exif"] = b"Exif\x00\x00" + patch_orientation(meta["tiff"])
        if icc:
            kwargs["icc_profile"] = icc
        rgb.save(out, "JPEG", **kwargs)
    data = out.getvalue()
    check = Image.open(io.BytesIO(data))
    check.load()
    if check.size != meta["size"]:
        raise Refused(f"written JPG is {check.size}, expected {meta['size']}")
    block = exif.exif_from_jpeg(data)
    if block is not None and exif.parse_tiff(block).get("ifd0", {}).get(0x0112, 1) != 1:
        raise Refused("written JPG has an Orientation other than 1")
    if meta["taken"] is not None:
        taken, _ = exif.exif_datetime(exif.parse_tiff(block))
        if taken != meta["taken"]:
            raise Refused(f"EXIF date in the JPG is {taken}, expected {meta['taken']}")
    return data


def to_jpg(path) -> bytes:
    """The HEIC at `path` as a JPG with the same date, GPS and upright pixels."""
    pillow_heif, Image = load_heif()
    return convert_bytes(Image, str(path), heic_meta(pillow_heif, str(path)))


def same_edit(heic_path, jpg_path) -> bool:
    """`same_picture`, but strict enough to tell two edits of one photo apart."""
    if not same_picture(heic_path, jpg_path):
        return False
    from PIL import ImageChops, ImageOps, ImageStat
    _, Image = load_heif()
    small = []
    for path in (heic_path, jpg_path):
        with Image.open(path) as img:
            small.append(ImageOps.exif_transpose(img).convert("RGB").reduce(8))
    if small[0].size != small[1].size:
        return False
    diff = ImageChops.difference(*small)
    return (sum(ImageStat.Stat(diff).mean) / 3 <= SAME_EDIT_MEAN
            and max(high for _, high in diff.getextrema()) <= SAME_EDIT_MAX)


def same_picture(heic_path, jpg_path) -> bool:
    """Whether the JPG is this HEIC at full size, as displayed. An unreadable
    or edited JPG is not the same picture."""
    pillow_heif, Image = load_heif()
    size = heic_meta(pillow_heif, str(heic_path))["size"]
    try:
        with Image.open(jpg_path) as img:
            if img.format != "JPEG":
                return False
            jpg_size = img.size
        with open(jpg_path, "rb") as fh:
            block = exif.exif_from_jpeg(fh.read(512 * 1024))
        orientation = exif.parse_tiff(block)["ifd0"].get(0x0112, 1) if block else 1
        if orientation in (5, 6, 7, 8):
            jpg_size = jpg_size[::-1]
        if jpg_size != size:
            return False
        mean, cell, turned = picture_difference(
            Image, str(heic_path), str(jpg_path), orientation)
    except Exception:
        return False
    return mean <= SAME_PICTURE_MAX and cell <= SAME_CELL_MAX and turned >= mean
