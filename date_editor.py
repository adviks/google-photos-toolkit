#!/usr/bin/env python3
"""
date_editor.py — GUI tool to manually set metadata dates on photos/videos.

Usage:
    python date_editor.py

Select a folder, pick files, set a date, and apply.
"""

import os
import sys
import struct
import subprocess
import threading
from datetime import datetime, timezone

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


class SetDateApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Manual Date Editor")
        self.root.geometry("950x650")
        self.root.minsize(750, 500)

        self.selected_dir = ""
        self.files = []

        style = ttk.Style()
        style.theme_use("vista" if "vista" in style.theme_names() else "clam")

        self._build_ui()

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=(10, 10, 10, 0))
        top.pack(fill=tk.X)
        ttk.Label(top, text="Folder:").pack(side=tk.LEFT)
        self.folder_var = tk.StringVar()
        self.folder_entry = ttk.Entry(top, textvariable=self.folder_var, width=50)
        self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        self.folder_entry.bind("<Return>", lambda e: self.scan())
        ttk.Button(top, text="Browse...", command=self.browse).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(top, text="Scan", command=self.scan).pack(side=tk.LEFT)

        main = ttk.Frame(self.root, padding=(10, 5))
        main.pack(fill=tk.BOTH, expand=True)

        list_frame = ttk.LabelFrame(main, text="Files", padding=4)
        list_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        columns = ("filename", "current_date", "ext")
        self.tree = ttk.Treeview(list_frame, columns=columns, show="headings", selectmode="extended")
        self.tree.heading("filename", text="Filename")
        self.tree.heading("current_date", text="Current Metadata Date")
        self.tree.heading("ext", text="Type")
        self.tree.column("filename", width=280, minwidth=150)
        self.tree.column("current_date", width=200, minwidth=120)
        self.tree.column("ext", width=60, minwidth=40, anchor=tk.CENTER)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.tree.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        editor = ttk.LabelFrame(main, text="Set Date", padding=10)
        editor.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))

        def spin(parent, label, from_, to, width):
            f = ttk.Frame(parent)
            f.pack(fill=tk.X, pady=2)
            ttk.Label(f, text=label, width=4).pack(side=tk.LEFT)
            var = tk.StringVar()
            w = ttk.Spinbox(f, from_=from_, to=to, textvariable=var, width=width, format="%02.0f" if from_ == 1 else "%.0f")
            w.pack(side=tk.RIGHT)
            return var, w

        self.yr_var, _ = spin(editor, "Year", 1900, 2099, 6)
        self.mo_var, _ = spin(editor, "Mon", 1, 12, 4)
        self.da_var, _ = spin(editor, "Day", 1, 31, 4)
        self.hr_var, _ = spin(editor, "Hour", 0, 23, 4)
        self.mi_var, _ = spin(editor, "Min", 0, 59, 4)
        self.sc_var, _ = spin(editor, "Sec", 0, 59, 4)

        ttk.Separator(editor, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=10)

        self.apply_btn = ttk.Button(editor, text="Apply to Selected", command=self.apply, state=tk.DISABLED)
        self.apply_btn.pack(fill=tk.X, pady=(0, 5))
        ttk.Button(editor, text="Now", command=self._fill_now).pack(fill=tk.X)

        ttk.Separator(editor, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=10)
        self.info_var = tk.StringVar(value="Select a file")
        ttk.Label(editor, textvariable=self.info_var, wraplength=180).pack(fill=tk.X)

        bottom = ttk.Frame(self.root, padding=(10, 0, 10, 5))
        bottom.pack(fill=tk.X)

        self.status_var = tk.StringVar(value="Ready")
        self.status_label = ttk.Label(bottom, textvariable=self.status_var, relief=tk.SUNKEN, anchor=tk.W, padding=5)
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.progress = ttk.Progressbar(bottom, mode="determinate", length=150)
        self.progress.pack(side=tk.RIGHT)

    def browse(self):
        folder = filedialog.askdirectory(title="Select folder with media files")
        if folder:
            self.folder_var.set(folder)

    def scan(self):
        folder = self.folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showerror("Error", "Select a valid folder.")
            return
        self.selected_dir = folder
        self.tree.delete(*self.tree.get_children())
        self.files = []
        self.status_var.set("Scanning...")
        self.progress["value"] = 0
        self.root.update()

        def thread():
            all_files = []
            for dirpath, dirnames, filenames in os.walk(folder):
                dirnames[:] = [d for d in dirnames if d not in SKIP_FOLDERS]
                for f in filenames:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in MEDIA_EXTENSIONS:
                        all_files.append((dirpath, f, ext))
            total = len(all_files)
            entries = []
            for idx, (dirpath, f, ext) in enumerate(all_files):
                fp = os.path.join(dirpath, f)
                dt = get_datetime_from_metadata(fp, ext)
                date_str = dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "\u2014"
                entries.append({"filepath": fp, "filename": f, "ext": ext, "dt": dt, "date_str": date_str})
                if (idx + 1) % 25 == 0 or idx == total - 1:
                    def progress_cb(cur=idx+1, tot=total):
                        self.progress["maximum"] = tot
                        self.progress["value"] = cur
                        self.status_var.set(f"Scanning... {cur}/{tot}")
                    self.root.after(0, progress_cb)
            self.root.after(0, lambda: self._scan_done(entries))
        threading.Thread(target=thread, daemon=True).start()

    def _scan_done(self, entries):
        self.files = entries
        self.tree.delete(*self.tree.get_children())
        for e in entries:
            self.tree.insert("", tk.END, values=(e["filename"], e["date_str"], e["ext"]))
        self.status_var.set(f"{len(entries)} files")
        self.apply_btn.configure(state=tk.DISABLED)
        self.info_var.set("Select a file")

    def _on_select(self, event):
        sel = self.tree.selection()
        if len(sel) == 1:
            idx = self.tree.index(sel[0])
            e = self.files[idx]
            if e["dt"]:
                self.yr_var.set(f"{e['dt'].year:04d}")
                self.mo_var.set(f"{e['dt'].month:02d}")
                self.da_var.set(f"{e['dt'].day:02d}")
                self.hr_var.set(f"{e['dt'].hour:02d}")
                self.mi_var.set(f"{e['dt'].minute:02d}")
                self.sc_var.set(f"{e['dt'].second:02d}")
                self.info_var.set(e["filename"])
            else:
                self._fill_now()
                self.info_var.set(f"No date found \u2014 defaults to now")
            self.apply_btn.configure(state=tk.NORMAL if sel else tk.DISABLED)
        elif sel:
            self.apply_btn.configure(state=tk.NORMAL)
            self.info_var.set(f"{len(sel)} files selected")
        else:
            self.apply_btn.configure(state=tk.DISABLED)
            self.info_var.set("Select a file")

    def _fill_now(self):
        now = datetime.now()
        self.yr_var.set(f"{now.year:04d}")
        self.mo_var.set(f"{now.month:02d}")
        self.da_var.set(f"{now.day:02d}")
        self.hr_var.set(f"{now.hour:02d}")
        self.mi_var.set(f"{now.minute:02d}")
        self.sc_var.set(f"{now.second:02d}")

    def apply(self):
        sel = self.tree.selection()
        if not sel:
            return
        try:
            dt = datetime(
                int(self.yr_var.get()),
                int(self.mo_var.get()),
                int(self.da_var.get()),
                int(self.hr_var.get()),
                int(self.mi_var.get()),
                int(self.sc_var.get()),
            )
        except ValueError as e:
            messagebox.showerror("Invalid Date", str(e))
            return

        indices = [self.tree.index(s) for s in sel]
        count = len(indices)
        if not messagebox.askyesno("Confirm", f"Set date to {dt.strftime('%Y-%m-%d %H:%M:%S')} on {count} file(s)?"):
            return

        ok = 0
        err = 0
        self.progress["maximum"] = count
        for i, idx in enumerate(indices):
            e = self.files[idx]
            fp = e["filepath"]
            ext = e["ext"]
            try:
                if ext in (".jpg", ".jpeg") and piexif:
                    write_exif_jpeg(fp, dt)
                if ext in (".mp4", ".m4v", ".mov") and MP4:
                    write_qt_date(fp, dt)
                    write_keys_creationdate(fp, dt)
                    patch_mvhd(fp, dt)
                set_file_timestamps(fp, dt)
                e["dt"] = dt
                e["date_str"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                ok += 1
            except Exception as ex:
                err += 1
                print(f"Error: {e['filename']} -> {ex}")
            self.progress["value"] = i + 1
            self.root.update()

        self._refresh_row(indices)
        self.status_var.set(f"Applied: {ok}, Errors: {err}")
        messagebox.showinfo("Done", f"Updated: {ok}\nErrors: {err}")

    def _refresh_row(self, indices):
        for idx in indices:
            e = self.files[idx]
            item = self.tree.get_children()[idx]
            self.tree.item(item, values=(e["filename"], e["date_str"], e["ext"]))


def main():
    root = tk.Tk()
    App = SetDateApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
