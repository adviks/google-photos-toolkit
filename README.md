# Google Photos Toolkit

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/downloads/)

```bash
git clone https://github.com/adviks/gphotos-tools.git
cd gphotos-tools
pip install piexif mutagen Pillow
```

I built these scripts because I got tired of fighting with Google Takeout. The ZIPs come down, the metadata is in those annoying `.json` sidecars, nothing has proper dates, and your photos are just a mess of random filenames. These scripts fix all that.

## Before you start

```bash
pip install piexif mutagen Pillow
```

If you have videos, grab [ffmpeg](https://ffmpeg.org/) too — that's what writes the metadata (the scripts use it read-only for MP4 date reading, mutagen would corrupt your videos if it wrote to them).

---

## What you'll probably use

### 1. `takeout_fix.py` — the main reason this exists

Point this at your Takeout folder full of ZIPs. It:
- Extracts everything
- Reads every `.json` sidecar
- Writes the real capture date into your photos and videos (EXIF for JPEGs, QuickTime atoms for MP4s)
- Moves JSONs to `_sidecar_jsons/`
- Moves anything it couldn't match to `_needs_review/`
- Separates Live Photo video components into `_live_video_components/`

For most people, this is all you need. Run it and you're done.

```
python takeout_fix.py                                # opens the GUI
python takeout_fix.py /path/to/takeout --cli         # or run it in the terminal
python takeout_fix.py /path --cli --dry-run          # preview without changes
```

### 2. `photo_organizer.py` — sort everything into folders

Once your files have real dates, you can organize them into `Year/` or `Year/Month-Name/` folders. Move or copy — your choice.

```
python photo_organizer.py                            # GUI
python photo_organizer.py /src /dst --cli --by-month # terminal, by month
```

---

## When you want more control

### `metadata_fixer.py` — scan, fix, rename

This one shows you a table of every file in a folder: what date it has, what date it should have, what metadata is missing, and what the renamed file would look like. You pick which fixes to apply — EXIF, QuickTime, mvhd header, file timestamps, or renaming to `YYYYMMDD_HHMMSS`.

Useful if you want to clean up metadata from the filename (the dates are often baked into the filename from WhatsApp, BeautyPlus, CYMERA, etc.).

```
python metadata_fixer.py                             # GUI
python metadata_fixer.py /path --cli --fix --rename
```

### `deduplicator.py` — find exact duplicates

Scans everything by MD5 hash, groups identical files, and lets you move the copies to a `duplicates/` folder with one click. Undo is saved.

```
python deduplicator.py                               # GUI
python deduplicator.py /path --cli --execute         # scan and move dupes
```

### `date_editor.py` — manually set a date

GUI only. Browse through your files, select one or many, set the date you want, and apply. Good for fixing the handful of files that slipped through.

```
python date_editor.py
```

---

## Optional: optimizing large files

These are for shrinking things down. Not everyone needs them, but if you have huge photos or 4K video, they help a lot.

### `image_optimizer.py`

Re-encodes JPEGs at a lower quality setting (default 85), optionally resizes images wider than a threshold. Originals are backed up to `_image_originals/` so you can restore.

```
python image_optimizer.py                            # GUI
python image_optimizer.py /path --cli --quality 85 --resize 4000
```

### `video_optimizer.py`

Three modes:
- **Shrink** — 4K videos down to 1080p
- **Compress** — H.264 to H.265 (smaller files, same resolution)
- **Optimize** — both at once (4K → 1080p H.265 + H.264 → H.265 in one pass)

Also has verify, repair, and clean temp files tools built in.

```
python video_optimizer.py                            # GUI
python video_optimizer.py /path --cli --optimize     # one-pass optimize
```

### `corrupt_scanner.py` — find broken videos

Scans for corrupt files (NAL errors, decoder crashes, missing streams). Useful after recovery or transfers to check what's salvageable.

```
python corrupt_scanner.py                            # GUI
python corrupt_scanner.py /path --cli
```

---

## A few notes

- Every script is standalone — just download the one you need and run it.
- Undo files are saved as JSON right in the folder you process (rename undo, dedup undo, organizer undo, etc.).
- The `--cli` flag switches from GUI to command-line mode. Add `--help` to see what flags each script accepts, like `python metadata_fixer.py --cli --help`.
