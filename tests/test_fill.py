"""fill-dates: estimated dates and positions for JPGs that have none."""
from __future__ import annotations

import os
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path

from ibackup import exif, exifcopy, fill, pipeline
from ibackup.config import load_config
from ibackup.db import Database
from tests import synth
from tests.test_adopt import (DAY, MAY, RUN_DAY, VILA_NOVA, AdoptTestCase, write_heic,
                              write_jpg)

REL = "2021/05_May/IMG_0500.jpg"
GUESS = datetime(2021, 5, 20, 12, 30, 5)
SOUTH = (-8.480350, -115.206894)
HEAD = "file,day_time,day_from,lat,lon,gps_from,range_days\n"


class FillTests(AdoptTestCase):
    def setUp(self):
        super().setUp()
        self.adopt()
        self.aside = self.root / "jpg-before"
        self.csv = self.root / "list.csv"
        self.jpg = self.dest / REL
        self.original = self.jpg.read_bytes()

    def fill(self, *lines, apply=True, code=0, extra=()) -> str:
        self.csv.write_text(HEAD + "".join(f"{x}\n" for x in lines), encoding="utf-8-sig")
        got, out = self.run_cli("fill-dates", "--list", str(self.csv), "--aside",
                                str(self.aside), *extra, *(["--apply"] if apply else []))
        self.assertEqual(got, code, out)
        return out

    def row(self, name="IMG_0500.jpg"):
        with Database(load_config(dest=self.dest).db_path) as db:
            row, = db.find_by_filename([name])
        return row

    BOTH = f"{REL},2021-05-20 12:30:05,neighbours,{SOUTH[0]},{SOUTH[1]},old index,0"
    DATE = f"{REL},2021-05-20 12:30:05,neighbours,,,,0"
    GPS = f"{REL},,,{SOUTH[0]},{SOUTH[1]},old index,"

    def check(self, taken, gps):
        data = self.jpg.read_bytes()
        tags = self.tags(data)
        self.assertEqual(exif.exif_datetime(tags),
                         (taken, "estimated") if taken else (None, ""))
        got = exif.exif_gps(tags)
        if gps is None:
            self.assertIsNone(got)
        else:
            self.assertAlmostEqual(got[0], gps[0], places=6)
            self.assertAlmostEqual(got[1], gps[1], places=6)
        self.assertEqual(exifcopy.without_estimate(data), self.original)
        self.assertEqual((self.aside / REL).read_bytes(), self.original)
        self.assertEqual(int(self.jpg.stat().st_mtime), int(RUN_DAY))
        row = self.row()
        self.assertEqual(row["taken_at"], (taken or datetime(2021, 5, 1)).isoformat())
        self.assertEqual(row["taken_at_source"], "estimated" if taken else "folder")
        self.assertEqual(row["lat"] is None, gps is None)
        self.assertEqual(row["source_kind"], pipeline.ADOPTED)
        now = self.files()
        self.assertEqual({k: v for k, v in now.items() if k != REL},
                         {k: v for k, v in self.before.items() if k != REL})
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_without_apply_nothing_changes(self):
        out = self.fill(self.BOTH, apply=False)
        self.assertRegex(out, r"date and GPS +1\b")
        self.assertEqual(self.files(), self.before)
        self.assertFalse(self.aside.exists())
        self.assertEqual(self.row()["taken_at_source"], "folder")

    def test_date_and_gps(self):
        self.fill(self.BOTH)
        self.check(GUESS, SOUTH)
        self.assertRegex(self.fill(self.BOTH), r"skipped, already filled in +1\b")
        first = self.files()
        for command in ("reorganize", "relocate", "regeocode", "reindex"):
            self.run_cli(command)
        self.assertEqual(self.files(), first)

    def test_only_the_date_then_the_gps(self):
        self.fill(self.DATE)
        self.check(GUESS, None)
        self.fill(self.GPS)
        self.check(GUESS, SOUTH)

    def test_only_gps_then_the_date(self):
        self.fill(self.GPS)
        self.check(None, SOUTH)
        self.fill(self.DATE)
        self.check(GUESS, SOUTH)

    def test_other_programs_read_it(self):
        from PIL import Image
        self.fill(self.BOTH)
        with Image.open(self.jpg) as img:
            tags = img.getexif()
            self.assertEqual(tags.get_ifd(0x8769)[0x9003], "2021:05:20 12:30:05")
            gps = tags.get_ifd(0x8825)
        self.assertEqual((gps[1], gps[3]), ("S", "W"))
        self.assertAlmostEqual(float(gps[4][0]) + float(gps[4][1]) / 60
                               + float(gps[4][2]) / 3600, -SOUTH[1], places=6)

    def test_a_lost_index_is_rebuilt_with_the_estimate(self):
        self.fill(self.BOTH)
        db = load_config(dest=self.dest).db_path
        for path in db.parent.glob("index.db*"):
            path.unlink()
        self.run_cli("reindex")
        self.check(GUESS, SOUTH)

    def test_exact_date_from_the_heic_replaces_the_estimate(self):
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY, VILA_NOVA)
        for line in (self.BOTH, self.GPS):
            with self.subTest(line):
                self.fill(line)
                code, out = self.run_cli("import", "--source", str(self.src),
                                         "--restore-dates", str(self.aside))
                self.assertEqual(code, 0, out)
                tags = self.tags(self.jpg.read_bytes())
                self.assertEqual(exif.exif_datetime(tags), (MAY, "exif:DateTimeOriginal"))
                self.assertAlmostEqual(exif.exif_gps(tags)[0], VILA_NOVA[0], places=3)
                self.assertEqual((self.aside / REL).read_bytes(), self.original)
                self.assertEqual(self.run_cli("verify", "--deep")[0], 0)
                self.assertRegex(self.fill(self.BOTH), r"skipped, has a date +1\b")
            self.jpg.write_bytes(self.original)
            os.utime(self.jpg, (RUN_DAY, RUN_DAY))
            with Database(load_config(dest=self.dest).db_path) as db:
                db.conn.execute("DELETE FROM media WHERE rel_path = ?", (REL,))
                db.conn.execute("DELETE FROM source_cache")
                db.conn.execute("DELETE FROM heic_origins")
            self.run_cli("reindex")

    def test_an_exact_date_is_never_replaced(self):
        rel = "2022/10_October/Vila Nova/IMG_0089.jpg"
        out = self.fill(f"{rel},2022-10-01 10:00:00,neighbours,1,1,old index,0",
                        "2022/10_October/none.jpg,2022-10-01 10:00:00,neighbours,,,,0",
                        "2021/05_May/IMG_0500.MOV,2021-05-02 10:00:00,neighbours,,,,0")
        self.assertRegex(out, r"skipped, has a date +1\b")
        self.assertRegex(out, r"skipped, not in the backup +1\b")
        self.assertRegex(out, r"skipped, not a JPG from the old backup +1\b")
        self.assertEqual(self.files(), self.before)

    def test_exif_without_a_date_stays_as_it_is(self):
        data = synth.build_jpeg(synth.build_exif(None, None))
        self.jpg.write_bytes(data)
        out = self.fill(self.BOTH)
        self.assertRegex(out, r"skipped, has EXIF of its own +1\b")
        self.assertEqual(self.jpg.read_bytes(), data)

    def test_another_month_is_skipped(self):
        out = self.fill(f"{REL},2021-06-01 00:00:00,neighbours,,,,0")
        self.assertIn("another month", out)
        self.assertEqual(self.files(), self.before)

    def test_a_bad_list_changes_nothing(self):
        for line in (f"{REL},20.05.2021,neighbours,,,,0", f"{REL},,,12,,old index,",
                     f"{REL},,,95,10,old index,", f"{REL},,,0,0,old index,",
                     f"{REL},,,nan,10,old index,"):
            with self.subTest(line):
                self.assertIn("line 3", self.fill(self.DATE.replace("0500", "0501"), line,
                                                  code=2))
        self.fill(self.DATE, self.DATE, code=2)
        self.csv.write_text("file\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            fill.read_list(self.csv)
        self.assertEqual(self.files(), self.before)

    def test_a_file_changed_since_indexing_is_left_alone(self):
        changed = self.original + b"x"
        self.jpg.write_bytes(changed)
        self.assertIn("changed since it was indexed", self.fill(self.BOTH, code=1))
        self.assertEqual(self.jpg.read_bytes(), changed)
        self.assertFalse((self.aside / REL).exists())

    def test_a_rolled_back_index_is_repaired_with_any_list(self):
        old = dict(self.row())
        self.fill(self.DATE)
        self.fill(self.GPS)
        with Database(load_config(dest=self.dest).db_path) as db:
            db.update_content(old["id"], **{k: old[k] for k in (
                "size", "partial_md5", "taken_at", "taken_at_source", "lat", "lon",
                "gps_source")})
        self.fill(self.GPS)
        self.check(None, SOUTH)
        self.fill(self.DATE)
        self.check(GUESS, SOUTH)

    def test_the_original_is_still_a_duplicate(self):
        for stamp, restore in ((1620372600, ()), (1620372700, ("--restore-dates",
                                                               str(self.aside)))):
            self.fill(self.BOTH)
            (self.src / "IMG_0500.jpg").write_bytes(self.original)
            os.utime(self.src / "IMG_0500.jpg", (stamp, stamp))
            code, out = self.run_cli("import", "--source", str(self.src), *restore)
            self.assertRegex(out, r"duplicates skipped +1\b")
            self.assertEqual(self.files().keys(), self.before.keys())

    def test_a_clip_keeps_its_own_date(self):
        self.fill(self.BOTH)
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY, VILA_NOVA)
        (self.src / "IMG_0500.MOV").write_bytes(synth.build_mov("2021-05-07T09:30:00+0300"))
        self.run_cli("import", "--source", str(self.src))
        self.assertEqual(self.row("IMG_0500_2.MOV")["taken_at"], MAY.isoformat())

    def test_a_date_corrected_by_hand_is_not_touched(self):
        self.fill(self.BOTH)
        data = self.jpg.read_bytes().replace(b"2021:05:20 12:30:05", b"2021:05:21 12:30:05")
        self.jpg.write_bytes(data)
        write_heic(self.src / "IMG_0500.HEIC", 2, MAY, VILA_NOVA)
        self.run_cli("import", "--source", str(self.src), "--restore-dates", str(self.aside))
        self.assertEqual(self.jpg.read_bytes(), data)

    def test_exif_behind_fill_bytes_is_seen(self):
        block = synth.build_jpeg(synth.build_exif(None, None))
        self.assertTrue(exifcopy.insert_point(block[:2] + b"\xff" + block[2:])[1])

    def test_the_comment_says_where_each_part_came_from(self):
        self.fill(self.DATE)
        self.fill(self.GPS)
        self.assertIn(b"ibackup estimate: date from an earlier list, GPS from old index",
                      self.jpg.read_bytes())

    def test_no_copy_no_change(self):
        blocked = self.aside / REL
        blocked.parent.mkdir(parents=True)
        blocked.write_bytes(b"something else")
        self.fill(self.BOTH, code=1)
        self.assertEqual(self.files(), self.before)

    def test_stop_between_the_file_and_the_index_is_repaired(self):
        with unittest.mock.patch.object(Database, "update_content",
                                        side_effect=KeyboardInterrupt):
            try:
                self.fill(self.BOTH, code=130)
            except KeyboardInterrupt:
                pass
        self.assertNotEqual(self.jpg.read_bytes(), self.original)
        self.fill(self.BOTH)
        self.check(GUESS, SOUTH)

    def test_not_enough_space_changes_nothing(self):
        with unittest.mock.patch.object(fill, "free_space", return_value=10):
            self.assertIn("not enough free space", self.fill(self.BOTH, code=2))
        self.assertEqual(self.files(), self.before)

    def test_aside_inside_the_backup_is_refused(self):
        self.aside = self.dest / "x"
        self.fill(self.BOTH, code=2)
        self.assertEqual(self.files(), self.before)

    def test_an_estimate_does_not_place_other_photos(self):
        nice = self.dest / "2021" / "05_May" / "Nice" / "IMG_0700.jpg"
        write_jpg(nice, 31)
        self.run_cli("reindex")
        rel = nice.relative_to(self.dest).as_posix()
        for day, stamp in (("", datetime(2021, 5, 1, 0, 10)),
                           ("2021-05-20 12:30:05", datetime(2021, 5, 20, 12, 40))):
            self.fill(f"{rel},{day},x,{VILA_NOVA[0]},{VILA_NOVA[1]},old index,0")
            name = f"DSC_{stamp.day}.JPG"
            write_jpg(self.src / name, stamp.day, stamp)
            self.run_cli("import", "--source", str(self.src))
            self.assertTrue((self.dest / "2021" / "05_May" / name).exists(), name)


class EstimateBlockTests(unittest.TestCase):
    def test_positions_read_back(self):
        for gps in ((46.77810555, 23.62228055), SOUTH, (0.0000004, 179.99999999),
                    (-89.9999999, -0.00001), (59.99999999, 9.99999999)):
            tags = exif.parse_tiff(exifcopy.estimate_tiff(DAY, gps, "x"))
            got = exif.exif_gps(tags)
            self.assertLess(abs(got[0] - gps[0]) + abs(got[1] - gps[1]), 1e-6, gps)
            self.assertEqual(exif.exif_datetime(tags), (DAY, "estimated"))


if __name__ == "__main__":
    unittest.main()
