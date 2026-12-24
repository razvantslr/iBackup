"""tools/rename_fake_heic.py on a small adopted backup."""
from __future__ import annotations

import io
import sqlite3
import unittest
import unittest.mock
from contextlib import redirect_stdout

from ibackup.config import load_config
from ibackup.db import Database
from tests.test_adopt import DAY, MAY, AdoptTestCase, write_heic, write_jpg
from tools import rename_fake_heic as tool


class RenameFakeHeicTests(AdoptTestCase):
    def setUp(self):
        super().setUp()
        self.may = self.dest / "2021" / "05_May"
        write_jpg(self.may / "IMG_E0500.HEIC", 21, MAY)
        write_jpg(self.may / "IMG_E0501.HEIC", 22, MAY)
        write_jpg(self.may / "IMG_E0501.jpg", 23, MAY)       # the name is taken
        write_heic(self.may / "IMG_0502.HEIC", 24, DAY)      # really HEIC
        self.adopt()
        self.before = self.files()

    def run_tool(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = tool.main([str(self.dest), *argv])
        return code, out.getvalue()

    def test_dry_run_changes_nothing(self):
        code, out = self.run_tool()
        self.assertEqual(code, 1)
        self.assertIn("to rename: 1, left as they are: 1, failed: 1", out)
        self.assertEqual(self.files(), self.before)

    def test_apply_renames_file_and_row_and_keeps_the_lock(self):
        code, out = self.run_tool("--apply")
        self.assertIn("renamed: 1, left as they are: 1, failed: 1", out)
        expected = dict(self.before)
        expected["2021/05_May/IMG_E0500.jpg"] = expected.pop("2021/05_May/IMG_E0500.HEIC")
        self.assertEqual(self.files(), expected)
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)
        code, out = self.run_cli("reindex")
        self.run_cli("reorganize")
        self.assertEqual(self.files(), expected)
        with Database(load_config(dest=self.dest).db_path) as db:
            self.assertEqual({r["rel_path"] for r in db.all_media()}, set(expected))

    def test_failed_rename_leaves_the_index_as_it_was(self):
        with unittest.mock.patch.object(tool.os, "rename", side_effect=PermissionError("in use")):
            code, out = self.run_tool("--apply")
        self.assertEqual(code, 1)
        self.assertEqual(self.files(), self.before)
        self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_interrupt_or_failed_commit_undoes_both(self):
        class Conn:
            """The real connection, with a commit that fails once."""
            def __init__(self, conn, error):
                self.conn, self.error = conn, error

            def commit(self):
                error, self.error = self.error, None
                if error:
                    raise error
                self.conn.commit()

            def __getattr__(self, name):
                return getattr(self.conn, name)

        rel = "2021/05_May/IMG_E0500.HEIC"
        for error in (sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()):
            with Database(load_config(dest=self.dest).db_path) as db:
                db.conn = Conn(db.conn, error)
                with self.assertRaises(type(error)):
                    tool.rename(db, self.dest, rel, rel.replace(".HEIC", ".jpg"))
            self.assertEqual(self.files(), self.before)
            self.assertEqual(self.run_cli("verify", "--deep")[0], 0)

    def test_dry_run_says_when_a_file_is_not_in_the_index(self):
        write_jpg(self.may / "IMG_E0503.HEIC", 25, MAY)
        self.assertIn("IMG_E0503.HEIC: it is not in the index", self.run_tool()[1])

    def test_refuses_a_backup_that_was_not_adopted(self):
        (self.dest / ".ibackup" / "config.toml").unlink()
        self.assertEqual(self.run_tool("--apply")[0], 2)
        self.assertEqual(self.files(), self.before)


if __name__ == "__main__":
    unittest.main()
