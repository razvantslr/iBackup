"""sort: the loose files of an adopted backup go into the folder of their place."""
from __future__ import annotations

import json
import os
import shutil
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

from ibackup import cli, sort
from ibackup.config import load_config
from ibackup.db import Database
from tests import synth
from tests.test_adopt import DAY, VILA_NOVA, AdoptTestCase, write_jpg

LABEL = b"ASCII\x00\x00\x00Screenshot"
FAR = (44.43, 26.10)            # Bucuresti, in the built-in list
OCTOBER = "2022/10_October"


def at(hours=0.0, day=DAY) -> datetime:
    return day + timedelta(hours=hours)


class SortTestCase(AdoptTestCase):
    """The backup of the adopt tests, plus what each test puts in `self.october`."""

    def setUp(self):
        super().setUp()
        (self.dest / "2021" / "05_May" / "IMG_0500.MOV").unlink()
        self.adopt()
        self.config(screenshot_dir="./Screenshots")

    def config(self, **values):
        path = self.dest / ".ibackup" / "config.toml"
        text = path.read_text(encoding="utf-8")
        for name, value in values.items():
            old, = [line for line in text.splitlines() if line.startswith(f"{name} = ")]
            text = text.replace(old, f'{name} = "{value}"')
        path.write_text(text, encoding="utf-8")

    def jpg(self, rel: str, taken=None, gps=None, *, seed=None, comment=None,
            make="Apple", model="iPhone 13") -> str:
        path = self.dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        block = (synth.build_exif(taken, gps, make, model, comment=comment)
                 if taken or gps or comment else None)
        path.write_bytes(synth.build_jpeg(block, (seed or rel).encode().ljust(64)))
        return rel

    def png(self, rel: str, taken=DAY, comment=LABEL, gps=None) -> str:
        path = self.dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        block = (synth.build_exif(taken, gps, None, None, comment=comment)
                 if taken or comment or gps else None)
        path.write_bytes(synth.build_png(block) + rel.encode())
        return rel

    def mov(self, rel: str, taken=DAY, gps=VILA_NOVA, utc=False) -> str:
        path = self.dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        seconds = int((taken - datetime(1904, 1, 1)).total_seconds()) if utc else None
        path.write_bytes(synth.build_mov(
            None if utc else f"{taken:%Y-%m-%dT%H:%M:%S}+0300",
            f"{gps[0]:+08.4f}{gps[1]:+09.4f}/" if gps else None, seconds) + rel.encode())
        return rel

    def index(self):
        code, out = self.run_cli("reindex")
        self.assertEqual(code, 0, out)
        self.before = self.files()

    def sort(self, *argv, code=0) -> str:
        got, out = self.run_cli("sort", *argv)
        self.assertEqual(got, code, out)
        return out

    def moves(self) -> dict:
        """old path -> new path, by content; nothing may be lost or changed."""
        now = {content: rel for rel, content in self.files().items()}
        old = {content: rel for rel, content in self.before.items()}
        self.assertEqual(len(now), len(self.files()))
        self.assertEqual(now.keys(), old.keys())
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)
        return {old[c]: rel for c, rel in now.items() if rel != old[c]}

    def rows(self) -> dict:
        with Database(load_config(dest=self.dest).db_path) as db:
            return {row["id"]: dict(row) for row in db.all_media()}

    def check(self, expected: dict, stays=()):
        """Sort, and compare every move; `stays` must be named in the log."""
        self.index()
        dry = self.sort()
        self.assertEqual(self.files(), self.before)
        done = self.sort("--apply")
        self.assertEqual(self.moves(), expected)
        for out in (dry, done):
            self.assertRegex(out, rf"files moved +{len(expected)}\b")
        log = max((self.dest / ".ibackup" / "logs").glob("sort-2*.log")).read_text("utf-8")
        for rel in stays:
            self.assertIn(f"stays: {rel}: ", log)
        self.assertRegex(self.sort("--apply"), r"files moved +0\b")

    def journals(self) -> list[Path]:
        return sorted((self.dest / ".ibackup" / "sort").glob("*.jsonl"))


class ScreenshotTests(SortTestCase):
    def test_labelled_screenshots_go_into_the_folder_of_their_month(self):
        loose = self.png(f"{OCTOBER}/IMG_0001.PNG")
        placed = self.png(f"{OCTOBER}/Vila Nova/IMG_0002.PNG")
        jpg = self.jpg(f"{OCTOBER}/IMG_0003.jpg", DAY, comment=LABEL)
        event = self.png(f"{OCTOBER}/party/IMG_0004.PNG")
        self.check({loose: f"{OCTOBER}/Screenshots/IMG_0001.PNG",
                    placed: f"{OCTOBER}/Screenshots/IMG_0002.PNG",
                    jpg: f"{OCTOBER}/Screenshots/IMG_0003.jpg"})
        self.assertTrue((self.dest / event).exists())
        kinds = {r["rel_path"]: (r["kind"], r["place"]) for r in self.rows().values()}
        self.assertEqual(kinds[f"{OCTOBER}/Screenshots/IMG_0002.PNG"], ("screenshot", None))

    def test_png_without_the_label_is_listed_and_stays(self):
        dated = self.png(f"{OCTOBER}/IMG_0001.PNG", comment=None)
        bare = self.png(f"{OCTOBER}/IMG_0002.PNG", taken=None, comment=None)
        placed = self.png(f"{OCTOBER}/Vila Nova/IMG_0003.PNG", comment=None)
        other = self.png(f"{OCTOBER}/IMG_0004.PNG", comment=b"ASCII\x00\x00\x00hello")
        self.check({}, stays=[dated, bare, placed, other])

    def test_a_name_is_enough_for_a_loose_file_not_for_one_in_a_place_folder(self):
        loose = self.jpg(f"{OCTOBER}/Screenshot_20221029.jpg", DAY)
        self.jpg(f"{OCTOBER}/Vila Nova/Screenshot_20221028.jpg", DAY)
        self.check({loose: f"{OCTOBER}/Screenshots/Screenshot_20221029.jpg"})

    def test_needs_the_setting_that_new_screenshots_follow(self):
        self.png(f"{OCTOBER}/IMG_0001.PNG")
        self.index()
        for value in ("", "Screenshots"):
            self.config(screenshot_dir=value)
            self.assertIn("screenshot_dir", self.sort("--apply", code=2))
        self.assertEqual(self.files(), self.before)

    def test_a_month_is_told_by_the_date(self):
        rel = self.png("2022/12_December/IMG_0001.PNG", datetime(2022, 11, 30, 23, 0))
        lost = self.png("2022/12_December/IMG_0002.PNG", None)
        self.check({rel: "2022/11_November/Screenshots/IMG_0001.PNG",
                    lost: "2022/12_December/Screenshots/IMG_0002.PNG"})


class PlaceTests(SortTestCase):
    def test_video_with_gps_goes_into_the_folder_of_its_place(self):
        near = (VILA_NOVA[0] + 0.012, VILA_NOVA[1])   # another cell, 1.3 km away
        a = self.mov(f"{OCTOBER}/IMG_0001.MOV")
        b = self.mov(f"{OCTOBER}/IMG_0002.MOV", gps=near)
        c = self.mov("2022/11_November/IMG_0003.MOV", at(24 * 10))
        self.check({a: f"{OCTOBER}/Vila Nova/IMG_0001.MOV",
                    b: f"{OCTOBER}/Vila Nova/IMG_0002.MOV",
                    c: "2022/11_November/Vila Nova/IMG_0003.MOV"})

    def test_a_new_folder_is_spelled_like_in_the_other_months(self):
        name = "Bucure\u0219ti"
        self.jpg(f"2020/01_January/{name}/IMG_0001.jpg", datetime(2020, 1, 5), FAR)
        self.jpg(f"2020/02_February/{name}/IMG_0002.jpg", datetime(2020, 2, 5), FAR)
        self.jpg("2020/03_March/Bucuresti/IMG_0003.jpg", datetime(2020, 3, 5), FAR)
        rel = self.mov("2020/04_April/IMG_0004.MOV", datetime(2020, 4, 5), FAR)
        self.check({rel: f"2020/04_April/{name}/IMG_0004.MOV"})

    def test_gps_without_a_name_for_the_place_stays(self):
        self.check({}, stays=[self.mov(f"{OCTOBER}/IMG_0001.MOV", gps=(-60.0, 10.0))])

    def test_the_date_decides_the_month_the_header_of_a_movie_does_not(self):
        a = self.mov("2022/12_December/IMG_0001.MOV")
        b = self.mov(f"{OCTOBER}/IMG_0002.MOV", datetime(2022, 11, 9), utc=True)
        self.check({a: f"{OCTOBER}/Vila Nova/IMG_0001.MOV",
                    b: f"{OCTOBER}/Vila Nova/IMG_0002.MOV"})

    def test_a_taken_name_gets_a_number(self):
        self.jpg(f"{OCTOBER}/Vila Nova/CLIP.MOV")
        rel = self.mov(f"{OCTOBER}/CLIP.MOV")
        self.check({rel: f"{OCTOBER}/Vila Nova/CLIP_2.MOV"})

    def test_clip_and_edited_copy_go_next_to_their_photo(self):
        self.jpg(f"{OCTOBER}/party/IMG_0001.jpg", DAY)
        self.jpg(f"{OCTOBER}/party/IMG_0002.jpg", at(5))
        clip = self.mov(f"{OCTOBER}/IMG_0001.MOV", at(1 / 3600), FAR)
        edit = self.jpg(f"{OCTOBER}/IMG_E0001.jpg", DAY)
        other = self.mov(f"{OCTOBER}/IMG_0002.MOV", DAY, FAR)   # another moment
        self.check({clip: f"{OCTOBER}/party/IMG_0001.MOV",
                    edit: f"{OCTOBER}/party/IMG_E0001.jpg",
                    other: f"{OCTOBER}/Bucuresti/IMG_0002.MOV"})

    def test_a_loose_pair_stays_together(self):
        photo = self.jpg(f"{OCTOBER}/IMG_0001.jpg", DAY)
        clip = self.mov(f"{OCTOBER}/IMG_0001.MOV", DAY, FAR)
        undated = self.jpg(f"{OCTOBER}/IMG_0002.jpg")
        its_clip = self.mov(f"{OCTOBER}/IMG_0002.MOV", DAY, FAR)
        self.check({rel: rel.replace("October/", "October/Bucuresti/")
                    for rel in (photo, clip, undated, its_clip)})

    def test_an_undated_photo_with_a_clip_of_another_month_stays(self):
        photo = self.jpg(f"{OCTOBER}/IMG_0001.jpg")
        clip = self.mov(f"{OCTOBER}/IMG_0001.MOV", datetime(2020, 4, 5), FAR)
        self.check({clip: "2020/04_April/Bucuresti/IMG_0001.MOV"}, stays=[photo])

    def test_a_name_that_more_than_two_share_makes_no_pair(self):
        photo = self.jpg(f"{OCTOBER}/IMG_0001.jpg")
        self.jpg(f"{OCTOBER}/Vila Nova/IMG_0001.jpg")
        clip = self.mov(f"{OCTOBER}/IMG_0001.MOV", datetime(2022, 10, 3), None)
        self.check({}, stays=[photo, clip])

    def test_clip_without_gps_joins_its_undated_photo(self):
        self.jpg(f"{OCTOBER}/Vila Nova/IMG_0001.jpg")
        clip = self.mov(f"{OCTOBER}/IMG_0001.MOV", datetime(2022, 10, 3), None)
        self.check({clip: f"{OCTOBER}/Vila Nova/IMG_0001.MOV"})


class DayTests(SortTestCase):
    def test_the_only_place_of_the_day(self):
        a = self.jpg(f"{OCTOBER}/FRIEND_1.jpg", at(9), make=None, model=None)
        b = self.mov(f"{OCTOBER}/FRIEND_2.MOV", at(-9), None)
        next_day = self.jpg(f"{OCTOBER}/FRIEND_3.jpg", at(24))
        undated = self.jpg(f"{OCTOBER}/FRIEND_4.jpg")
        self.check({a: f"{OCTOBER}/Vila Nova/FRIEND_1.jpg",
                    b: f"{OCTOBER}/Vila Nova/FRIEND_2.MOV"}, stays=[next_day, undated])

    def test_several_places_need_agreement_close_in_time(self):
        self.jpg(f"{OCTOBER}/Vila Nova/IMG_0090.jpg", at(0.9), VILA_NOVA)
        self.mov(f"{OCTOBER}/Bucuresti/IMG_0091.MOV", at(3), FAR)
        between = self.jpg(f"{OCTOBER}/a.jpg", at(0.45))    # Vila Nova on both sides
        beside = self.jpg(f"{OCTOBER}/b.jpg", at(3.05))     # 3 minutes after Bucuresti
        one_side = self.jpg(f"{OCTOBER}/c.jpg", at(1.2))
        far = self.jpg(f"{OCTOBER}/d.jpg", at(8))
        self.check({between: f"{OCTOBER}/Vila Nova/a.jpg",
                    beside: f"{OCTOBER}/Bucuresti/b.jpg"}, stays=[one_side, far])

    def test_two_places_minutes_away_do_not_decide(self):
        self.jpg(f"{OCTOBER}/Bucuresti/IMG_0091.jpg", at(0.2), FAR)
        self.check({}, stays=[self.jpg(f"{OCTOBER}/a.jpg", at(0.04))])

    def test_the_modification_date_of_a_picture_is_no_exact_date(self):
        self.jpg(f"{OCTOBER}/a.jpg", DAY)
        self.index()
        with Database(load_config(dest=self.dest).db_path) as db:
            row, = [r for r in db.all_media() if r["rel_path"] == f"{OCTOBER}/a.jpg"]
            db.set_columns(row["id"], taken_at_source="exif:DateTime")
        self.sort("--apply")
        self.assertEqual(self.moves(), {})

    def test_a_loose_video_with_gps_counts_as_a_place(self):
        video = self.mov(f"{OCTOBER}/IMG_0001.MOV", at(2), FAR)
        self.check({video: f"{OCTOBER}/Bucuresti/IMG_0001.MOV"},
                   stays=[self.jpg(f"{OCTOBER}/a.jpg", at(1))])

    def test_the_time_in_the_header_of_a_movie_is_no_exact_date(self):
        self.check({}, stays=[self.mov(f"{OCTOBER}/after movie.MOV", DAY, None, utc=True)])

    def test_film_scans_never_move(self):
        self.check({}, stays=[
            self.jpg(f"{OCTOBER}/00012.jpg", at(1), make="NORITSU KOKI", model="EZ Controller"),
            self.jpg(f"{OCTOBER}/00013.jpg", at(1), make="Plustek", model="OpticFilm")])

    def test_a_film_scan_does_not_follow_a_clip(self):
        scan = self.jpg(f"{OCTOBER}/A1.jpg", DAY, make="EPSON", model="Perfection V600")
        clip = self.mov(f"{OCTOBER}/A1.MOV", DAY)
        self.check({clip: f"{OCTOBER}/Vila Nova/A1.MOV"}, stays=[scan])

    def test_a_guess_is_no_evidence_for_the_next_one(self):
        first = self.jpg(f"{OCTOBER}/guess.jpg", at(1))
        self.check({first: f"{OCTOBER}/Vila Nova/guess.jpg"})
        # With another place now known for that day, the next one stays, although
        # the guess lies a minute away from it.
        self.jpg(f"{OCTOBER}/Bucuresti/IMG_0091.jpg", at(9), FAR)
        self.check({}, stays=[self.jpg(f"{OCTOBER}/next.jpg", at(1.01))])
        with Database(load_config(dest=self.dest).db_path) as db:
            row, = db.find_by_filename(["guess.jpg"])
        self.assertIsNone(row["lat"])


class SafetyTests(SortTestCase):
    def setUp(self):
        super().setUp()
        self.expected = {
            self.png(f"{OCTOBER}/IMG_0001.PNG"): f"{OCTOBER}/Screenshots/IMG_0001.PNG",
            self.mov(f"{OCTOBER}/IMG_0002.MOV"): f"{OCTOBER}/Vila Nova/IMG_0002.MOV",
            self.jpg(f"{OCTOBER}/IMG_0003.jpg", at(1)): f"{OCTOBER}/Vila Nova/IMG_0003.jpg",
            self.mov(f"{OCTOBER}/IMG_0004.MOV", gps=FAR, taken=at(24)):
                f"{OCTOBER}/Bucuresti/IMG_0004.MOV",
            self.png("2021/05_May/Vila Nova/IMG_0005.PNG", datetime(2021, 5, 9)):
                "2021/05_May/Screenshots/IMG_0005.PNG"}
        self.index()
        self.rows_before = self.rows()

    def test_undo_puts_everything_back(self):
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)
        self.assertFalse((self.dest / "2021/05_May/Vila Nova").exists())
        journal, = self.journals()
        now = self.files()
        self.sort("--undo", str(journal))
        self.assertEqual(self.files(), now)
        self.assertRegex(self.sort("--undo", str(journal), "--apply"), r"files moved +5\b")
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.rows(), self.rows_before)
        self.assertFalse((self.dest / OCTOBER / "Screenshots").exists())
        self.assertRegex(self.sort("--undo", str(journal), "--apply"), r"files moved +0\b")
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)

    def test_undo_leaves_alone_what_moved_again(self):
        self.sort("--apply")
        journal, = self.journals()
        with Database(load_config(dest=self.dest).db_path) as db:
            row, = db.find_by_filename(["IMG_0002.MOV"])
            os.rename(self.dest / row["rel_path"], self.dest / "elsewhere.MOV")
            db.set_columns(row["id"], rel_path="elsewhere.MOV")
        self.assertRegex(self.sort("--undo", str(journal), "--apply"), r"left alone +1\b")
        self.assertTrue((self.dest / "elsewhere.MOV").exists())

    def stop_at(self, target: str, count: int, *argv, after=False):
        """Run `sort` and break it off at the count-th call of `target`."""
        module, name = target.rsplit(".", 1)
        owner = {"os": os, "Database": Database}[module]
        real, calls = getattr(owner, name), []

        def stop(*args, **kwargs):
            calls.append(1)
            if len(calls) < count:
                return real(*args, **kwargs)
            if after:
                real(*args, **kwargs)
            raise KeyboardInterrupt
        with unittest.mock.patch.object(owner, name, stop):
            self.assertEqual(self.run_cli("sort", *argv)[0], 130)

    def test_a_run_that_stops_anywhere_is_continued(self):
        for target, after in (("os.rename", False), ("os.rename", True),
                              ("Database.set_columns", False), ("Database.set_columns", True)):
            for count in (1, 3, 5):
                with self.subTest(target=target, after=after, count=count):
                    self.stop_at(target, count, "--apply", after=after)
                    self.sort("--apply")
                    self.assertEqual(self.moves(), self.expected)
                    for journal in reversed(self.journals()):
                        self.sort("--undo", str(journal), "--apply")
                    self.assertEqual(self.files(), self.before)
                    self.assertEqual(self.rows(), self.rows_before)
                    shutil.rmtree(self.dest / ".ibackup" / "sort")

    def test_an_undo_that_stops_is_continued(self):
        for count in (1, 3, 5):
            with self.subTest(count=count):
                self.sort("--apply")
                journal, = self.journals()
                self.stop_at("Database.set_columns", count, "--undo", str(journal), "--apply")
                self.sort("--undo", str(journal), "--apply")
                self.assertEqual(self.files(), self.before)
                self.assertEqual(self.rows(), self.rows_before)
                shutil.rmtree(self.dest / ".ibackup" / "sort")

    def test_an_index_that_got_ahead_of_the_disk_is_put_back(self):
        # A power cut can lose the last renames after the index was saved.
        self.stop_at("Database.set_columns", 5, "--apply", after=True)
        old, new = f"{OCTOBER}/IMG_0002.MOV", f"{OCTOBER}/Vila Nova/IMG_0002.MOV"
        os.rename(self.dest / new, self.dest / old)
        self.assertEqual(self.run_cli("verify")[0], 1)
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)

    def test_a_power_cut_after_the_end_is_repaired_too(self):
        self.sort("--apply")
        old, new = f"{OCTOBER}/IMG_0002.MOV", f"{OCTOBER}/Vila Nova/IMG_0002.MOV"
        os.rename(self.dest / new, self.dest / old)     # the disk had not written it yet
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)

    def test_a_reindex_after_a_stop_does_not_block_the_next_run(self):
        self.stop_at("Database.set_columns", 3, "--apply")
        self.assertEqual(self.run_cli("reindex")[0], 0)
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)
        self.assertEqual(len(self.rows()), len(self.rows_before))

    def test_undo_works_with_a_rebuilt_index(self):
        self.sort("--apply")
        for name in ("index.db", "index.db-wal", "index.db-shm"):
            (self.dest / ".ibackup" / name).unlink(missing_ok=True)
        self.jpg("1999/01_January/first.jpg", seed="shifts the ids")
        self.assertEqual(self.run_cli("reindex")[0], 0)
        journal, = self.journals()
        self.assertRegex(self.sort("--undo", str(journal), "--apply"), r"files moved +5\b")
        now = self.files()
        now.pop("1999/01_January/first.jpg")
        self.assertEqual(now, self.before)

    def test_a_name_the_index_still_has_is_not_used(self):
        gone = self.jpg(f"{OCTOBER}/Vila Nova/IMG_0002.MOV", seed="gone")
        self.index()
        (self.dest / gone).unlink()
        self.sort("--apply")
        self.assertTrue((self.dest / OCTOBER / "Vila Nova" / "IMG_0002_2.MOV").exists())

    def test_a_dry_run_after_a_stop_changes_nothing(self):
        self.stop_at("Database.set_columns", 3, "--apply")
        now, rows = self.files(), self.rows()
        self.assertRegex(self.sort(), r"run that stopped +1\b")
        self.assertEqual((self.files(), self.rows()), (now, rows))

    def test_a_file_in_the_way_is_never_overwritten(self):
        real = sort._write_journal

        def appear(cfg, moves):
            self.jpg(f"{OCTOBER}/Vila Nova/IMG_0002.MOV", seed="in the way")
            return real(cfg, moves)
        with unittest.mock.patch.object(sort, "_write_journal", appear):
            out = self.sort("--apply", code=1)
        self.assertIn("already a file with that name", out)
        self.assertTrue((self.dest / OCTOBER / "IMG_0002.MOV").exists())
        self.assertIn(b"in the way",
                      (self.dest / OCTOBER / "Vila Nova" / "IMG_0002.MOV").read_bytes())

    def test_a_file_changed_since_it_was_indexed_stays(self):
        with (self.dest / OCTOBER / "IMG_0002.MOV").open("ab") as fh:
            fh.write(b"more")
        self.assertIn("not the file the index knows", self.sort("--apply", code=1))
        self.assertTrue((self.dest / OCTOBER / "IMG_0002.MOV").exists())

    def test_limit(self):
        self.sort("--apply", "--limit", "2")
        self.assertEqual(len(self.moves()), 2)
        self.sort("--apply")
        self.assertEqual(self.moves(), self.expected)

    def test_the_undo_list_is_complete_before_the_first_move(self):
        self.stop_at("os.rename", 1, "--apply")
        lines = self.journals()[0].read_text(encoding="utf-8").splitlines()
        got = {e["from"]["rel_path"]: e["to"]["rel_path"] for e in map(json.loads, lines)}
        self.assertEqual(got, self.expected)

    def test_sorted_files_are_locked_again(self):
        self.sort("--apply")
        for command in ("reorganize", "regeocode", "relocate", "reindex"):
            self.assertEqual(self.run_cli(command)[0], 0, command)
            self.assertEqual(self.moves(), self.expected, command)

    def test_a_lost_index_finds_the_screenshots(self):
        self.sort("--apply")
        for name in ("index.db", "index.db-wal", "index.db-shm"):
            (self.dest / ".ibackup" / name).unlink(missing_ok=True)
        self.run_cli("reindex")
        row, = [r for r in self.rows().values() if r["filename"] == "IMG_0001.PNG"]
        self.assertEqual((row["kind"], row["place"]), ("screenshot", None))

    def test_only_for_an_adopted_backup(self):
        dest = self.root / "own"
        self.assertEqual(cli.main(["--dest", str(dest), "init"]), 0)
        self.assertEqual(cli.main(["--dest", str(dest), "sort"]), 2)


class ImportTests(SortTestCase):
    """New files follow the same rules; the old ones are not touched by an import."""

    def copy_in(self, name: str, maker, *args, **kwargs):
        dest, self.dest = self.dest, self.src
        try:
            maker(name, *args, **kwargs)
        finally:
            self.dest = dest

    def test_new_files_follow_the_rules(self):
        loose = self.jpg(f"{OCTOBER}/OLD.jpg", at(1))
        self.index()
        self.copy_in("IMG_1001.PNG", self.png)
        self.copy_in("IMG_1002.PNG", self.png, comment=None)
        self.copy_in("IMG_1003.jpg", self.jpg, at(9), make=None, model=None)
        self.copy_in("IMG_1004.jpg", self.jpg, at(24 * 2))
        self.copy_in("IMG_1005.MOV", self.mov, at(1), (VILA_NOVA[0] + 0.012, VILA_NOVA[1]))
        self.assertEqual(self.import_new(), [
            f"{OCTOBER}/IMG_1002.PNG", f"{OCTOBER}/IMG_1004.jpg",
            f"{OCTOBER}/Screenshots/IMG_1001.PNG", f"{OCTOBER}/Vila Nova/IMG_1003.jpg",
            f"{OCTOBER}/Vila Nova/IMG_1005.MOV"])
        self.assertTrue((self.dest / loose).exists())
        first = self.files()
        for command in ("relocate", "reorganize", "regeocode"):
            self.assertEqual(self.run_cli(command)[0], 0, command)
            self.assertEqual(self.files(), first, command)

    def test_an_imported_clip_stays_locked_to_its_old_photo(self):
        self.jpg(f"{OCTOBER}/IMG_0001.jpg", at(1))
        self.index()
        shutil.copy2(self.dest / OCTOBER / "IMG_0001.jpg", self.src / "IMG_0001.jpg")
        self.copy_in("IMG_0001.MOV", self.mov, at(1), None)
        self.assertEqual(self.import_new(), [f"{OCTOBER}/IMG_0001.MOV"])
        self.sort("--apply")
        row, = [r for r in self.rows().values() if r["filename"] == "IMG_0001.MOV"]
        self.assertEqual(row["rel_path"], f"{OCTOBER}/Vila Nova/IMG_0001.MOV")
        self.assertEqual(row["place_source"], "adopted-photo")

    def test_png_without_label_or_date_is_said_and_stored_as_a_photo(self):
        self.copy_in("IMG_1001.PNG", self.png, None, None)
        code, out = self.run_cli("import", "--source", str(self.src))
        self.assertEqual(code, 0)
        self.assertIn("without the iPhone's screenshot label", out)
        row, = [r for r in self.rows().values() if r["filename"] == "IMG_1001.PNG"]
        self.assertEqual(row["kind"], "photo")

    def test_several_places_that_day_leave_a_new_photo_loose(self):
        self.jpg(f"{OCTOBER}/Bucuresti/IMG_0091.jpg", at(2), FAR)
        self.index()
        self.copy_in("IMG_1003.jpg", self.jpg, at(1))
        self.assertEqual(self.import_new(), [f"{OCTOBER}/IMG_1003.jpg"])


if __name__ == "__main__":
    unittest.main()
