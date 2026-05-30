#!/usr/bin/env python3
"""
deduplicator.py — Find and move duplicate media files.

Scans a folder for duplicate media files by MD5 hash and groups them.
The first file in each group (sorted: plain names before copy suffixes,
year-named folders first) is kept; the rest are moved to a
duplicates/<folder>/ subfolder.

Usage:
  GUI:  python deduplicator.py
  CLI:  python deduplicator.py <folder> --cli [--execute]
"""

import os, re, hashlib, json, shutil, threading, sys
from collections import defaultdict
from datetime import datetime

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".mp4", ".m4v", ".mov", ".heic", ".gif", ".png", ".webp"}
SKIP_FOLDERS = {"duplicates", "_live_video_components", "_sidecar_jsons", "__pycache__", "testing", "_errors"}
UNDO_DEDUP = "dedup_undo.json"


def has_dup_suffix(name):
    base = os.path.splitext(name)[0]
    return bool(re.search(r"\s*\(\d+\)\s*$", base))


def is_year_dir(name):
    return name.isdigit() and 1900 <= int(name) <= 2099


def format_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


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


def _keeper_sort_key(item):
    size, h, src_name, rel, fname, fp = item
    return (has_dup_suffix(fname), not is_year_dir(src_name), fname)


def scan_dedup(root, progress_callback):
    all_files = []
    for f in os.listdir(root):
        fp = os.path.join(root, f)
        if os.path.isfile(fp):
            ext = os.path.splitext(f)[1].lower()
            if ext in MEDIA_EXTENSIONS:
                all_files.append((os.path.basename(root), "", f, fp))
    for entry in sorted(os.listdir(root)):
        fp = os.path.join(root, entry)
        if os.path.isdir(fp) and entry not in SKIP_FOLDERS:
            for dirpath, _, filenames in os.walk(fp):
                for f in filenames:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in MEDIA_EXTENSIONS:
                        rel = os.path.relpath(dirpath, fp)
                        all_files.append((entry, rel, f, os.path.join(dirpath, f)))

    total = len(all_files)
    if total == 0:
        progress_callback(0, 0, [], 0, 0)
        return

    files_with_sig = []
    for idx, item in enumerate(all_files):
        src_name, rel, fname, fp = item
        size = os.path.getsize(fp)
        h = file_md5(fp)
        files_with_sig.append((size, h, src_name, rel, fname, fp))
        if (idx + 1) % 25 == 0 or idx == total - 1:
            progress_callback(idx + 1, total, None, 0, 0)

    groups = defaultdict(list)
    for item in files_with_sig:
        size, h, src_name, rel, fname, fp = item
        if h is not None:
            groups[(size, h)].append(item)

    results = []
    dup_count = 0
    group_count = 0

    for key, files in sorted(groups.items()):
        if len(files) <= 1:
            continue
        group_count += 1
        files.sort(key=_keeper_sort_key)
        for i, (size, h, src_name, rel, fname, fp) in enumerate(files):
            is_keeper = (i == 0)
            if not is_keeper:
                dup_count += 1
            results.append({
                "hash": h[:12],
                "size": size,
                "size_str": format_size(size),
                "folder": src_name,
                "filename": fname,
                "filepath": fp,
                "is_keeper": is_keeper,
                "is_dup": not is_keeper,
            })

    if group_count > 0:
        progress_callback(total, total, results, group_count, dup_count)
    else:
        progress_callback(total, total, [], 0, 0)
    return results


# ─── GUI ───────────────────────────────────────────────────────

class DedupApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Deduplicator")
        self.root.geometry("1000x650")
        self.root.minsize(700, 400)
        self.selected_dir = os.path.dirname(os.path.abspath(__file__))
        self.dedup_results = []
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

        table_frame = ttk.Frame(self.root)
        table_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        columns = ("hash", "size", "folder", "filename", "status")
        self.dedup_tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended")
        self.dedup_tree.heading("hash", text="Content Hash")
        self.dedup_tree.heading("size", text="Size")
        self.dedup_tree.heading("folder", text="Folder")
        self.dedup_tree.heading("filename", text="Filename")
        self.dedup_tree.heading("status", text="Status")

        self.dedup_tree.column("hash", width=130, minwidth=80)
        self.dedup_tree.column("size", width=80, minwidth=60, anchor=tk.CENTER)
        self.dedup_tree.column("folder", width=80, minwidth=50)
        self.dedup_tree.column("filename", width=320, minwidth=150)
        self.dedup_tree.column("status", width=80, minwidth=60, anchor=tk.CENTER)

        vsb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.dedup_tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.dedup_tree.xview)
        self.dedup_tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.dedup_tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        self.dedup_tree.tag_configure("keeper", foreground="#155724")
        self.dedup_tree.tag_configure("dup", foreground="#856404", background="#FFF3CD")

        btn_frame = ttk.Frame(self.root, padding=(10, 0, 10, 5))
        btn_frame.pack(fill=tk.X)
        self.dedup_count = ttk.Label(btn_frame, text="")
        self.dedup_count.pack(side=tk.LEFT)
        ttk.Button(btn_frame, text="Undo Last", command=self.dedup_undo).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Execute", command=self.dedup_execute).pack(side=tk.RIGHT, padx=3)
        ttk.Button(btn_frame, text="Scan", command=self.dedup_scan).pack(side=tk.RIGHT, padx=3)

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

    def dedup_scan(self):
        folder = self.folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showerror("Error", "Select a valid folder.")
            return
        self.selected_dir = folder
        self.dedup_tree.delete(*self.dedup_tree.get_children())
        self.dedup_results = []
        self.stats_var.set("Scanning for duplicates...")
        self.progress["value"] = 0
        self.root.update()

        def thread():
            def cb(current, total, results, groups, dup_copies):
                def update():
                    self.progress["maximum"] = total
                    self.progress["value"] = current
                    if current == total:
                        self._dedup_scan_done(results, groups, dup_copies)
                self.root.after(0, update)
            scan_dedup(folder, cb)

        threading.Thread(target=thread, daemon=True).start()

    def _dedup_scan_done(self, results, groups, dup_copies):
        self.dedup_results = results
        self.dedup_tree.delete(*self.dedup_tree.get_children())

        if groups == 0:
            self.stats_var.set("No duplicates found.")
            self.dedup_count.config(text="All files unique")
            return

        self.stats_var.set(f"Found {groups} duplicate groups ({dup_copies} removable copies)")
        self.dedup_count.config(text=f"{len(results)} files in {groups} groups, {dup_copies} to move")

        for r in results:
            tag = "keeper" if r["is_keeper"] else "dup"
            status = "KEEP" if r["is_keeper"] else "MOVE"
            self.dedup_tree.insert("", tk.END,
                values=(r["hash"], r["size_str"], r["folder"], r["filename"], status),
                tags=(tag,))

    def dedup_execute(self):
        if not self.dedup_results:
            messagebox.showinfo("Info", "Scan first.")
            return

        to_move = [r for r in self.dedup_results if r["is_dup"]]
        if not to_move:
            messagebox.showinfo("Info", "No duplicates to move.")
            return

        folder = self.folder_var.get().strip()
        self.selected_dir = folder
        dupes_dir = os.path.join(folder, "duplicates")

        if not messagebox.askyesno("Confirm", f"Move {len(to_move)} duplicate files to:\n{dupes_dir}/\n\nUndo log will be saved."):
            return

        undo_session = {"timestamp": datetime.now().isoformat(), "operations": []}
        moved = 0
        errors = 0
        total_jobs = len(to_move)

        for idx, r in enumerate(to_move):
            src = r["filepath"]
            rel = os.path.relpath(os.path.dirname(src), os.path.join(folder, r["folder"]))
            dst_dir = os.path.join(dupes_dir, r["folder"], rel)
            dst = os.path.join(dst_dir, r["filename"])

            counter = 1
            candidate = dst
            while os.path.exists(candidate):
                base, ext = os.path.splitext(r["filename"])
                candidate = os.path.join(dst_dir, f"{base}_{counter}{ext}")
                counter += 1
            dst = candidate

            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                undo_session["operations"].append({"src": src, "dst": dst})
                moved += 1
            except Exception as e:
                errors += 1
                print(f"Error: {r['filename']} -> {e}")

            self.progress["maximum"] = total_jobs
            self.progress["value"] = idx + 1
            self.root.update()

        if undo_session["operations"]:
            undo_path = os.path.join(folder, UNDO_DEDUP)
            existing = []
            if os.path.exists(undo_path):
                try:
                    with open(undo_path, "r") as f:
                        existing = json.load(f)
                except Exception:
                    pass
            existing.append(undo_session)
            with open(undo_path, "w") as f:
                json.dump(existing, f, indent=2)

        messagebox.showinfo("Done", f"Moved: {moved}\nErrors: {errors}")
        self.dedup_scan()

    def dedup_undo(self):
        folder = self.folder_var.get().strip()
        if not folder:
            messagebox.showerror("Error", "No folder selected.")
            return
        self.selected_dir = folder
        undo_path = os.path.join(folder, UNDO_DEDUP)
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
        if not messagebox.askyesno("Confirm", f"Undo last dedup ({len(ops)} files)?"):
            return
        restored = 0
        errors = 0
        for op in reversed(ops):
            src, dst = op["src"], op["dst"]
            try:
                if os.path.exists(dst):
                    os.makedirs(os.path.dirname(src), exist_ok=True)
                    shutil.move(dst, src)
                    restored += 1
            except Exception as e:
                errors += 1
        sessions.pop()
        with open(undo_path, "w") as f:
            json.dump(sessions, f, indent=2)
        if not sessions:
            os.remove(undo_path)
        messagebox.showinfo("Done", f"Restored: {restored}\nErrors: {errors}")
        self.dedup_scan()


# ─── CLI ───────────────────────────────────────────────────────

def cli_main():
    import argparse
    parser = argparse.ArgumentParser(description="Find and remove duplicate media files")
    parser.add_argument("folder", help="Folder containing media files")
    parser.add_argument("--execute", action="store_true", help="Move duplicates to dupes_dir/ folder")
    args = parser.parse_args()

    folder = args.folder
    if not os.path.isdir(folder):
        print(f"Error: {folder} is not a valid directory.")
        sys.exit(1)

    do_execute = args.execute

    print("Scanning for duplicates...")
    all_results = []

    def progress_cb(current, total, results, groups, dup_copies):
        if results is not None:
            all_results.clear()
            all_results.extend(results)
        print(f"  {current}/{total}", end="\r")

    scan_dedup(folder, progress_cb)
    print()

    to_move = [r for r in all_results if not r["is_keeper"]]
    keepers = [r for r in all_results if r["is_keeper"]]

    if not all_results:
        print("No duplicate groups found.")
        return

    print(f"\n{len(keepers)} keepers, {len(to_move)} duplicates to move in {sum(1 for r in all_results if r['is_keeper'])} groups" if keepers else "0 groups")
    # Count unique groups
    seen_hashes = set()
    for r in keepers:
        seen_hashes.add(r["hash"])
    print(f"Duplicate groups: {len(seen_hashes)}")

    for r in all_results:
        status = "KEEP" if r["is_keeper"] else "MOVE"
        print(f"  [{status}] {r['filename']:45s} {r['size_str']:>8s}  {r['folder']}")

    if not do_execute:
        print("\nUse --execute to move duplicates.")
        return

    if not to_move:
        print("No duplicates to move.")
        return

    dupes_dir = os.path.join(folder, "duplicates")
    print(f"\nMoving {len(to_move)} files to {dupes_dir}/ ...")

    undo_session = {"timestamp": datetime.now().isoformat(), "operations": []}
    moved = 0
    errors = 0

    for idx, r in enumerate(to_move):
        src = r["filepath"]
        rel = os.path.relpath(os.path.dirname(src), os.path.join(folder, r["folder"]))
        dst_dir = os.path.join(dupes_dir, r["folder"], rel)
        dst = os.path.join(dst_dir, r["filename"])

        counter = 1
        candidate = dst
        while os.path.exists(candidate):
            base, ext = os.path.splitext(r["filename"])
            candidate = os.path.join(dst_dir, f"{base}_{counter}{ext}")
            counter += 1
        dst = candidate

        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            undo_session["operations"].append({"src": src, "dst": dst})
            moved += 1
        except Exception as e:
            errors += 1
            print(f"  Error: {r['filename']} -> {e}")

        print(f"  [{idx + 1}/{len(to_move)}]", end="\r")

    print()
    if undo_session["operations"]:
        undo_path = os.path.join(folder, UNDO_DEDUP)
        existing = []
        if os.path.exists(undo_path):
            try:
                with open(undo_path, "r") as f:
                    existing = json.load(f)
            except Exception:
                pass
        existing.append(undo_session)
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)

    print(f"Done! Moved: {moved}, Errors: {errors}")


def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        cli_main()
        return

    root = tk.Tk()
    app = DedupApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
