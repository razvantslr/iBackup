"""Taking over a backup that another tool made, without moving any of its files.

The other tool's `.ibackup` folder is renamed to `.ibackup-v0` and kept whole;
a new config and index are written next to it, and every file already there is
indexed as locked. Undo: delete the new `.ibackup`, rename `.ibackup-v0` back.
"""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from . import organize, pipeline
from .config import INTERNAL_DIR, OLD_INTERNAL_DIR, Config, write_default_config
from .db import OLD_INDEX, Database, is_foreign_index, is_old_tool_index, old_locations
from .geocode import Geocoder
from .reporter import Reporter


def settings_for(dest: Path) -> Config:
    """The layout the old tool used: 05_May, no folder for unknown places,
    screenshots among the photos, no HEIC and no .aae."""
    return replace(Config(dest=dest), adopted=True, language="en", capitalize_months=True,
                   unknown_place="", screenshot_dir="", heic_to_jpg=True,
                   include_sidecars=False)


def check(cfg: Config) -> bool:
    """True for a fresh adoption, False to continue an interrupted one.
    Raises ValueError when there is nothing to adopt or it is not safe."""
    old = cfg.dest / OLD_INTERNAL_DIR
    if is_foreign_index(cfg.db_path):
        if old.exists():
            raise ValueError(f"{old} already exists, and {cfg.db_path} is damaged or "
                             f"made by another tool; nothing was changed.")
        if not is_old_tool_index(cfg.db_path):
            raise ValueError(f"{cfg.db_path} is damaged, or made by a tool that "
                             f"'adopt' does not know; nothing was changed.")
        return True
    if not is_old_tool_index(old / cfg.db_path.name):
        raise ValueError(f"No other tool's index in {cfg.internal_dir}: nothing to "
                         f"adopt. For a new backup use 'init'.")
    if cfg.config_path.exists() and not cfg.adopted:
        raise ValueError(f"{cfg.config_path} is not the config of an adopted "
                         f"backup; nothing was changed.")
    return False


def snapshot(dest: Path) -> dict[str, tuple[int, int]]:
    """rel path -> (size, mtime) of every file outside the index folders."""
    def fail(exc: OSError) -> None:
        raise exc

    out = {}
    for dirpath, dirnames, filenames in os.walk(dest, onerror=fail):
        if Path(dirpath) == dest:
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in (INTERNAL_DIR, OLD_INTERNAL_DIR)]
        for name in filenames:
            full = os.path.join(dirpath, name)
            stat = os.stat(full)
            out[os.path.relpath(full, dest).replace("\\", "/")] = (
                stat.st_size, stat.st_mtime_ns)
    return out


def rename_old_index(cfg: Config) -> None:
    os.rename(cfg.internal_dir, cfg.dest / OLD_INTERNAL_DIR)


def take_over(cfg: Config, geocoder: Geocoder, report: Reporter,
              before: dict[str, tuple[int, int]]) -> dict:
    """Index the files as locked, then check that none of them changed."""
    write_default_config(cfg)
    with Database(cfg.db_path) as db:
        # The old tool's place names, so new photos go into its folders.
        places = old_locations(cfg.dest / OLD_INTERNAL_DIR / cfg.db_path.name)
        for lat, lon, city in places:
            key = geocoder.cluster_key(lat, lon)
            db.cache_place(key[0], key[1], organize.place_folder(city, cfg), OLD_INDEX)
        db.conn.commit()
        found = pipeline.reindex(cfg, db, geocoder, report)
        indexed = {row["rel_path"] for row in db.all_media()}
    after = snapshot(cfg.dest)
    changed = sorted(rel for rel in before.keys() | after.keys()
                     if before.get(rel) != after.get(rel))
    missing = sorted(after.keys() - indexed)
    for rel in changed:
        report.error(f"changed while adopting: {rel}")
    for rel in missing:
        report.warn(f"not indexed: {rel}")
    return {"files in the backup": len(after), "indexed and locked": len(indexed),
            "not indexed": len(missing), "unreadable": found["unreadable"],
            "place names kept": len(places),
            "changed while adopting": len(changed)}
