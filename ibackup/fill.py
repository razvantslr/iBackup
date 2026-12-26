"""Writing an estimated date and position into adopted JPGs that have none.

The estimates come as a CSV with the columns file, day_time, day_from, lat, lon
and gps_from (other columns are ignored). An exact date or position is never
replaced; what is written is marked, so an exact date can replace it later.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import exif, exifcopy
from .config import Config
from .db import Database
from .hashing import partial_md5, partial_md5_from_reader
from .heic import Refused
from .mediameta import extract
from .pipeline import ADOPTED, FOLDER_DATE, NOT_EXACT, remember_original
from .reporter import Reporter
from .util import GB, free_space, human_size

COLUMNS = {"file", "day_time", "day_from", "lat", "lon", "gps_from"}


@dataclass
class Estimate:
    rel: str
    taken: datetime | None
    gps: tuple[float, float] | None
    how: str


def read_list(path: Path) -> list[Estimate]:
    """Every line of the list that has something to write. Raises ValueError."""
    out, seen = [], set()
    with Path(path).open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = COLUMNS - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path} has no column {', '.join(sorted(missing))}")
        for line in reader:
            try:
                if line["file"].lower() in seen:
                    raise ValueError("listed twice")
                seen.add(line["file"].lower())
                taken = (datetime.strptime(line["day_time"], "%Y-%m-%d %H:%M:%S")
                         if line["day_time"] else None)
                gps = ((float(line["lat"]), float(line["lon"]))
                       if line["lat"] or line["lon"] else None)
                if gps and not (abs(gps[0]) <= 90 and abs(gps[1]) <= 180 and any(gps)):
                    raise ValueError(f"no such position: {gps}")
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"{path}, line {reader.line_num}: {exc}") from None
            if taken or gps:
                out.append(Estimate(line["file"], taken, gps,
                                    _how(taken and line["day_from"], gps and line["gps_from"])))
    return out


def _how(date_from, gps_from) -> str:
    return ", ".join(f"{what} from {source}" for what, source in
                     (("date", date_from), ("GPS", gps_from)) if source)


def _plan(row, new: Estimate) -> tuple[Estimate | None, str]:
    """What this photo still needs, or why it gets nothing."""
    if row is None:
        return None, "not in the backup"
    if (row["source_kind"] != ADOPTED or row["kind"] != "photo"
            or PurePosixPath(new.rel).suffix.lower() not in (".jpg", ".jpeg")):
        return None, "not a JPG from the old backup"
    if row["taken_at_source"] not in NOT_EXACT:
        return None, "has a date"
    if new.taken and f"{new.taken:%Y-%m}" != (row["taken_at"] or "")[:7]:
        return None, "estimated in another month than its folder"
    old_taken = (datetime.fromisoformat(row["taken_at"])
                 if row["taken_at_source"] == exif.ESTIMATED else None)
    old_gps = (row["lat"], row["lon"]) if row["lat"] is not None else None
    if (old_taken or not new.taken) and (old_gps or not new.gps):
        return None, "already filled in"
    how = new.how
    if old_taken or old_gps:
        new_from = new.how.rsplit(" from ", 1)[-1]
        how = _how("an earlier list" if old_taken else new_from,
                   "an earlier list" if old_gps else new_from)
    return Estimate(new.rel, old_taken or new.taken, old_gps or new.gps, how), ""


def fill(cfg: Config, db: Database, report: Reporter, estimates: list[Estimate],
         aside: Path, apply: bool, limit: int | None = None) -> dict:
    """Write the estimates; without `apply` only count them."""
    rows = {row["rel_path"]: row for row in db.all_media()}
    stats = {"in the list": len(estimates), "date and GPS": 0, "only the date": 0,
             "only GPS": 0, "errors": 0}
    skipped: dict[str, int] = {}
    todo, size = [], 0
    for new in estimates:
        if limit is not None and len(todo) >= limit:
            break
        need, why = _plan(rows.get(new.rel), new)
        if need is not None:
            try:
                data = (cfg.dest / new.rel).read_bytes()
                if (exifcopy.insert_point(data)[1]
                        and exifcopy.without_estimate(data) is None):
                    need, why = None, "has EXIF of its own"
                else:
                    _check_known(cfg, rows[new.rel], data, aside)
            except (Refused, OSError) as exc:
                stats["errors"] += 1
                report.error(f"cannot be filled in: {new.rel}: {exc}")
                continue
        if need is None:
            skipped[why] = skipped.get(why, 0) + 1
            report.detail(f"skipped: {new.rel}: {why}")
            continue
        todo.append(need)
        size += rows[new.rel]["size"]

    free = free_space(aside)
    report.info(f"Photos to fill in: {len(todo)}. Their copies in {aside} take "
                f"{human_size(size)}; free there: {human_size(free)}.")
    if apply and todo and free - size < max(0.0, cfg.min_free_gb) * GB:
        raise ValueError(f"not enough free space for the copies in {aside}; "
                         f"nothing was changed.")
    for done, need in enumerate(todo, 1):
        if apply:
            try:
                _fill_one(cfg, db, rows[need.rel], need, aside)
            except (Refused, OSError) as exc:
                stats["errors"] += 1
                report.error(f"not filled in: {need.rel}: {exc}")
                continue
        stats["date and GPS" if need.taken and need.gps
              else "only the date" if need.taken else "only GPS"] += 1
        report.detail(f"{'filled in' if apply else 'would fill in'}: {need.rel}: "
                      f"{need.taken or '-'}, {need.gps or '-'} ({need.how})")
        report.progress(done, len(todo), "photos")
    return stats | {f"skipped, {why}": n for why, n in sorted(skipped.items())}


def _check_known(cfg: Config, row, data: bytes, aside: Path) -> None:
    """Refuse a file that is not the one in the index. After a run that stopped
    before the index was saved, the file has an estimate the index does not know;
    then the original inside it must be the indexed one, or the one in `aside`."""
    original = exifcopy.without_estimate(data)
    for content in (data, original):
        if content is not None and len(content) == row["size"] and row["partial_md5"] == \
                partial_md5_from_reader(lambda at, n: content[at:at + n], len(content),
                                        cfg.partial_chunk):
            return
    kept = aside / row["rel_path"]
    if original is None or not kept.is_file() or kept.read_bytes() != original:
        raise Refused("changed since it was indexed")


def _fill_one(cfg: Config, db: Database, row, need: Estimate, aside: Path) -> None:
    jpg = cfg.dest / need.rel
    if free_space(cfg.dest) < max(0.0, cfg.min_free_gb) * GB + 2 * row["size"]:
        raise Refused("not enough free space")
    if not _holds(jpg, need):   # it does when a run stopped before the index was updated
        _check_known(cfg, row, jpg.read_bytes(), aside)
        jpg.with_name(jpg.name + exifcopy.TMP_SUFFIX).unlink(missing_ok=True)
        exifcopy.add_estimate(str(jpg), need.taken, need.gps, need.how,
                              str(aside / need.rel))
        if not _holds(jpg, need):
            raise Refused("the new EXIF does not read back")
    remember_original(db, row, aside / need.rel, cfg.partial_chunk)
    size = jpg.stat().st_size
    lat, lon = need.gps or (None, None)
    db.update_content(
        int(row["id"]), size=size, partial_md5=partial_md5(jpg, size, cfg.partial_chunk),
        taken_at=need.taken.isoformat() if need.taken else row["taken_at"],
        taken_at_source=exif.ESTIMATED if need.taken else FOLDER_DATE,
        lat=lat, lon=lon, gps_source=exif.ESTIMATED if need.gps else "")
    db.conn.commit()


def _holds(jpg: Path, need: Estimate) -> bool:
    """Whether the file already has exactly this estimate."""
    with jpg.open("rb") as fh:
        if exifcopy.without_estimate(fh.read()) is None:
            return False
    meta = extract(jpg, use_filename=False, use_mtime=False, detect_screenshots=False)
    if meta.taken_at != need.taken or meta.has_gps != (need.gps is not None):
        return False
    return need.gps is None or max(abs(meta.lat - need.gps[0]),
                                   abs(meta.lon - need.gps[1])) < 1e-6
