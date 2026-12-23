"""tools/fix_final.py: EXIF copy, HEIC conversion, misnamed files; dry run changes nothing."""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from tests import synth

try:
    import pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
except ImportError:
    pillow_heif = None

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "fix_final.py"
spec = importlib.util.spec_from_file_location("fix_final", SCRIPT)
fix_final = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fix_final)

D8 = datetime(2022, 10, 26, 19, 59, 50)


def tiff_exif(taken: datetime, orientation: int = 6, gps: bool = True) -> bytes:
    ex = Image.Exif()
    ex[0x010F] = "Apple"
    ex[0x0112] = orientation
    ex[0x0132] = taken.strftime("%Y:%m:%d %H:%M:%S")
    sub = ex.get_ifd(0x8769)
    sub[0x9003] = taken.strftime("%Y:%m:%d %H:%M:%S")
    if gps:
        g = ex.get_ifd(0x8825)
        g[1], g[2], g[3], g[4] = "N", (28.0, 7.0, 0.0), "W", (16.0, 43.0, 0.0)
    return ex.tobytes()[6:]


def write_heic(path: Path, taken: datetime, size=(40, 20), orientation: int = 6, gps=True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.linear_gradient("L").resize(size).convert("RGB")
    img.save(path, format="HEIF", exif=b"Exif\x00\x00" + tiff_exif(taken, orientation, gps), quality=80)


def displayed(path: Path) -> tuple:
    return tuple(pillow_heif.open_heif(str(path)).size)


def write_old_jpg(path: Path, size, exif_bytes=None, like: Path | None = None) -> None:
    """Like the old tool: Pillow q95, upright pixels, EXIF dropped."""
    path.parent.mkdir(parents=True, exist_ok=True)
    kw = {"quality": 95, "subsampling": 2}
    if exif_bytes:
        kw["exif"] = exif_bytes
    if like is not None:
        with Image.open(like) as src:
            img = src.convert("RGB")
        assert img.size == size
    else:
        img = Image.new("RGB", size, (10, 200, 10))
    img.save(path, "JPEG", **kw)


def jpeg_exif(path: Path):
    info = fix_final.jpeg_segments(path.read_bytes())
    if info["exif"] is None:
        return None
    return fix_final.exif.parse_tiff(info["exif"])


def snapshot(*roots: Path) -> dict:
    snap = {}
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                p = Path(dirpath) / name
                snap[str(p)] = (p.stat().st_mtime_ns, p.read_bytes())
    return snap


class PatchOrientationTests(unittest.TestCase):
    @unittest.skipIf(pillow_heif is None, "pillow-heif not installed")
    def test_sets_orientation_to_one_and_nothing_else(self):
        tiff = tiff_exif(D8, orientation=6)
        patched = fix_final.patch_orientation(tiff)
        self.assertEqual(len(patched), len(tiff))
        self.assertEqual(fix_final.exif.parse_tiff(patched)["ifd0"][0x0112], 1)
        diff = [i for i in range(len(tiff)) if tiff[i] != patched[i]]
        self.assertLessEqual(len(diff), 2)

    def test_block_without_orientation_is_unchanged(self):
        block = synth.build_exif(D8)
        self.assertEqual(fix_final.patch_orientation(block), block)

    def test_garbage_is_refused(self):
        with self.assertRaises(fix_final.Refused):
            fix_final.patch_orientation(b"nonsense")


@unittest.skipIf(pillow_heif is None, "pillow-heif not installed")
class FixFinalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        base = Path(self.tmp.name)
        self.backup = base / "backup_final"
        self.heic = base / "salvare-backup"
        self.aside_heic = base / "heic-scoase-din-backup"
        self.aside_jpg = base / "jpg-inainte-de-exif"
        self.out = base / "out"
        b, h = self.backup, self.heic
        (b / ".ibackup").mkdir(parents=True)
        (b / ".ibackup" / "index.db").write_bytes(b"not touched")

        write_heic(h / "IMG_0008.HEIC", D8)
        size = displayed(h / "IMG_0008.HEIC")
        self.size = size
        self.adeje = b / "2022" / "10_October" / "Adeje"
        write_old_jpg(self.adeje / "IMG_0008.jpg", size, like=h / "IMG_0008.HEIC")  # A: gets EXIF
        write_heic(h / "IMG_0009.HEIC", D8)
        write_old_jpg(self.adeje / "IMG_0009.jpg", size, b"Exif\x00\x00" + synth.build_exif(D8))  # has EXIF
        write_heic(h / "IMG_0010.HEIC", D8)
        write_old_jpg(b / "2022" / "10_October" / "X" / "IMG_0010.jpg", (64, 48))  # other size
        write_heic(h / "IMG_E0011.HEIC", D8)                                     # no JPG

        self.apr = b / "2021" / "04_April" / "202104__"
        write_heic(self.apr / "IMG_0025.HEIC", datetime(2021, 4, 3, 10, 0, 0))   # B: convert
        write_heic(self.apr / "IMG_0026.HEIC", datetime(2021, 4, 3, 10, 1, 0))   # B: duplicate
        write_old_jpg(self.apr / "IMG_0026.jpg", size, like=self.apr / "IMG_0026.HEIC")
        (self.apr / "IMG_0026.MOV").write_bytes(synth.build_mov())

        self.june = b / "2021" / "06_June"
        write_heic(self.june / "IDDH0362.JPG", datetime(2021, 6, 1, 12, 0, 0))   # C: HEIC named .JPG
        self.june.joinpath("TKGOE6213.JPG").write_bytes(synth.build_mov())       # C: video named .JPG
        self.june.joinpath("IMG_6114.JPG").write_bytes(synth.build_png())        # C: left alone

        self.before = snapshot(b, h)
        self.original_0008 = (self.adeje / "IMG_0008.jpg").read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *extra) -> tuple[int, str]:
        argv = [str(self.backup), "--heic", str(self.heic), "--aside-heic", str(self.aside_heic),
                "--aside-jpg", str(self.aside_jpg), *extra]
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = fix_final.main(argv, out_dir=self.out)
        return code, buf.getvalue()

    def last_log(self) -> str:
        logs = sorted(self.out.glob("fix-backup_final-*.log"), key=os.path.getmtime)
        return logs[-1].read_text(encoding="utf-8")

    def test_dry_run_changes_nothing_and_plans_everything(self):
        code, printed = self.run_tool()
        self.assertEqual(code, 0, printed)
        self.assertIn("2 exif, 1 convert, 1 move, 1 fix-heic, 1 rename", printed)
        self.assertIn("(dry run)", printed)
        self.assertEqual(snapshot(self.backup, self.heic), self.before)
        self.assertFalse(self.aside_heic.exists())
        self.assertFalse(self.aside_jpg.exists())
        log = self.last_log()
        self.assertIn("already has EXIF", log)
        self.assertIn("pixel size differs", log)
        self.assertIn("0 JPGs named <name> in its month folder", log)
        self.assertIn("not a JPEG and not HEIC/video", log)

    def test_apply(self):
        code, printed = self.run_tool("--apply")
        self.assertEqual(code, 0, printed + self.last_log())

        # A: EXIF added, image bytes untouched, original kept aside.
        jpg = self.adeje / "IMG_0008.jpg"
        new = jpg.read_bytes()
        tags = jpeg_exif(jpg)
        self.assertEqual(fix_final.exif.exif_datetime(tags)[0], D8)
        self.assertEqual(tags["ifd0"][0x0112], 1)
        self.assertIsNotNone(fix_final.exif.exif_gps(tags))
        pos, _ = fix_final.insert_point(self.original_0008)
        self.assertEqual(new[:pos], self.original_0008[:pos])
        self.assertTrue(new.endswith(self.original_0008[pos:]))
        aside = self.aside_jpg / "2022" / "10_October" / "Adeje" / "IMG_0008.jpg"
        self.assertEqual(aside.read_bytes(), self.original_0008)
        self.assertEqual(jpg.stat().st_mtime_ns // 10**7, aside.stat().st_mtime_ns // 10**7)
        Image.open(jpg).load()

        # B: converted, duplicate kept as JPG only, Live Photo video stays.
        conv = self.apr / "IMG_0025.jpg"
        img = Image.open(conv)
        img.load()
        self.assertEqual(img.size, self.size)
        self.assertEqual(fix_final.exif.exif_datetime(jpeg_exif(conv))[0], datetime(2021, 4, 3, 10, 0, 0))
        self.assertEqual(jpeg_exif(conv)["ifd0"][0x0112], 1)
        luma = fix_final.jpeg_segments(conv.read_bytes())["luma"]
        self.assertEqual(sys.modules["measure_final"].quality_label(luma), "q95 (IJG table, exact)")
        self.assertTrue((self.aside_heic / "2021" / "04_April" / "202104__" / "IMG_0025.HEIC").exists())
        self.assertTrue((self.aside_heic / "2021" / "04_April" / "202104__" / "IMG_0026.HEIC").exists())
        self.assertEqual(fix_final.exif.exif_datetime(jpeg_exif(self.apr / "IMG_0026.jpg"))[0],
                         datetime(2021, 4, 3, 10, 1, 0))
        self.assertTrue((self.apr / "IMG_0026.MOV").exists())

        # C: HEIC content became a real JPG, video renamed, PNG left alone.
        fixed = self.june / "IDDH0362.JPG"
        self.assertEqual(fixed.read_bytes()[:2], b"\xff\xd8")
        self.assertTrue((self.aside_heic / "2021" / "06_June" / "IDDH0362.JPG").exists())
        self.assertTrue((self.june / "TKGOE6213.mov").exists())
        self.assertFalse((self.june / "TKGOE6213.JPG").exists())
        self.assertTrue((self.june / "IMG_6114.JPG").exists())

        # Nothing HEIC or half-written left; salvare-backup and the index untouched.
        left = [p for p in self.backup.rglob("*") if p.suffix.lower() in (".heic", ".heif")
                or p.name.endswith(fix_final.TMP_SUFFIX)]
        self.assertEqual(left, [])
        self.assertEqual((self.backup / ".ibackup" / "index.db").read_bytes(), b"not touched")
        self.assertEqual(snapshot(self.heic), {k: v for k, v in self.before.items()
                                               if k.startswith(str(self.heic))})

        # A second run finds nothing left to do.
        code, printed = self.run_tool("--apply")
        self.assertEqual(code, 0)
        self.assertIn("0 exif, 0 convert, 0 move, 0 fix-heic, 0 rename", printed)

    def test_sibling_jpg_with_another_date_keeps_the_heic(self):
        other = datetime(2020, 1, 1, 8, 0, 0)
        write_old_jpg(self.apr / "IMG_0027.jpg", self.size, b"Exif\x00\x00" + tiff_exif(other, 1))
        write_heic(self.apr / "IMG_0027.HEIC", datetime(2021, 4, 3, 10, 2, 0))
        write_heic(self.apr / "IMG_0028.HEIC", datetime(2021, 4, 3, 10, 3, 0))
        write_old_jpg(self.apr / "IMG_0028.jpg", self.size,
                      b"Exif\x00\x00" + tiff_exif(datetime(2021, 4, 3, 10, 3, 0), 1),
                      like=self.apr / "IMG_0028.HEIC")
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 0, self.last_log())
        self.assertTrue((self.apr / "IMG_0027.HEIC").exists())
        self.assertIn("kept: ", self.last_log())
        self.assertFalse((self.apr / "IMG_0028.HEIC").exists())
        self.assertTrue((self.aside_heic / "2021" / "04_April" / "202104__" / "IMG_0028.HEIC").exists())

    def camera_jpg(self, name: str, taken: datetime, orientation: int = 6, gps: bool = True,
                   edit=None) -> Path:
        """HEIC plus a JPG as a phone writes it: stored turned, Orientation says how to show it."""
        heic = self.apr / (name + ".HEIC")
        write_heic(heic, taken)
        with Image.open(heic) as src:
            stored = src.convert("RGB").transpose(Image.Transpose.ROTATE_90)
        if edit:
            stored = edit(stored)
        self.assertEqual(stored.size, self.size[::-1])
        jpg = self.apr / (name + ".JPG")
        stored.save(jpg, "JPEG", quality=95, exif=b"Exif\x00\x00" + tiff_exif(taken, orientation, gps))
        return jpg

    def test_camera_jpg_with_orientation_replaces_the_heic(self):
        taken = datetime(2021, 4, 26, 12, 24, 28)
        jpg = self.camera_jpg("IMG_0531", taken)
        before = jpg.read_bytes()
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 0, self.last_log())
        self.assertEqual(jpg.read_bytes(), before)
        self.assertFalse((self.apr / "IMG_0531.HEIC").exists())
        self.assertTrue((self.aside_heic / "2021" / "04_April" / "202104__" / "IMG_0531.HEIC").exists())

    def test_camera_jpg_that_would_lose_something_keeps_the_heic(self):
        taken = datetime(2021, 4, 26, 12, 24, 28)
        self.camera_jpg("IMG_0532", taken, orientation=1)   # really sideways
        self.camera_jpg("IMG_0533", taken, orientation=8)   # upside down
        self.camera_jpg("IMG_0534", taken, gps=False)
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 0, self.last_log())
        for name in ("IMG_0532", "IMG_0533", "IMG_0534"):
            self.assertTrue((self.apr / (name + ".HEIC")).exists(), name)
        log = self.last_log()
        self.assertIn("not a JPEG of the same displayed size", log)
        self.assertIn("not the same picture as", log)
        self.assertIn("the HEIC has GPS", log)

    def test_edited_camera_jpg_keeps_the_heic(self):
        def patch(img):
            img.paste((255, 0, 0), (0, 0, img.width // 4, img.height // 4))
            return img

        self.camera_jpg("IMG_0535", datetime(2021, 4, 26, 12, 24, 28), edit=patch)
        self.run_tool("--apply")
        self.assertTrue((self.apr / "IMG_0535.HEIC").exists())
        self.assertIn("not the same picture as", self.last_log())

    def test_picture_check_sees_colour_local_edits_and_upside_down(self):
        base = Image.new("RGB", (64, 64), (120, 100, 90))
        base.paste((123, 103, 93), (0, 0, 64, 32))           # low contrast, brighter top
        grey = base.convert("L").convert("RGB")
        local = base.copy()
        local.paste((200, 100, 90), (0, 0, 8, 8))
        plan = fix_final.Plan()
        plan.Image = Image
        self.out.mkdir(parents=True, exist_ok=True)
        names = {"base": base, "grey": grey, "local": local, "turned": base.transpose(Image.Transpose.ROTATE_180)}
        for name, img in names.items():
            img.save(self.out / f"{name}.png")
        path = {name: str(self.out / f"{name}.png") for name in names}
        self.assertTrue(fix_final.same_picture(plan, "B", path["base"], path["base"]))
        for name in ("grey", "local", "turned"):
            self.assertFalse(fix_final.same_picture(plan, "B", path["base"], path[name]), name)
        self.assertTrue(fix_final.same_picture(plan, "B", path["base"], path["turned"], orientation=3))
        self.assertIn("upside down", plan.skips[-1][2])

    def test_two_heics_with_different_exif_for_one_jpg_use_neither(self):
        jpg = self.backup / "2022" / "10_October" / "Y" / "IMG_0012.jpg"
        write_heic(self.heic / "a" / "IMG_0012.HEIC", datetime(2022, 10, 1, 9, 0, 0))
        write_old_jpg(jpg, self.size, like=self.heic / "a" / "IMG_0012.HEIC")
        write_heic(self.heic / "b" / "IMG_0012.HEIC", datetime(2022, 10, 5, 9, 0, 0))
        before = jpg.read_bytes()
        self.run_tool("--apply")
        self.assertEqual(jpg.read_bytes(), before)
        self.assertIn("2 HEICs with different EXIF match", self.last_log())

    def test_other_picture_with_the_same_name_gets_nothing(self):
        jpg = self.backup / "2022" / "10_October" / "Z" / "IMG_0013.jpg"
        write_old_jpg(jpg, self.size)                     # plain green, not the HEIC's picture
        write_heic(self.heic / "IMG_0013.HEIC", datetime(2022, 10, 2, 9, 0, 0))
        before = jpg.read_bytes()
        self.run_tool("--apply")
        self.assertEqual(jpg.read_bytes(), before)
        self.assertIn("not the same picture as", self.last_log())

    def test_dateless_heic_next_to_its_jpg_leaves(self):
        heic = self.apr / "IMG_0029.HEIC"
        heic.parent.mkdir(parents=True, exist_ok=True)
        Image.linear_gradient("L").resize((30, 50)).convert("RGB").save(heic, format="HEIF", quality=80)
        write_old_jpg(self.apr / "IMG_0029.jpg", (30, 50), like=heic)
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 0, self.last_log())
        self.assertFalse(heic.exists())

    def test_non_ntfs_drive_needs_the_flag(self):
        with unittest.mock.patch.object(fix_final, "fs_type", return_value="exFAT"):
            code, _ = self.run_tool("--apply")
            self.assertEqual(code, 130)
            self.assertEqual(snapshot(self.backup, self.heic), self.before)
            self.assertIn("not NTFS", self.last_log())
            code, _ = self.run_tool("--apply", "--not-ntfs-ok")
        self.assertEqual(code, 0, self.last_log())

    def test_identical_heic_copies_count_as_one(self):
        (self.heic / "copy").mkdir()
        (self.heic / "copy" / "IMG_0008.HEIC").write_bytes((self.heic / "IMG_0008.HEIC").read_bytes())
        code, printed = self.run_tool("--apply")
        self.assertEqual(code, 0, self.last_log())
        self.assertIn("same EXIF also in 1 other HEIC", self.last_log())
        self.assertEqual(fix_final.exif.exif_datetime(jpeg_exif(self.adeje / "IMG_0008.jpg"))[0], D8)

    def test_leftover_from_an_interrupted_run_blocks_apply(self):
        (self.adeje / ("IMG_0008.jpg" + fix_final.TMP_SUFFIX)).write_bytes(b"half")
        before = snapshot(self.backup, self.heic)
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 130)
        self.assertEqual(snapshot(self.backup, self.heic), before)
        log = self.last_log()
        self.assertIn("not applied", log)
        self.assertIn("IMG_0008.jpg" + fix_final.TMP_SUFFIX, log)

    def test_misnamed_heic_keeps_a_copy_of_the_original(self):
        original = (self.june / "IDDH0362.JPG").read_bytes()
        self.run_tool("--apply")
        self.assertEqual((self.aside_heic / "2021" / "06_June" / "IDDH0362.JPG").read_bytes(), original)
        self.assertNotEqual((self.june / "IDDH0362.JPG").read_bytes(), original)

    def test_progress_journal_is_written(self):
        self.run_tool("--apply")
        journals = list(self.out.glob("fix-backup_final-*.progress.txt"))
        self.assertEqual(len(journals), 1)
        text = journals[0].read_text(encoding="utf-8")
        self.assertEqual(text.count("start\t"), 6)
        self.assertEqual(text.count("\tok\t"), 6)

    def test_failed_exif_keeps_the_heic(self):
        real = fix_final.do_exif

        def flaky(action, root, aside_jpg):
            if action["src"].endswith("IMG_0026.HEIC"):
                raise fix_final.Refused("simulated")
            return real(action, root, aside_jpg)
        with unittest.mock.patch.object(fix_final, "do_exif", flaky):
            code, _ = self.run_tool("--apply")
        self.assertEqual(code, 1)
        self.assertTrue((self.apr / "IMG_0026.HEIC").exists())
        log = self.last_log()
        self.assertIn("FAILED exif", log)
        self.assertIn("SKIPPED move", log)

    def test_not_enough_space_changes_nothing(self):
        fake = unittest.mock.Mock(free=1024)
        with unittest.mock.patch.object(fix_final.shutil, "disk_usage", return_value=fake):
            code, _ = self.run_tool("--apply")
        self.assertEqual(code, 130)
        self.assertEqual(snapshot(self.backup, self.heic), self.before)
        self.assertIn("not applied", self.last_log())

    def test_refuses_aside_inside_backup(self):
        with unittest.mock.patch("sys.stderr", io.StringIO()):
            code, _ = self.run_tool("--aside-heic", str(self.backup / "x"))
        self.assertEqual(code, 2)
        self.assertEqual(snapshot(self.backup, self.heic), self.before)

    def test_existing_aside_copy_with_other_content_is_refused(self):
        aside = self.aside_jpg / "2022" / "10_October" / "Adeje" / "IMG_0008.jpg"
        aside.parent.mkdir(parents=True)
        aside.write_bytes(b"something else")
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, 1)
        self.assertEqual((self.adeje / "IMG_0008.jpg").read_bytes(), self.original_0008)
        self.assertIn("exists with other content", self.last_log())


if __name__ == "__main__":
    unittest.main()
