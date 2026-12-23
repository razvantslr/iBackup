"""Make backup_final JPG-only and give its converted JPGs back their EXIF.

Three kinds of change, planned in a dry run first (the default):

A. EXIF copy. The old tool's HEIC -> JPG conversions lost their EXIF (date,
   GPS). For each HEIC in --heic (the originals), the JPG with the same name in
   the year\\MM_Month folder of the HEIC's date gets the HEIC's EXIF, with
   Orientation set to 1 because its pixels are already upright. Only when there
   is exactly one such JPG, it has no EXIF block and its pixel size equals the
   HEIC's displayed size. The image data is kept byte for byte; the original JPG
   is copied to --aside-jpg first.
B. HEIC files inside the backup. When a JPG with the same name sits in the
   same folder, it is kept (and gets the EXIF as in A if it has none) if it
   shows the same picture at the same size once its Orientation is applied, and
   lacks neither the HEIC's date nor its GPS; otherwise both files stay. With
   no JPG of that name, the HEIC is converted to one next to it (quality 95,
   4:2:0, EXIF with Orientation 1, ICC profile kept). A HEIC whose JPG passed
   or was written is then moved to --aside-heic.
C. Files named .jpg whose content is not a JPEG: HEIC content is converted to a
   real JPG under the same name (the original moves to --aside-heic); video
   content is renamed to .mov / .mp4. Anything else is only reported.

Nothing is deleted: originals are moved or copied aside, on the same drive.

    python tools/fix_final.py D:\\poze\\backup_final --heic D:\\salvare-backup
    python tools/fix_final.py D:\\poze\\backup_final --heic D:\\salvare-backup --apply

Writes fix-<name>-<YYYYMMDD-HHMMSS>.log next to this script and prints its path.
Needs Pillow and pillow-heif.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import io
import os
import platform
import re
import shutil
import struct
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inspect_backup import fs_path, plain                    # noqa: E402
from measure_final import jpeg_segments, say                 # noqa: E402
from verify_backup import inside, safe_name, section, write_text  # noqa: E402
from ibackup import exif, isobmff                            # noqa: E402
from ibackup.util import human_size                          # noqa: E402

META_DIR = ".ibackup"
JPEG_EXT = {".jpg", ".jpeg"}
HEIC_EXT = {".heic", ".heif"}
MONTH_DIR = re.compile(r"^(\d{2})_", re.ASCII)
TMP_SUFFIX = ".fixpart"
QUALITY = 95
SUBSAMPLING_420 = 2
MAX_APP1 = 65533
SPACE_MARGIN = 2 * 1024 ** 3
THUMB = 32
SAME_PICTURE_MAX = 6.0   # mean absolute RGB difference of 32x32 thumbnails
SAME_CELL_MAX = 30       # largest difference of one cell: a local edit
# EXIF Orientation -> the Pillow transpose that shows the picture upright
UPRIGHT = {2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM", 5: "TRANSPOSE",
           6: "ROTATE_270", 7: "TRANSVERSE", 8: "ROTATE_90"}
CHUNK = 4 * 1024 * 1024


class Refused(Exception):
    """A planned change that must not go ahead; the file is left as it is."""


# ------------------------------------------------------------------ helpers

def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def fs_type(path: str) -> str:
    if os.name != "nt":
        return "unknown"
    import ctypes
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    name = ctypes.create_unicode_buffer(64)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(root, None, 0, None, None, None, name, 64)
    return name.value if ok else "unknown"


def load_heif():
    try:
        import pillow_heif
        from PIL import Image
    except ImportError as exc:
        raise SystemExit(f"{exc.name} is missing: pip install pillow pillow-heif") from exc
    pillow_heif.register_heif_opener()
    return pillow_heif, Image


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
            raise Refused(f"{plain(dst)} exists with other content")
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
            raise Refused(f"copy to {plain(dst)} does not match the original")
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def move_aside(src: str, dst: str) -> None:
    """A rename only: never copy-and-delete across drives."""
    if os.path.exists(dst):
        raise Refused(f"{plain(dst)} already exists")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)


# ------------------------------------------------------------------ plan

class Plan:
    def __init__(self):
        self.actions: list[dict] = []
        self.skips: list[tuple[str, str, str]] = []   # (phase, path, reason)
        self.errors: list[tuple[str, str]] = []
        self.walk_errors: list[tuple[str, str]] = []
        self.targets: set = set()
        self.claims: dict = {}          # normcase(jpg) -> {"jpg": path, "claims": [(phase, heic, meta)]}
        self.pending_moves: list = []   # (heic, aside, normcase(jpg) or None, why)
        self.leftovers: list = []
        self.Image = None

    def skip(self, phase: str, path: str, reason: str) -> None:
        self.skips.append((phase, plain(path), reason))

    def add(self, **action) -> None:
        self.actions.append(action)


def walk(root: str, exts: set, plan: Plan, skip_meta: bool):
    def onerror(exc: OSError) -> None:
        plan.walk_errors.append((plain(getattr(exc, "filename", None) or root), f"{type(exc).__name__}: {exc}"))

    root_fs = fs_path(root)
    for dirpath, dirnames, filenames in os.walk(root_fs, onerror=onerror):
        if skip_meta and os.path.normcase(dirpath) == os.path.normcase(root_fs):
            dirnames[:] = [d for d in dirnames if d.lower() != META_DIR]
        dirnames.sort(key=str.lower)
        for name in sorted(filenames, key=str.lower):
            if name.endswith(TMP_SUFFIX):
                plan.leftovers.append(plain(os.path.join(dirpath, name)))
                continue
            if os.path.splitext(name)[1].lower() in exts:
                full = os.path.join(dirpath, name)
                yield full, os.path.relpath(full, root_fs)


def jpeg_head(path: str) -> tuple[bytes, dict]:
    with open(path, "rb") as fh:
        data = fh.read(512 * 1024)
    return data, jpeg_segments(data)


def jpeg_tags(info: dict) -> dict:
    """Parsed EXIF of a JPG; empty when it has none or it is damaged."""
    if info["exif"] is None:
        return {}
    try:
        return exif.parse_tiff(info["exif"])
    except Exception:
        return {}


def displayed_size(info: dict, orientation: int):
    """JPG pixel size after its EXIF Orientation (5-8 are quarter turns)."""
    if info["size"] and orientation in (5, 6, 7, 8):
        return info["size"][::-1]
    return info["size"]


def plan_exif(plan: Plan, phase: str, heic: str, meta: dict, jpg: str) -> bool:
    """Record that heic may give its EXIF to jpg, if every check passes.
    finalize() turns the claims into actions."""
    if meta["tiff"] is None or meta["taken"] is None:
        plan.skip(phase, heic, "HEIC has no EXIF date")
        return False
    key = os.path.normcase(jpg)
    try:
        data, info = jpeg_head(jpg)
    except OSError as exc:
        plan.errors.append((plain(jpg), f"{type(exc).__name__}: {exc}"))
        return False
    if data[:2] != b"\xff\xd8":
        plan.skip(phase, heic, f"{plain(jpg)} is not a JPEG")
        return False
    if info["exif"] is not None:
        plan.skip(phase, heic, f"{plain(jpg)} already has EXIF")
        return False
    if info["size"] != meta["size"]:
        plan.skip(phase, heic, f"pixel size differs: JPG {info['size']}, HEIC {meta['size']}")
        return False
    try:
        app1_for(meta["tiff"])
    except Refused as exc:
        plan.skip(phase, heic, str(exc))
        return False
    if not same_picture(plan, phase, heic, jpg):
        return False
    plan.claims.setdefault(key, {"jpg": jpg, "claims": []})["claims"].append((phase, heic, meta))
    return True


def same_picture(plan: Plan, phase: str, heic: str, jpg: str, orientation: int = 1) -> str:
    """The measured difference as text if both files show the same picture, else ''."""
    try:
        mean, cell, turned = picture_difference(plan.Image, heic, jpg, orientation)
    except Exception as exc:
        plan.errors.append((plain(heic), f"cannot compare with {plain(jpg)}: {type(exc).__name__}: {exc}"))
        return ""
    text = f"difference {mean:.1f}, largest cell {cell}"
    if mean > SAME_PICTURE_MAX or cell > SAME_CELL_MAX:
        plan.skip(phase, heic, f"not the same picture as {plain(jpg)} ({text})")
        return ""
    if turned < mean:
        plan.skip(phase, heic, f"{plain(jpg)} fits better upside down ({text}, turned {turned:.1f})")
        return ""
    return text


def finalize(plan: Plan) -> None:
    """One EXIF action per JPG; several HEICs with different EXIF for one JPG
    are ambiguous, so none of them is used. A HEIC leaves the backup only when
    its JPG gets its EXIF or already has the same date."""
    resolved = set()
    for key, entry in plan.claims.items():
        claims = entry["claims"]
        blocks = {patch_orientation(meta["tiff"]) for _p, _h, meta in claims}
        if len(blocks) > 1:
            for phase, heic, _meta in claims:
                plan.skip(phase, heic, f"{len(claims)} HEICs with different EXIF match {plain(entry['jpg'])}")
            continue
        phase, heic, meta = claims[0]
        resolved.add(key)
        plan.add(kind="exif", src=heic, jpg=entry["jpg"], tiff=meta["tiff"], taken=meta["taken"],
                 also=[h for _p, h, _m in claims[1:]])
    for heic, aside, key, why in plan.pending_moves:
        if key is None or key in resolved:
            plan.add(kind="move", src=heic, dst=aside, why=why, needs=key)
        else:
            plan.skip("B", heic, "kept: its JPG does not get its EXIF")


def index_month_jpgs(root: str, plan: Plan) -> dict:
    """(year, month) -> lower stem -> [paths] for JPGs under year\\MM_Month."""
    index: dict = {}
    for full, rel in walk(root, JPEG_EXT, plan, skip_meta=True):
        parts = rel.split(os.sep)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        m = MONTH_DIR.match(parts[1])
        if not m:
            continue
        stem = os.path.splitext(parts[-1])[0].lower()
        index.setdefault((int(parts[0]), int(m.group(1))), {}).setdefault(stem, []).append(full)
    return index


def plan_phase_a(plan: Plan, pillow_heif, root: str, heic_dir: str) -> None:
    say(f"A: indexing JPGs in {root} ...")
    index = index_month_jpgs(root, plan)
    say(f"A: reading HEIC files in {heic_dir} ...")
    for full, _rel in walk(heic_dir, HEIC_EXT, plan, skip_meta=False):
        try:
            meta = heic_meta(pillow_heif, full)
        except Exception as exc:
            plan.errors.append((plain(full), f"HEIC unreadable: {type(exc).__name__}: {exc}"))
            continue
        if meta["taken"] is None:
            plan.skip("A", full, "HEIC has no EXIF date")
            continue
        stem = os.path.splitext(os.path.basename(full))[0].lower()
        found = index.get((meta["taken"].year, meta["taken"].month), {}).get(stem, [])
        if len(found) != 1:
            plan.skip("A", full, f"{len(found)} JPGs named {stem} in its month folder")
            continue
        plan_exif(plan, "A", full, meta, found[0])


def sibling_jpgs(path: str) -> list:
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0].lower()
    return [os.path.join(folder, n) for n in sorted(os.listdir(folder))
            if os.path.splitext(n)[0].lower() == stem and os.path.splitext(n)[1].lower() in JPEG_EXT]


def plan_phase_b(plan: Plan, pillow_heif, root: str, aside_heic: str) -> None:
    say(f"B: reading HEIC files in {root} ...")
    for full, rel in walk(root, HEIC_EXT, plan, skip_meta=True):
        try:
            meta = heic_meta(pillow_heif, full)
        except Exception as exc:
            plan.errors.append((plain(full), f"HEIC unreadable: {type(exc).__name__}: {exc}"))
            continue
        aside = os.path.join(fs_path(aside_heic), rel)
        try:
            jpgs = sibling_jpgs(full)
        except OSError as exc:
            plan.errors.append((plain(full), f"{type(exc).__name__}: {exc}"))
            continue
        if len(jpgs) > 1:
            plan.skip("B", full, f"{len(jpgs)} JPGs with its name in the folder")
            continue
        if jpgs:
            try:
                data, info = jpeg_head(jpgs[0])
            except OSError as exc:
                plan.errors.append((plain(jpgs[0]), f"{type(exc).__name__}: {exc}"))
                continue
            tags = jpeg_tags(info)
            orientation = tags.get("ifd0", {}).get(0x0112, 1)
            size = displayed_size(info, orientation)
            if data[:2] != b"\xff\xd8" or size != meta["size"]:
                plan.skip("B", full, f"kept: {plain(jpgs[0])} is not a JPEG of the same displayed size "
                                     f"(JPG {size}, HEIC {meta['size']})")
                continue
            if info["exif"] is None and meta["taken"] is not None:
                if plan_exif(plan, "B", full, meta, jpgs[0]):
                    plan.pending_moves.append((full, aside, os.path.normcase(jpgs[0]),
                                               "the same picture is next to it as JPG and gets its EXIF"))
                continue
            jpg_taken = exif.exif_datetime(tags)[0] if tags else None
            if meta["taken"] is not None and jpg_taken != meta["taken"]:
                plan.skip("B", full, f"kept: {plain(jpgs[0])} has EXIF date {jpg_taken}, "
                                     f"the HEIC {meta['taken']}")
                continue
            if meta["tiff"] and exif.exif_gps(exif.parse_tiff(meta["tiff"])) and not (
                    tags and exif.exif_gps(tags)):
                plan.skip("B", full, f"kept: the HEIC has GPS, {plain(jpgs[0])} has none")
                continue
            same = same_picture(plan, "B", full, jpgs[0], orientation)
            if not same:
                continue
            plan.pending_moves.append((full, aside, None, f"the same picture is next to it as JPG: {same}"))
            continue
        target = os.path.splitext(full)[0] + ".jpg"
        if os.path.normcase(target) in plan.targets or os.path.exists(target):
            plan.skip("B", full, f"{plain(target)} is taken")
            continue
        plan.targets.add(os.path.normcase(target))
        plan.add(kind="convert", src=full, dst=target, meta=meta, aside=aside)


def plan_phase_c(plan: Plan, root: str, aside_heic: str) -> None:
    say(f"C: checking that .jpg files in {root} are JPEGs ...")
    for full, rel in walk(root, JPEG_EXT, plan, skip_meta=True):
        try:
            with open(full, "rb") as fh:
                head = fh.read(4)
                size = os.fstat(fh.fileno()).st_size
                kind = isobmff.container_kind(fh, size) if head[:2] != b"\xff\xd8" else "jpeg"
                fh.seek(0)
                brand = isobmff.read_ftyp(fh, size) if kind == "quicktime" else None
        except OSError as exc:
            plan.errors.append((plain(full), f"{type(exc).__name__}: {exc}"))
            continue
        if kind == "jpeg":
            continue
        if kind == "heif":
            plan.add(kind="fix-heic", src=full, aside=os.path.join(fs_path(aside_heic), rel))
        elif kind == "quicktime":
            ext = ".mov" if brand == b"qt  " else ".mp4"
            target = os.path.splitext(full)[0] + ext
            if os.path.exists(target) or os.path.normcase(target) in plan.targets:
                plan.skip("C", full, f"video content, but {plain(target)} is taken")
                continue
            plan.targets.add(os.path.normcase(target))
            plan.add(kind="rename", src=full, dst=target)
        else:
            plan.skip("C", full, f"not a JPEG and not HEIC/video (first bytes {head!r}, {size} bytes); left as it is")


# ------------------------------------------------------------------ apply

def do_exif(action: dict, root: str, aside_jpg: str) -> str:
    jpg = action["jpg"]
    with open(jpg, "rb") as fh:
        data = fh.read()
    pos, has_exif = insert_point(data)
    if has_exif:
        raise Refused("the JPG has EXIF now")
    app1 = app1_for(action["tiff"])
    new = data[:pos] + app1 + data[pos:]
    info = jpeg_segments(new[:pos + len(app1) + 1024])
    taken, _ = exif.exif_datetime(exif.parse_tiff(info["exif"]))
    if taken != action["taken"]:
        raise Refused(f"EXIF date in the new file would be {taken}, expected {action['taken']}")
    mtime = os.stat(jpg).st_mtime
    rel = os.path.relpath(jpg, fs_path(root))
    copy_aside(jpg, os.path.join(fs_path(aside_jpg), rel))
    write_atomic(jpg, new, mtime)
    with open(jpg, "rb") as fh:
        back = fh.read()
    if back != new:
        write_atomic(jpg, data, mtime)
        raise Refused("read-back differed from what was written; the original was put back")
    return f"EXIF date {taken}" + (f" (same EXIF also in {len(action['also'])} other HEIC)" if action["also"] else "")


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
    block = jpeg_segments(data)["exif"]
    if block is not None and exif.parse_tiff(block).get("ifd0", {}).get(0x0112, 1) != 1:
        raise Refused("written JPG has an Orientation other than 1")
    if meta["taken"] is not None:
        taken, _ = exif.exif_datetime(exif.parse_tiff(block))
        if taken != meta["taken"]:
            raise Refused(f"EXIF date in the JPG is {taken}, expected {meta['taken']}")
    return data


def do_convert(action: dict, Image) -> str:
    src, dst = action["src"], action["dst"]
    if os.path.exists(dst):
        raise Refused(f"{plain(dst)} exists now")
    data = convert_bytes(Image, src, action["meta"])
    write_atomic(dst, data, os.stat(src).st_mtime)
    move_aside(src, action["aside"])
    icc = "" if b"ICC_PROFILE\x00" in data[:200000] else ", no ICC profile in the HEIC"
    return f"{human_size(len(data))}{icc}, HEIC moved to {plain(action['aside'])}"


def do_fix_heic(action: dict, pillow_heif, Image) -> str:
    src = action["src"]
    meta = heic_meta(pillow_heif, src)
    data = convert_bytes(Image, src, meta)
    copy_aside(src, action["aside"])
    write_atomic(src, data, os.stat(src).st_mtime)
    return f"HEIC content copied to {plain(action['aside'])}, real JPG written in its place"


def do_move(action: dict) -> str:
    move_aside(action["src"], action["dst"])
    return f"moved to {plain(action['dst'])} ({action['why']})"


def do_rename(action: dict) -> str:
    if os.path.exists(action["dst"]):
        raise Refused(f"{plain(action['dst'])} exists now")
    os.rename(action["src"], action["dst"])
    return f"renamed to {os.path.basename(action['dst'])}"


ORDER = {"exif": 0, "convert": 1, "move": 2, "fix-heic": 3, "rename": 4}


def apply(plan: Plan, root: str, aside_jpg: str, pillow_heif, Image, results: list, journal) -> None:
    failed_jpgs = set()

    def record(row) -> None:
        results.append(row)
        journal.write("\t".join(row) + "\n")
        journal.flush()

    for action in sorted(plan.actions, key=lambda a: ORDER[a["kind"]]):
        target = action.get("jpg") or action["src"]
        if action["kind"] == "move" and action["needs"] in failed_jpgs:
            record(("move", plain(target), "SKIPPED", "its JPG's EXIF copy failed; HEIC kept in place"))
            continue
        journal.write(f"start\t{action['kind']}\t{plain(target)}\n")
        journal.flush()
        try:
            if action["kind"] == "exif":
                note = do_exif(action, root, aside_jpg)
            elif action["kind"] == "convert":
                note = do_convert(action, Image)
            elif action["kind"] == "move":
                note = do_move(action)
            elif action["kind"] == "fix-heic":
                note = do_fix_heic(action, pillow_heif, Image)
            else:
                note = do_rename(action)
            record((action["kind"], plain(target), "ok", note))
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            record((action["kind"], plain(target), "FAILED", f"{type(exc).__name__}: {exc}"))
            if action["kind"] == "exif":
                failed_jpgs.add(os.path.normcase(action["jpg"]))
        if len(results) % 200 == 0:
            say(f"  applied {len(results)} of {len(plan.actions)}")


# ------------------------------------------------------------------ report

def needed_bytes(plan: Plan) -> int:
    total = 0
    for a in plan.actions:
        if a["kind"] == "exif":
            total += os.path.getsize(a["jpg"]) + MAX_APP1
        elif a["kind"] in ("convert", "fix-heic"):
            total += 3 * os.path.getsize(a["src"])
    return total


def describe(action: dict) -> str:
    kind = action["kind"]
    if kind == "exif":
        return f"exif     {plain(action['jpg'])}  <- {plain(action['src'])}  (date {action['taken']})"
    if kind == "convert":
        return f"convert  {plain(action['src'])}  -> {os.path.basename(action['dst'])}, HEIC aside"
    if kind == "move":
        return f"move     {plain(action['src'])}  -> {plain(action['dst'])}  ({action['why']})"
    if kind == "fix-heic":
        return f"fix-heic {plain(action['src'])}  (HEIC content: real JPG under the same name)"
    return f"rename   {plain(action['src'])}  -> {os.path.basename(action['dst'])}  (video content)"


def reason_kind(reason: str) -> str:
    text = re.sub(r"\S*[\\/]\S*", "<file>", reason)
    text = re.sub(r"named \S+", "named <name>", text)
    return text.split(":")[0]


def report(out: list, plan: Plan, results, applied: bool) -> None:
    section(out, 2, "PLAN")
    counts = Counter(a["kind"] for a in plan.actions)
    for kind in ORDER:
        out.append(f"  {counts.get(kind, 0):>6}  {kind}")
    out.append(f"  {len(plan.skips):>6}  skipped (left as they are)")
    reasons = Counter((p, reason_kind(r)) for p, _f, r in plan.skips)
    for (phase, reason), n in sorted(reasons.items(), key=lambda kv: (kv[0][0], -kv[1])):
        out.append(f"          {phase} {n:>6}  {reason}")
    section(out, 3, "RESULTS" if applied else "PLANNED CHANGES (dry run: nothing was changed)")
    if applied:
        status = Counter((k, s) for k, _t, s, _n in results)
        for (kind, state), n in sorted(status.items()):
            out.append(f"  {n:>6}  {kind} {state}")
        out.append("")
        for kind, target, state, note in results:
            out.append(f"  {state:<6} {kind:<8} {target}  {note}")
    else:
        for action in sorted(plan.actions, key=lambda a: ORDER[a["kind"]]):
            out.append("  " + describe(action))
    section(out, 4, "SKIPPED")
    for phase, path, reason in plan.skips:
        out.append(f"  {phase} {path}: {reason}")
    section(out, 5, "ERRORS")
    out.append(f"folders that could not be listed: {len(plan.walk_errors)}")
    for path, message in plan.walk_errors:
        out.append(f"  {path}: {message}")
    out.append(f"unreadable files: {len(plan.errors)}")
    for path, message in plan.errors:
        out.append(f"  {path}: {message}")
    out.append(f"left-over {TMP_SUFFIX} files from an interrupted run: {len(plan.leftovers)}")
    for path in plan.leftovers:
        out.append(f"  {path}")


def main(argv=None, out_dir=None) -> int:
    parser = argparse.ArgumentParser(description="Make backup_final JPG-only and restore EXIF of converted JPGs.")
    parser.add_argument("backup")
    parser.add_argument("--heic", help="folder with the HEIC originals of the backup's converted JPGs (step A)")
    parser.add_argument("--aside-heic", help="where HEIC files leave the backup (default: next to it, heic-scoase-din-backup)")
    parser.add_argument("--aside-jpg", help="where JPGs are copied before their EXIF changes (default: next to it, jpg-inainte-de-exif)")
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    parser.add_argument("--not-ntfs-ok", action="store_true",
                        help="allow --apply on a drive that is not NTFS (replacing a file is not crash-safe there)")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.backup)
    parent = os.path.dirname(root.rstrip("\\/"))
    heic_dir = os.path.abspath(args.heic) if args.heic else None
    aside_heic = os.path.abspath(args.aside_heic or os.path.join(parent, "heic-scoase-din-backup"))
    aside_jpg = os.path.abspath(args.aside_jpg or os.path.join(parent, "jpg-inainte-de-exif"))
    for folder in [root] + ([heic_dir] if heic_dir else []):
        if not os.path.isdir(fs_path(folder)):
            print(f"not a folder: {folder}", file=sys.stderr)
            return 2
    out_path = (Path(out_dir) if out_dir else Path(__file__).resolve().parent).resolve()
    root_p = Path(root).resolve()
    checks = [(out_path, "the report folder"), (Path(aside_heic).resolve(), "--aside-heic"),
              (Path(aside_jpg).resolve(), "--aside-jpg")]
    if heic_dir:
        checks.append((Path(heic_dir).resolve(), "--heic"))
    for path, label in checks:
        if inside(path, root_p) or inside(root_p, path):
            print(f"refusing: {label} {path} overlaps the backup {root}", file=sys.stderr)
            return 2
    if heic_dir:
        heic_p = Path(heic_dir).resolve()
        for path, label in ((Path(aside_heic).resolve(), "--aside-heic"), (Path(aside_jpg).resolve(), "--aside-jpg")):
            if inside(path, heic_p) or inside(heic_p, path):
                print(f"refusing: {label} {path} overlaps --heic {heic_dir}", file=sys.stderr)
                return 2
    for path in (aside_heic, aside_jpg):
        if os.path.splitdrive(path)[0].lower() != os.path.splitdrive(root)[0].lower():
            print(f"refusing: {path} is on another drive than the backup; moves must be renames", file=sys.stderr)
            return 2

    pillow_heif, Image = load_heif()
    started = datetime.now()
    t0 = time.monotonic()
    plan = Plan()
    plan.Image = Image
    results = []
    partial = None
    try:
        if heic_dir:
            plan_phase_a(plan, pillow_heif, root, heic_dir)
        plan_phase_b(plan, pillow_heif, root, aside_heic)
        plan_phase_c(plan, root, aside_heic)
        for folder in (aside_heic, aside_jpg):
            if os.path.isdir(fs_path(folder)):
                for _ in walk(folder, set(), plan, skip_meta=False):
                    pass
        finalize(plan)
        if args.apply:
            need = needed_bytes(plan)
            free = shutil.disk_usage(root).free
            fs = fs_type(root)
            if fs.upper() != "NTFS" and not args.not_ntfs_ok:
                partial = (f"not applied: the drive is {fs}, not NTFS; a power cut or unplug while a file "
                           f"is replaced can leave it only as {TMP_SUFFIX} (its aside copy stays). "
                           f"Run again with --not-ntfs-ok to accept that")
            elif plan.walk_errors or plan.leftovers:
                partial = ("not applied: some folders could not be listed, or files from an interrupted "
                           "run are left (see ERRORS)")
            elif free < need + SPACE_MARGIN:
                partial = (f"not applied: {human_size(free)} free, about {human_size(need + SPACE_MARGIN)} "
                           f"needed")
            else:
                say(f"applying {len(plan.actions)} changes ...")
                out_path.mkdir(parents=True, exist_ok=True)
                journal_path = out_path / f"fix-{safe_name(root)}-{started.strftime('%Y%m%d-%H%M%S')}.progress.txt"
                with open(journal_path, "w", encoding="utf-8", errors="backslashreplace") as journal:
                    apply(plan, root, aside_jpg, pillow_heif, Image, results, journal)
    except KeyboardInterrupt:
        partial = ("interrupted by Ctrl+C; the changes under RESULTS are done, the one in progress "
                   "(last 'start' line in the .progress.txt) may be half-way; a re-run plans it again")
    except Exception as exc:
        partial = f"stopped by an error ({type(exc).__name__}: {exc}); nothing after it was done"

    out: list[str] = []
    if partial:
        out += [f"*** PARTIAL REPORT: {partial} ***", ""]
    out.append("1. HEADER")
    out.append(f"script:  {Path(__file__).name}  ({'APPLY' if args.apply else 'dry run'})")
    out.append(f"time:    {started.strftime('%Y-%m-%d %H:%M:%S')}")
    out.append(f"python:  {sys.version.split()[0]} ({platform.python_implementation()}), "
               f"pillow-heif {pillow_heif.__version__}")
    out.append(f"backup:  {root}")
    out.append(f"heic:    {heic_dir or '(not given: step A skipped)'}")
    out.append(f"aside:   HEIC -> {aside_heic}; JPG copies -> {aside_jpg}")
    out.append(f"drive:   {fs_type(root)} file system")
    report(out, plan, results, applied=args.apply and bool(results or not plan.actions))
    out.append("")
    out.append(f"finished in {time.monotonic() - t0:.1f}s")

    log = out_path / f"fix-{safe_name(root)}-{started.strftime('%Y%m%d-%H%M%S')}.log"
    out_path.mkdir(parents=True, exist_ok=True)
    write_text(log, out)
    failed = sum(1 for r in results if r[2] == "FAILED")
    counts = Counter(a["kind"] for a in plan.actions)
    say(str(log))
    errors = len(plan.errors) + len(plan.walk_errors) + len(plan.leftovers)
    say(", ".join(f"{counts.get(k, 0)} {k}" for k in ORDER) + f", {len(plan.skips)} skipped, "
        f"{errors} errors" + (f", {failed} FAILED" if results else "")
        + (" - PARTIAL" if partial else "") + ("" if args.apply else " (dry run)"))
    if partial:
        return 130
    return 1 if failed or errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
