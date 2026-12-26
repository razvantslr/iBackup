# iBackup

Back up photos from an iPhone (or from old backup folders) onto an SSD, sorted
into `year / month / location`, without duplicates, with a SQLite index that
remembers everything.

```
E:\Backup\Photos\
  2025\
    01_ianuarie\
      Barcelona\
        IMG_0001.HEIC
        IMG_0001.MOV      <- Live Photo, kept next to its still
      Fara_locatie\
  2024\
    08_august\
      Bucuresti\
  Screenshots\
    2025\01_ianuarie\
  .ibackup\
    index.db              <- the index; it travels with the SSD
    config.toml
    logs\
```

Month folders are Romanian by default (`language = "ro"`); pass `--language en`
or edit the config for English ones.

## Requirements

- Python 3.11 or newer. **No required dependencies** - the core is stdlib only.
- For the iPhone, one of:
  - `pip install pymobiledevice3` — recommended (AFC), plus the **Apple Devices**
    app from the Microsoft Store (or iTunes) for the USB driver;
  - `pip install pywin32` — the MTP route, which works with the driver Windows
    already ships.
- To store HEIC photos as JPG: `pip install pillow pillow-heif`.

## Quick start

```bash
python -m ibackup --dest E:/Backup/Photos init
python -m ibackup --dest E:/Backup/Photos devices
python -m ibackup --dest E:/Backup/Photos scan --source D:/OldPhotos
python -m ibackup --dest E:/Backup/Photos import --source D:/OldPhotos
python -m ibackup --dest E:/Backup/Photos import --source iphone
python -m ibackup --dest E:/Backup/Photos status
```

After `init` the path is stored in `config.toml`, so from elsewhere you can pass
`--config E:/Backup/Photos/.ibackup/config.toml` instead of `--dest`.

## Commands

| Command | What it does |
|---|---|
| `init` | Create the structure, `config.toml` and an empty index. |
| `adopt` | Take over a backup made by another tool, without moving its files. |
| `scan --source X` | Dry run: say what would be copied; copies nothing, only writes a log. |
| `import --source X` | Copy for real. `X` = a folder, `iphone`, `iphone:afc`, `iphone:mtp`. |
| `devices` | Which ways of reaching the phone are available right now. |
| `status` | What the backup holds: by year, by location, how much space. |
| `verify [--deep]` | Check the files on the SSD against the index. |
| `relocate` | Run the location guessing on its own. |
| `sort` | Move the loose files of an adopted backup into the folders of their place. |
| `reorganize` | Re-apply the layout rules to the whole backup after a config change. |
| `regeocode` | Recompute the locations from the stored coordinates after a geocoding change. |
| `reindex` | Rebuild the index from the existing files (if `index.db` is lost). |
| `geonames --download` | Install the full place dataset for geocoding. |

Useful `import` options: `--dry-run`, `--limit N`, `--verbose`, `--no-infer`,
`--strict-dedup`, `--no-cache`, `--language en`, `--radius-km 10`,
`--only`/`--include`/`--exclude` followed by any of
`photo screenshot video sidecar`.

## How it works

**1. The fingerprint.** For every file we compute `size + MD5(first 64 KB + last
64 KB)`. It is cheap, and over AFC it can be computed by reading only 128 KB from
the phone, so a duplicate is recognised without downloading the photo.

**2. Deduplication.** The fingerprint is looked up in the index. When the file is
already on this machine (a folder source), a match is confirmed with a full MD5
before we call it a duplicate, so a fingerprint collision can never make us drop
a photo. For the iPhone that confirmation would mean downloading the file just to
learn we already have it, so by default size + partial MD5 is trusted there;
`--strict-dedup` turns confirmation on for the phone too.

**3. The source cache.** What we learned about a source file - its fingerprint
and the decision we reached - is remembered against its path, size and mtime.
Re-running the same folder then costs a directory walk and one `stat` per file,
with no reads at all. `--no-cache` forces a re-read.

**4. The date.** In order of trust: EXIF `DateTimeOriginal` → `DateTimeDigitized`
→ EXIF `DateTime` → `GPSDateStamp` → for video, `com.apple.quicktime.creationdate`
or the `©day` atom (both carry a UTC offset, so they give the true local time) →
`mvhd` → a date in the filename (`IMG_20190712_183042`,
`Screenshot 2023-05-01 at 12.33.44`, `IMG-20190712-WA0001`) → the file's
modification time. Whichever source won is stored in the index, so you can tell
how confident any photo's placement is.

**5. The location.** GPS coordinates from EXIF (or ISO 6709 from video) are
rounded to about a kilometre and looked up in a city database. Among the cities
within the radius (25 km by default) the **largest** one wins - which is why a
photo taken in Badalona lands in `Barcelona` instead of a folder of its own. With
no city in range the folder becomes `GPS_44.4N_26.1E`. With no GPS at all:
`Fara_locatie`.

**6. Guessed locations.** At the end, photos left in `Fara_locatie` take the
location of the nearest photo in time that does have GPS (±3 hours by default)
and are moved there. Only files currently in `Fara_locatie` are moved, so this
can never disturb a placement based on real coordinates. Turn it off with
`--no-infer`.

**7. Screenshots** are filed by kind rather than place - they carry no GPS and
would otherwise fill the no-location folder. A file is a screenshot if it carries
the iPhone's label (EXIF UserComment `Screenshot`), if its name or folder says so, if its EXIF `Software` tag says so, or if it is a PNG with no
EXIF date, no GPS and no camera name. `--verbose` prints which rule fired.

**8. Writing.** A temporary `.part` file → verification (size + fingerprint) →
atomic rename. An interruption leaves no half-written files, and the original's
modification time is preserved. Copying stops with a clear message before the
drive fills up (`safety.min_free_gb`, default 1 GB).

## What it does not do

- **It never deletes anything**, on the phone or in the source folders.
- It does not modify files - they are copied byte for byte, unless you turn on
  `heic_to_jpg`, which stores a JPG instead of the HEIC.
- It sends nothing over the internet. The one exception is
  `geonames --download`, which you start yourself.

## Configuration

`E:\Backup\Photos\.ibackup\config.toml`:

```toml
dest = "E:/Backup/Photos"

[organize]
language = "ro"                 # month folder names: ro or en
capitalize_months = false       # true => 05_May instead of 05_may
unknown_place = "Fara_locatie"
video_subdir = ""               # e.g. "Video" to keep videos separate
screenshot_dir = "Screenshots"  # own tree; "./Screenshots" = inside the month;
                                # "" = file screenshots like ordinary photos
detect_screenshots = true
rename_with_timestamp = false   # true => 20250114_183042_IMG_0001.heic
adopted = false                 # set by `adopt`: only `sort` moves what was there

[convert]
heic_to_jpg = false             # store HEIC as JPG

[dedup]
partial_chunk_kb = 64
confirm_with_full_md5 = true
strict_remote_dedup = false

[geo]
radius_km = 25.0
prefer = "population"           # or "nearest"
dataset = ""
cluster_decimals = 2

[geo.aliases]
Bucuresti = "Home"              # rename a location folder

[infer]
enabled = true
window_hours = 3.0

[include]
videos = true
sidecars = true
source_cache = true

[safety]
verify_after_copy = true
min_free_gb = 1.0
```

Layout settings can be changed on a backup that already exists: edit the config
and run `reorganize`. (Filenames are left alone, so `rename_with_timestamp`
applies to newly imported files only.)

Geocoding settings work the same way, but through `regeocode`: a place name is
written into the index once, at import time, so installing the GeoNames dataset,
widening `radius_km` or adding an alias only affects future imports until you run
it. `regeocode` recomputes every location from the coordinates already in the
index and moves whatever changed.

## Taking over a backup made by another tool

`adopt` is for a backup that already has a `.ibackup/index.db` written by another
tool. Without `--apply` it only says what it would do. With it:

1. the old `.ibackup` is renamed to `.ibackup-v0` and kept whole. Do not delete it:
   it is also the sign that this backup has files that must not move;
2. a new config and index are written, with the layout that backup already has
   (`05_May`, no folder for unknown places, screenshots among the photos);
3. every file is indexed and locked: no command except `sort` moves it, now or
   later. If the index is lost, `reindex` locks everything it finds.

New photos go into the folders already there (`Vila Nova`, not
`Vila_Nova`), and place names come from the old index where it has them.
If the new `.ibackup` is lost, every command stops until you run `adopt --apply`
again, which locks everything it finds. To undo, delete the new `.ibackup` and
rename `.ibackup-v0` back.

## Sorting an adopted backup

`sort` moves the files that lie directly in a month folder of an adopted backup.
Without `--apply` it only says what it would do; the log names every file it moves,
and every loose file that stays, with the reason. Set `screenshot_dir = "./Screenshots"` in the config first.

1. Screenshots go into `Screenshots` inside their month, also out of place folders.
   A PNG that nothing marks as a screenshot is listed and stays.
2. A Live Photo clip (same name, same moment) or an edited copy (`IMG_E1234`) goes
   next to its photo.
3. A file with GPS goes into the folder of its place, spelled like the folders
   already there. A position within 2 km of one that the old tool had named gets that
   name.
4. A file without GPS but with an exact date (EXIF, or the creation date of an
   iPhone movie) goes into the only place where files
   with GPS were taken that day. If there were several, it moves only when all of
   those within 30 minutes are in one place, and they lie on both sides of it or one
   is within 5 minutes.

A file whose exact date is in another month goes to that month. Named folders that
are not places (events) keep everything they have, and film scans never move. An
`import` applies the same rules to the new files; one more `sort` lets the older ones
use the new evidence.

Before the first move, `sort` writes an undo list in `.ibackup/sort`. After a run that
stopped, the next one first puts the index and the files in agreement.
`sort --undo FILE --apply` puts back what that run moved. Nothing is ever overwritten:
when a name is taken, the file gets a number.

## HEIC stored as JPG

With `heic_to_jpg = true` a HEIC is written as a JPG (quality 95) with the same
date, GPS and upright pixels. The index remembers the HEIC's fingerprint, so it is
converted once. A HEIC is skipped when the backup already has its JPG: same name,
same EXIF date (for a JPG without a date: the same month folder), same size and
the same picture. In any doubt it is imported. `scan` converts nothing, so its
total is the size of the HEICs (the JPGs are larger), and a HEIC that lies next to
its own new JPG shows as one more copy.

JPGs that another tool made usually lost their date and GPS. With
`--restore-dates FOLDER`, an `import` that meets the HEIC of such a JPG copies the
HEIC's EXIF into it. The picture data stays byte for byte the same, the file stays
where it is, and the JPG as it was is kept in `FOLDER`, which must be outside the
backup.

`fill-dates --list FILE.csv --aside FOLDER` does the same for JPGs whose HEIC is
gone, with dates and positions you estimated yourself (columns `file`, `day_time`,
`day_from`, `lat`, `lon`, `gps_from`). It only counts until you add `--apply`. It
never replaces an exact date, and it marks what it writes (EXIF UserComment
`ibackup estimate`), so that `--restore-dates` can still put the exact date there.

## iPhone: read this first

- **Unlock the phone** and accept *Trust This Computer* on first connection.
- On **MTP**, set `Settings > Photos > Transfer to Mac or PC` to **Keep
  Originals**. On *Automatic* the iPhone converts HEIC to JPEG while copying, so
  you get a different file from the original - a different fingerprint too, which
  means it will be copied again on every run.
- Over AFC an edited photo or video comes in both ways: the original, and the edited
  version next to it as `IMG_E1234` (the phone keeps it outside `/DCIM`).
  Edited again later, it comes in once more, as `IMG_E1234_2`.
  Slow motion without a rendered file on the phone comes in only as the original.
- We read `/DCIM`, the camera roll. Photos that live only in iCloud and are not
  downloaded to the phone will not appear; for those, set
  `Settings > Photos > Download and Keep Originals` and wait for the sync.
- AFC is considerably faster and checks duplicates without downloading. If
  `devices` shows `NO` for both, install `pymobiledevice3` and the *Apple
  Devices* app.
- `--exclude screenshot` still fetches each photo before it can be classified,
  since a screenshot cannot be recognised from its name. Over USB that costs
  real time.

## Geocoding: built-in list vs. GeoNames

By default the list in `ibackup/geocode.py` is used - 211 major cities with
approximate centres. It covers cities, not villages. For real resolution:

```bash
python -m ibackup --dest E:/Backup/Photos geonames --download
```

That fetches `cities5000.zip` (~2 MB) from geonames.org and converts it into a
local TSV - roughly 50,000 places, offline, permanently. To download it yourself
instead, use `geonames --install cities5000.zip`.

Installing it before the first import saves a step, but it is not a one-way door:
run `regeocode` afterwards and everything already filed under a `GPS_44.4N_26.1E`
folder gets its real city name.

## Tests

```bash
python -m unittest discover -s tests -t .
```

145 tests, no dependencies. The test files (JPEG with EXIF, PNG, HEIC, MOV) are
built byte by byte in `tests/synth.py`, so the tests exercise exactly our parsers
without keeping real photos in the repo.

## Performance

`tools/benchmark.py` builds a synthetic camera roll of realistic shape and times
each phase. On a 10,749-file library (6157 photos, 1946 screenshots, 928 videos,
749 Live Photo pairs, 220 duplicates), on Windows with small payloads so the
per-file overhead is what shows:

| phase | time | files/s | peak memory |
|---|---|---|---|
| cold import | 1m 26s | 125 | 7.4 MB |
| re-import, source cache | 2s | 4400 | 2.5 MB |
| re-import, `--no-cache` | 9s | 1139 | 2.6 MB |
| `verify --deep` | 3s | 2863 | 0.8 MB |
| `regeocode` (no-op) | 1s | 5378 | 1.5 MB |

Memory is flat in the size of the library for every phase, so a much larger roll
costs time but not space. A re-import is 35x faster than the first one, which is
the source cache doing its job.

```bash
python tools/benchmark.py --files 10000
```

Real photos are megabytes rather than kilobytes, so a real first import is bound
by disk throughput rather than by these numbers; the point of the small payloads
is to measure everything else.

## What changed in v0.2

v0.1 was a working proof of concept that stopped short of the hard parts. v0.2
keeps what it got right and finishes the rest.

Kept from v0.1: screenshot detection, the free-space check before copying, the
`--only`/`--include`/`--exclude` filters, and the idea of caching hashes against
size and mtime.

Added: dates from EXIF and QuickTime instead of `mtime` alone — which is the
important one, since `mtime` on an old backup folder is when the file was last
copied, not when the photo was taken; reverse geocoding into city folders;
reading the iPhone directly over AFC or MTP; Live Photo pairing; collision-safe
naming; atomic writes with verification; an index of the backup rather than of
the sources; `verify`, `reindex`, `relocate`, `reorganize` and `regeocode`; and a test suite.

Fixed along the way: two photos with the same name in the same month used to
overwrite each other silently; the "already backed up" check looked in the backup
root instead of the dated folder, so it never fired and every run re-copied
everything; `--dry-run` created the whole folder tree before deciding not to
write; and four logging calls used `print`-style varargs or a missing `f` prefix,
in the error handlers.

Dropped: blake3, which was a dependency for no gain here — full hashing only runs
to confirm a local duplicate, and `verify --deep` uses the partial fingerprint;
and the screenshot resolution heuristic, which flagged anything at or below
1792×828 and so misfiled every resized photo.
