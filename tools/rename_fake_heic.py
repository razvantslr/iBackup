"""Give files named .HEIC their real extension when they are JPG or PNG inside.

The iPhone writes some edited photos (IMG_E1234.HEIC) as JPG. For an adopted
iBackup backup: each such file is renamed in its folder and its row in the index
follows, so the file stays known and locked. The content is not touched, no file
is overwritten and nothing is deleted. Files that are really HEIC are only listed.

    python tools/rename_fake_heic.py D:\\poze\\backup_final
    python tools/rename_fake_heic.py D:\\poze\\backup_final --apply
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import os
import sqlite3
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ibackup import adopt, heic                    # noqa: E402
from ibackup.config import load_config             # noqa: E402
from ibackup.db import Database, is_foreign_index  # noqa: E402

REAL_EXT = {"jpeg": ".jpg", "png": ".png"}


def check(db: Database, root: Path, rel: str, new_rel: str) -> None:
    if (root / new_rel).exists() or db.rel_path_exists(new_rel):
        raise ValueError(f"{Path(new_rel).name} exists")
    if not db.rel_path_exists(rel):
        raise ValueError("it is not in the index")


def rename(db: Database, root: Path, rel: str, new_rel: str) -> None:
    """File and row together: both change or neither."""
    renamed = False
    try:
        db.conn.execute("UPDATE media SET rel_path = ?, filename = ? WHERE rel_path = ?",
                        (new_rel, Path(new_rel).name, rel))
        os.rename(root / rel, root / new_rel)
        renamed = True
        db.conn.commit()
    except BaseException:  # Ctrl+C too: closing the database would commit the row
        db.conn.rollback()
        if renamed:
            os.rename(root / new_rel, root / rel)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("backup", type=Path)
    parser.add_argument("--apply", action="store_true",
                        help="rename (default: only say what would happen)")
    args = parser.parse_args(argv)

    cfg = load_config(dest=args.backup)
    if not cfg.adopted or not cfg.db_path.is_file() or is_foreign_index(cfg.db_path):
        print(f"{args.backup} is not a backup that iBackup adopted; nothing was changed.")
        return 2

    log_path = cfg.log_dir / f"rename-heic-{datetime.now():%Y%m%d-%H%M%S}.log"
    counts = {"renamed" if args.apply else "to rename": 0, "left as they are": 0,
              "failed": 0}
    done = next(iter(counts))
    with log_path.open("w", encoding="utf-8") as log, Database(cfg.db_path) as db:
        def say(text: str) -> None:
            log.write(text + "\n")
            log.flush()
            print(text.encode(sys.stdout.encoding or "utf-8", "replace")
                  .decode(sys.stdout.encoding or "utf-8"))

        say(f"rename_fake_heic ({'APPLY' if args.apply else 'DRY RUN'}) {args.backup}")
        for rel in sorted(adopt.snapshot(cfg.dest)):
            path = cfg.dest / rel
            if path.suffix.lower() not in heic.HEIC_EXT:
                continue
            try:
                ext = REAL_EXT.get(heic.content_kind(path))
                if ext is None:
                    counts["left as they are"] += 1
                    say(f"  left      {rel}: not a JPG or PNG inside")
                    continue
                new_rel = str(Path(rel).with_suffix(ext)).replace("\\", "/")
                check(db, cfg.dest, rel, new_rel)
                if args.apply:
                    rename(db, cfg.dest, rel, new_rel)
            except (OSError, ValueError, sqlite3.Error) as exc:
                counts["failed"] += 1
                say(f"  FAILED    {rel}: {exc}")
                continue
            counts[done] += 1
            say(f"  {done:<9} {rel} -> {Path(new_rel).name}")
        say(", ".join(f"{name}: {count}" for name, count in counts.items()))
        if not args.apply:
            say("Nothing was changed. Run again with --apply to do it.")
    print(f"Log: {log_path}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
