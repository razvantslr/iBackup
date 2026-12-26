"""Adopting another tool's backup, and storing HEIC as JPG at import."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import sqlite3
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ibackup import cli, exif, heic, pipeline
from ibackup.config import load_config
from ibackup.db import Database
from ibackup.organize import dest_dir
from ibackup.sources import afc
from ibackup.util import sanitize_component
from tests import fakes, synth

try:
    import pillow_heif
    from PIL import Image, ImageDraw
    pillow_heif.register_heif_opener()
except ImportError:
    pillow_heif = None

VILA_NOVA = (38.55, -28.70)
DAY = datetime(2022, 10, 29, 11, 22, 32)
MAY = datetime(2021, 5, 7, 9, 30, 0)
RUN_DAY = datetime(2026, 4, 6, 17, 7, 0).timestamp()   # when the old tool ran


def picture(seed: int, size=(600, 400)):
    img = Image.linear_gradient("L").resize(size).convert("RGB")
    draw = ImageDraw.Draw(img)
    x = seed * 70 % 400
    draw.rectangle((x, 50, x + 150, 250),
                   fill=(seed * 53 % 256, seed * 101 % 256, 40))
    return img


def write_heic(path: Path, seed: int, taken=None, gps=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    kw = {"exif": b"Exif\x00\x00" + synth.build_exif(taken, gps)} if taken else {}
    picture(seed).save(path, format="HEIF", quality=85, **kw)
    return path


def write_jpg(path: Path, seed: int, taken=None, gps=None, size=(600, 400)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    kw = {"exif": b"Exif\x00\x00" + synth.build_exif(taken, gps)} if taken else {}
    picture(seed, size).save(path, "JPEG", quality=95, subsampling=2, **kw)
    os.utime(path, (RUN_DAY, RUN_DAY))
    return path


@unittest.skipIf(pillow_heif is None, "pillow-heif not installed")
class AdoptTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dest = self.root / "backup_final"
        self.src = self.root / "phone"
        self.src.mkdir()
        self.october = self.dest / "2022" / "10_October"
        write_jpg(self.october / "Vila Nova" / "IMG_0089.jpg", 1, DAY, VILA_NOVA)
        write_jpg(self.dest / "2021" / "05_May" / "IMG_0500.jpg", 2)      # lost its date
        write_jpg(self.dest / "2011" / "05_May" / "party" / "a.jpg", 3,
                  datetime(2015, 1, 1, 10, 0))                             # event folder
        synth_mov = self.dest / "2021" / "05_May" / "IMG_0500.MOV"
        synth_mov.write_bytes(synth.build_mov())
        (self.dest / ".ibackup").mkdir()
        conn = sqlite3.connect(self.dest / ".ibackup" / "index.db")
        conn.execute("CREATE TABLE media_index (path TEXT PRIMARY KEY, hash TEXT)")
        conn.execute("CREATE TABLE location_cache (lat_r REAL, lon_r REAL, city TEXT)")
        conn.executemany("INSERT INTO location_cache VALUES (?, ?, ?)",
                         [(*VILA_NOVA, "Vila Nova"), (1.0, 1.0, None)])
        conn.commit()
        conn.close()
        self.old_index = (self.dest / ".ibackup" / "index.db").read_bytes()
        self.before = self.files()

    def tearDown(self):
        self._tmp.cleanup()

    def files(self) -> dict:
        return {p.relative_to(self.dest).as_posix():
                (hashlib.md5(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                for p in self.dest.rglob("*")
                if p.is_file() and not p.relative_to(self.dest).parts[0].startswith(".ibackup")}

    def run_cli(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = cli.main(["--dest", str(self.dest), *argv])
        return code, out.getvalue()

    def adopt(self):
        code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 0, out)

    def import_new(self) -> list[str]:
        """Import self.src; the old files must be exactly as they were."""
        code, out = self.run_cli("import", "--source", str(self.src))
        self.assertEqual(code, 0, out)
        now = self.files()
        for rel, content in self.before.items():
            self.assertEqual(now.get(rel), content, rel)
        return sorted(now.keys() - self.before.keys())

    def tags(self, data: bytes) -> dict:
        return exif.parse_tiff(exif.exif_from_jpeg(data))


class AdoptTests(AdoptTestCase):
    def test_without_apply_nothing_changes(self):
        code, out = self.run_cli("adopt")
        self.assertEqual(code, 0, out)
        self.assertIn("4 files", out)
        self.assertIn("Nothing was changed", out)
        self.assertEqual([p.name for p in (self.dest / ".ibackup").iterdir()], ["index.db"])
        self.assertFalse((self.dest / ".ibackup-v0").exists())

    def test_adopt_keeps_the_old_index_and_locks_every_file(self):
        self.adopt()
        self.assertEqual((self.dest / ".ibackup-v0" / "index.db").read_bytes(), self.old_index)
        self.assertEqual(self.files(), self.before)
        cfg = load_config(dest=self.dest)
        self.assertTrue(cfg.adopted and cfg.heic_to_jpg and cfg.capitalize_months)
        self.assertEqual((cfg.language, cfg.unknown_place, cfg.screenshot_dir), ("en", "", ""))
        self.assertNotIn("sidecar", cfg.allowed_kinds())
        with Database(cfg.db_path) as db:
            rows = {r["rel_path"]: r for r in db.all_media()}
        self.assertEqual({r["source_kind"] for r in rows.values()}, {pipeline.ADOPTED})
        dateless = rows["2021/05_May/IMG_0500.jpg"]
        self.assertEqual((dateless["taken_at"], dateless["taken_at_source"]),
                         ("2021-05-01T00:00:00", "folder"))
        code, out = self.run_cli("verify", "--deep")
        self.assertEqual(code, 0, out)

    def test_nothing_ever_moves_the_old_files(self):
        self.adopt()
        for command in ("reorganize", "regeocode", "relocate", "reindex"):
            code, out = self.run_cli(command)
            self.assertEqual(code, 0, out)
            self.assertEqual(self.files(), self.before, command)

    def test_a_lost_index_locks_the_files_again(self):
        self.adopt()
        for name in ("index.db", "index.db-wal", "index.db-shm"):
            (self.dest / ".ibackup" / name).unlink(missing_ok=True)
        self.run_cli("reindex")
        self.run_cli("reorganize")
        self.assertEqual(self.files(), self.before)

    def test_losing_the_whole_new_index_folder_stops_every_command(self):
        self.adopt()
        shutil.rmtree(self.dest / ".ibackup")
        for argv in (["reindex"], ["reorganize"], ["init"],
                     ["import", "--source", str(self.src)]):
            code, out = self.run_cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("adopt --apply", out)
        self.assertFalse((self.dest / ".ibackup").exists())
        self.adopt()
        self.run_cli("reorganize")
        self.assertEqual(self.files(), self.before)

    def test_import_waits_for_a_whole_index(self):
        self.adopt()
        for name in ("index.db", "index.db-wal", "index.db-shm"):
            (self.dest / ".ibackup" / name).unlink(missing_ok=True)
        shutil.copy(self.october / "Vila Nova" / "IMG_0089.jpg", self.src)
        for command in ("scan", "import"):
            code, out = self.run_cli(command, "--source", str(self.src))
            self.assertEqual(code, 2, out)
            self.assertIn("reindex", out)
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.run_cli("reindex")[0], 0)
        self.assertEqual(self.import_new(), [])

    def test_a_file_that_cannot_be_read_makes_adopt_fail_loudly(self):
        real = pipeline.partial_md5

        def broken(path, *args):
            if path.name == "a.jpg":
                raise OSError("bad sector")
            return real(path, *args)

        with unittest.mock.patch.object(pipeline, "partial_md5", broken):
            code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("2011/05_May/party/a.jpg", out)
        self.adopt()

    def test_another_config_cannot_unlock_the_files(self):
        self.adopt()
        other = self.root / "other.toml"
        other.write_text('[organize]\nlanguage = "ro"\n', encoding="utf-8")
        code, _ = self.run_cli("--config", str(other), "reindex")
        self.assertEqual(code, 2)

    def test_damaged_index_after_adoption_says_what_to_do(self):
        self.adopt()
        for name in ("index.db-wal", "index.db-shm"):
            (self.dest / ".ibackup" / name).unlink(missing_ok=True)
        (self.dest / ".ibackup" / "index.db").write_bytes(b"garbage" * 1000)
        for argv in (["reindex"], ["adopt", "--apply"]):
            code, out = self.run_cli(*argv)
            self.assertEqual(code, 2)
            self.assertIn("damaged", out)
        self.assertEqual(self.files(), self.before)

    def test_a_damaged_index_of_our_own_is_not_adopted(self):
        (self.dest / ".ibackup" / "index.db").write_bytes(b"garbage" * 1000)
        code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 2)
        self.assertFalse((self.dest / ".ibackup-v0").exists())

    def test_an_interrupted_adoption_continues(self):
        with unittest.mock.patch.object(pipeline, "reindex", side_effect=OSError("unplugged")):
            code, _ = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 2)
        self.adopt()
        self.assertEqual((self.dest / ".ibackup-v0" / "index.db").read_bytes(), self.old_index)
        self.assertEqual(self.files(), self.before)

    def test_refuses_when_there_is_nothing_to_adopt(self):
        shutil.rmtree(self.dest / ".ibackup")
        code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("nothing to adopt", out)
        self.assertFalse((self.dest / ".ibackup").exists())

    def test_refuses_when_an_old_copy_is_in_the_way(self):
        (self.dest / ".ibackup-v0").mkdir()
        code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 2)
        self.assertEqual((self.dest / ".ibackup" / "index.db").read_bytes(), self.old_index)

    def test_missing_pillow_heif_is_said_before_anything_changes(self):
        with unittest.mock.patch.object(heic, "load_heif",
                                        side_effect=heic.HeicUnavailable("pip install")):
            code, out = self.run_cli("adopt", "--apply")
        self.assertEqual(code, 2)
        self.assertFalse((self.dest / ".ibackup-v0").exists())


class HeicImportTests(AdoptTestCase):
    def setUp(self):
        super().setUp()
        self.adopt()

    def test_new_heic_becomes_a_jpg_in_the_old_folder_of_its_place(self):
        taken = datetime(2022, 10, 30, 8, 0, 0)
        write_heic(self.src / "IMG_0200.HEIC", 5, taken, VILA_NOVA)
        os.utime(self.src / "IMG_0200.HEIC", (1667109600, 1667109600))
        new = self.import_new()
        self.assertEqual(new, ["2022/10_October/Vila Nova/IMG_0200.jpg"])
        data = (self.dest / new[0]).read_bytes()
        tags = self.tags(data)
        self.assertEqual(exif.exif_datetime(tags)[0], taken)
        lat, lon = exif.exif_gps(tags)
        self.assertAlmostEqual(lat, VILA_NOVA[0], places=3)
        self.assertAlmostEqual(lon, VILA_NOVA[1], places=3)
        jpg = self.october / "Vila Nova" / "IMG_0200.jpg"
        self.assertTrue(heic.same_picture(self.src / "IMG_0200.HEIC", jpg))
        self.assertEqual(int(jpg.stat().st_mtime), 1667109600)
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_new_place_folder_is_spelled_like_the_old_ones(self):
        write_heic(self.src / "IMG_0201.HEIC", 5, datetime(2023, 3, 1, 8, 0), VILA_NOVA)
        write_heic(self.src / "IMG_0202.HEIC", 6, datetime(2023, 3, 1, 9, 0), VILA_NOVA)
        write_heic(self.src / "IMG_0203.HEIC", 7, datetime(2023, 4, 1, 9, 0), (0.5, -30.5))
        new = ["2023/03_March/Vila Nova/IMG_0201.jpg", "2023/03_March/Vila Nova/IMG_0202.jpg",
               "2023/04_April/GPS_0.5N_30.5W/IMG_0203.jpg"]
        self.assertEqual(self.import_new(), new)
        for command in ("reorganize", "regeocode"):
            self.run_cli(command)
            self.assertEqual(sorted(self.files().keys() - self.before.keys()), new, command)

    def test_spelling_of_new_place_folders(self):
        cfg = load_config(dest=self.dest)
        for place, folder in (("Sector 1", "Sector 1"), ("St. Gallen", "St. Gallen"),
                              ("Baile_1_Mai", "Baile 1 Mai"), ("A/B c", "A B c"),
                              ("GPS_28.1N_16.7W", "GPS_28.1N_16.7W"), ("Con", "_Con")):
            path = dest_dir(datetime(2019, 1, 2), place, "photo", cfg)
            self.assertEqual(path.name, folder)
            self.assertEqual(sanitize_component(folder), sanitize_component(place))

    def test_second_run_and_another_copy_of_the_heic_add_nothing(self):
        source = write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        self.assertEqual(len(self.import_new()), 1)
        first = self.files()
        self.import_new()
        shutil.copy(source, self.src / "other name.HEIC")
        self.import_new()
        self.assertEqual(self.files(), first)

    def test_heic_already_converted_by_the_old_tool_is_skipped(self):
        write_heic(self.src / "IMG_0089.HEIC", 1, DAY, VILA_NOVA)
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY)          # its JPG has no date
        code, out = self.run_cli("scan", "--source", str(self.src))
        self.assertIn("HEIC already in the backup as JPG                2", out)
        self.assertEqual(self.import_new(), [])

    def test_another_picture_with_the_same_name_is_imported(self):
        write_heic(self.src / "IMG_0089.HEIC", 4, DAY, VILA_NOVA)     # same second
        write_heic(self.src / "IMG_0500.HEIC", 6, MAY)                 # same month
        self.assertEqual(self.import_new(),
                         ["2021/05_May/IMG_0500_2.jpg",
                          "2022/10_October/Vila Nova/IMG_0089_2.jpg"])

    def test_smaller_jpg_does_not_stand_for_the_heic(self):
        small = write_jpg(self.dest / "2021" / "05_May" / "IMG_0501.jpg", 7, MAY, size=(300, 200))
        self.run_cli("reindex")
        self.before = self.files()
        write_heic(self.src / "IMG_0501.HEIC", 7, MAY)
        self.assertEqual(self.import_new(), ["2021/05_May/IMG_0501_2.jpg"])
        self.assertTrue(small.exists())

    def test_edited_photo_goes_next_to_its_original_as_jpg(self):
        # On the phone some IMG_E files are JPGs under a .HEIC name.
        edited = write_jpg(self.src / "IMG_E0089.HEIC", 8, DAY, (41.39, 2.17))
        new = self.import_new()
        self.assertEqual(new, ["2022/10_October/Vila Nova/IMG_E0089.jpg"])
        self.assertEqual((self.dest / new[0]).read_bytes(), edited.read_bytes())

    def test_live_photo_movie_follows_the_converted_jpg(self):
        write_heic(self.src / "IMG_0300.HEIC", 9, DAY, VILA_NOVA)
        (self.src / "IMG_0300.MOV").write_bytes(synth.build_mov(created=None) + b"x")
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY)
        (self.src / "IMG_0500.MOV").write_bytes(synth.build_mov(created=None) + b"y")
        self.assertEqual(self.import_new(),
                         ["2021/05_May/IMG_0500_2.MOV",
                          "2022/10_October/Vila Nova/IMG_0300.MOV",
                          "2022/10_October/Vila Nova/IMG_0300.jpg"])

    def test_jpg_next_to_its_heic_is_the_one_kept(self):
        write_heic(self.src / "IMG_0400.HEIC", 10, DAY, VILA_NOVA)
        write_jpg(self.src / "IMG_0400.JPG", 10, DAY, VILA_NOVA)
        self.assertEqual(self.import_new(),
                         ["2022/10_October/Vila Nova/IMG_0400.JPG"])

    def test_sidecars_stay_out_and_broken_heic_is_an_error(self):
        (self.src / "IMG_1.AAE").write_bytes(b"<?xml")
        (self.src / "IMG_2.HEIC").write_bytes(b"not a picture at all")
        code, out = self.run_cli("import", "--source", str(self.src))
        self.assertEqual(code, 1)
        self.assertIn("neither HEIC", out)
        self.assertEqual(self.files(), self.before)

    def test_moves_reach_only_imported_files_and_keep_the_old_folders(self):
        write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        self.import_new()
        first = self.files()
        for command in ("reorganize", "relocate"):
            self.run_cli(command)
            self.assertEqual(self.files(), first, command)

    def test_photo_without_gps_joins_an_old_neighbour(self):
        write_jpg(self.src / "DSC_0003.JPG", 11, datetime(2022, 10, 29, 12, 0, 0))
        write_jpg(self.src / "DSC_0900.JPG", 12, datetime(2023, 7, 1, 12, 0, 0))
        self.assertEqual(self.import_new(),
                         ["2022/10_October/Vila Nova/DSC_0003.JPG",
                          "2023/07_July/DSC_0900.JPG"])

    def test_files_next_to_an_adopted_photo_stay_with_it(self):
        # A neighbour with GPS, 10 minutes away, must not pull the movie away.
        write_jpg(self.dest / "2021" / "05_May" / "IMG_0510.jpg", 13, MAY)
        write_jpg(self.dest / "2021" / "05_May" / "Nice" / "IMG_0511.jpg", 14,
                  datetime(2021, 5, 7, 9, 40), VILA_NOVA)
        self.run_cli("reindex")
        self.before = self.files()
        shutil.copy(self.dest / "2021" / "05_May" / "IMG_0510.jpg", self.src / "IMG_0510.JPG")
        (self.src / "IMG_0510.MOV").write_bytes(synth.build_mov(created=None) + b"z")
        write_jpg(self.src / "IMG_E0510.JPG", 15, MAY)
        new = ["2021/05_May/IMG_0510.MOV", "2021/05_May/IMG_E0510.JPG"]
        self.assertEqual(self.import_new(), new)
        for command in ("relocate", "reorganize", "regeocode"):
            self.run_cli(command)
            self.assertEqual(sorted(self.files().keys() - self.before.keys()), new, command)

    def test_regeocode_keeps_the_old_place_names(self):
        write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        self.import_new()
        first = self.files()
        self.run_cli("regeocode")
        self.assertEqual(self.files(), first)
        write_heic(self.src / "IMG_0201.HEIC", 6, DAY, VILA_NOVA)
        self.assertIn("2022/10_October/Vila Nova/IMG_0201.jpg", self.import_new())

    def test_heic_not_read_whole_is_an_error(self):
        write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        real, seen = pipeline.partial_md5, []

        def other_bytes_on_the_phone(path, *args):
            seen.append(path)
            return "from the phone" if len(seen) == 1 else real(path, *args)

        with unittest.mock.patch.object(pipeline, "partial_md5", other_bytes_on_the_phone), \
                unittest.mock.patch.object(heic, "to_jpg") as to_jpg:
            code, out = self.run_cli("import", "--source", str(self.src))
        self.assertEqual(code, 1, out)
        to_jpg.assert_not_called()
        self.assertEqual(self.files(), self.before)

    def test_new_file_is_flushed_before_it_gets_its_name(self):
        write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        final = self.october / "Vila Nova" / "IMG_0200.jpg"
        seen = []
        with unittest.mock.patch.object(
                pipeline.os, "fsync", side_effect=lambda fd: seen.append(final.exists())):
            self.import_new()
        self.assertEqual(seen, [False])

    def test_scan_changes_nothing(self):
        write_heic(self.src / "IMG_0200.HEIC", 5, DAY, VILA_NOVA)
        code, out = self.run_cli("--verbose", "scan", "--source", str(self.src))
        self.assertEqual(code, 0, out)
        self.assertIn("2022/10_October/Vila Nova/IMG_0200.jpg", out)
        self.assertIn("HEIC converted to JPG", out)
        self.assertEqual(self.files(), self.before)


class RestoreDatesTests(AdoptTestCase):
    """--restore-dates: 2021/05_May/IMG_0500.jpg is the JPG without a date."""
    REL = "2021/05_May/IMG_0500.jpg"

    def setUp(self):
        super().setUp()
        self.adopt()
        self.aside = self.root / "jpg-before"
        self.jpg = self.dest / self.REL
        self.original = self.jpg.read_bytes()
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY, VILA_NOVA)
        os.utime(self.src / "IMG_0500.HEIC", (1620372600, 1620372600))

    def restore(self, command="import", code=0) -> str:
        expected = code
        code, out = self.run_cli(command, "--source", str(self.src),
                                 "--restore-dates", str(self.aside))
        self.assertEqual(code, expected, out)
        return out

    def check_restored(self):
        data = self.jpg.read_bytes()
        tags = self.tags(data)
        self.assertEqual(exif.exif_datetime(tags)[0], MAY)
        self.assertAlmostEqual(exif.exif_gps(tags)[0], VILA_NOVA[0], places=3)
        self.assertEqual(len(data) - len(self.original),
                         4 + 6 + len(exif.exif_from_jpeg(data)))
        self.assertTrue(data.endswith(self.original[20:]))
        self.assertEqual((self.aside / self.REL).read_bytes(), self.original)
        self.assertEqual(int(self.jpg.stat().st_mtime), int(RUN_DAY))
        with Database(load_config(dest=self.dest).db_path) as db:
            row, = db.find_by_filename(["IMG_0500.jpg"])
        self.assertEqual(row["taken_at"], MAY.isoformat())
        self.assertTrue(row["taken_at_source"].startswith("exif"))
        self.assertAlmostEqual(row["lat"], VILA_NOVA[0], places=3)
        self.assertEqual(row["source_kind"], pipeline.ADOPTED)
        now = self.files()
        self.assertEqual(now.keys(), self.before.keys())
        self.assertEqual({k: v for k, v in now.items() if k != self.REL},
                         {k: v for k, v in self.before.items() if k != self.REL})
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_date_and_gps_come_back_and_the_picture_stays(self):
        out = self.restore()
        self.assertIn("of which got their date back from the HEIC       1", out)
        self.check_restored()
        first = self.files()
        self.assertIn("got their date back from the HEIC       0", self.restore())
        for command in ("reorganize", "relocate", "regeocode", "reindex"):
            self.run_cli(command)
        self.assertEqual(self.files(), first)

    def test_date_comes_back_from_an_iphone(self):
        folder = self.root / "iphone" / "DCIM" / "100APPLE"
        folder.mkdir(parents=True)
        shutil.copy2(self.src / "IMG_0500.HEIC", folder)
        write_heic(folder / "IMG_0600.HEIC", 40, MAY, VILA_NOVA)
        phone = fakes.FakeAsyncAfcService(self.root / "iphone")

        def run():
            with unittest.mock.patch.object(afc, "_import_pymobiledevice3",
                                            fakes.afc_import_hook(phone)):
                return self.run_cli("import", "--source", "iphone:afc",
                                    "--restore-dates", str(self.aside))

        code, out = run()
        self.assertEqual(code, 0, out)
        new = self.dest / "2021" / "05_May" / "Vila Nova" / "IMG_0600.jpg"
        self.assertTrue(new.exists(), sorted(self.files().keys() - self.before.keys()))
        phone.calls.clear()
        self.assertEqual(run()[0], 0)
        self.assertEqual(phone.calls["fopen"], 0)   # the second run reads no file
        new.unlink()
        new.parent.rmdir()
        with Database(load_config(dest=self.dest).db_path) as db:
            db.conn.execute("DELETE FROM heic_origins")
            db.conn.execute("DELETE FROM media WHERE filename = 'IMG_0600.jpg'")
        self.check_restored()

    def test_edited_versions_from_an_iphone_go_next_to_the_old_files(self):
        """The originals are in the backup already, in folders that must not change."""
        phone = self.root / "iphone"
        dcim = phone / "DCIM" / "100APPLE"
        dcim.mkdir(parents=True)
        shutil.copy2(self.october / "Vila Nova" / "IMG_0089.jpg", dcim / "IMG_0089.JPG")
        shutil.copy2(self.dest / "2011" / "05_May" / "party" / "a.jpg", dcim / "IMG_0011.JPG")
        for stem, taken in ("IMG_0089", DAY), ("IMG_0011", None):
            edit = phone / "PhotoData/Mutations/DCIM/100APPLE" / stem / "Adjustments"
            write_heic(edit / "FullSizeRender.heic", 41, taken)
            write_jpg(edit / "PenultimateFullSizeRender.jpg", 42)
        with unittest.mock.patch.object(
                afc, "_import_pymobiledevice3",
                fakes.afc_import_hook(fakes.FakeAsyncAfcService(phone))):
            code, out = self.run_cli("import", "--source", "iphone:afc")
        self.assertEqual(code, 0, out)
        now = self.files()
        self.assertEqual({k: now.get(k) for k in self.before}, self.before)
        expected = ["2011/05_May/party/IMG_E0011.jpg",
                    "2022/10_October/Vila Nova/IMG_E0089.jpg"]
        self.assertEqual(sorted(now.keys() - self.before.keys()), expected)
        for command in ("reorganize", "relocate", "regeocode"):
            self.assertEqual(self.run_cli(command)[0], 0, command)
        self.assertEqual(self.files(), now)

    def test_two_edits_of_one_photo_are_told_apart(self):
        a = write_heic(self.root / "a.HEIC", 41, DAY)
        (self.root / "a.jpg").write_bytes(heic.to_jpg(a))
        self.assertTrue(heic.same_edit(a, self.root / "a.jpg"))
        img = Image.open(self.root / "a.jpg")
        spot = img.copy()
        ImageDraw.Draw(spot).rectangle((300, 200, 304, 204), fill=(0, 0, 0))
        spot.save(self.root / "spot.jpg", quality=95)
        img.point(lambda v: min(255, v + 3)).save(self.root / "tint.jpg", quality=95)
        for name in ("spot.jpg", "tint.jpg"):
            self.assertTrue(heic.same_picture(a, self.root / name), name)
            self.assertFalse(heic.same_edit(a, self.root / name), name)

    def test_scan_only_says_what_it_would_do(self):
        out = self.restore("scan")
        self.assertIn("JPGs without a date: 1.", out)
        self.assertIn("got their date back from the HEIC       1", out)
        self.assertEqual(self.files(), self.before)
        self.assertFalse(self.aside.exists())

    def test_without_the_flag_the_jpg_is_untouched_and_a_later_run_restores_it(self):
        self.assertEqual(self.import_new(), [])
        self.restore()
        self.check_restored()

    def test_stop_between_the_file_and_the_index_is_repaired(self):
        with unittest.mock.patch.object(Database, "update_content",
                                        side_effect=KeyboardInterrupt):
            try:
                self.run_cli("import", "--source", str(self.src),
                             "--restore-dates", str(self.aside))
            except KeyboardInterrupt:
                pass
        self.assertNotEqual(self.jpg.read_bytes(), self.original)
        self.restore()
        self.check_restored()

    def test_leftover_of_a_killed_write_does_not_block(self):
        Path(f"{self.jpg}.fixpart").write_bytes(b"half")
        self.restore()
        self.check_restored()

    def test_failed_restore_is_reported_and_tried_again(self):
        blocked = self.aside / self.REL
        blocked.parent.mkdir(parents=True)
        blocked.write_bytes(b"something else")
        out = self.restore(code=1)
        self.assertIn("date not restored", out)
        self.assertEqual(self.files(), self.before)
        blocked.unlink()
        self.restore()
        self.check_restored()

    def test_heic_without_an_exif_date_changes_nothing(self):
        real = heic.heic_meta
        with unittest.mock.patch.object(
                heic, "heic_meta", lambda *a: {**real(*a), "taken": None}):
            self.restore(code=1)
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_every_copy_of_the_photo_gets_its_date(self):
        other = self.jpg.parent / "Nice" / "IMG_0500.jpg"
        other.parent.mkdir()
        shutil.copy2(self.jpg, other)
        self.run_cli("reindex")
        self.assertIn("got their date back from the HEIC       2", self.restore())
        for path in (self.jpg, other):
            self.assertEqual(exif.exif_datetime(self.tags(path.read_bytes()))[0], MAY)
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_restored_photo_without_a_place_does_not_hide_the_next_neighbour(self):
        write_jpg(self.jpg.parent / "Nice" / "IMG_0700.jpg", 31,
                  datetime(2021, 5, 7, 10, 30), VILA_NOVA)
        self.run_cli("reindex")
        self.restore()
        write_jpg(self.src / "DSC_1.JPG", 32, datetime(2021, 5, 7, 9, 40))
        self.restore()
        # "Nice" is not the name of that place, so it counts as an event folder.
        self.assertTrue((self.jpg.parent / "Vila Nova" / "DSC_1.JPG").exists())

    def test_another_picture_with_that_name_gives_no_date(self):
        write_heic(self.src / "IMG_0500.HEIC", 6, MAY)
        self.restore()
        self.assertEqual(self.jpg.read_bytes(), self.original)
        self.assertTrue((self.jpg.parent / "IMG_0500_2.jpg").exists())

    def test_folder_inside_the_backup_is_refused(self):
        code, out = self.run_cli("import", "--source", str(self.src),
                                 "--restore-dates", str(self.dest / "x"))
        self.assertEqual(code, 2)
        self.assertIn("outside the backup", out)
        self.assertEqual(self.files(), self.before)


if __name__ == "__main__":
    unittest.main()
