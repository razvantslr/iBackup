"""Sorting the files that lie loose in the month folders of an adopted backup.

In order, for each of them:
  1. a screenshot goes into the Screenshots folder of its month;
  2. a Live Photo clip, or an edited copy, goes next to its photo;
  3. a file with GPS goes into the folder of its place;
  4. a file without GPS goes into the only place where files with GPS were taken
     that day; with several places, only when those closest in time agree.
Anything else stays where it is. Files in named folders never move, except
screenshots out of place folders. Film scans never move.

Every move is written to an undo list before the first one happens, so a run
that stops half-way is put in order by the next one, and a finished one can be
taken back.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath

from . import exif, organize, pipeline
from .config import Config
from .db import Database
from .geocode import Geocoder
from .hashing import partial_md5
from .mediameta import extract
from .reporter import Reporter
from .screenshot import BARE_PNG, IPHONE_LABEL
from .util import sanitize_component, unique_path

JOURNAL_DIR = "sort"
SCREENSHOT, PAIRED = "screenshot", "next to its photo or clip"
BY_GPS, SAME_DAY = "place from GPS", "the only place that day"
CLOSE = "several places that day, the closest in time agree"

# When a day has several places: all the evidence this close must agree, and it must
# lie on both sides, or one of it must be closer still.
CLOSE_IN_TIME = timedelta(minutes=30)
VERY_CLOSE = timedelta(minutes=5)
SAME_MOMENT = timedelta(seconds=3)
# The dates that say when it was taken. Not here: EXIF DateTime and the time in a
# movie's header, which an edit or an export sets anew.
EXACT = ("exif:DateTimeOriginal", "exif:DateTimeDigitized", "qt:creationdate", "qt:day")

SCANNERS = re.compile(r"noritsu|frontier|plustek|scan|epson|flextight|pakon|reflecta", re.IGNORECASE)
_IN_MONTH = re.compile(r"(\d{4})/(0[1-9]|1[0-2])_[^/]+/(?:(.+)/)?([^/]+)")


class File:
    """A row of the index, with what the rules need from it."""

    def __init__(self, row):
        self.row = row
        self.rel = row["rel_path"]
        match = _IN_MONTH.fullmatch(self.rel)
        self.month = (int(match[1]), int(match[2])) if match else None
        self.folder = (match[3] or "") if match else None    # "" = loose
        name = PurePosixPath(self.rel)
        self.stem = re.sub(r"^img_e(?=\d+$)", "img_", name.stem.lower())
        self.png = name.suffix.lower() == ".png"
        self.taken = (pipeline._parse_taken(row["taken_at"])
                      if row["taken_at_source"] in EXACT else None)
        self.gps = ((row["lat"], row["lon"]) if row["lat"] is not None
                    and row["gps_source"] not in (exif.ESTIMATED, "inferred") else None)
        self.place: str | None = None    # key of the place it proves
        self.unreadable = False

    def target_month(self) -> tuple[int, int]:
        """The month of its exact date; without one, the folder it lies in."""
        return (self.taken.year, self.taken.month) if self.taken else self.month

    def is_scan(self) -> bool:
        return bool(SCANNERS.search(f"{self.row['camera_make']} {self.row['camera_model']}"))


def place_key(name: str) -> str:
    return sanitize_component(name).lower()


class Days:
    """Where the files with GPS were taken, day by day."""

    def __init__(self, files):
        self.days: dict[date, list[tuple[datetime, str]]] = defaultdict(list)
        for f in files:
            if f.taken and f.place:
                self.days[f.taken.date()].append((f.taken, f.place))
        for seen in self.days.values():
            seen.sort()

    def place(self, taken: datetime) -> tuple[str | None, str]:
        """(place key, which rule gave it), or (None, why there is none)."""
        seen = self.days.get(taken.date())
        if not seen:
            return None, "no place known for that day"
        if len({key for _, key in seen}) == 1:
            return seen[0][1], SAME_DAY
        near = [(when, key) for when, key in seen if abs(when - taken) <= CLOSE_IN_TIME]
        if len({key for _, key in near}) == 1 and (
                near[0][0] <= taken <= near[-1][0]
                or min(abs(when - taken) for when, _ in near) <= VERY_CLOSE):
            return near[0][1], CLOSE
        return None, "several places that day"


@dataclass
class Move:
    file: File
    to: str
    rule: str
    new: dict       # the columns of its row that change


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    left: list[tuple[File, str]] = field(default_factory=list)


class Sorter:
    def __init__(self, cfg: Config, db: Database, geocoder: Geocoder, report: Reporter,
                 only_new: bool = False):
        """`only_new`: only what we imported ourselves, as after an import."""
        self.cfg, self.db, self.report, self.only_new = cfg, db, report, only_new
        self.files = [File(row) for row in db.all_media()]
        self.names = {place_key(name): name for name in db.place_names()}
        self._cells: dict = {}
        self._dirs: dict = {}
        for f in self.files:
            if f.gps is None:
                continue
            if self.in_place_folder(f):
                f.place = place_key(f.folder)
            else:
                cell = geocoder.cluster_key(*f.gps)
                if cell not in self._cells:
                    name, source = pipeline.resolve_place(cfg, db, geocoder, *f.gps)
                    # A name made of coordinates says two places differ, not more.
                    if source != "grid":
                        self.names.setdefault(place_key(name), name)
                    self._cells[cell] = place_key(name)
                f.place = self._cells[cell]

    def in_place_folder(self, f: File) -> bool:
        return bool(f.folder) and place_key(f.folder) in self.names

    # --- deciding ----------------------------------------------------------

    def plan(self) -> Plan:
        out = Plan()
        days = Days(self.files)
        twins = defaultdict(list)
        for f in self.files:
            if f.month:
                twins[f.month, f.stem].append(f)
        # A name the index knows is taken, also when its file is missing.
        taken = {str(self.cfg.dest / f.rel).lower() for f in self.files}
        done: set[int] = set()
        for n, f in enumerate(self.files, 1):
            self.report.progress(n, len(self.files), "looked at")
            if id(f) in done or not self._may_move(f):
                continue
            is_screenshot = self._is_screenshot(f)
            if f.unreadable:
                out.left.append((f, "cannot be read"))
                continue
            if f.folder and is_screenshot and f.reason != IPHONE_LABEL:
                continue    # out of a named folder only what the iPhone labelled
            if is_screenshot and self.cfg.screenshot_dir:
                self._move(out, f, self._screenshots(f), SCREENSHOT, taken,
                           kind="screenshot", place=None)
                continue
            if f.png and is_screenshot is None and f.gps is None:
                out.left.append((f, "PNG without the iPhone's screenshot label"))
                continue
            if f.folder:
                continue
            if f.is_scan():
                out.left.append((f, "film scan"))
                continue
            same_name = twins[f.month, f.stem]
            group = [f] + [g for g in same_name if g is not f and (
                _same_moment(f, g) if f.taken and g.taken else
                len(same_name) == 2 and self._could_be_pair(f, g))]
            group.sort(key=lambda g: (g.row["kind"] == "video", g.rel))
            folder, rule = self._folder_for(f, group, days)
            for g in group:
                if g.folder or id(g) in done or not self._may_move(g) or (
                        g is not f and (g.is_scan() or self._is_screenshot(g) is not False)):
                    continue
                done.add(id(g))
                if folder is None:
                    out.left.append((g, rule))
                    continue
                source = f"sort:{rule}"
                if (g.row["source_kind"] != pipeline.ADOPTED
                        and any(pipeline._is_locked(p.row) for p in group)):
                    source = pipeline.WITH_ADOPTED    # it stays with the old file
                self._move(out, g, folder, rule, taken, place=folder.name, place_source=source)
        return out

    def _may_move(self, f: File) -> bool:
        if f.month is None or f.row["kind"] not in ("photo", "video", "screenshot"):
            return False
        if self.only_new:
            return not f.folder and not pipeline._is_locked(f.row)
        return not f.folder or (f.row["kind"] != "video" and self.in_place_folder(f))

    def _is_screenshot(self, f: File) -> bool | None:
        """None: it could be one, but nothing in the file says so."""
        if f.row["kind"] == "video" or not self.cfg.detect_screenshots:
            return False
        if not hasattr(f, "reason"):
            meta = extract(self.cfg.dest / f.rel, logical_path=PurePosixPath(f.rel).name,
                           use_filename=False, use_mtime=False)
            f.reason, f.unreadable = meta.screenshot_reason, bool(meta.read_error)
        if f.png and f.reason in ("", BARE_PNG):
            return None
        return bool(f.reason)

    def _could_be_pair(self, f: File, g: File) -> bool:
        """A photo that lost its date and a clip: the only two of that name in that
        month. The name is all there is, so an event folder does not count."""
        return (f.target_month() == g.target_month()
                and (f.row["kind"] == "video") != (g.row["kind"] == "video")
                and (not g.folder or self.in_place_folder(g)))

    def _folder_for(self, f: File, group: list[File],
                    days: Days) -> tuple[PurePosixPath | None, str]:
        """The folder for the loose files of a group that belongs together."""
        named = {PurePosixPath(g.rel).parent for g in group if g.folder and g.taken and f.taken}
        if len(named) == 1:
            return named.pop(), PAIRED
        for g in group:
            if g.gps:
                if g.place not in self.names:
                    return None, "GPS, but no name known for the place"
                return self._place_dir(group, g.place), BY_GPS
        named = {PurePosixPath(g.rel).parent for g in group if self.in_place_folder(g)}
        if len(named) == 1:
            return named.pop(), PAIRED
        why = "no exact date"
        for g in group:
            if g.taken and self.cfg.infer_enabled:
                key, why = days.place(g.taken)
                if key in self.names:
                    return self._place_dir(group, key), why
                if key:
                    why = "no name known for the place of that day"
        return None, why

    def _place_dir(self, group: list[File], key: str) -> PurePosixPath:
        dated = next((g for g in group if g.taken), group[0])
        return self._dir(dated.target_month(), self.names[key], "photo")

    def _screenshots(self, f: File) -> PurePosixPath:
        return self._dir(f.target_month(), None, "screenshot")

    def _dir(self, month: tuple[int, int], place: str | None, kind: str) -> PurePosixPath:
        key = (month, place, kind)
        if key not in self._dirs:
            self._dirs[key] = organize.dest_dir(datetime(*month, 1), place, kind, self.cfg)
        return self._dirs[key]

    def _move(self, out: Plan, f: File, folder: PurePosixPath, rule: str,
              taken: set[str], **new) -> None:
        if folder == PurePosixPath(f.rel).parent:
            return
        path = unique_path(self.cfg.dest / folder / PurePosixPath(f.rel).name, taken)
        taken.add(str(path).lower())
        to = (folder / path.name).as_posix()
        out.moves.append(Move(f, to, rule, new | {"rel_path": to, "filename": path.name}))


def _same_moment(f: File, g: File) -> bool:
    return abs(f.taken - g.taken) <= SAME_MOMENT


# --- doing it ---------------------------------------------------------------

def sort(cfg: Config, db: Database, geocoder: Geocoder, report: Reporter, *,
         apply: bool, only_new: bool = False, limit: int | None = None) -> dict:
    """Plan the moves and, with `apply`, do them."""
    stats = {"put in order after a run that stopped": settle(cfg, db, report, apply)}
    plan = Sorter(cfg, db, geocoder, report, only_new).plan()
    moves = plan.moves if limit is None else plan.moves[:limit]
    for f, why in plan.left:
        report.detail(f"stays: {f.rel}: {why}")
    for move in moves:
        report.detail(f"{'moving' if apply else 'would move'}: {move.file.rel} -> {move.to} "
                      f"[{move.rule}]")
    failed: set[int] = set()
    if apply and moves:
        journal = _write_journal(cfg, moves)
        report.info(f"Undo list: {journal}")
        failed = _run(cfg, db, report, _read_journal(journal), "from", "to")
        _close_journal(db, journal)
    moved = [m for m in moves if m.file.row["id"] not in failed]
    rules = Counter(m.rule for m in moved)
    stats["moved"] = len(moved)
    stats |= {f"  {rule}": rules[rule]
              for rule in (SCREENSHOT, PAIRED, BY_GPS, SAME_DAY, CLOSE)}
    stats["of which into another month, by their date"] = sum(
        _IN_MONTH.fullmatch(m.to) is not None
        and m.to.split("/")[:2] != m.file.rel.split("/")[:2] for m in moved)
    stats["of which got a number, the name was taken"] = sum(
        PurePosixPath(m.to).name != PurePosixPath(m.file.rel).name for m in moved)
    stats["errors"] = len(failed)
    return stats | {f"stays: {why}": n for why, n in
                    sorted(Counter(why for _, why in plan.left).items())}


def undo(cfg: Config, db: Database, report: Reporter, journal: Path, apply: bool) -> dict:
    """Put the files of an undo list back where they were."""
    entries = _read_journal(journal)
    settle(cfg, db, report, apply)
    here = [e for e in entries if _row_at(db, e, "to")]
    failed: set[int] = set()
    if apply:
        with journal.open("a", encoding="utf-8") as fh:   # open again until it is done
            fh.write('{"undo": true}\n')
        failed = _run(cfg, db, report, here[::-1], "to", "from")
        _close_journal(db, journal)
    return {"moved": len(here) - len(failed), "errors": len(failed),
            "moved elsewhere since, left alone": len(entries) - len(here)}


COLUMNS = ("rel_path", "filename", "kind", "place", "place_source")


def _write_journal(cfg: Config, moves: list[Move]) -> Path:
    folder = cfg.internal_dir / JOURNAL_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = unique_path(folder / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl")
    temp = path.with_name(path.name + ".part")
    with temp.open("w", encoding="utf-8") as fh:
        for move in moves:
            row = move.file.row
            old = {name: row[name] for name in COLUMNS}
            fh.write(json.dumps({"id": row["id"], "size": row["size"],
                                 "partial_md5": row["partial_md5"], "from": old,
                                 "to": old | move.new}, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temp, path)
    return path


def _read_journal(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.startswith('{"id"')]


def _close_journal(db: Database, path: Path) -> None:
    db.make_durable()
    with path.open("a", encoding="utf-8") as fh:
        fh.write('\n{"done": true}\n')


def _is_open(path: Path) -> bool:
    with path.open(encoding="utf-8") as fh:
        last = None
        for last in fh:
            pass
    return last != '{"done": true}\n'


def _row_at(db: Database, entry: dict, side: str):
    """The row of this entry, if the index has it at that side of the move. An
    index that was rebuilt gave it another id."""
    rel = entry[side]["rel_path"]
    row = db.media_by_id(entry["id"])
    if row is not None and row["rel_path"] == rel:
        return row
    row = db.media_by_path(rel)
    return row if row is not None and _same_content(row, entry) else None


def _same_content(a, b) -> bool:
    return (a["size"], a["partial_md5"]) == (b["size"], b["partial_md5"])


def _run(cfg: Config, db: Database, report: Reporter, entries: list[dict],
         here: str, there: str) -> set[int]:
    """Move each file from `here` to `there`. Returns the ids that did not move."""
    failed: set[int] = set()
    emptied: set[Path] = set()
    for n, entry in enumerate(entries, 1):
        old = cfg.dest / entry[here]["rel_path"]
        new = cfg.dest / entry[there]["rel_path"]
        try:
            row = _row_at(db, entry, here)
            if row is None or old.stat().st_size != row["size"]:
                raise OSError("not the file the index knows")
            if new.exists() or db.rel_path_exists(entry[there]["rel_path"]):
                raise FileExistsError("there is already a file with that name")
            new.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old, new)
        except OSError as exc:
            failed.add(entry["id"])
            report.error(f"not moved: {entry[here]['rel_path']}: {exc}")
            continue
        db.set_columns(row["id"], **entry[there])
        db.conn.commit()
        emptied.add(old.parent)
        report.progress(n, len(entries), "moved")
    for folder in emptied:
        if folder.is_dir():
            pipeline._prune_empty(folder, cfg.dest)
    return failed


def settle(cfg: Config, db: Database, report: Reporter, apply: bool) -> int:
    """After a run that stopped: make the index say where each file really is.

    The last undo list is always looked at: a power cut can undo what the disk had
    not written yet, also after the run ended."""
    count = 0
    journals = sorted((cfg.internal_dir / JOURNAL_DIR).glob("*.jsonl"),
                      key=lambda path: path.stat().st_mtime_ns)
    for journal in journals:
        is_open = _is_open(journal)
        if not is_open and journal != journals[-1]:
            continue
        for entry in _read_journal(journal):
            for side, other in (("from", "to"), ("to", "from")):
                row = _row_at(db, entry, side)
                there = cfg.dest / entry[other]["rel_path"]
                if (row is None or (cfg.dest / row["rel_path"]).exists()
                        or not there.is_file() or there.stat().st_size != row["size"]
                        or partial_md5(there, row["size"], cfg.partial_chunk)
                        != row["partial_md5"]):
                    continue
                count += 1
                report.detail(f"the index had it at {row['rel_path']}, "
                              f"it is at {entry[other]['rel_path']}")
                if apply:
                    # A 'reindex' in between has added the file once more.
                    double = db.media_by_path(entry[other]["rel_path"])
                    if double is not None:
                        db.delete_media(double["id"])
                    db.set_columns(row["id"], **entry[other])
                break
        if apply and is_open:
            _close_journal(db, journal)
    return count
