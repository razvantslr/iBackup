"""The SQLite index that remembers what is already in the backup.

The database is the source of truth for deduplication and for knowing where
each file ended up. It lives in <backup>/.ibackup/index.db, so it travels with
the SSD. If it is ever lost, `reindex` rebuilds it from the files on disk.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_info (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    id              INTEGER PRIMARY KEY,
    size            INTEGER NOT NULL,
    partial_md5     TEXT    NOT NULL,
    full_md5        TEXT,
    rel_path        TEXT    NOT NULL UNIQUE,
    filename        TEXT    NOT NULL,
    kind            TEXT    NOT NULL,
    taken_at        TEXT,
    taken_at_source TEXT,
    lat             REAL,
    lon             REAL,
    gps_source      TEXT,
    place           TEXT,
    place_source    TEXT,
    camera_make     TEXT,
    camera_model    TEXT,
    group_key       TEXT,
    companion_of    INTEGER,
    source_kind     TEXT,
    source_ref      TEXT,
    source_name     TEXT,
    imported_at     TEXT,
    run_id          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_media_fingerprint ON media(size, partial_md5);
CREATE INDEX IF NOT EXISTS idx_media_taken       ON media(taken_at);
CREATE INDEX IF NOT EXISTS idx_media_place       ON media(place);
CREATE INDEX IF NOT EXISTS idx_media_group       ON media(group_key);

CREATE TABLE IF NOT EXISTS duplicates (
    id               INTEGER PRIMARY KEY,
    run_id           INTEGER,
    source_kind      TEXT,
    source_ref       TEXT,
    source_name      TEXT,
    size             INTEGER,
    partial_md5      TEXT,
    matched_media_id INTEGER,
    seen_at          TEXT
);

-- The HEIC files a converted JPG (or an already converted one) stands for, and
-- the JPGs as they were before a date was written into them (BEFORE_DATE).
CREATE TABLE IF NOT EXISTS heic_origins (
    size        INTEGER NOT NULL,
    partial_md5 TEXT    NOT NULL,
    full_md5    TEXT    NOT NULL,
    media_id    INTEGER NOT NULL,
    source_ref  TEXT,
    PRIMARY KEY (size, partial_md5, full_md5)
);

CREATE INDEX IF NOT EXISTS idx_media_filename    ON media(filename COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS source_cache (
    source_kind TEXT    NOT NULL,
    source_ref  TEXT    NOT NULL,
    size        INTEGER NOT NULL,
    mtime       REAL    NOT NULL,
    partial_md5 TEXT    NOT NULL,
    media_id    INTEGER,
    seen_at     TEXT,
    PRIMARY KEY (source_kind, source_ref)
);

CREATE TABLE IF NOT EXISTS place_cache (
    lat    REAL NOT NULL,
    lon    REAL NOT NULL,
    place  TEXT NOT NULL,
    source TEXT,
    PRIMARY KEY (lat, lon)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    started_at  TEXT,
    finished_at TEXT,
    source      TEXT,
    dest        TEXT,
    mode        TEXT,
    stats_json  TEXT
);

CREATE TABLE IF NOT EXISTS errors (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER,
    source_ref TEXT,
    message    TEXT,
    at         TEXT
);
"""


BEFORE_DATE = "before-date"   # heic_origins.source_ref of a JPG that got a date
OLD_INDEX = "old-index"   # place_cache.source of the names `adopt` brought over


@contextmanager
def _temporary_copy(path: Path):
    """A connection to a copy of `path` and its -wal: opening a WAL database in
    place writes a -shm file even read-only."""
    with tempfile.TemporaryDirectory(prefix="ibackup-check-") as tmp:
        copy = Path(tmp) / "index.db"
        shutil.copyfile(path, copy)
        wal = path.with_name(path.name + "-wal")
        if wal.is_file():
            shutil.copyfile(wal, Path(tmp) / "index.db-wal")
        conn = sqlite3.connect(str(copy))
        try:
            yield conn
        finally:
            conn.close()


def table_names(path: Path) -> set[str] | None:
    """The tables of a database, or None if it cannot be read as one."""
    with _temporary_copy(Path(path)) as conn:
        try:
            return {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")}
        except sqlite3.DatabaseError:
            return None


def is_foreign_index(path: Path) -> bool:
    """True if `path` is a database that another tool made (tables, no
    schema_info), or a file that cannot be read as a database."""
    path = Path(path)
    if not path.is_file():
        return False
    names = table_names(path)
    return names is None or (bool(names) and "schema_info" not in names)


def is_old_tool_index(path: Path) -> bool:
    """True if `path` is the index of the old tool, the one `adopt` knows."""
    path = Path(path)
    return path.is_file() and "media_index" in (table_names(path) or ())


def old_locations(path: Path) -> list[tuple[float, float, str]]:
    """(lat, lon, city) from the old tool's location_cache, if it has one."""
    with _temporary_copy(Path(path)) as conn:
        try:
            return [(lat, lon, city) for lat, lon, city in conn.execute(
                "SELECT lat_r, lon_r, city FROM location_cache")
                if city and isinstance(lat, float) and isinstance(lon, float)]
        except sqlite3.DatabaseError:
            return []


def _now() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT OR REPLACE INTO schema_info(key, value) VALUES ('version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self.conn.commit()

    def mark_indexed(self) -> None:
        self.conn.execute("INSERT OR REPLACE INTO schema_info(key, value)"
                          " VALUES ('indexed', '1')")

    def is_indexed(self) -> bool:
        """Whether a reindex has gone through the whole backup with this index."""
        return self.conn.execute(
            "SELECT 1 FROM schema_info WHERE key = 'indexed'").fetchone() is not None

    def close(self) -> None:
        try:
            self.conn.commit()
        finally:
            self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def transaction(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # --- runs --------------------------------------------------------------

    def start_run(self, source: str, dest: str, mode: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs(started_at, source, dest, mode) VALUES (?, ?, ?, ?)",
            (_now(), source, dest, mode),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict) -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at = ?, stats_json = ? WHERE id = ?",
            (_now(), json.dumps(stats, ensure_ascii=False), run_id),
        )
        self.conn.commit()

    def log_error(self, run_id: int | None, source_ref: str, message: str) -> None:
        self.conn.execute(
            "INSERT INTO errors(run_id, source_ref, message, at) VALUES (?, ?, ?, ?)",
            (run_id, source_ref, message[:2000], _now()),
        )

    # --- deduplication -----------------------------------------------------

    def find_by_fingerprint(self, size: int, partial_md5: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM media WHERE size = ? AND partial_md5 = ?",
            (size, partial_md5),
        ))

    def find_by_heic(self, size: int, partial_md5: str) -> list[sqlite3.Row]:
        """The JPGs that stand for a HEIC with this fingerprint."""
        return list(self.conn.execute(
            "SELECT media.*, heic_origins.full_md5 AS heic_md5,"
            " heic_origins.source_ref AS heic_ref FROM heic_origins"
            " JOIN media ON media.id = heic_origins.media_id"
            " WHERE heic_origins.size = ? AND heic_origins.partial_md5 = ?",
            (size, partial_md5),
        ))

    def add_heic_origin(self, size: int, partial_md5: str, full_md5: str,
                        media_id: int, source_ref: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO heic_origins(size, partial_md5, full_md5,"
            " media_id, source_ref) VALUES (?, ?, ?, ?, ?)",
            (size, partial_md5, full_md5, media_id, source_ref),
        )

    def find_by_filename(self, names: list[str]) -> list[sqlite3.Row]:
        """Rows with one of these file names, letter case ignored."""
        marks = ", ".join("?" for _ in names)
        return list(self.conn.execute(
            f"SELECT * FROM media WHERE filename COLLATE NOCASE IN ({marks})"
            " ORDER BY rel_path", names,
        ))

    def set_full_md5(self, media_id: int, full_md5: str) -> None:
        self.conn.execute("UPDATE media SET full_md5 = ? WHERE id = ?", (full_md5, media_id))

    def record_duplicate(self, run_id: int | None, item, matched_id: int,
                         size: int, partial_md5: str) -> None:
        self.conn.execute(
            "INSERT INTO duplicates(run_id, source_kind, source_ref, source_name,"
            " size, partial_md5, matched_media_id, seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, item.kind, item.ref, item.name, size, partial_md5,
             matched_id, _now()),
        )

    # --- insert / update ---------------------------------------------------

    def insert_media(self, **kw) -> int:
        columns = (
            "size", "partial_md5", "full_md5", "rel_path", "filename", "kind",
            "taken_at", "taken_at_source", "lat", "lon", "gps_source", "place",
            "place_source", "camera_make", "camera_model", "group_key",
            "companion_of", "source_kind", "source_ref", "source_name",
            "imported_at", "run_id",
        )
        values = [kw.get(col) for col in columns]
        placeholders = ", ".join("?" for _ in columns)
        cur = self.conn.execute(
            f"INSERT INTO media({', '.join(columns)}) VALUES ({placeholders})",
            values,
        )
        return int(cur.lastrowid)

    def update_location(self, media_id: int, *, place: str, place_source: str,
                        lat: float | None, lon: float | None,
                        gps_source: str, rel_path: str) -> None:
        self.conn.execute(
            "UPDATE media SET place = ?, place_source = ?, lat = ?, lon = ?,"
            " gps_source = ?, rel_path = ? WHERE id = ?",
            (place, place_source, lat, lon, gps_source, rel_path, media_id),
        )

    def undated_adopted(self) -> tuple[int, int]:
        """(count, bytes) of the adopted JPGs without an exact date."""
        return tuple(self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM media WHERE source_kind = 'adopted'"
            " AND taken_at_source IN ('folder', 'estimated')"
            " AND (filename LIKE '%.jpg' OR filename LIKE '%.jpeg')").fetchone())

    def update_content(self, media_id: int, *, size: int, partial_md5: str,
                       taken_at: str, taken_at_source: str, lat: float | None,
                       lon: float | None, gps_source: str) -> None:
        """The file got its EXIF back: new fingerprint, date and coordinates."""
        self.conn.execute(
            "UPDATE media SET size = ?, partial_md5 = ?, full_md5 = NULL, taken_at = ?,"
            " taken_at_source = ?, lat = ?, lon = ?, gps_source = ? WHERE id = ?",
            (size, partial_md5, taken_at, taken_at_source, lat, lon, gps_source, media_id))

    def set_rel_path(self, media_id: int, rel_path: str) -> None:
        self.conn.execute("UPDATE media SET rel_path = ? WHERE id = ?",
                          (rel_path, media_id))

    def media_by_path(self, rel_path: str):
        return self.conn.execute(
            "SELECT * FROM media WHERE rel_path = ?", (rel_path,)).fetchone()

    def make_durable(self) -> None:
        """Commit, and wait until it is on the disk: a commit alone can still be
        lost in a power cut (synchronous=NORMAL)."""
        self.conn.commit()
        self.conn.execute("PRAGMA wal_checkpoint(FULL)").fetchall()

    def set_columns(self, media_id: int, **values) -> None:
        self.conn.execute(
            f"UPDATE media SET {', '.join(f'{name} = ?' for name in values)} WHERE id = ?",
            (*values.values(), media_id))

    def rel_path_exists(self, rel_path: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM media WHERE rel_path = ? LIMIT 1", (rel_path,)
        ).fetchone()
        return row is not None

    def delete_media(self, media_id: int) -> None:
        self.conn.execute("DELETE FROM media WHERE id = ?", (media_id,))

    # --- source fingerprint cache ------------------------------------------

    def cached_source(self, source_kind: str, source_ref: str,
                      size: int, mtime: float):
        """What we learned last time about this exact source file.

        Matching on size AND mtime is the rsync heuristic: cheap, and wrong only
        if a file changed while keeping both. --no-cache bypasses it. The stored
        media_id records the decision we reached, so a re-run of the same folder
        does not have to read the file again to reach it a second time.
        """
        return self.conn.execute(
            "SELECT partial_md5, media_id FROM source_cache WHERE source_kind = ?"
            " AND source_ref = ? AND size = ? AND mtime = ?",
            (source_kind, source_ref, size, mtime),
        ).fetchone()

    def cache_source(self, source_kind: str, source_ref: str, size: int,
                     mtime: float, partial_md5: str,
                     media_id: int | None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO source_cache(source_kind, source_ref, size,"
            " mtime, partial_md5, media_id, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (source_kind, source_ref, size, mtime, partial_md5, media_id, _now()),
        )

    def media_by_id(self, media_id: int):
        return self.conn.execute(
            "SELECT * FROM media WHERE id = ?", (media_id,)
        ).fetchone()

    # --- geocoding cache ---------------------------------------------------

    def cached_place(self, lat: float, lon: float):
        row = self.conn.execute(
            "SELECT place, source FROM place_cache WHERE lat = ? AND lon = ?",
            (lat, lon),
        ).fetchone()
        return (row["place"], row["source"]) if row else None

    def clear_place_cache(self) -> None:
        """Drop the cached lookups; used when the geocoding settings change.
        The names an adopted backup already uses for its folders stay."""
        self.conn.execute("DELETE FROM place_cache WHERE source != ?", (OLD_INDEX,))

    def cache_place(self, lat: float, lon: float, place: str, source: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO place_cache(lat, lon, place, source)"
            " VALUES (?, ?, ?, ?)",
            (lat, lon, place, source),
        )

    def place_names(self) -> list[str]:
        """The places we have a name for, not only coordinates."""
        return [row[0] for row in self.conn.execute(
            "SELECT DISTINCT place FROM place_cache WHERE source != 'grid'")]

    def old_places(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT lat, lon, place FROM place_cache WHERE source = ?", (OLD_INDEX,)))

    # --- queries used when guessing a location -----------------------------

    def media_without_place(self, unknown_place: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM media WHERE lat IS NULL AND taken_at IS NOT NULL"
            " AND (place = ? OR place IS NULL) ORDER BY taken_at",
            (unknown_place,),
        ))

    def nearest_located_in_time(self, taken_at: str, window_hours: float):
        """The closest photo in time with GPS and a place, within the window."""
        try:
            pivot = datetime.fromisoformat(taken_at)
        except ValueError:
            return None
        delta = timedelta(hours=window_hours)
        # A folder's date is the first of its month, an estimate can be hours off.
        exact = " AND COALESCE(taken_at_source, '') NOT IN ('folder', 'estimated')"
        low, high = (pivot - delta).isoformat(), (pivot + delta).isoformat()
        before = self.conn.execute(
            "SELECT * FROM media WHERE lat IS NOT NULL AND taken_at IS NOT NULL"
            f" AND place != ''{exact} AND taken_at BETWEEN ? AND ?"
            " ORDER BY taken_at DESC LIMIT 1",
            (low, taken_at),
        ).fetchone()
        after = self.conn.execute(
            "SELECT * FROM media WHERE lat IS NOT NULL AND taken_at IS NOT NULL"
            f" AND place != ''{exact} AND taken_at BETWEEN ? AND ?"
            " ORDER BY taken_at ASC LIMIT 1",
            (taken_at, high),
        ).fetchone()
        best, best_gap = None, None
        for row in (before, after):
            if row is None:
                continue
            try:
                gap = abs((datetime.fromisoformat(row["taken_at"]) - pivot).total_seconds())
            except ValueError:
                continue
            if best_gap is None or gap < best_gap:
                best, best_gap = row, gap
        return best

    def group_members(self, group_key: str) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM media WHERE group_key = ?", (group_key,)
        ))

    # --- reporting ---------------------------------------------------------

    def all_media(self):
        return self.conn.execute("SELECT * FROM media ORDER BY rel_path")

    def iter_media(self, batch: int = 500):
        """Walk every row without holding the whole table in memory.

        Paging by id rather than streaming one cursor means the caller can
        update rows as it goes - which reorganize and regeocode both do - since
        an update never moves a row's id.
        """
        last_id = 0
        while True:
            rows = list(self.conn.execute(
                "SELECT * FROM media WHERE id > ? ORDER BY id LIMIT ?",
                (last_id, batch),
            ))
            if not rows:
                return
            yield from rows
            last_id = int(rows[-1]["id"])

    def count_media(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM media").fetchone()[0])

    def stats(self) -> dict:
        cur = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes,"
            " SUM(CASE WHEN kind = 'photo' THEN 1 ELSE 0 END) AS photos,"
            " SUM(CASE WHEN kind = 'video' THEN 1 ELSE 0 END) AS videos,"
            " SUM(CASE WHEN kind = 'screenshot' THEN 1 ELSE 0 END) AS screenshots,"
            " SUM(CASE WHEN lat IS NOT NULL THEN 1 ELSE 0 END) AS with_gps,"
            " MIN(taken_at) AS first_taken, MAX(taken_at) AS last_taken"
            " FROM media"
        ).fetchone()
        out = dict(cur)
        out["places"] = [
            dict(row) for row in self.conn.execute(
                # Screenshots are filed by kind, so their place column is
                # meaningless and would distort the tally.
                "SELECT place, COUNT(*) AS n FROM media WHERE place IS NOT NULL"
                " AND kind != 'screenshot' GROUP BY place ORDER BY n DESC LIMIT 20"
            )
        ]
        out["years"] = [
            dict(row) for row in self.conn.execute(
                "SELECT substr(taken_at, 1, 4) AS year, COUNT(*) AS n FROM media"
                " WHERE taken_at IS NOT NULL GROUP BY year ORDER BY year"
            )
        ]
        out["duplicates_seen"] = int(
            self.conn.execute("SELECT COUNT(*) FROM duplicates").fetchone()[0]
        )
        return out
