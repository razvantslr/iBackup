"""Tests for the two iPhone backends, driven by stand-in devices.

These cover everything around the transport - walking the camera roll, reading
ranges, staging a file, and running the whole import pipeline against a source
that is not a folder. They cannot confirm that pymobiledevice3 or the Windows
shell behave as assumed; that still needs a phone.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import os
import time
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ibackup import pipeline
from ibackup.config import Config
from ibackup.db import Database
from ibackup.geocode import Geocoder
from ibackup.reporter import Reporter
from ibackup.sources import afc as afc_module
from ibackup.sources import mtp as mtp_module
from ibackup.sources.base import SourceLost
from tests import fakes, synth

BARCELONA = (41.3901, 2.1701)
CITIES = [("Barcelona", "ES", 41.39, 2.17, 1620000)]


class PhoneTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.phone = self.root / "phone"
        self.dest = self.root / "backup"
        self.report = Reporter(quiet=True)
        self.cfg = Config(dest=self.dest, infer_enabled=False)

    def tearDown(self):
        self.report.close()
        self._tmp.cleanup()

    def populate_phone(self):
        """A small camera roll: a Live Photo pair, a plain photo, a screenshot."""
        dcim = self.phone / "DCIM" / "100APPLE"
        dcim.mkdir(parents=True)
        synth.write_photo(dcim / "IMG_0001.JPG", datetime(2025, 1, 14, 18, 0),
                          BARCELONA, payload=b"one" * 300)
        (dcim / "IMG_0002.HEIC").write_bytes(
            synth.build_heic(synth.build_exif(datetime(2025, 1, 14, 18, 5),
                                              BARCELONA)))
        (dcim / "IMG_0002.MOV").write_bytes(
            synth.build_mov("2025-01-14T18:05:00+0100", "+41.3901+002.1701/"))
        second = self.phone / "DCIM" / "101APPLE"
        second.mkdir(parents=True)
        synth.write_png(second / "IMG_0100.PNG")
        (second / "readme.txt").write_text("not media", encoding="utf-8")
        return dcim

    def import_from(self, source):
        with Database(self.cfg.db_path) as db:
            geo = Geocoder(CITIES)
            importer = pipeline.Importer(self.cfg, db, geo, self.report)
            stats = importer.import_source(source)
            rows = [dict(r) for r in db.all_media()]
        return stats, rows

    def rel_paths(self):
        return sorted(p.relative_to(self.dest).as_posix()
                      for p in self.dest.rglob("*")
                      if p.is_file() and ".ibackup" not in p.parts)


# --- AFC --------------------------------------------------------------------

class AfcSourceTests(PhoneTestCase):
    service_class = fakes.FakeAfcService

    def make_source(self, service=None, **kwargs):
        service = service or self.service_class(self.phone)
        with patch.object(afc_module, "_import_pymobiledevice3",
                          fakes.afc_import_hook(service)):
            source = afc_module.AfcSource(**kwargs)
        return source, service

    def test_walks_the_camera_roll(self):
        self.populate_phone()
        source, service = self.make_source()
        items = list(source.iter_items())

        names = sorted(i.name for i in items)
        self.assertEqual(names, ["IMG_0001.JPG", "IMG_0002.HEIC",
                                 "IMG_0002.MOV", "IMG_0100.PNG"])
        self.assertTrue(all(i.ref.startswith("/DCIM/") for i in items))
        self.assertTrue(all(i.kind == "afc" for i in items))
        self.assertTrue(all(i.size > 0 for i in items))
        # readme.txt is not media and never reaches the pipeline.
        self.assertNotIn("readme.txt", names)

    def test_the_device_name_reaches_the_label(self):
        self.populate_phone()
        source, _ = self.make_source()
        self.assertIn("Razvan's iPhone", source.label)

    def test_sizes_and_timestamps_are_carried_over(self):
        dcim = self.populate_phone()
        source, _ = self.make_source()
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        on_disk = dcim / "IMG_0001.JPG"
        self.assertEqual(item.size, on_disk.stat().st_size)
        self.assertAlmostEqual(item.mtime, on_disk.stat().st_mtime, places=0)

    def test_nanosecond_timestamps_are_converted(self):
        """Some AFC builds report mtime in nanoseconds."""
        self.populate_phone()
        source, service = self.make_source()
        real_stat = service.stat

        def nanosecond_stat(path):
            info = dict(real_stat(path))
            if info["st_ifmt"] == "S_IFREG":
                info["st_mtime"] = 1_700_000_000 * 1_000_000_000
            return info

        with patch.object(service, "stat", nanosecond_stat):
            item = next(iter(source.iter_items()))
        self.assertAlmostEqual(item.mtime, 1_700_000_000, places=0)

    def test_read_range_returns_the_right_bytes(self):
        dcim = self.populate_phone()
        source, service = self.make_source()
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        expected = (dcim / "IMG_0001.JPG").read_bytes()

        self.assertEqual(source.read_range(item, 0, 16), expected[:16])
        self.assertEqual(source.read_range(item, 10, 20), expected[10:30])
        self.assertGreater(service.calls["fseek"], 0)
        self.assertEqual(service.calls["get_file_contents"], 0)

    def test_a_device_without_seek_falls_back_to_whole_reads(self):
        dcim = self.populate_phone()
        service = fakes.FakeAfcServiceNoSeek(self.phone)
        source, _ = self.make_source(service)

        self.assertFalse(source.supports_random_read)
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        expected = (dcim / "IMG_0001.JPG").read_bytes()
        self.assertEqual(source.read_range(item, 4, 8), expected[4:12])

    def test_fetch_stages_the_file(self):
        dcim = self.populate_phone()
        source, _ = self.make_source()
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        staging = self.root / "staging"
        with source.localize(item, staging) as local:
            self.assertTrue(local.is_temp)
            self.assertEqual(local.path.read_bytes(),
                             (dcim / "IMG_0001.JPG").read_bytes())
            staged = local.path
        # Not claimed by the pipeline, so the staged copy is cleaned up.
        self.assertFalse(staged.exists())

    def test_no_device_raises_a_readable_error(self):
        with patch.object(afc_module, "_import_pymobiledevice3",
                          fakes.afc_import_hook(None)):
            with self.assertRaises(afc_module.AfcUnavailable) as ctx:
                afc_module.AfcSource()
        self.assertIn("Trust This Computer", str(ctx.exception))

    def test_missing_package_raises_a_readable_error(self):
        def explode():
            raise afc_module.AfcUnavailable(
                "pymobiledevice3 is not installed. Run: pip install pymobiledevice3")

        with patch.object(afc_module, "_import_pymobiledevice3", explode):
            with self.assertRaises(afc_module.AfcUnavailable) as ctx:
                afc_module.AfcSource()
        self.assertIn("pip install", str(ctx.exception))

    def test_an_unreadable_folder_does_not_stop_the_walk(self):
        self.populate_phone()
        source, service = self.make_source()
        real_listdir = service.listdir

        def flaky(path):
            if path.endswith("101APPLE"):
                raise OSError("device busy")
            return real_listdir(path)

        with patch.object(service, "listdir", flaky):
            names = sorted(i.name for i in source.iter_items())
        self.assertEqual(names, ["IMG_0001.JPG", "IMG_0002.HEIC", "IMG_0002.MOV"])
        self.assertEqual([path for path, _ in source.skipped], ["/DCIM/101APPLE"])


    # --- edited versions ---

    def edit(self, stem, *names, folder="100APPLE", data=b"edited"):
        where = (self.phone / "PhotoData" / "Mutations" / "DCIM" / folder / stem
                 / "Adjustments")
        where.mkdir(parents=True, exist_ok=True)
        for name in names:
            (where / name).write_bytes(data + stem.encode() + name.encode())
        return where

    def edits(self, **kwargs):
        source, _ = self.make_source(**kwargs)
        found = {i.name: i for i in source.iter_items() if i.edit_of}
        return found, source

    def test_edited_versions_come_with_their_original(self):
        self.populate_phone()
        self.edit("IMG_0001", "FullSizeRender.jpg", "Adjustments.plist",
                  "PenultimateFullSizeRender.jpg")
        self.edit("IMG_0002", "FullSizeRender.heic", "FullSizeRender.mov")
        self.edit("IMG_0100", "FullSizeRender.jpg", folder="101APPLE")
        found, source = self.edits()
        self.assertEqual(sorted(found), ["IMG_E0001.JPG", "IMG_E0002.HEIC",
                                         "IMG_E0002.MOV", "IMG_E0100.JPG"])
        item = found["IMG_E0001.JPG"]
        self.assertEqual((item.rel_dir, item.edit_of), ("/DCIM/100APPLE", "IMG_0001"))
        self.assertIn("FullSizeRender.jpg", item.ref)
        self.assertEqual(source.skipped, [])

    def test_the_still_of_an_edited_video_is_left_out(self):
        dcim = self.populate_phone()
        (dcim / "IMG_0003.MOV").write_bytes(synth.build_mov())
        self.edit("IMG_0003", "FullSizeRender.jpg", "FullSizeRender.mov")
        self.assertEqual(list(self.edits()[0]), ["IMG_E0003.MOV"])

    def test_an_edit_without_its_original_is_reported(self):
        self.populate_phone()
        self.edit("IMG_0777", "FullSizeRender.jpg")
        found, source = self.edits()
        self.assertEqual(found, {})
        self.assertIn("without its original", source.skipped[0][1])

    def test_a_folder_of_edits_that_cannot_be_read_is_reported(self):
        self.populate_phone()
        self.edit("IMG_0001", "FullSizeRender.jpg")
        source, service = self.make_source()
        real = service.listdir

        def flaky(path):
            if path == "/PhotoData/Mutations":
                raise OSError("device busy")
            return real(path)

        with patch.object(service, "listdir", flaky):
            items = list(source.iter_items())
        self.assertEqual(len(items), 4)
        self.assertEqual([p for p, _ in source.skipped], ["/PhotoData/Mutations"])

    def test_a_video_filter_leaves_edited_photos_out(self):
        self.populate_phone()
        self.edit("IMG_0002", "FullSizeRender.heic", "FullSizeRender.mov")
        self.edit("IMG_0001", "FullSizeRender.jpg", "FullSizeRender.mov")
        self.assertEqual(list(self.edits(accept_kinds={"video"})[0]), ["IMG_E0002.MOV"])
        self.cfg.kinds = ["video"]
        stats, rows = self.import_from(self.make_source(accept_kinds={"video"})[0])
        self.assertEqual(sorted(r["filename"] for r in rows),
                         ["IMG_0002.MOV", "IMG_E0002.MOV"])
        self.assertEqual(stats.source_skipped, 0)

    def test_an_edited_clip_is_kept_when_only_photos_are_left_out(self):
        self.populate_phone()
        self.edit("IMG_0002", "FullSizeRender.heic", "FullSizeRender.mov")
        self.cfg.kinds = ["video", "screenshot"]
        _, rows = self.import_from(self.make_source(accept_kinds={"video", "screenshot"})[0])
        self.assertEqual(sorted(r["filename"] for r in rows if r["kind"] == "video"),
                         ["IMG_0002.MOV", "IMG_E0002.MOV"])

    def test_an_empty_original_does_not_stop_the_import(self):
        dcim = self.populate_phone()
        (dcim / "IMG_0001.JPG").write_bytes(b"")
        self.edit("IMG_0001", "FullSizeRender.jpg")
        stats, rows = self.import_from(self.make_source()[0])
        self.assertEqual((stats.source_skipped, stats.errors, len(rows)), (2, 0, 3))

    def test_a_folder_with_files_and_a_subfolder_keeps_its_edits(self):
        dcim = self.populate_phone()
        synth.write_photo(dcim / "AAA" / "IMG_0050.JPG", datetime(2025, 1, 14), None)
        self.edit("IMG_0001", "FullSizeRender.jpg")
        _, rows = self.import_from(self.make_source()[0])
        self.assertIn("IMG_E0001.JPG", [r["filename"] for r in rows])

    def test_the_edit_of_a_numbered_original_gets_its_number(self):
        self.populate_phone()
        other = self.phone / "DCIM" / "102APPLE"
        synth.write_photo(other / "IMG_0001.JPG", datetime(2025, 1, 15), BARCELONA,
                          payload=b"other" * 90)
        self.edit("IMG_0001", "FullSizeRender.jpg", folder="102APPLE")
        _, rows = self.import_from(self.make_source()[0])
        names = {r["filename"]: r["taken_at"][:10] for r in rows}
        self.assertEqual((names["IMG_0001_2.JPG"], names["IMG_E0001_2.JPG"]),
                         ("2025-01-15", "2025-01-15"))

    def test_a_photo_from_before_1970_and_its_edit(self):
        dcim = self.populate_phone()
        synth.write_photo(dcim / "IMG_0009.JPG", datetime(1965, 5, 1, 12, 0), None)
        self.edit("IMG_0009", "FullSizeRender.jpg")
        stats, rows = self.import_from(self.make_source()[0])
        self.assertEqual(stats.errors, 0)
        self.assertIn("IMG_E0009.JPG", [r["filename"] for r in rows])

    def test_an_edit_made_again_comes_in_again_and_a_scan_copies_nothing(self):
        self.populate_phone()
        self.edit("IMG_0001", "FullSizeRender.jpg")
        self.import_from(self.make_source()[0])
        self.edit("IMG_0001", "FullSizeRender.jpg", data=b"edited once more")
        before = self.rel_paths()
        with Database(self.cfg.db_path) as db:
            stats = pipeline.Importer(self.cfg, db, Geocoder(CITIES), self.report,
                                      dry_run=True).import_source(self.make_source()[0])
        self.assertEqual((stats.imported, self.rel_paths()), (1, before))
        _, rows = self.import_from(self.make_source()[0])
        self.assertIn("IMG_E0001_2.JPG", [r["filename"] for r in rows])

    def test_the_edit_goes_next_to_its_original_with_its_date(self):
        self.populate_phone()
        where = self.edit("IMG_0001", "FullSizeRender.jpg")
        synth.write_photo(where / "FullSizeRender.jpg", datetime(2026, 9, 1), None)
        os.utime(where / "FullSizeRender.jpg", (1_790_000_000, 1_790_000_000))
        self.edit("IMG_0002", "FullSizeRender.heic", "FullSizeRender.mov")
        stats, rows = self.import_from(self.make_source()[0])
        by_name = {r["filename"]: r for r in rows}
        for name in ("IMG_0001.JPG", "IMG_0002.HEIC", "IMG_0002.MOV"):
            old, new = by_name[name], by_name[name.replace("IMG_", "IMG_E")]
            self.assertEqual(Path(new["rel_path"]).parent, Path(old["rel_path"]).parent)
            self.assertEqual(new["taken_at"], by_name[name.replace("MOV", "HEIC")]["taken_at"])
            self.assertEqual(new["place"], "Barcelona")
        taken = datetime(2025, 1, 14, 18, 0)
        file = self.dest / by_name["IMG_E0001.JPG"]["rel_path"]
        self.assertEqual(file.stat().st_mtime, taken.timestamp())
        self.assertEqual((stats.edits, stats.errors), (3, 0))

        again, rows_again = self.import_from(self.make_source()[0])
        self.assertEqual((again.imported, len(rows_again)), (0, len(rows)))

    def test_an_edited_screenshot_stays_a_screenshot(self):
        self.populate_phone()
        self.edit("IMG_0100", "FullSizeRender.jpg", folder="101APPLE")
        _, rows = self.import_from(self.make_source()[0])
        old, new = (next(r for r in rows if r["filename"] == n)
                    for n in ("IMG_0100.PNG", "IMG_E0100.JPG"))
        self.assertEqual((new["kind"], Path(new["rel_path"]).parent),
                         ("screenshot", Path(old["rel_path"]).parent))

    def test_an_edit_waits_when_its_original_fails(self):
        self.populate_phone()
        self.edit("IMG_0001", "FullSizeRender.jpg")
        source, service = self.make_source()
        real = source._fetch

        def failing(item, target):
            if item.name == "IMG_0001.JPG":
                raise IOError("cable")
            real(item, target)

        with patch.object(source, "_fetch", failing):
            stats, rows = self.import_from(source)
        self.assertEqual(stats.errors, 1)
        self.assertNotIn("IMG_E0001.JPG", [r["filename"] for r in rows])
        _, rows = self.import_from(self.make_source()[0])
        self.assertIn("IMG_E0001.JPG", [r["filename"] for r in rows])


class AsyncAfcSourceTests(AfcSourceTests):
    """The same behaviour with the async calls of pymobiledevice3 8 and later."""
    service_class = fakes.FakeAsyncAfcService
    test_nanosecond_timestamps_are_converted = None  # its patch calls stat directly

    def test_the_phone_is_answered_while_nobody_calls(self):
        self.populate_phone()
        source, service = self.make_source()
        next(iter(source.iter_items()))
        before = service.heartbeats
        time.sleep(0.3)   # a photo being converted
        self.assertGreater(service.heartbeats, before + 3)
        self.assertEqual(len(service.loops), 1)

        thread = source._run._thread
        source.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(service.calls["aclose"], 1)

    def test_errors_of_a_call_reach_the_caller(self):
        self.populate_phone()
        source, _ = self.make_source()

        async def times_out():
            raise TimeoutError("the phone did not answer")

        with self.assertRaisesRegex(TimeoutError, "did not answer"):
            source._run(times_out)

    def test_slow_call_is_waited_for(self):
        source, _ = self.make_source()

        async def slow():
            await asyncio.sleep(0.8)
            return "done"

        self.assertEqual(source._run(slow), "done")

    def test_phone_that_never_answers_ends_the_wait(self):
        self.populate_phone()
        source, service = self.make_source()
        service.silent = True
        with patch.object(afc_module, "ANSWER_SECONDS", 0.6):
            with self.assertRaisesRegex(SourceLost, "did not answer"):
                list(source.iter_items())
        started = time.monotonic()
        with self.assertRaises(SourceLost):   # the next calls do not wait again
            list(source.iter_items())
        source.close()
        self.assertLess(time.monotonic() - started, 0.5)

    def test_answer_arriving_as_the_wait_ends_is_kept(self):
        source, _ = self.make_source()

        class Late(concurrent.futures.Future):
            def result(self, timeout=None):
                if not self.done():
                    self.set_result("late")
                    raise TimeoutError
                return super().result(timeout)

        def late(coro, loop):
            coro.close()
            return Late()

        waiting = asyncio.Future(loop=source._run._loop)
        with patch.object(asyncio, "run_coroutine_threadsafe", late):
            self.assertEqual(source._run(lambda: waiting), "late")
        source.close()


class AfcImportTests(PhoneTestCase):
    service_class = fakes.FakeAfcService

    """The whole pipeline, against a source that is not a folder."""

    def make_source(self):
        service = self.service_class(self.phone)
        with patch.object(afc_module, "_import_pymobiledevice3",
                          fakes.afc_import_hook(service)):
            return afc_module.AfcSource(), service

    def test_import_from_the_phone(self):
        self.populate_phone()
        source, service = self.make_source()
        stats, rows = self.import_from(source)

        self.assertEqual(stats.imported, 4)
        self.assertEqual(stats.errors, 0)
        paths = self.rel_paths()
        for expected in ("2025/01_ianuarie/Barcelona/IMG_0001.JPG",
                         "2025/01_ianuarie/Barcelona/IMG_0002.HEIC",
                         "2025/01_ianuarie/Barcelona/IMG_0002.MOV"):
            self.assertIn(expected, paths)
        shot = [r for r in rows if r["kind"] == "screenshot"]
        self.assertEqual(len(shot), 1)
        self.assertTrue(shot[0]["rel_path"].startswith("Screenshots/"))
        # The Live Photo pair stayed together under one group.
        groups = {r["group_key"] for r in rows if r["group_key"]}
        self.assertEqual(len(groups), 1)
        self.assertTrue(all(r["source_kind"] == "afc" for r in rows))

    def test_a_photo_without_exif_keeps_the_phone_date(self):
        dcim = self.phone / "DCIM" / "100APPLE"
        photo = synth.write_photo(dcim / "IMG_0003.JPG", payload=b"three" * 300)
        stamp = datetime(2019, 7, 12, 12, 0).timestamp()
        os.utime(photo, (stamp, stamp))
        source, _ = self.make_source()
        self.import_from(source)

        self.assertEqual(self.rel_paths(),
                         ["2019/07_iulie/Fara_locatie/IMG_0003.JPG"])

    def test_a_backup_under_a_screenshot_folder_does_not_flag_phone_photos(self):
        self.dest = self.root / "Screenshot Backup" / "Photos"
        self.cfg = Config(dest=self.dest, infer_enabled=False)
        dcim = self.phone / "DCIM" / "100APPLE"
        synth.write_photo(dcim / "IMG_0001.JPG", datetime(2025, 1, 14, 18, 0),
                          BARCELONA, payload=b"one" * 300)
        source, _ = self.make_source()
        _, rows = self.import_from(source)

        self.assertEqual(rows[0]["kind"], "photo")
        self.assertEqual(self.rel_paths(),
                         ["2025/01_ianuarie/Barcelona/IMG_0001.JPG"])

    def test_staging_is_emptied_and_files_are_moved_not_copied(self):
        self.populate_phone()
        source, _ = self.make_source()
        self.import_from(source)
        self.assertEqual(list(self.cfg.staging_dir.iterdir()), [])
        self.assertEqual(list(self.dest.rglob("*.part")), [])

    def test_duplicates_are_found_without_downloading(self):
        """The point of AFC: 128 KB of reads decides it, not the whole file."""
        self.populate_phone()
        source, _ = self.make_source()
        self.import_from(source)

        cfg = Config(dest=self.dest, infer_enabled=False, use_source_cache=False)
        source, service = self.make_source()
        service.calls.clear()
        with Database(cfg.db_path) as db:
            importer = pipeline.Importer(cfg, db, Geocoder(CITIES), self.report)
            stats = importer.import_source(source)

        self.assertEqual(stats.duplicates, 4)
        self.assertEqual(stats.imported, 0)
        self.assertEqual(service.calls["get_file_contents"], 0)
        self.assertGreater(service.calls["fread"], 0)

    def test_a_file_vanishing_mid_run_is_reported_not_fatal(self):
        dcim = self.populate_phone()
        source, service = self.make_source()
        real_open = service.fopen

        def vanish(path, mode="r"):
            if path.endswith("IMG_0001.JPG"):
                raise OSError("file no longer available")
            return real_open(path, mode)

        with patch.object(service, "fopen", vanish):
            stats, rows = self.import_from(source)

        self.assertEqual(stats.errors, 1)
        self.assertEqual(stats.imported, 3)
        self.assertNotIn("IMG_0001.JPG", {r["filename"] for r in rows})


class AsyncAfcImportTests(AfcImportTests):
    service_class = fakes.FakeAsyncAfcService

    def test_a_file_cut_short_is_an_error_not_a_copy(self):
        self.populate_phone()
        source, service = self.make_source()
        real_fread, big = service.fread, afc_module.CHUNK

        with patch.object(afc_module, "CHUNK", 100):
            def cut(handle, size):
                service.calls["cut"] += size == 100
                return b"" if size == 100 and service.calls["cut"] == 3 \
                    else real_fread(handle, size)

            with patch.object(service, "fread", cut):
                stats, rows = self.import_from(source)
        self.assertEqual(big, 4 * 1024 * 1024)
        self.assertEqual((stats.errors, stats.imported), (1, 3))

    def test_a_file_that_grew_is_an_error_not_a_copy(self):
        dcim = self.populate_phone()
        source, service = self.make_source()
        real_fetch = source._fetch

        def grow_then_fetch(item, target):
            if item.name == "IMG_0001.JPG":
                with (dcim / item.name).open("ab") as f:
                    f.write(b"more")
            real_fetch(item, target)

        with patch.object(source, "_fetch", grow_then_fetch):
            stats, rows = self.import_from(source)
        self.assertEqual((stats.errors, stats.imported), (1, 3))
        self.assertNotIn("IMG_0001.JPG", {r["filename"] for r in rows})

    def test_unplugged_phone_is_an_error_and_the_next_run_continues(self):
        for call, which in (("stat", 0), ("stat", 3), ("listdir", 0),
                            ("listdir", 2), ("fopen", 1), ("fread", 3)):
            with self.subTest(call=call, which=which):
                self.tearDown()
                self.setUp()
                self.populate_phone()
                source, service = self.make_source()
                service.unplug_at = (call, which)
                stats, _ = self.import_from(source)
                self.assertTrue(service.unplugged)
                self.assertGreaterEqual(stats.errors, 1)
                self.assertLess(stats.imported, 4)
                for handle in service._handles.values():
                    handle.close()

                source, _ = self.make_source()
                again, rows = self.import_from(source)
                self.assertEqual(again.errors, 0)
                self.assertEqual(stats.imported + again.imported, 4)

    def test_unreadable_camera_roll_is_an_error(self):
        source, service = self.make_source()   # no /DCIM at all
        stats, _ = self.import_from(source)
        self.assertEqual(stats.errors, 1)


# --- MTP --------------------------------------------------------------------

class MtpSourceTests(PhoneTestCase):
    def make_source(self, copy_timeout=2.0, **kwargs):
        shell = fakes.FakeShell(self.phone, **kwargs)
        with patch.object(mtp_module, "_import_win32", fakes.mtp_import_hook(shell)):
            source = mtp_module.MtpSource(copy_timeout=copy_timeout)
        return source, shell

    def test_finds_the_phone_among_the_drives(self):
        self.populate_phone()
        source, _ = self.make_source()
        self.assertIn("Apple iPhone", source.label)

    def test_walks_the_camera_roll(self):
        self.populate_phone()
        source, _ = self.make_source()
        items = list(source.iter_items())
        names = sorted(i.name for i in items)
        self.assertEqual(names, ["IMG_0001.JPG", "IMG_0002.HEIC",
                                 "IMG_0002.MOV", "IMG_0100.PNG"])
        self.assertTrue(all(i.kind == "mtp" for i in items))
        self.assertTrue(all(i.size > 0 for i in items))

    def test_mtp_cannot_read_partially(self):
        """Which is why every file has to be fetched before it can be judged."""
        self.populate_phone()
        source, _ = self.make_source()
        self.assertFalse(source.supports_random_read)

    def test_copyhere_staging_round_trip(self):
        dcim = self.populate_phone()
        source, shell = self.make_source()
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        staging = self.root / "staging"
        with source.localize(item, staging) as local:
            self.assertEqual(local.path.read_bytes(),
                             (dcim / "IMG_0001.JPG").read_bytes())
        self.assertEqual(shell.copies, 1)
        # The per-item scratch folder is cleaned up behind us.
        leftovers = [p for p in staging.iterdir()] if staging.is_dir() else []
        self.assertEqual(leftovers, [])

    def test_a_copy_that_never_arrives_times_out(self):
        self.populate_phone()
        source, _ = self.make_source(copy_timeout=0.5, refuse_copies=True)
        item = next(i for i in source.iter_items() if i.name == "IMG_0001.JPG")
        with self.assertRaises(TimeoutError):
            with source.localize(item, self.root / "staging"):
                pass

    def test_no_device_raises_a_readable_error(self):
        shell = fakes.FakeShell(self.phone, device_name="Local Disk (C:)")
        with patch.object(mtp_module, "_import_win32", fakes.mtp_import_hook(shell)):
            with self.assertRaises(mtp_module.MtpUnavailable):
                mtp_module.MtpSource(device_name="Nokia 3310")

    def test_import_from_the_phone(self):
        self.populate_phone()
        source, _ = self.make_source()
        stats, rows = self.import_from(source)

        self.assertEqual(stats.imported, 4)
        self.assertEqual(stats.errors, 0)
        self.assertIn("2025/01_ianuarie/Barcelona/IMG_0001.JPG", self.rel_paths())
        self.assertTrue(all(r["source_kind"] == "mtp" for r in rows))
        self.assertEqual(list(self.cfg.staging_dir.iterdir()), [])

    def test_a_second_run_finds_duplicates(self):
        self.populate_phone()
        source, _ = self.make_source()
        self.import_from(source)
        source, _ = self.make_source()
        stats, rows = self.import_from(source)
        self.assertEqual(stats.imported, 0)
        self.assertEqual(stats.duplicates, 4)
        self.assertEqual(len(rows), 4)


if __name__ == "__main__":
    unittest.main()
