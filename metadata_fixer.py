#!/usr/bin/env python3
"""
metadata_fixer.py — Scan, fix, and rename media file metadata.

Features:
  - Fix EXIF dates in JPEG files
  - Fix QuickTime dates in MP4/MOV files
  - Fix mvhd header year in MP4 files
  - Set file timestamps (mtime/ctime)
  - Assign year-end dummy dates for dateless files
  - Rename files to YYYYMMDD_HHMMSS pattern

Usage:
  GUI:  python metadata_fixer.py
  CLI:  python metadata_fixer.py <folder> --cli [--fix] [--mvhd] [--timestamps] [--rename] [--dummy-dates] [--dry-run]
"""

import os, re, json, hashlib, struct, subprocess, threading, shutil, sys
from collections import defaultdict
from datetime import datetime, timezone, timedelta

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import piexif
except ImportError:
    piexif = None

try:
    from mutagen.mp4 import MP4
except ImportError:
    MP4 = None

_FFMPEG = shutil.which("ffmpeg") is not None

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".mp4", ".m4v", ".mov", ".heic", ".gif", ".png", ".webp"}
SKIP_FOLDERS = {"duplicates", "_live_video_components", "_sidecar_jsons", "__pycache__", "testing", "_errors"}
UNDO_RENAMER = "photo_renamer_undo.json"

MAC_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)


def clean_name(name):
    base = os.path.splitext(name)[0]
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", base)
    return cleaned.lower()


def has_dup_suffix(name):
    base = os.path.splitext(name)[0]
    return bool(re.search(r"\s*\(\d+\)\s*$", base))


def is_year_dir(name):
    return name.isdigit() and 1900 <= int(name) <= 2099


# ─── EXIF helpers ─────────────────────────────────────────────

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


# ─── QuickTime / ffmpeg helpers ────────────────────────────────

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


# ─── mvhd binary patch helpers ─────────────────────────────────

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


# ─── Metadata reading helpers ──────────────────────────────────

def get_datetime_from_metadata(filepath, ext):
    dt = None
    try:
        if ext in (".jpg", ".jpeg") and piexif:
            exif = piexif.load(filepath)
            raw = exif.get("Exif", {}).get(piexif.ExifIFD.DateTimeOriginal)
            if raw:
                dt = datetime.strptime(raw.decode() if isinstance(raw, bytes) else raw, "%Y:%m:%d %H:%M:%S")
    except Exception:
        pass
    if dt is None and ext in (".mp4", ".m4v", ".mov") and MP4:
        try:
            vid = MP4(filepath)
            raw = vid.get("\xa9day")
            if raw:
                for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                    try:
                        dt = datetime.strptime(str(raw[0]), fmt)
                        break
                    except ValueError:
                        pass
        except Exception:
            pass
    if dt is None and ext in (".mp4", ".m4v", ".mov") and MP4:
        try:
            vid = MP4(filepath)
            raw = vid.get("----:com.apple.quicktime:creationdate")
            if raw:
                raw_bytes = raw[0][2] if isinstance(raw[0], tuple) else raw[0]
                if isinstance(raw_bytes, bytes) and len(raw_bytes) >= 16:
                    date_part = raw_bytes[4:].decode("latin-1").split("+")[0].split("-")[0]
                    dt = datetime.strptime(date_part, "%Y%m%dT%H%M%S")
        except Exception:
            pass
    if dt is None:
        try:
            ts = os.path.getmtime(filepath)
            dt = datetime.fromtimestamp(ts)
            if not (1900 <= dt.year <= 2099):
                dt = None
        except Exception:
            dt = None
    return dt


def parse_date_from_filename(name):
    clean = name
    while re.search(r"\s*\(\d+\)", clean):
        clean = re.sub(r"\s*\(\d+\)", "", clean, count=1)
    clean = re.sub(r"\s+copy$", "", clean, flags=re.IGNORECASE)
    clean = clean.strip()

    patterns = [
        (r"(\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"(\d{4})[-](\d{2})[-](\d{2})\s+(\d{2})\.(\d{2})\.(\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"(\d{4})[-](\d{2})[-](\d{2})\s+(\d{2})[-_](\d{2})[-_](\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"(\d{4})[-](\d{2})[-](\d{2})[-](\d{2})[-](\d{2})[-](\d{2})[-]\d{3}",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"IMG[-](\d{4})(\d{2})(\d{2})[-]WA",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), 12, 0, 0)),
        (r"BeautyPlus_video_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"BeautyPlus_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})_",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"CYMERA[_-](\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"PicsArt[_-](\d{2})[-](\d{2})[-](\d{2})\.(\d{2})\.(\d{2})",
         lambda g: (None, int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]))),
        (r"(\d{2})[-](\d{2})[-](\d{4})[-_](\d{2})[-](\d{2})",
         lambda g: (int(g[3]), int(g[2]), int(g[1]), int(g[4]), int(g[5]), 0)),
        (r"video[-](\d{4})[-](\d{2})[-](\d{2})[-](\d{2})[-](\d{2})[-](\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), int(g[4]), int(g[5]), int(g[6]))),
        (r"(\d{4})[-](\d{2})[-](\d{2})",
         lambda g: (int(g[1]), int(g[2]), int(g[3]), 12, 0, 0)),
    ]
    for pattern, extractor in patterns:
        m = re.search(pattern, clean)
        if m:
            try:
                vals = extractor(m)
                if vals[0] is None:
                    continue
                y, mo, d, h, mi, s = vals
                if 1900 <= y <= 2099 and 1 <= mo <= 12 and 1 <= d <= 31 and 0 <= h <= 23 and 0 <= mi <= 59:
                    return datetime(y, mo, d, h, mi, s)
            except (ValueError, IndexError):
                continue
    return None


def get_mvhd_year(filepath):
    try:
        with open(filepath, "rb") as f:
            data = f.read()
            pos = data.find(b"mvhd")
            if pos == -1:
                return None
            version = data[pos + 4]
            if version == 0:
                offs = pos + 4 + 4 + 4
            elif version == 1:
                offs = pos + 4 + 4 + 4 + 4 + 4
            else:
                return None
            seconds = struct.unpack(">I", data[offs:offs + 4])[0]
            return (MAC_EPOCH + timedelta(seconds=seconds)).year
    except Exception:
        return None


def get_ntfs_creation_year(filepath):
    try:
        return datetime.fromtimestamp(os.path.getctime(filepath)).year
    except Exception:
        return None


def classify_pattern(filename):
    if re.match(r"^[a-f0-9\-]{30,}\.", filename, re.I):
        return "UUID"
    if filename.startswith("IMG-") or filename.startswith("VID-"):
        return "WhatsApp"
    if filename.startswith("IMG_") and re.search(r"\d{8}_\d{6}", filename):
        return "IMG_YYYYMMDD"
    if filename.startswith("CYMERA_"):
        return "CYMERA"
    if filename.startswith("BeautyPlus_"):
        return "BeautyPlus"
    if filename.startswith("PicsArt_"):
        return "PicsArt"
    if re.match(r"\d{8}_\d{6}", filename):
        return "YYYYMMDD_HHMMSS"
    if re.match(r"\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}", filename):
        return "Explicit"
    if "copy" in filename.lower():
        return "Copy"
    if filename.startswith("Untitled"):
        return "Untitled"
    return "Other"


def get_folder_year(dirpath):
    name = os.path.basename(dirpath)
    if name.isdigit() and 1900 <= int(name) <= 2099:
        return int(name)
    return None


# ─── Scan ──────────────────────────────────────────────────────

def scan_metadata(root_dir, callback):
    all_files = []
    for entry in os.listdir(root_dir):
        fp = os.path.join(root_dir, entry)
        if os.path.isfile(fp):
            ext = os.path.splitext(entry)[1].lower()
            if ext in MEDIA_EXTENSIONS:
                all_files.append((root_dir, entry, ext))
    for entry in sorted(os.listdir(root_dir)):
        fp = os.path.join(root_dir, entry)
        if os.path.isdir(fp) and entry not in SKIP_FOLDERS:
            for dirpath, _, filenames in os.walk(fp):
                for f in filenames:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in MEDIA_EXTENSIONS:
                        all_files.append((dirpath, f, ext))

    results = []
    total = len(all_files)
    for idx, (dirpath, f, ext) in enumerate(all_files):
        fp = os.path.join(dirpath, f)
        dt_meta = get_datetime_from_metadata(fp, ext)
        dt_fn = parse_date_from_filename(f)
        dt = dt_fn or dt_meta
        folder_year = get_folder_year(dirpath)
        date_year = dt.year if dt else None
        pattern_label = classify_pattern(f)

        needs_dummy_date = False
        if dt is None and folder_year is not None:
            needs_dummy_date = True
            dt = datetime(folder_year, 12, 31, 23, 59, 59)
            date_year = folder_year

        proposed = None
        if dt:
            base = dt.strftime("%Y%m%d_%H%M%S")
            dup_suffix = re.search(r"\s*\(\d+\)", os.path.splitext(f)[0])
            if dup_suffix:
                proposed = base + dup_suffix.group() + ext
            else:
                proposed = base + ext

        year_mismatch = (folder_year is not None and date_year is not None and folder_year != date_year)

        needs_exif = False
        needs_qtd = False
        needs_keys_date = False
        needs_mvhd = False
        needs_timestamps = False
        needs_rename = False

        if dt:
            if needs_dummy_date:
                needs_exif = ext in (".jpg", ".jpeg")
                needs_qtd = ext in (".mp4", ".m4v", ".mov")
                needs_keys_date = ext in (".mp4", ".m4v", ".mov") and bool(MP4)
                needs_mvhd = ext in (".mp4", ".m4v", ".mov")
            else:
                if ext in (".jpg", ".jpeg") and dt_fn and not dt_meta:
                    needs_exif = True
                elif ext in (".jpg", ".jpeg") and dt_fn and dt_meta and dt_fn != dt_meta:
                    needs_exif = True
            if ext in (".mp4", ".m4v", ".mov"):
                if dt_fn and not dt_meta:
                    needs_qtd = True
                elif dt_fn and dt_meta and dt_fn != dt_meta:
                    needs_qtd = True
                if MP4 and (dt_fn or needs_dummy_date):
                    try:
                        vid = MP4(fp)
                        if "----:com.apple.quicktime:creationdate" not in vid:
                            needs_keys_date = True
                    except Exception:
                        needs_keys_date = dt_fn or needs_dummy_date
                mvhd_yr = get_mvhd_year(fp)
                if mvhd_yr and mvhd_yr != date_year:
                    needs_mvhd = True
            mtime_yr = None
            try:
                mtime_yr = datetime.fromtimestamp(os.path.getmtime(fp)).year
            except Exception:
                pass
            ctime_yr = get_ntfs_creation_year(fp)
            needs_timestamps = (
                (mtime_yr is not None and mtime_yr != date_year)
                or (ctime_yr is not None and ctime_yr != date_year)
            )
            if f != proposed:
                needs_rename = True

        needs_any_fix = needs_exif or needs_qtd or needs_keys_date or needs_mvhd or needs_timestamps

        results.append({
            "filepath": fp,
            "old_name": f,
            "ext": ext,
            "folder": os.path.basename(dirpath),
            "dt": dt,
            "date_year": date_year,
            "folder_year": folder_year,
            "proposed_name": proposed,
            "pattern": pattern_label,
            "year_mismatch": year_mismatch,
            "has_date": dt is not None,
            "needs_exif": needs_exif,
            "needs_qtd": needs_qtd,
            "needs_keys_date": needs_keys_date,
            "needs_mvhd": needs_mvhd,
            "needs_timestamps": needs_timestamps,
            "needs_dummy_date": needs_dummy_date,
            "needs_rename": needs_rename,
            "needs_any_fix": needs_any_fix,
        })

        if (idx + 1) % 50 == 0 or idx == total - 1:
            callback(idx + 1, total, results)

    return results


# ─── GUI ───────────────────────────────────────────────────────

class MetadataFixerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Metadata Fixer")
        self.root.geometry("1200x750")
        self.root.minsize(900, 500)
        self.selected_dir = os.path.dirname(os.path.abspath(__file__))
        self.meta_results = []
        style = ttk.Style()
        style.theme_use("vista" if "vista" in style.theme_names() else "clam")
        self._build_ui()

    def _build_ui(self):
        top_frame = ttk.Frame(self.root, padding=(10, 10, 10, 0))
        top_frame.pack(fill=tk.X)
        ttk.Label(top_frame, text="Folder:").pack(side=tk.LEFT)
        self.folder_var = tk.StringVar(value=self.selected_dir)
        self.folder_entry = ttk.Entry(top_frame, textvariable=self.folder_var, width=60)
        self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        self.folder_entry.bind("<Return>", lambda e: self._update_folder())
        ttk.Button(top_frame, text="Browse...", command=self.browse_folder).pack(side=tk.LEFT)

        opt_frame = ttk.LabelFrame(self.root, text="Operations", padding=8)
        opt_frame.pack(fill=tk.X, padx=10, pady=(5, 0))

        self.meta_fix = tk.BooleanVar(value=True)
        self.meta_mvhd = tk.BooleanVar(value=True)
        self.meta_ts = tk.BooleanVar(value=True)
        self.meta_dummy = tk.BooleanVar(value=False)
        self.meta_rename = tk.BooleanVar(value=True)

        cb_row = ttk.Frame(opt_frame)
        cb_row.pack(fill=tk.X)
        ttk.Checkbutton(cb_row, text="Fix EXIF/QuickTime/Android video dates", variable=self.meta_fix).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_row, text="Fix MP4 mvhd header year", variable=self.meta_mvhd).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_row, text="Set file timestamps (survives zip/transfer)", variable=self.meta_ts).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_row, text="Year-end dummy date for dateless files", variable=self.meta_dummy).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_row, text="Rename files to YYYYMMDD_HHMMSS", variable=self.meta_rename).pack(side=tk.LEFT, padx=5)

        table_frame = ttk.Frame(self.root)
        table_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        columns = ("name", "proposed", "pattern", "year", "exif", "qt", "keys", "mvhd", "ts", "rename")
        self.meta_tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")
        self.meta_tree.heading("name", text="Filename")
        self.meta_tree.heading("proposed", text="Proposed")
        self.meta_tree.heading("pattern", text="Pattern")
        self.meta_tree.heading("year", text="Year")
        self.meta_tree.heading("exif", text="EXIF")
        self.meta_tree.heading("qt", text="QT")
        self.meta_tree.heading("keys", text="Keys")
        self.meta_tree.heading("mvhd", text="mvhd")
        self.meta_tree.heading("ts", text="TS")
        self.meta_tree.heading("rename", text="Rename")

        self.meta_tree.column("name", width=220, minwidth=100)
        self.meta_tree.column("proposed", width=170, minwidth=80)
        self.meta_tree.column("pattern", width=100, minwidth=60)
        self.meta_tree.column("year", width=50, minwidth=40, anchor=tk.CENTER)
        self.meta_tree.column("exif", width=45, minwidth=35, anchor=tk.CENTER)
        self.meta_tree.column("qt", width=35, minwidth=30, anchor=tk.CENTER)
        self.meta_tree.column("keys", width=35, minwidth=30, anchor=tk.CENTER)
        self.meta_tree.column("mvhd", width=40, minwidth=30, anchor=tk.CENTER)
        self.meta_tree.column("ts", width=30, minwidth=25, anchor=tk.CENTER)
        self.meta_tree.column("rename", width=50, minwidth=40, anchor=tk.CENTER)

        vsb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.meta_tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.meta_tree.xview)
        self.meta_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.meta_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self.meta_tree.tag_configure("fix", foreground="#856404", background="#FFF3CD")
        self.meta_tree.tag_configure("ok", foreground="#155724")

        btn_frame = ttk.Frame(self.root, padding=(10, 0, 10, 5))
        btn_frame.pack(fill=tk.X)
        self.meta_count = ttk.Label(btn_frame, text="")
        self.meta_count.pack(side=tk.LEFT)
        ttk.Button(btn_frame, text="Undo", command=self.meta_undo).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Export CSV", command=self.meta_export).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Execute", command=self.meta_execute).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Scan", command=self.meta_scan).pack(side=tk.RIGHT, padx=3)

        bottom_frame = ttk.Frame(self.root)
        bottom_frame.pack(fill=tk.X, padx=10, pady=(0, 5))
        self.stats_var = tk.StringVar(value="Ready")
        stats_bar = ttk.Label(bottom_frame, textvariable=self.stats_var, relief=tk.SUNKEN, anchor=tk.W, padding=5)
        stats_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress = ttk.Progressbar(bottom_frame, mode="determinate", length=200)
        self.progress.pack(side=tk.RIGHT, padx=(10, 0))

    def _update_folder(self):
        folder = self.folder_var.get().strip()
        if os.path.isdir(folder):
            self.selected_dir = folder

    def browse_folder(self):
        folder = filedialog.askdirectory(title="Select folder", initialdir=self.selected_dir)
        if folder:
            self.selected_dir = folder
            self.folder_var.set(folder)

    def meta_scan(self):
        folder = self.folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showerror("Error", "Select a valid folder.")
            return
        self.selected_dir = folder
        self.meta_tree.delete(*self.meta_tree.get_children())
        self.meta_results = []
        self.stats_var.set("Scanning metadata...")
        self.progress["value"] = 0
        self.root.update()

        def thread():
            def cb(current, total, results):
                def update():
                    self.progress["maximum"] = total
                    self.progress["value"] = current
                    if current == total:
                        self._meta_scan_done(results)
                self.root.after(0, update)
            scan_metadata(folder, cb)

        threading.Thread(target=thread, daemon=True).start()

    def _meta_scan_done(self, results):
        self.meta_results = results
        self.meta_tree.delete(*self.meta_tree.get_children())
        needs_fix = sum(1 for r in results if r.get("needs_any_fix"))
        needs_rename = sum(1 for r in results if r.get("needs_rename"))

        if not results:
            self.stats_var.set("No media files found.")
            self.meta_count.config(text="")
            return

        self.stats_var.set(f"{len(results)} files, {needs_fix} need metadata fix, {needs_rename} need rename")
        self.meta_count.config(text=f"{len(results)} files | {needs_fix} fix | {needs_rename} rename")

        for r in results:
            tag = "ok"
            if r.get("needs_any_fix") or r.get("needs_rename"):
                tag = "fix"
            self.meta_tree.insert("", tk.END, values=(
                r["old_name"],
                r.get("proposed_name") or "\u2014",
                r["pattern"],
                str(r["date_year"]) if r["date_year"] else "\u2014",
                "\u2713" if r["needs_exif"] else "",
                "\u2713" if r["needs_qtd"] else "",
                "\u2713" if r["needs_keys_date"] else "",
                "\u2713" if r["needs_mvhd"] else "",
                "\u2713" if r["needs_timestamps"] else "",
                "\u2713" if r["needs_rename"] else "",
            ), tags=(tag,))

    def meta_execute(self):
        if not self.meta_results:
            messagebox.showinfo("Info", "Scan first.")
            return

        folder = self.folder_var.get().strip()
        self.selected_dir = folder
        do_fix = self.meta_fix.get()
        do_mvhd = self.meta_mvhd.get()
        do_ts = self.meta_ts.get()
        do_dummy = self.meta_dummy.get()
        do_ren = self.meta_rename.get()

        if not any([do_fix, do_mvhd, do_ts, do_dummy, do_ren]):
            messagebox.showinfo("Info", "Select at least one operation.")
            return

        targets = [r for r in self.meta_results if r.get("has_date")]

        msg_parts = []
        if do_fix: msg_parts.append("Fix EXIF/QT/KeysDate")
        if do_mvhd: msg_parts.append("Fix mvhd")
        if do_ts: msg_parts.append("Fix timestamps")
        if do_dummy: msg_parts.append("Assign dummy dates")
        if do_ren: msg_parts.append("Rename files")

        count = sum(1 for r in targets if
            (do_fix and (r["needs_exif"] or r["needs_qtd"] or r["needs_keys_date"] or r["needs_mvhd"] or r["needs_timestamps"]))
            or (do_dummy and r.get("needs_dummy_date"))
            or (do_ren and r["needs_rename"]))
        if count == 0:
            messagebox.showinfo("Info", "Nothing to do \u2014 all files are up to date.")
            return

        if not messagebox.askyesno("Confirm", f"Execute on {count} files?\n\n" + "\n".join("\u2022 " + p for p in msg_parts) + "\n\nUndo log will be saved."):
            return

        undo_data = []
        stats = {"exif": 0, "qtd": 0, "keys": 0, "mvhd": 0, "ts": 0, "dummy": 0, "rename": 0, "errors": 0}
        total_jobs = len(targets)

        for idx, r in enumerate(targets):
            try:
                is_dummy = r.get("needs_dummy_date") and do_dummy

                if do_fix or is_dummy:
                    if r["needs_exif"] and (do_fix or is_dummy):
                        write_exif_jpeg(r["filepath"], r["dt"])
                        stats["exif"] += 1
                    if r["needs_qtd"] and (do_fix or is_dummy):
                        write_qt_date(r["filepath"], r["dt"])
                        stats["qtd"] += 1
                    if r["needs_keys_date"] and (do_fix or is_dummy):
                        if write_keys_creationdate(r["filepath"], r["dt"]):
                            stats["keys"] += 1
                    if r["needs_mvhd"] and (do_mvhd or is_dummy):
                        if patch_mvhd(r["filepath"], r["dt"]):
                            stats["mvhd"] += 1
                    if r["needs_timestamps"] and (do_ts or is_dummy):
                        set_file_timestamps(r["filepath"], r["dt"])
                        stats["ts"] += 1
                    if is_dummy:
                        stats["dummy"] += 1

                if do_ren and r["needs_rename"]:
                    dirpath = os.path.dirname(r["filepath"])
                    new_name = r["proposed_name"]
                    new_path = os.path.join(dirpath, new_name)
                    counter = 1
                    candidate = new_path
                    while os.path.exists(candidate) and candidate != r["filepath"]:
                        base = r["dt"].strftime("%Y%m%d_%H%M%S")
                        candidate = os.path.join(dirpath, f"{base} ({counter}){r['ext']}")
                        counter += 1
                    os.rename(r["filepath"], candidate)
                    undo_data.append({"old": r["filepath"], "new": candidate})
                    stats["rename"] += 1

            except Exception as e:
                stats["errors"] += 1
                print(f"Error: {r['old_name']} -> {e}")
                errors_dir = os.path.join(self.selected_dir, "_errors")
                rel = os.path.relpath(os.path.dirname(r["filepath"]), self.selected_dir)
                dst = os.path.join(errors_dir, rel, r["old_name"])
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.move(r["filepath"], dst)
                except Exception:
                    pass

            self.progress["maximum"] = total_jobs
            self.progress["value"] = idx + 1
            self.root.update()

        if undo_data:
            undo_path = os.path.join(self.selected_dir, UNDO_RENAMER)
            try:
                existing = []
                if os.path.exists(undo_path):
                    with open(undo_path, "r") as f:
                        existing = json.load(f)
                existing.append({"timestamp": datetime.now().isoformat(), "operations": undo_data})
                with open(undo_path, "w") as f:
                    json.dump(existing, f, indent=2)
            except Exception as e:
                print(f"Undo log error: {e}")

        msg = "Done!"
        for k, v in stats.items():
            if v:
                msg += f"\n  {k}: {v}"
        messagebox.showinfo("Complete", msg)
        self.meta_scan()

    def meta_undo(self):
        folder = self.folder_var.get().strip()
        if not folder:
            messagebox.showerror("Error", "Select a folder.")
            return
        self.selected_dir = folder
        undo_path = os.path.join(folder, UNDO_RENAMER)
        if not os.path.exists(undo_path):
            messagebox.showinfo("Undo", "No undo log found.")
            return
        try:
            with open(undo_path, "r") as f:
                sessions = json.load(f)
        except Exception as e:
            messagebox.showerror("Error", f"Failed: {e}")
            return
        if not sessions:
            messagebox.showinfo("Undo", "Undo log empty.")
            return
        last = sessions[-1]
        ops = last["operations"]
        if not messagebox.askyesno("Confirm", f"Undo last rename ({len(ops)} files)?"):
            return
        restored = 0
        errors = 0
        for op in reversed(ops):
            try:
                if os.path.exists(op["new"]):
                    os.rename(op["new"], op["old"])
                    restored += 1
            except Exception as e:
                errors += 1
        sessions.pop()
        with open(undo_path, "w") as f:
            json.dump(sessions, f, indent=2)
        if not sessions:
            os.remove(undo_path)
        messagebox.showinfo("Done", f"Restored: {restored}\nErrors: {errors}")
        self.meta_scan()

    def meta_export(self):
        if not self.meta_results:
            messagebox.showinfo("Info", "Nothing to export.")
            return
        folder = self.folder_var.get().strip()
        report_path = os.path.join(folder, "photo_renamer_report.csv")
        try:
            with open(report_path, "w", newline="") as f:
                f.write("Current,Proposed,Pattern,Folder,Date Year,Has Date,Year Mismatch,"
                        "Needs EXIF,Needs QT,Needs KeysDate,Needs mvhd,Needs Timestamps,Needs Rename,Full Path\n")
                for r in self.meta_results:
                    p = r["proposed_name"] if r["proposed_name"] else "\u2014"
                    dy = str(r["date_year"]) if r["date_year"] else "\u2014"
                    f.write(f'"{r["old_name"]}","{p}","{r["pattern"]}","{r["folder"]}",'
                            f'"{dy}","{r["has_date"]}","{r["year_mismatch"]}",'
                            f'"{r["needs_exif"]}","{r["needs_qtd"]}","{r["needs_keys_date"]}",'
                            f'"{r["needs_mvhd"]}","{r["needs_timestamps"]}",'
                            f'"{r["needs_rename"]}","{r["filepath"]}"\n')
            messagebox.showinfo("Exported", f"Saved:\n{report_path}")
        except Exception as e:
            messagebox.showerror("Error", f"Failed: {e}")


# ─── CLI ───────────────────────────────────────────────────────

def cli_main():
    import argparse
    parser = argparse.ArgumentParser(description="Scan and fix metadata in media files")
    parser.add_argument("folder", help="Folder containing media files")
    parser.add_argument("--fix", action="store_true", help="Fix EXIF/QuickTime metadata")
    parser.add_argument("--mvhd", action="store_true", help="Fix MP4 mvhd header year")
    parser.add_argument("--timestamps", action="store_true", help="Set file timestamps")
    parser.add_argument("--rename", action="store_true", help="Rename files to YYYYMMDD_HHMMSS")
    parser.add_argument("--dummy-dates", action="store_true", help="Assign year-end dummy dates")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    args = parser.parse_args()

    folder = args.folder
    if not os.path.isdir(folder):
        print(f"Error: {folder} is not a valid directory.")
        sys.exit(1)

    do_fix = args.fix
    do_mvhd = args.mvhd
    do_ts = args.timestamps
    do_ren = args.rename
    do_dummy = args.dummy_dates
    dry_run = args.dry_run

    print(f"Scanning {folder} ...")
    results = scan_metadata(folder, lambda c, t, r: None)

    if not results:
        print("No media files found.")
        return

    needs_fix = sum(1 for r in results if r.get("needs_any_fix"))
    needs_rename = sum(1 for r in results if r.get("needs_rename"))
    print(f"\n{len(results)} files, {needs_fix} need metadata fix, {needs_rename} need rename\n")

    for r in results:
        flags = ""
        if r["needs_exif"]: flags += " EXIF"
        if r["needs_qtd"]: flags += " QT"
        if r["needs_keys_date"]: flags += " KEYS"
        if r["needs_mvhd"]: flags += " MVHD"
        if r["needs_timestamps"]: flags += " TS"
        if r["needs_rename"]: flags += " RENAME"
        if r["needs_dummy_date"]: flags += " DUMMY"
        print(f"  {r['old_name']:45s} -> {r.get('proposed_name', '-'):25s} [{flags.strip()}]")

    if dry_run:
        print("\nDry run \u2014 no changes made.")
        return

    if not any([do_fix, do_mvhd, do_ts, do_ren, do_dummy]):
        print("\nNo operations requested (use --fix, --mvhd, --timestamps, --rename, --dummy-dates).")
        return

    targets = [r for r in results if r.get("has_date")]
    undo_data = []
    stats = {"exif": 0, "qtd": 0, "keys": 0, "mvhd": 0, "ts": 0, "dummy": 0, "rename": 0, "errors": 0}

    print("\nExecuting...")
    for idx, r in enumerate(targets):
        try:
            is_dummy = r.get("needs_dummy_date") and do_dummy

            if do_fix or is_dummy:
                if r["needs_exif"] and (do_fix or is_dummy):
                    write_exif_jpeg(r["filepath"], r["dt"])
                    stats["exif"] += 1
                if r["needs_qtd"] and (do_fix or is_dummy):
                    write_qt_date(r["filepath"], r["dt"])
                    stats["qtd"] += 1
                if r["needs_keys_date"] and (do_fix or is_dummy):
                    if write_keys_creationdate(r["filepath"], r["dt"]):
                        stats["keys"] += 1
                if r["needs_mvhd"] and (do_mvhd or is_dummy):
                    if patch_mvhd(r["filepath"], r["dt"]):
                        stats["mvhd"] += 1
                if r["needs_timestamps"] and (do_ts or is_dummy):
                    set_file_timestamps(r["filepath"], r["dt"])
                    stats["ts"] += 1
                if is_dummy:
                    stats["dummy"] += 1

            if do_ren and r["needs_rename"]:
                dirpath = os.path.dirname(r["filepath"])
                new_name = r["proposed_name"]
                new_path = os.path.join(dirpath, new_name)
                counter = 1
                candidate = new_path
                while os.path.exists(candidate) and candidate != r["filepath"]:
                    base = r["dt"].strftime("%Y%m%d_%H%M%S")
                    candidate = os.path.join(dirpath, f"{base} ({counter}){r['ext']}")
                    counter += 1
                os.rename(r["filepath"], candidate)
                undo_data.append({"old": r["filepath"], "new": candidate})
                stats["rename"] += 1

        except Exception as e:
            stats["errors"] += 1
            print(f"  Error: {r['old_name']} -> {e}")
            errors_dir = os.path.join(folder, "_errors")
            rel = os.path.relpath(os.path.dirname(r["filepath"]), folder)
            dst = os.path.join(errors_dir, rel, r["old_name"])
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(r["filepath"], dst)
            except Exception:
                pass

        print(f"  [{idx + 1}/{len(targets)}]", end="\r")

    print("\n")
    if undo_data:
        undo_path = os.path.join(folder, UNDO_RENAMER)
        try:
            existing = []
            if os.path.exists(undo_path):
                with open(undo_path, "r") as f:
                    existing = json.load(f)
            existing.append({"timestamp": datetime.now().isoformat(), "operations": undo_data})
            with open(undo_path, "w") as f:
                json.dump(existing, f, indent=2)
        except Exception as e:
            print(f"Undo log error: {e}")

    print("Done!")
    for k, v in stats.items():
        if v:
            print(f"  {k}: {v}")


def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        cli_main()
        return

    missing = []
    if piexif is None:
        missing.append("piexif")
    if MP4 is None:
        missing.append("mutagen")
    if missing:
        print(f"Missing packages: pip install {' '.join(missing)}")

    root = tk.Tk()
    app = MetadataFixerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
