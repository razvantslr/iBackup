"""Turning metadata into a path on the SSD: year / month / place / file."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import PurePosixPath

from .config import Config
from .util import month_folder, sanitize_component, sanitize_filename

NO_DATE_FOLDER = "fara_data"


def place_folder(place: str | None, cfg: Config) -> str:
    if not place:
        if not cfg.unknown_place:
            return ""
        return sanitize_component(cfg.unknown_place, fallback="Fara_locatie")
    return sanitize_component(place, fallback=cfg.unknown_place)


def target_filename(name: str, taken_at: datetime | None, cfg: Config,
                    stem_override: str | None = None) -> str:
    """The final filename. By default we keep the name the camera gave it."""
    clean = sanitize_filename(name)
    if stem_override:
        ext = clean[clean.rfind("."):] if "." in clean else ""
        return f"{stem_override}{ext}"
    if cfg.rename_with_timestamp and taken_at is not None:
        prefix = taken_at.strftime("%Y%m%d_%H%M%S")
        if clean.startswith(prefix):
            return clean
        return f"{prefix}_{clean}"
    return clean


def date_parts(taken_at: datetime | None, cfg: Config) -> list[str]:
    """The time half of a path: ['2025', '01_ianuarie'], or the no-date folder."""
    if taken_at is None:
        return [NO_DATE_FOLDER]
    return [f"{taken_at.year:04d}", month_folder(taken_at.month, cfg.language,
                                                   cfg.capitalize_months)]


def dest_dir(taken_at: datetime | None, place: str | None, kind: str,
             cfg: Config) -> PurePosixPath:
    """The folder, relative to the backup root, where a file belongs.

    Screenshots are filed by kind rather than by place: they almost never carry
    GPS, so they would all pile up in the "no location" folder, and a name like
    `Barcelona` answers a different question than `Screenshots` does.
    """
    if kind == "screenshot" and cfg.screenshot_dir:
        spec = cfg.screenshot_dir
        if spec.startswith("./"):
            # "./Screenshots" keeps them inside the month, next to the places.
            leaf = sanitize_component(spec[2:], fallback="Screenshots")
            return PurePosixPath(*date_parts(taken_at, cfg), leaf)
        root = sanitize_component(spec, fallback="Screenshots")
        return PurePosixPath(root, *date_parts(taken_at, cfg))

    parts = date_parts(taken_at, cfg)
    folder = place_folder(place, cfg)
    if folder:
        parts.append(_folder_in_use(parts, folder, cfg) if cfg.adopted else folder)
    if kind == "video" and cfg.video_subdir:
        parts.append(sanitize_component(cfg.video_subdir, fallback="Video"))
    return PurePosixPath(*parts)


def _folder_in_use(month: list[str], folder: str, cfg: Config) -> str:
    """The other tool wrote `Vila Nova` where we write `Vila_Nova`: use its
    folder when this month has one, and the spelling of the other months for a
    new one."""
    base = cfg.dest.joinpath(*month)
    if (base / folder).is_dir():
        return folder
    for entry in sorted(base.iterdir()) if base.is_dir() else ():
        if (entry.is_dir()
                and sanitize_component(entry.name).lower() == folder.lower()):
            return entry.name
    if folder.startswith(("GPS_", "_")):
        return folder
    ours = folder.replace("_", " ")
    used = Counter(entry.name for entry in cfg.dest.glob("[12][0-9][0-9][0-9]/[01][0-9]_*/*/")
                   if sanitize_component(entry.name).lower() == folder.lower()
                   and (entry.name == ours or entry.name.lower() != ours.lower()))
    return max(used, key=lambda name: (used[name], name == ours), default=ours)


def dest_relpath(name: str, taken_at: datetime | None, place: str | None,
                 kind: str, cfg: Config, stem_override: str | None = None) -> PurePosixPath:
    return dest_dir(taken_at, place, kind, cfg) / target_filename(
        name, taken_at, cfg, stem_override
    )
