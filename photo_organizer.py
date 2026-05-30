#!/usr/bin/env python3
"""
photo_organizer.py — Organize photos & videos by date into YYYY/ or YYYY/MM-MonthName/ folders.

Extracts dates from EXIF metadata, filename patterns, and file timestamps.
Supports undo via organizer_undo.json.

Usage:
    python photo_organizer.py                    # GUI mode
    python photo_organizer.py <src> <dst> --cli [--by-month] [--copy]
"""

import os
import sys
import re
import json
import shutil
import hashlib
import threading
from datetime import datetime, timezone
from collections import defaultdict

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

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".mp4", ".m4v", ".mov", ".heic", ".gif", ".png", ".webp"}
SKIP_FOLDERS = {"duplicates", "_live_video_components", "_sidecar_jsons", "__pycache__", "testing"}
UNDO_FILE = "organizer_undo.json"

MONTH_NAMES = ["", "January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December"]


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


def get_file_timestamp_date(filepath):
    try:
        ts = os.path.getmtime(filepath)
        dt = datetime.fromtimestamp(ts)
        if 1900 <= dt.year <= 2099:
            return dt
    except Exception:
        pass
    try:
        ts = os.path.getctime(filepath)
        dt = datetime.fromtimestamp(ts)
        if 1900 <= dt.year <= 2099:
            return dt
    except Exception:
        pass
    return None


def extract_date(filepath, ext):
    dt = get_datetime_from_metadata(filepath, ext)
    if dt:
        return dt
    dt = parse_date_from_filename(os.path.basename(filepath))
    if dt:
        return dt
    return get_file_timestamp_date(filepath)


def file_md5(filepath):
    try:
        h = hashlib.md5()
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def format_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def target_folder_name(dt, by_month):
    if by_month:
        return f"{dt.year:04d}/{dt.month:02d}-{MONTH_NAMES[dt.month]}"
    return str(dt.year)


def safe_filename(dt, ext):
    return dt.strftime("%Y%m%d_%H%M%S") + ext


# ──────────────── SCAN ────────────────

def scan_organize(src_root, dest_root, by_month, progress_callback):
    all_files = []
    for f in os.listdir(src_root):
        fp = os.path.join(src_root, f)
        if os.path.isfile(fp):
            ext = os.path.splitext(f)[1].lower()
            if ext in MEDIA_EXTENSIONS:
                all_files.append((os.path.basename(src_root), "", f, fp))
    for entry in sorted(os.listdir(src_root)):
        fp = os.path.join(src_root, entry)
        if os.path.isdir(fp) and entry not in SKIP_FOLDERS:
            for dirpath, _, filenames in os.walk(fp):
                for f in filenames:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in MEDIA_EXTENSIONS:
                        rel = os.path.relpath(dirpath, fp)
                        all_files.append((entry, rel, f, os.path.join(dirpath, f)))

    total = len(all_files)
    if total == 0:
        progress_callback(0, 0, [], 0, 0, 0)
        return

    results = []
    no_date = 0
    organized = 0
    for idx, (src_name, rel, fname, fp) in enumerate(all_files):
        ext = os.path.splitext(fname)[1].lower()
        dt = extract_date(fp, ext)

        if dt:
            target_dir = os.path.join(dest_root, target_folder_name(dt, by_month))
            target_name = fname
            rel_path = os.path.join(target_folder_name(dt, by_month), fname)
            organized += 1
        else:
            target_dir = os.path.join(dest_root, "NoDate")
            target_name = fname
            rel_path = os.path.join("NoDate", fname)

        target_path = os.path.join(target_dir, target_name)

        results.append({
            "src": fp,
            "fname": fname,
            "folder": src_name,
            "dt": dt,
            "date_str": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "\u2014",
            "target_dir": target_dir,
            "target_name": target_name,
            "target_path": target_path,
            "rel_path": rel_path,
            "will_move": True,
        })

        if (idx + 1) % 25 == 0 or idx == total - 1:
            progress_callback(idx + 1, total, results, organized, no_date)

    return results


# ──────────────── EXECUTE ────────────────

def execute_organize(results, action, undo_path, progress_callback):
    undo_data = []
    moved = 0
    skipped = 0
    errors = 0
    total = len(results)

    for idx, r in enumerate(results):
        if not r["will_move"]:
            skipped += 1
            progress_callback(idx + 1, total, moved, skipped, errors)
            continue

        src = r["src"]
        dst_dir = r["target_dir"]
        dst = r["target_path"]

        try:
            os.makedirs(dst_dir, exist_ok=True)

            if os.path.exists(dst):
                src_size = os.path.getsize(src)
                dst_size = os.path.getsize(dst)
                if src_size == dst_size:
                    src_hash = file_md5(src)
                    dst_hash = file_md5(dst)
                    if src_hash and dst_hash and src_hash == dst_hash:
                        if action == "move":
                            os.remove(src)
                            undo_data.append({"action": "delete", "path": src})
                        skipped += 1
                        progress_callback(idx + 1, total, moved, skipped, errors)
                        continue

                base, ext = os.path.splitext(r["target_name"])
                counter = 1
                while os.path.exists(dst):
                    dst = os.path.join(dst_dir, f"{base}_{counter}{ext}")
                    counter += 1

            if action == "move":
                shutil.move(src, dst)
            else:
                shutil.copy2(src, dst)

            undo_data.append({"action": action, "src": src, "dst": dst})
            moved += 1
        except Exception as e:
            errors += 1
            print(f"Error processing {r['fname']}: {e}")

        progress_callback(idx + 1, total, moved, skipped, errors)

    if undo_data:
        existing = []
        if os.path.exists(undo_path):
            try:
                with open(undo_path, "r") as f:
                    existing = json.load(f)
            except Exception:
                pass
        existing.append({
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "operations": undo_data,
        })
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)

    return moved, skipped, errors


# ──────────────── GUI ────────────────

class OrganizerApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Photo Organizer")
        self.root.geometry("1100x650")
        self.root.minsize(800, 450)

        self.selected_src = ""
        self.selected_dst = ""
        self.results = []

        style = ttk.Style()
        style.theme_use("vista" if "vista" in style.theme_names() else "clam")

        self._build_ui()

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        # ── Folder selection ──
        folder_frame = ttk.LabelFrame(main, text="Folders", padding=8)
        folder_frame.pack(fill=tk.X, pady=(0, 5))

        ttk.Label(folder_frame, text="Source:").grid(row=0, column=0, sticky=tk.W, padx=(0, 5))
        self.src_var = tk.StringVar()
        self.src_entry = ttk.Entry(folder_frame, textvariable=self.src_var, width=50)
        self.src_entry.grid(row=0, column=1, sticky=tk.EW, padx=(0, 5))
        ttk.Button(folder_frame, text="Browse...", command=lambda: self._browse("src")).grid(row=0, column=2)

        ttk.Label(folder_frame, text="Dest:").grid(row=1, column=0, sticky=tk.W, padx=(0, 5), pady=(3, 0))
        self.dst_var = tk.StringVar()
        self.dst_entry = ttk.Entry(folder_frame, textvariable=self.dst_var, width=50)
        self.dst_entry.grid(row=1, column=1, sticky=tk.EW, padx=(0, 5), pady=(3, 0))
        ttk.Button(folder_frame, text="Browse...", command=lambda: self._browse("dst")).grid(row=1, column=2, pady=(3, 0))

        folder_frame.columnconfigure(1, weight=1)

        # ── Options ──
        opt_frame = ttk.LabelFrame(main, text="Options", padding=8)
        opt_frame.pack(fill=tk.X, pady=(0, 5))

        self.by_month = tk.BooleanVar(value=True)
        ttk.Radiobutton(opt_frame, text="Year only (2024/)", variable=self.by_month, value=False).pack(side=tk.LEFT, padx=5)
        ttk.Radiobutton(opt_frame, text="Year + Month (2024/01-January/)", variable=self.by_month, value=True).pack(side=tk.LEFT, padx=5)

        ttk.Separator(opt_frame, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=10)

        self.action_mode = tk.StringVar(value="move")
        ttk.Radiobutton(opt_frame, text="Move files", variable=self.action_mode, value="move").pack(side=tk.LEFT, padx=5)
        ttk.Radiobutton(opt_frame, text="Copy files", variable=self.action_mode, value="copy").pack(side=tk.LEFT, padx=5)

        # ── Table ──
        table_frame = ttk.Frame(main)
        table_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("fname", "date", "folder", "target")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")
        self.tree.heading("fname", text="Filename")
        self.tree.heading("date", text="Date")
        self.tree.heading("folder", text="Source Folder")
        self.tree.heading("target", text="Target Path")

        self.tree.column("fname", width=200, minwidth=100)
        self.tree.column("date", width=160, minwidth=100)
        self.tree.column("folder", width=100, minwidth=60)
        self.tree.column("target", width=350, minwidth=150)

        vsb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=0, column=2, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self.tree.tag_configure("has_date", foreground="#155724")
        self.tree.tag_configure("no_date", foreground="#856404", background="#FFF3CD")

        # ── Buttons ──
        btn_frame = ttk.Frame(main, padding=(0, 5, 0, 0))
        btn_frame.pack(fill=tk.X)

        self.count_label = ttk.Label(btn_frame, text="")
        self.count_label.pack(side=tk.LEFT)

        ttk.Button(btn_frame, text="Undo Last", command=self.undo).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Execute", command=self.execute).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Scan & Preview", command=self.start_scan).pack(side=tk.RIGHT, padx=3)

        # ── Status ──
        status_frame = ttk.Frame(self.root)
        status_frame.pack(fill=tk.X, padx=10, pady=(0, 5))

        self.stats_var = tk.StringVar(value="Ready")
        stats_bar = ttk.Label(status_frame, textvariable=self.stats_var, relief=tk.SUNKEN, anchor=tk.W, padding=5)
        stats_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.progress = ttk.Progressbar(status_frame, mode="determinate", length=200)
        self.progress.pack(side=tk.RIGHT, padx=(10, 0))

    def _browse(self, target):
        folder = filedialog.askdirectory(title=f"Select {'source' if target == 'src' else 'destination'} folder")
        if folder:
            if target == "src":
                self.src_var.set(folder)
                self.selected_src = folder
            else:
                self.dst_var.set(folder)
                self.selected_dst = folder

    def start_scan(self):
        src = self.src_var.get().strip()
        dst = self.dst_var.get().strip()

        if not src or not os.path.isdir(src):
            messagebox.showerror("Error", "Select a valid source folder.")
            return
        if not dst:
            dst = src
            self.dst_var.set(src)

        self.selected_src = src
        self.selected_dst = dst
        self.tree.delete(*self.tree.get_children())
        self.results = []
        self.stats_var.set("Scanning...")
        self.progress["value"] = 0
        self.root.update()

        def thread():
            def cb(current, total, results, organized, no_date):
                def update():
                    self.progress["maximum"] = total
                    self.progress["value"] = current
                    if current == total:
                        self._scan_done(results, organized, no_date)
                self.root.after(0, update)
            scan_organize(src, dst, self.by_month.get(), cb)

        threading.Thread(target=thread, daemon=True).start()

    def _scan_done(self, results, organized, no_date):
        self.results = results
        self.tree.delete(*self.tree.get_children())

        total = len(results)
        no_date_count = sum(1 for r in results if r["dt"] is None)

        if total == 0:
            self.stats_var.set("No media files found.")
            self.count_label.config(text="No files")
            return

        self.stats_var.set(f"Found {total} files ({organized} with dates, {no_date_count} without dates)")
        self.count_label.config(text=f"{total} files to organize")

        for r in results:
            tag = "no_date" if r["dt"] is None else "has_date"
            self.tree.insert("", tk.END,
                             values=(r["fname"], r["date_str"], r["folder"], r["rel_path"]),
                             tags=(tag,))

    def execute(self):
        if not self.results:
            messagebox.showinfo("Info", "Scan first.")
            return

        action = self.action_mode.get()
        dst = self.selected_dst
        total = len(self.results)

        msg = f"{action.title()} {total} files into:\n{dst}/\n\n"
        if self.by_month.get():
            msg += "Structure: YYYY/MM-MonthName/\n"
        else:
            msg += "Structure: YYYY/\n"
        msg += "\nUndo log will be saved."

        if not messagebox.askyesno("Confirm", msg):
            return

        undo_path = os.path.join(dst, UNDO_FILE)
        self.stats_var.set(f"Organizing ({action})...")

        def thread():
            def cb(current, total, moved, skipped, errors):
                def update():
                    self.progress["maximum"] = total
                    self.progress["value"] = current
                    if current == total:
                        self._execute_done(moved, skipped, errors)
                self.root.after(0, update)
            execute_organize(self.results, action, undo_path, cb)

        threading.Thread(target=thread, daemon=True).start()

    def _execute_done(self, moved, skipped, errors):
        msg = f"Done!\n  Moved: {moved}\n  Skipped (already exists): {skipped}\n  Errors: {errors}"
        messagebox.showinfo("Complete", msg)
        self.stats_var.set(f"Organized: {moved} files, {skipped} skipped, {errors} errors")
        self.start_scan()

    def undo(self):
        dst = self.selected_dst
        if not dst:
            dst = self.dst_var.get().strip()
        if not dst:
            messagebox.showerror("Error", "No destination folder.")
            return

        undo_path = os.path.join(dst, UNDO_FILE)
        if not os.path.exists(undo_path):
            messagebox.showinfo("Undo", "No undo log found.")
            return

        try:
            with open(undo_path, "r") as f:
                sessions = json.load(f)
        except Exception as e:
            messagebox.showerror("Error", f"Failed to read undo log: {e}")
            return

        if not sessions:
            messagebox.showinfo("Undo", "Undo log empty.")
            return

        last = sessions[-1]
        ops = last["operations"]
        action = last.get("action", "move")

        if not messagebox.askyesno("Confirm", f"Undo last organize ({len(ops)} operations, {action})?"):
            return

        restored = 0
        errors = 0
        for op in reversed(ops):
            try:
                if action == "move":
                    src, dst_path = op["src"], op["dst"]
                    if os.path.exists(dst_path):
                        os.makedirs(os.path.dirname(src), exist_ok=True)
                        shutil.move(dst_path, src)
                        restored += 1
                elif action == "copy":
                    dst_path = op["dst"]
                    if os.path.exists(dst_path):
                        os.remove(dst_path)
                        restored += 1
                elif op.get("action") == "delete":
                    pass
            except Exception as e:
                errors += 1
                print(f"Undo error: {e}")

        sessions.pop()
        with open(undo_path, "w") as f:
            json.dump(sessions, f, indent=2)
        if not sessions:
            os.remove(undo_path)

        messagebox.showinfo("Done", f"Undo complete\n  Restored: {restored}\n  Errors: {errors}")
        self.start_scan()


def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        import argparse
        parser = argparse.ArgumentParser(description="Photo Organizer")
        parser.add_argument("src", help="Source folder")
        parser.add_argument("dst", nargs="?", help="Destination folder (defaults to source)")
        parser.add_argument("--by-month", action="store_true", help="Organize into YYYY/MM-MonthName/")
        parser.add_argument("--copy", action="store_true", help="Copy instead of move")
        args = parser.parse_args()

        src = args.src
        dst = args.dst or src

        if not os.path.isdir(src):
            print(f"Error: source folder not found: {src}")
            return

        by_month = args.by_month
        action = "copy" if args.copy else "move"

        def progress_callback(current, total, results, organized, no_date):
            if current == 0 and total == 0:
                print("No media files found.")
                return
            if results and current == total:
                print(f"\nScan complete: {len(results)} files ({organized} with dates)")
            else:
                print(f"\rScanning... {current}/{total}", end="")

        results = scan_organize(src, dst, by_month, progress_callback)
        if not results:
            return

        print(f"\nOrganizing {len(results)} files ({action})...")

        def exec_callback(current, total, moved, skipped, errors):
            if current == total:
                print(f"\nDone — Moved: {moved}, Skipped: {skipped}, Errors: {errors}")
            else:
                print(f"\rOrganizing... {current}/{total}", end="")

        undo_path = os.path.join(dst, UNDO_FILE)
        execute_organize(results, action, undo_path, exec_callback)
    else:
        root = tk.Tk()
        app = OrganizerApp(root)
        root.mainloop()


if __name__ == "__main__":
    main()
