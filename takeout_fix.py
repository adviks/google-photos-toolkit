#!/usr/bin/env python3
"""
takeout_fix.py — Process Google Takeout ZIP(s) and embed photo metadata into EXIF/QuickTime.

Usage:
    python takeout_fix.py                # GUI mode (default)
    python takeout_fix.py <folder> --cli # CLI mode
    python takeout_fix.py <folder> --cli --dry-run --no-extract

Pipeline:
    1. Extracts all takeout-*.zip files in the folder (supports multiple)
    2. Scans every .json sidecar, reads photoTakenTime from each
    3. Writes the capture timestamp into the matching media file's EXIF/QuickTime metadata
    4. Moves all sidecar JSONs to _sidecar_jsons/
    5. Moves unmatched/unparseable media files to _needs_review/ for manual handling
"""

import os
import sys
import re
import json
import zipfile
import glob
import shutil
import struct
import subprocess
import threading
from datetime import datetime, timezone
from collections import defaultdict
from io import StringIO

try:
    import piexif
except ImportError:
    piexif = None

_FFMPEG = shutil.which("ffmpeg") is not None

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".mp4", ".m4v", ".mov", ".mv", ".heic", ".gif", ".png", ".webp"}
SKIP_DIRS = {"_sidecar_jsons", "_needs_review", "_live_video_components", "duplicates", "__pycache__"}

MAC_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)

# ═══════════════════════════════════
#  EMBEDDED HELPERS
# ═══════════════════════════════════

def write_exif_jpeg(filepath, dt):
    date_str = dt.strftime("%Y:%m:%d %H:%M:%S")
    try:
        exif_dict = piexif.load(filepath)
    except Exception:
        exif_dict = None
    _exif_dump_and_insert(filepath, exif_dict, date_str)

def _exif_dump_and_insert(filepath, exif_dict, date_str):
    if exif_dict is None:
        exif_dict = {"Exif": {}, "GPS": {}, "Interop": {}, "0th": {}, "1st": {}, "thumbnail": None}
    exif_dict["Exif"][piexif.ExifIFD.DateTimeOriginal] = date_str
    exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = date_str
    exif_dict["0th"][piexif.ImageIFD.DateTime] = date_str
    try:
        exif_bytes = piexif.dump(exif_dict)
    except Exception:
        fresh = {"Exif": {}, "GPS": {}, "Interop": {}, "0th": {}, "1st": {}, "thumbnail": None}
        fresh["Exif"][piexif.ExifIFD.DateTimeOriginal] = date_str
        fresh["Exif"][piexif.ExifIFD.DateTimeDigitized] = date_str
        fresh["0th"][piexif.ImageIFD.DateTime] = date_str
        exif_bytes = piexif.dump(fresh)
    piexif.insert(exif_bytes, filepath)

def write_qt_date(filepath, dt):
    try:
        ext = os.path.splitext(filepath)[1].lower()
        if ext not in (".mp4", ".m4v", ".mov"):
            return
        _write_ffmpeg_metadata(filepath, dt)
    except Exception:
        pass

def write_keys_creationdate(filepath, dt):
    try:
        _write_ffmpeg_metadata(filepath, dt)
        return True
    except Exception:
        return False

def _write_ffmpeg_metadata(filepath, dt):
    tmp = filepath + ".tmp.mp4"
    date_apple = dt.strftime("%Y:%m:%d %H:%M:%S")
    date_iso = dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    subprocess.run([
        "ffmpeg", "-y", "-i", filepath,
        "-metadata", f"date={date_apple}",
        "-metadata", f"creation_time={date_iso}",
        "-codec", "copy",
        tmp
    ], capture_output=True, timeout=60, check=True)
    os.replace(tmp, filepath)

def read_atom(f):
    size_data = f.read(4)
    if len(size_data) < 4:
        return None, None
    size = struct.unpack(">I", size_data)[0]
    type_data = f.read(4)
    if len(type_data) < 4:
        return None, None
    atom_type = type_data.decode("latin-1", errors="replace")
    return size, atom_type

def patch_mvhd(filepath, dt):
    ts = int((dt.replace(tzinfo=timezone.utc) - MAC_EPOCH).total_seconds())
    try:
        with open(filepath, "rb+") as f:
            while True:
                ret = read_atom(f)
                if ret[0] is None:
                    return False
                size, atype = ret
                if atype == "moov":
                    moov_end = f.tell() - 8 + size
                    break
                f.seek(f.tell() + size - 8)
            while f.tell() < moov_end:
                ret = read_atom(f)
                if ret[0] is None:
                    return False
                size, atype = ret
                if atype == "mvhd":
                    data_start = f.tell()
                    ver = struct.unpack(">B", f.read(1))[0]
                    f.read(3)
                    if ver == 0:
                        f.seek(data_start + 4)
                        f.write(struct.pack(">I", ts & 0xFFFFFFFF))
                        f.write(struct.pack(">I", ts & 0xFFFFFFFF))
                    else:
                        f.seek(data_start + 4)
                        f.write(struct.pack(">Q", ts))
                        f.write(struct.pack(">Q", ts))
                    return True
                f.seek(f.tell() + size - 8)
        return False
    except Exception:
        return False

def set_file_timestamps(filepath, dt):
    ts = dt.timestamp()
    os.utime(filepath, (ts, ts))

# ═══════════════════════════════════
#  STEP 1 — EXTRACT ZIPs
# ═══════════════════════════════════

def extract_all_zips(folder, log=print):
    zips = sorted(glob.glob(os.path.join(folder, "takeout-*.zip")))
    if not zips:
        log("  No takeout-*.zip files found.")
        return False

    for zp in zips:
        log(f"  Extracting {os.path.basename(zp)} ...", end="")
        try:
            with zipfile.ZipFile(zp, "r") as z:
                names = z.namelist()
                z.extractall(folder)
            log(f" {len(names)} files")
        except Exception as e:
            log(f" FAILED: {e}")
    return True


# ═══════════════════════════════════
#  STEP 2 — PARSE JSON SIDECARS
# ═══════════════════════════════════

def scan_json_sidecars(takeout_dir, log=print):
    mapping = {}
    dup_titles = defaultdict(list)
    total = parsed = 0

    for dirpath, dirnames, files in os.walk(takeout_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in files:
            if not fname.endswith(".json"):
                continue
            fp = os.path.join(dirpath, fname)
            total += 1
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
                title = data.get("title")
                ts_raw = data.get("photoTakenTime", {}).get("timestamp")
                if title and ts_raw:
                    key = title.lower()
                    ts = int(ts_raw)
                    if key in mapping:
                        dup_titles[key].append((ts, fp))
                    else:
                        mapping[key] = (ts, fp, title)
                        key_norm = key.replace(":", "_")
                        if key_norm != key and key_norm not in mapping:
                            mapping[key_norm] = (ts, fp, title)
                        parsed += 1
            except Exception:
                pass

    if dup_titles:
        log(f"  [!] {len(dup_titles)} filenames had multiple JSON sidecars (kept first)")
        shown = 0
        for title, extras in sorted(dup_titles.items()):
            if shown < 5:
                log(f"      {title[:50]} - {len(extras)+1} copies")
                shown += 1
            else:
                log(f"      ... and {len(dup_titles) - 5} more")
                break

    log(f"  JSON files found:     {total}")
    log(f"  Successfully parsed:  {parsed}")
    return mapping


# ═══════════════════════════════════
#  STEP 3 — MATCH & WRITE METADATA
# ═══════════════════════════════════

def apply_metadata(fp, ext, dt):
    try:
        if ext in (".jpg", ".jpeg") and piexif:
            write_exif_jpeg(fp, dt)
        if ext in (".mp4", ".m4v", ".mov") and _FFMPEG:
            write_qt_date(fp, dt)
            write_keys_creationdate(fp, dt)
            patch_mvhd(fp, dt)
        set_file_timestamps(fp, dt)
        return True
    except Exception:
        return False


def process_media(takeout_dir, mapping, log=print):
    matched = []
    unmatched = []
    live_video = []
    suffix_fallback = 0

    prefix_index = {}
    for key, (ts, jp, title) in mapping.items():
        clean_key = os.path.splitext(key)[0]
        ext = os.path.splitext(key)[1]
        if clean_key not in prefix_index:
            prefix_index[clean_key] = (ts, jp, title, ext)

    for dirpath, dirnames, files in os.walk(takeout_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in files:
            ext = os.path.splitext(fname)[1].lower()
            if ext not in MEDIA_EXTENSIONS or fname.endswith(".json"):
                continue

            fp = os.path.join(dirpath, fname)
            key = fname.lower()
            base = os.path.splitext(key)[0]

            if key in mapping:
                ts, json_path, title = mapping[key]
                dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
                matched.append((fp, ext, dt, json_path, title))
                continue

            stripped = re.sub(r"\s*\(\d+\)\s*", "", key, count=1)
            if stripped != key and stripped in mapping:
                ts, json_path, title = mapping[stripped]
                dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
                matched.append((fp, ext, dt, json_path, title))
                suffix_fallback += 1
                continue

            if base in prefix_index:
                ts, jp, title, title_ext = prefix_index[base]
                if ext == title_ext:
                    dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
                    matched.append((fp, ext, dt, jp, title))
                    suffix_fallback += 1
                    continue
            else:
                found = False
                for pkey, (ts, jp, title, title_ext) in prefix_index.items():
                    if ext == title_ext and (base in pkey or pkey in base):
                        dt = datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
                        matched.append((fp, ext, dt, jp, title))
                        suffix_fallback += 1
                        found = True
                        break
                if found:
                    continue

            if ext in (".mp4", ".m4v", ".mov") and base in prefix_index:
                ts, jp, title, title_ext = prefix_index[base]
                if title_ext == ".heic":
                    live_video.append((fp, ext, ts, jp, title))
                    continue

            if ext == ".mv":
                if os.path.exists(os.path.join(dirpath, fname + ".jpg")):
                    live_video.append((fp, ext, 0, None, fname))
                    continue
                else:
                    unmatched.append(fp)
                    continue

            unmatched.append(fp)

    return matched, unmatched, live_video, suffix_fallback


# ═══════════════════════════════════
#  STEP 4 — CLEANUP
# ═══════════════════════════════════

def cleanup(takeout_dir, matched, unmatched, live_video, log=print):
    sidecar_dir = os.path.join(takeout_dir, "_sidecar_jsons")
    review_dir = os.path.join(takeout_dir, "_needs_review")
    live_dir = os.path.join(takeout_dir, "_live_video_components")

    matched_json = set()
    for _, _, _, jp, _ in matched:
        if jp:
            matched_json.add(jp)

    all_json = set(matched_json)
    for dirpath, dirnames, files in os.walk(takeout_dir):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS | {"_sidecar_jsons", "_needs_review", "_live_video_components"}]
        for fname in files:
            if fname.endswith(".json"):
                all_json.add(os.path.join(dirpath, fname))

    json_moved = 0
    for fp in all_json:
        if not os.path.isfile(fp):
            continue
        rel = os.path.relpath(fp, takeout_dir)
        dst = os.path.join(sidecar_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(fp, dst)
        json_moved += 1

    review_moved = 0
    for fp in unmatched:
        if not os.path.isfile(fp):
            continue
        rel = os.path.relpath(fp, takeout_dir)
        dst = os.path.join(review_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(fp, dst)
        review_moved += 1

    live_moved = 0
    for fp, ext, ts, jp, title in live_video:
        if not os.path.isfile(fp):
            continue
        rel = os.path.relpath(fp, takeout_dir)
        dst = os.path.join(live_dir, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(fp, dst)
        live_moved += 1

    return json_moved, review_moved, live_moved


# ═══════════════════════════════════
#  CORE PIPELINE
# ═══════════════════════════════════

def run_pipeline(folder, no_extract=False, dry_run=False, log=print, progress=None):
    folder = os.path.abspath(folder)

    if not no_extract:
        log("[1/4] Extracting ZIPs...")
        extracted = extract_all_zips(folder, log)
        if extracted:
            log("  Extraction complete.")
        else:
            log("  (no ZIPs found, assuming already extracted)")
        if progress: progress(1, 4)
    else:
        log("[1/4] Skipping extraction.")
        if progress: progress(1, 4)

    takeout_dir = os.path.join(folder, "Takeout")
    if not os.path.isdir(takeout_dir):
        log(f"\nERROR: Takeout directory not found at:\n  {takeout_dir}")
        return

    log("\n[2/4] Parsing JSON sidecars...")
    mapping = scan_json_sidecars(takeout_dir, log)
    if not mapping:
        log("  No usable JSON sidecars found.")
        return
    if progress: progress(2, 4)

    log("\n[3/4] Matching media files & writing metadata...")
    matched, unmatched, live_video, suffix_match = process_media(takeout_dir, mapping, log)
    if suffix_match:
        log(f"  ({suffix_match} matched via suffix/truncation fallback)")

    if dry_run:
        log(f"\n  Would process: {len(matched)} files")
        log(f"  Would skip:    {len(unmatched)} unmatched")
        if live_video:
            log(f"  Live Photos:   {len(live_video)} video components (would move to _live_video_components/)")
        log("  (dry run -- no changes made)")
        return

    applied_ok = 0
    applied_err = 0
    total = len(matched)
    for idx, (fp, ext, dt, json_path, title) in enumerate(matched):
        if apply_metadata(fp, ext, dt):
            applied_ok += 1
        else:
            applied_err += 1
        if progress and (idx + 1) % 50 == 0 or idx == total - 1:
            progress(idx + 1, total, f"{idx+1}/{total} files")

    log(f"  Total matched:   {total}")
    log(f"  Written OK:      {applied_ok}")
    log(f"  Write errors:    {applied_err}")
    if unmatched:
        log(f"  Not in JSONs:    {len(unmatched)}")
    if live_video:
        log(f"  Live Photos:     {len(live_video)} video components detected")

    log("\n[4/4] Cleaning up...")
    json_moved, review_moved, live_moved = cleanup(takeout_dir, matched, unmatched, live_video, log)

    log("\n" + "=" * 54)
    log("  SUMMARY")
    log("=" * 54)
    log(f"  Media files with JSON sidecar:  {total}")
    if suffix_match:
        log(f"  (via fallback matching:        {suffix_match})")
    log(f"  Metadata written OK:            {applied_ok}")
    log(f"  Write errors:                   {applied_err}")
    log(f"  Unmatched files:                {len(unmatched)}")
    log(f"  Live Photo video components:    {live_moved}")
    log(f"  JSONs moved to _sidecar_jsons/: {json_moved}")
    log("=" * 54)

    if unmatched:
        log(f"\n  [!] {len(unmatched)} files moved to _needs_review/ for manual review")
    if live_moved:
        log(f"  Live Photo videos moved to _live_video_components/")

    log("\n  NEXT STEPS")
    log("  -----------------------------------------------")
    log("  1. Check _needs_review/ if any files remain")
    log("  2. Run photo_tools.py (metadata fix + rename)")
    log("  3. Run dedup tab to remove duplicates")
    log("  4. Run photo_organizer.py (sort into Year/Month)")


# ═══════════════════════════════════
#  GUI
# ═══════════════════════════════════

def _run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class TextRedirect:
        def __init__(self, widget):
            self.widget = widget
        def write(self, text):
            self.widget.insert(tk.END, text)
            self.widget.see(tk.END)
            self.widget.update_idletasks()
        def flush(self):
            pass

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title("Google Takeout Fix")
            self.root.geometry("750x580")
            self.root.minsize(600, 400)
            self.running = False

            style = ttk.Style()
            style.theme_use("vista" if "vista" in style.theme_names() else "clam")

            main = ttk.Frame(root, padding=12)
            main.pack(fill=tk.BOTH, expand=True)

            ttk.Label(main, text="Takeout folder:").pack(anchor=tk.W)
            frow = ttk.Frame(main)
            frow.pack(fill=tk.X, pady=(2, 8))
            self.folder_var = tk.StringVar()
            self.folder_entry = ttk.Entry(frow, textvariable=self.folder_var)
            self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
            ttk.Button(frow, text="Browse...", command=self.browse).pack(side=tk.RIGHT)

            opt = ttk.Frame(main)
            opt.pack(fill=tk.X, pady=(0, 8))
            self.no_extract_var = tk.BooleanVar()
            self.dry_run_var = tk.BooleanVar()
            ttk.Checkbutton(opt, text="Skip ZIP extraction", variable=self.no_extract_var).pack(side=tk.LEFT, padx=(0, 15))
            ttk.Checkbutton(opt, text="Dry run (preview only)", variable=self.dry_run_var).pack(side=tk.LEFT)

            self.process_btn = ttk.Button(main, text="Start Processing", command=self.start)
            self.process_btn.pack(pady=(0, 6))

            log_frame = ttk.LabelFrame(main, text="Log", padding=4)
            log_frame.pack(fill=tk.BOTH, expand=True)

            self.log_text = tk.Text(log_frame, wrap=tk.WORD, font=("Consolas", 10),
                                    bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4",
                                    relief=tk.SUNKEN, borderwidth=1, height=15)
            self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
            log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
            self.log_text.configure(yscrollcommand=log_scroll.set)

            prog_frame = ttk.Frame(main)
            prog_frame.pack(fill=tk.X, pady=(6, 0))
            self.status_var = tk.StringVar(value="Ready")
            self.status_label = ttk.Label(prog_frame, textvariable=self.status_var, anchor=tk.W)
            self.status_label.pack(side=tk.LEFT)

            self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate", length=200)
            self.progress_bar.pack(side=tk.RIGHT)

        def browse(self):
            folder = filedialog.askdirectory(title="Select folder containing Takeout ZIPs")
            if folder:
                self.folder_var.set(folder)

        def log(self, msg, end="\n"):
            self.log_text.insert(tk.END, msg + end)
            self.log_text.see(tk.END)
            self.root.update_idletasks()

        def set_progress(self, current, total, status=None):
            self.progress_bar["maximum"] = total
            self.progress_bar["value"] = current
            if status:
                self.status_var.set(status)
            self.root.update_idletasks()

        def start(self):
            if self.running:
                return
            folder = self.folder_var.get().strip()
            if not folder:
                messagebox.showerror("Error", "Select a folder containing Takeout ZIPs.")
                return
            if not os.path.isdir(folder):
                messagebox.showerror("Error", "Folder does not exist.")
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED, text="Processing...")
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Starting...")
            self.root.update_idletasks()

            def progress_cb(cur, total, status=None):
                self.root.after(0, lambda: self.set_progress(cur, total, status))

            def task():
                try:
                    run_pipeline(
                        folder,
                        no_extract=self.no_extract_var.get(),
                        dry_run=self.dry_run_var.get(),
                        log=lambda msg, end="\n": self.root.after(0, lambda: self.log(msg, end)),
                        progress=lambda cur, total, status=None: self.root.after(0, lambda: progress_cb(cur, total, status)),
                    )
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def done(self):
            self.running = False
            self.process_btn.configure(state=tk.NORMAL, text="Start Processing")
            self.status_var.set("Done")
            self.progress_bar["value"] = self.progress_bar["maximum"]

    root = tk.Tk()
    App(root)
    root.mainloop()


# ═══════════════════════════════════
#  MAIN
# ═══════════════════════════════════

def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        import argparse
        parser = argparse.ArgumentParser(description="Takeout fix tool")
        parser.add_argument("folder", nargs="?", help="Folder containing takeout-*.zip files")
        parser.add_argument("--no-extract", action="store_true")
        parser.add_argument("--dry-run", action="store_true")
        args = parser.parse_args()
        if args.folder:
            run_pipeline(args.folder, args.no_extract, args.dry_run)
        else:
            parser.print_help()
    else:
        _run_gui()


if __name__ == "__main__":
    main()
