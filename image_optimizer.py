#!/usr/bin/env python3
"""
image_optimizer.py -- Standalone image optimization tool with GUI and CLI.
Re-encodes JPEGs at lower quality, optionally resizes to a maximum dimension,
and preserves EXIF metadata. Supports dry-run, undo, and full restore.
"""
import os
import sys
import shutil
import json
import threading
from pathlib import Path
from datetime import datetime

try:
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True
except ImportError:
    print("Pillow is required. Install with: pip install Pillow")
    sys.exit(1)

BACKUP_DIR_NAME = "_image_originals"
UNDO_FILE = "optimize_images_undo.json"

IMAGE_EXTENSIONS = {".jpg", ".jpeg"}

SHUTDOWN_REQUESTED = False


def get_image_info(path):
    try:
        img = Image.open(path)
        info = {
            "width": img.width,
            "height": img.height,
            "size_mb": path.stat().st_size / 1048576,
        }
        img.close()
        return info
    except Exception:
        return None


def optimize_image(src_path, scan_root, backup_root, quality, resize_threshold,
                   min_size_bytes, log=print):
    src = Path(src_path)
    size_bytes = src.stat().st_size

    if size_bytes < min_size_bytes:
        return "skipped_too_small"

    rel = src.relative_to(scan_root)
    backup_path = backup_root / rel

    backup_path.parent.mkdir(parents=True, exist_ok=True)

    if backup_path.exists():
        return "skipped_backup_exists"

    info = get_image_info(src)
    was_resized = False
    orig_w = orig_h = 0
    if info:
        orig_w, orig_h = info["width"], info["height"]

    shutil.move(str(src), str(backup_path))
    log(f"  Moved original to: {backup_path}")

    temp_path = backup_path.with_name(f"_{src.stem}_temp{src.suffix}")

    try:
        img = Image.open(backup_path)

        exif = img.info.get("exif", None)

        if resize_threshold > 0:
            w, h = img.width, img.height
            if max(w, h) > resize_threshold:
                if w > h:
                    new_w, new_h = resize_threshold, int(h * resize_threshold / w)
                else:
                    new_h, new_w = resize_threshold, int(w * resize_threshold / h)
                img = img.resize((new_w, new_h), Image.LANCZOS)
                was_resized = True
                log(f"  Resized: {w}x{h} -> {new_w}x{new_h}")

        save_kwargs = {"format": "JPEG", "quality": quality, "optimize": True}
        if exif:
            save_kwargs["exif"] = exif

        img.save(temp_path, **save_kwargs)
        img.close()

        if not temp_path.exists() or temp_path.stat().st_size < 1000:
            shutil.move(str(backup_path), str(src))
            temp_path.unlink(missing_ok=True)
            return "error:output_too_small"

    except Exception as e:
        shutil.move(str(backup_path), str(src))
        temp_path.unlink(missing_ok=True)
        return f"error:{e}"

    shutil.move(str(temp_path), str(src))

    orig_size = backup_path.stat().st_size
    new_size = src.stat().st_size
    savings = orig_size - new_size

    try:
        orig_mtime = os.path.getmtime(str(backup_path))
        os.utime(str(src), (orig_mtime, orig_mtime))
    except OSError:
        pass

    result = {
        "file": src.name,
        "original_mb": round(orig_size / 1048576, 1),
        "new_mb": round(new_size / 1048576, 1),
        "saved_mb": round(savings / 1048576, 1),
        "saved_percent": round(savings / orig_size * 100, 1) if orig_size else 0,
        "was_resized": was_resized,
    }
    if was_resized:
        result["orig_resolution"] = f"{orig_w}x{orig_h}"
        result["new_resolution"] = f"{img.width}x{img.height}" if not img else f"{new_w}x{new_h}"

    return result


def undo_last(root_dir, log=print):
    undo_path = Path(root_dir) / UNDO_FILE
    if not undo_path.exists():
        log(f"No undo file found at {undo_path}")
        return 0, 0

    with open(undo_path) as f:
        sessions = json.load(f)

    if not sessions:
        log("Undo log is empty.")
        return 0, 0

    last = sessions[-1]
    ops = last.get("operations", [])
    log(f"Undoing {len(ops)} operations from {last.get('timestamp', '?')}...")

    restored = 0
    errors = 0
    for op in reversed(ops):
        try:
            original = Path(op["original"])
            backup = Path(op["backup"])
            if not backup.exists():
                log(f"  Backup not found, skipping: {backup}")
                errors += 1
                continue
            if original.exists():
                original.unlink()
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(backup), str(original))
            _cleanup_empty_dirs(backup.parent, Path(root_dir) / BACKUP_DIR_NAME)
            restored += 1
        except Exception as e:
            errors += 1
            log(f"  Error restoring {op.get('original', '?')}: {e}")

    sessions.pop()
    if sessions:
        with open(undo_path, "w") as f:
            json.dump(sessions, f, indent=2)
    else:
        undo_path.unlink(missing_ok=True)

    return restored, errors


def restore_all(root_dir, log=print):
    backup_root = Path(root_dir) / BACKUP_DIR_NAME
    if not backup_root.exists():
        log(f"No backup directory found at {backup_root}")
        return 0, 0

    restored = 0
    errors = 0
    for backup_file in sorted(backup_root.rglob("*")):
        if not backup_file.is_file():
            continue
        rel = backup_file.relative_to(backup_root)
        original = Path(root_dir) / rel
        try:
            if original.exists():
                original.unlink()
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(backup_file), str(original))
            restored += 1
        except Exception as e:
            errors += 1
            log(f"  Error restoring {rel}: {e}")

    _cleanup_empty_dirs(backup_root, backup_root)
    return restored, errors


def _cleanup_empty_dirs(path, stop_at):
    while path != stop_at and path != path.parent:
        try:
            if any(path.iterdir()):
                break
            path.rmdir()
            path = path.parent
        except Exception:
            break


def _setup_signal_handler():
    global SHUTDOWN_REQUESTED
    SHUTDOWN_REQUESTED = False
    def handler(sig, frame):
        global SHUTDOWN_REQUESTED
        SHUTDOWN_REQUESTED = True
    try:
        import signal
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)
    except Exception:
        pass


def _parse_size(s):
    s = s.strip().lower()
    if s.endswith("k"):
        return int(float(s[:-1]) * 1024)
    elif s.endswith("kb"):
        return int(float(s[:-2]) * 1024)
    elif s.endswith("m"):
        return int(float(s[:-1]) * 1048576)
    elif s.endswith("mb"):
        return int(float(s[:-2]) * 1048576)
    elif s.endswith("g"):
        return int(float(s[:-1]) * 1073741824)
    elif s.endswith("gb"):
        return int(float(s[:-2]) * 1073741824)
    else:
        return int(s)


def scan_and_optimize(root_dirs, dry_run=False, quality=85, resize_threshold=0,
                      min_size=524288, log=print, progress=None):
    exclude_dirs = {BACKUP_DIR_NAME}
    image_files = []
    for root in root_dirs:
        root = Path(root)
        if not root.exists():
            log(f"Warning: {root} does not exist, skipping")
            continue
        for f in sorted(root.rglob("*")):
            if f.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            if any(p in exclude_dirs for p in f.parts):
                continue
            image_files.append((root, f))

    log(f"Found {len(image_files)} image files total")
    log(f"Settings: quality={quality}, resize_threshold={resize_threshold}px, "
        f"min_size={min_size/1024:.0f} KB")
    log(f"Dry run: {'Yes' if dry_run else 'No'}")

    processed = 0
    skipped_small = 0
    skipped_backup = 0
    errors = []
    total_orig_mb = 0
    total_new_mb = 0
    total_savings = 0
    files_processed = []
    undo_ops = []
    per_folder = {}

    if dry_run:
        log("\n--- Dry Run: Would process these files ---")
        for i, (scan_root, vf) in enumerate(image_files):
            rel = vf.relative_to(scan_root)
            info = get_image_info(vf)
            size_kb = vf.stat().st_size / 1024
            dims = f"{info['width']}x{info['height']}" if info else "?"
            if size_kb < min_size / 1024:
                log(f"  [{i+1}/{len(image_files)}] {rel}  ({dims}, {size_kb:.0f} KB) -- SKIP (too small)")
                skipped_small += 1
            else:
                log(f"  [{i+1}/{len(image_files)}] {rel}  ({dims}, {size_kb:.0f} KB)")
            if progress:
                progress(i + 1, len(image_files), f"{i+1}/{len(image_files)}")
        log(f"\n  Would process: {len(image_files) - skipped_small}")
        log(f"  Would skip (small): {skipped_small}")
        return {
            "scanned": len(image_files),
            "processed": 0, "skipped_small": skipped_small, "skipped_backup": 0,
            "errors": 0, "total_orig_mb": 0, "total_new_mb": 0, "total_saved_mb": 0,
            "saved_pct": 0, "per_folder": {}, "files": [],
            "dry_run_eligible": len(image_files) - skipped_small,
        }

    _setup_signal_handler()

    for i, (scan_root, vf) in enumerate(image_files):
        rel = vf.relative_to(scan_root)

        if SHUTDOWN_REQUESTED:
            log("\nShutdown requested -- stopping.")
            break

        log(f"[{i+1}/{len(image_files)}] {rel}")

        info = get_image_info(vf)
        if info:
            log(f"  {info['width']}x{info['height']}, {info['size_mb']:.1f} MB")

        backup_root = scan_root / BACKUP_DIR_NAME
        result = optimize_image(vf, scan_root, backup_root, quality,
                                resize_threshold, min_size, log=log)

        if result == "skipped_too_small":
            skipped_small += 1
            log(f"  SKIP: below minimum size threshold")
        elif result == "skipped_backup_exists":
            skipped_backup += 1
            log(f"  SKIP: backup exists (delete in _{BACKUP_DIR_NAME} to redo)")
        elif isinstance(result, str) and result.startswith("error:"):
            errors.append(str(vf))
            log(f"  ERROR: {result}")
        elif isinstance(result, dict):
            processed += 1
            orig_mb = result["original_mb"]
            new_mb = result["new_mb"]
            saved_mb = result["saved_mb"]
            total_orig_mb += orig_mb
            total_new_mb += new_mb
            total_savings += saved_mb
            files_processed.append(result)
            folder_name = scan_root.name
            if folder_name not in per_folder:
                per_folder[folder_name] = {"processed": 0, "saved_mb": 0}
            per_folder[folder_name]["processed"] += 1
            per_folder[folder_name]["saved_mb"] += saved_mb
            resize_note = " (resized)" if result.get("was_resized") else ""
            log(f"  {orig_mb}MB -> {new_mb}MB (saved {saved_mb}MB, "
                f"{result['saved_percent']}%){resize_note}")

        if progress:
            progress(i + 1, len(image_files), f"{i+1}/{len(image_files)}")

    if undo_ops:
        undo_path = Path(root_dirs[0]) / UNDO_FILE
        existing = []
        if undo_path.exists():
            try:
                with open(undo_path) as f:
                    existing = json.load(f)
            except Exception:
                pass
        existing.append({
            "timestamp": datetime.now().isoformat(),
            "root_dirs": [str(p) for p in root_dirs],
            "operations": undo_ops,
        })
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)
        log(f"Undo log saved to: {UNDO_FILE}")

    stats = {
        "scanned": len(image_files),
        "processed": processed,
        "skipped_small": skipped_small,
        "skipped_backup": skipped_backup,
        "errors": len(errors),
        "total_orig_mb": total_orig_mb,
        "total_new_mb": total_new_mb,
        "total_saved_mb": total_savings,
        "saved_pct": total_savings / total_orig_mb * 100 if total_orig_mb else 0,
        "per_folder": per_folder,
        "files": files_processed,
    }
    _print_summary(stats, log)
    return stats


def _print_summary(stats, log):
    log("")
    log("=" * 60)
    log("SUMMARY -- IMAGE OPTIMIZATION")
    log("=" * 60)
    log(f"  Files scanned:       {stats['scanned']}")
    log(f"  Files optimized:     {stats['processed']}")
    log(f"  Skipped (too small): {stats['skipped_small']}")
    log(f"  Skipped (backup):    {stats['skipped_backup']}")
    log(f"  Errors:              {stats['errors']}")
    if stats['total_orig_mb']:
        log(f"  Total original size: {stats['total_orig_mb']:.0f} MB "
            f"({stats['total_orig_mb']/1024:.1f} GB)")
        log(f"  Total new size:      {stats['total_new_mb']:.0f} MB "
            f"({stats['total_new_mb']/1024:.1f} GB)")
        log(f"  Total space saved:   {stats['total_saved_mb']:.0f} MB "
            f"({stats['total_saved_mb']/1024:.1f} GB)")
        log(f"  Overall reduction:   {stats['saved_pct']:.1f}%")
    if stats['per_folder']:
        log("  Per-folder breakdown:")
        for fname, fst in sorted(stats['per_folder'].items()):
            log(f"    {fname}: {fst['processed']} files, saved "
                f"{fst['saved_mb']:.0f} MB ({fst['saved_mb']/1024:.1f} GB)")


def _run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title("Image Optimizer")
            self.root.geometry("780x680")
            self.root.minsize(620, 520)
            self.running = False

            style = ttk.Style()
            style.theme_use("vista" if "vista" in style.theme_names() else "clam")

            main = ttk.Frame(root, padding=12)
            main.pack(fill=tk.BOTH, expand=True)

            ttk.Label(main, text="Folder(s) to process:").pack(anchor=tk.W)
            frow = ttk.Frame(main)
            frow.pack(fill=tk.X, pady=(2, 4))

            self.folders_list = tk.Listbox(frow, height=3, selectmode=tk.EXTENDED)
            self.folders_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 5))
            fbtn_frame = ttk.Frame(frow)
            fbtn_frame.pack(side=tk.RIGHT, fill=tk.Y)
            ttk.Button(fbtn_frame, text="Add Folder...", command=self.add_folder).pack(pady=(0, 3))
            ttk.Button(fbtn_frame, text="Remove Selected", command=self.remove_folder).pack()

            settings_frame = ttk.LabelFrame(main, text="Settings", padding=8)
            settings_frame.pack(fill=tk.X, pady=(8, 4))

            # Quality
            qrow = ttk.Frame(settings_frame)
            qrow.pack(fill=tk.X, pady=2)
            ttk.Label(qrow, text="JPEG Quality:").pack(side=tk.LEFT)
            self.quality_var = tk.IntVar(value=85)
            self.quality_slider = ttk.Scale(qrow, from_=50, to=95, variable=self.quality_var,
                                            orient=tk.HORIZONTAL, command=self._update_quality_label)
            self.quality_slider.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 4))
            self.quality_label = ttk.Label(qrow, text="85", width=3)
            self.quality_label.pack(side=tk.LEFT)

            # Resize threshold
            rrow = ttk.Frame(settings_frame)
            rrow.pack(fill=tk.X, pady=2)
            self.resize_var = tk.IntVar(value=0)
            ttk.Checkbutton(rrow, text="Resize images wider than",
                            variable=self.resize_var, onvalue=1, offvalue=0,
                            command=self._toggle_resize).pack(side=tk.LEFT)
            self.resize_entry = ttk.Entry(rrow, width=8)
            self.resize_entry.insert(0, "4000")
            ttk.Label(rrow, text="px on longest side  (0 = disable)").pack(side=tk.LEFT, padx=(4, 0))
            self._toggle_resize()

            # Min file size
            mrow = ttk.Frame(settings_frame)
            mrow.pack(fill=tk.X, pady=2)
            ttk.Label(mrow, text="Minimum file size:").pack(side=tk.LEFT)
            self.min_size_var = tk.StringVar(value="500k")
            ttk.Entry(mrow, textvariable=self.min_size_var, width=10).pack(side=tk.LEFT, padx=(8, 4))
            ttk.Label(mrow, text="(e.g. 500k, 1m, 0 = no minimum)").pack(side=tk.LEFT)

            # Dry run
            opt = ttk.Frame(main)
            opt.pack(fill=tk.X, pady=(4, 6))
            self.dry_run_var = tk.BooleanVar()
            ttk.Checkbutton(opt, text="Dry run (preview only, no changes)",
                            variable=self.dry_run_var).pack(side=tk.LEFT, padx=(0, 15))

            # Action buttons
            action_frame = ttk.LabelFrame(main, text="Actions", padding=6)
            action_frame.pack(fill=tk.X, pady=(0, 4))
            action_row = ttk.Frame(action_frame)
            action_row.pack()
            self.process_btn = ttk.Button(action_row, text="Start Optimization",
                                          command=self.start, width=22)
            self.process_btn.pack(side=tk.LEFT, padx=4)
            ttk.Button(action_row, text="Undo Last Operation",
                       command=self.undo, width=22).pack(side=tk.LEFT, padx=4)
            ttk.Button(action_row, text="Restore All Originals",
                       command=self.restore_all_cmd, width=22).pack(side=tk.LEFT, padx=4)

            # Log area
            log_frame = ttk.LabelFrame(main, text="Log", padding=4)
            log_frame.pack(fill=tk.BOTH, expand=True)

            self.log_text = tk.Text(log_frame, wrap=tk.WORD, font=("Consolas", 10),
                                    bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4",
                                    relief=tk.SUNKEN, borderwidth=1, height=12)
            self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
            log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
            self.log_text.configure(yscrollcommand=log_scroll.set)

            # Progress
            prog_frame = ttk.Frame(main)
            prog_frame.pack(fill=tk.X, pady=(6, 0))
            self.status_var = tk.StringVar(value="Ready")
            self.status_label = ttk.Label(prog_frame, textvariable=self.status_var, anchor=tk.W)
            self.status_label.pack(side=tk.LEFT)

            self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate", length=250)
            self.progress_bar.pack(side=tk.RIGHT)

        def _update_quality_label(self, val):
            self.quality_label.configure(text=str(int(float(val))))

        def _toggle_resize(self):
            state = tk.NORMAL if self.resize_var.get() else tk.DISABLED
            self.resize_entry.configure(state=state)

        def add_folder(self):
            folder = filedialog.askdirectory(title="Select a folder containing images")
            if folder:
                current = list(self.folders_list.get(0, tk.END))
                if folder not in current:
                    self.folders_list.insert(tk.END, folder)

        def remove_folder(self):
            selected = self.folders_list.curselection()
            for idx in reversed(selected):
                self.folders_list.delete(idx)

        def log(self, msg, end="\n"):
            self.log_text.insert(tk.END, msg + end)
            self.log_text.see(tk.END)
            self.root.update_idletasks()

        def set_progress(self, current, total, status=None):
            self.progress_bar["maximum"] = max(total, 1)
            self.progress_bar["value"] = current
            if status:
                self.status_var.set(status)
            self.root.update_idletasks()

        def start(self):
            if self.running:
                return
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add at least one folder to process.")
                return
            for f in folders:
                if not os.path.isdir(f):
                    messagebox.showerror("Error", f"Folder does not exist:\n{f}")
                    return

            quality = self.quality_var.get()
            resize_threshold = 0
            if self.resize_var.get():
                try:
                    resize_threshold = int(self.resize_entry.get())
                except ValueError:
                    messagebox.showerror("Error", "Resize threshold must be a number (pixels)")
                    return

            try:
                min_size_raw = self.min_size_var.get().strip()
                min_size = _parse_size(min_size_raw) if min_size_raw != "0" else 0
            except ValueError:
                messagebox.showerror("Error", "Invalid minimum size format. Use e.g. 500k, 1m, 0")
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED, text="Processing...")
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Scanning...")
            self.root.update_idletasks()

            def task():
                try:
                    stats = scan_and_optimize(
                        folders, dry_run=self.dry_run_var.get(),
                        quality=quality, resize_threshold=resize_threshold,
                        min_size=min_size,
                        log=lambda msg, end="\n": self.root.after(0, lambda: self.log(msg, end)),
                        progress=lambda cur, total, status=None: self.root.after(
                            0, lambda: self.set_progress(cur, total, status or f"{cur}/{total}")),
                    )
                    self.root.after(0, lambda: self.done(stats))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                    self.root.after(0, lambda: self.done())

            threading.Thread(target=task, daemon=True).start()

        def undo(self):
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add the folder to undo from the list.")
                return
            root_dir = folders[0]
            if not messagebox.askyesno("Confirm",
                                       "Undo the last optimization?\n\n"
                                       "Original files will be restored from backup."):
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.status_var.set("Undoing...")
            self.root.update_idletasks()

            def task():
                try:
                    restored, errors = undo_last(root_dir,
                        log=lambda msg: self.root.after(0, lambda: self.log(msg)))
                    self.root.after(0, lambda: self.log(f"\nRestored: {restored}, Errors: {errors}"))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def restore_all_cmd(self):
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add the folder to restore.")
                return
            root_dir = folders[0]
            if not messagebox.askyesno("Confirm",
                                       "Restore ALL originals from backup?\n\n"
                                       "This will replace all optimized files with originals."):
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.status_var.set("Restoring...")
            self.root.update_idletasks()

            def task():
                try:
                    restored, errors = restore_all(root_dir,
                        log=lambda msg: self.root.after(0, lambda: self.log(msg)))
                    self.root.after(0, lambda: self.log(f"\nRestored: {restored}, Errors: {errors}"))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def done(self, stats=None):
            self.running = False
            self.process_btn.configure(state=tk.NORMAL, text="Start Optimization")
            self.status_var.set("Done")
            self.progress_bar["value"] = self.progress_bar["maximum"]
            if stats and stats["processed"]:
                per_folder_lines = ""
                for fname, fst in sorted(stats.get("per_folder", {}).items()):
                    per_folder_lines += f"\n  {fname}: {fst['processed']} files, saved {fst['saved_mb']:.0f} MB"
                msg = (
                    f"Optimization Complete\n"
                    f"{'=' * 30}\n\n"
                    f"  Files optimized:    {stats['processed']}\n"
                    f"  Skipped (small):    {stats['skipped_small']}\n"
                    f"  Skipped (backup):   {stats['skipped_backup']}\n"
                    f"  Errors:             {stats['errors']}\n\n"
                    f"  Original size:      {stats['total_orig_mb']:.0f} MB ({stats['total_orig_mb']/1024:.1f} GB)\n"
                    f"  New size:           {stats['total_new_mb']:.0f} MB ({stats['total_new_mb']/1024:.1f} GB)\n"
                    f"  Space saved:        {stats['total_saved_mb']:.0f} MB ({stats['total_saved_mb']/1024:.1f} GB)\n"
                    f"  Reduction:          {stats['saved_pct']:.1f}%"
                )
                if per_folder_lines:
                    msg += f"\n\nPer folder:{per_folder_lines}"
                messagebox.showinfo("Optimization Complete", msg)
            elif stats and stats.get("dry_run_eligible"):
                messagebox.showinfo("Dry Run Complete",
                    f"Found {stats['dry_run_eligible']} files eligible for optimization.\n"
                    f"({stats['skipped_small']} skipped as too small)")

    root = tk.Tk()
    App(root)
    root.mainloop()


def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        import argparse
        parser = argparse.ArgumentParser(
            description="Image Optimizer -- Re-encode JPEGs at lower quality, "
                        "optionally resize, preserve metadata")
        parser.add_argument("directories", nargs="*", help="Directories to scan")
        parser.add_argument("--quality", type=int, default=85,
                            help="JPEG quality 50-95 (default: 85)")
        parser.add_argument("--resize", type=int, default=0,
                            help="Resize images wider than N px on longest side "
                                 "(default: 0 = disabled)")
        parser.add_argument("--min-size", type=str, default="500k",
                            help="Skip files smaller than this (default: 500k)")
        parser.add_argument("--dry-run", action="store_true", help="Preview only")
        parser.add_argument("--undo", action="store_true",
                            help="Undo last operation in the given directory")
        parser.add_argument("--restore", action="store_true",
                            help="Restore ALL originals from backup")
        parser.add_argument("--parent", action="store_true",
                            help="Process all subdirectories sequentially")
        args = parser.parse_args()

        min_size = _parse_size(args.min_size) if args.min_size != "0" else 0

        def _process_one_dir(d):
            if args.undo:
                restored, errors = undo_last(d)
                print(f"  {d}: restored {restored}, errors {errors}")
            elif args.restore:
                restored, errors = restore_all(d)
                print(f"  {d}: restored {restored}, errors {errors}")
            else:
                scan_and_optimize([d], dry_run=args.dry_run, quality=args.quality,
                                  resize_threshold=args.resize, min_size=min_size)

        if args.parent:
            if not args.directories:
                print("Error: specify a parent directory with subfolders")
                sys.exit(1)
            parent = Path(args.directories[0])
            if not parent.exists():
                print(f"Error: {parent} does not exist")
                sys.exit(1)
            subdirs = sorted(d for d in parent.iterdir() if d.is_dir())
            if not subdirs:
                print(f"No subdirectories found in {parent}")
                sys.exit(0)
            print(f"Processing {len(subdirs)} subdirectories in {parent}:")
            for d in subdirs:
                print(f"\n{'='*60}")
                print(f"  >>> {d.name} <<<")
                print(f"{'='*60}")
                _process_one_dir(d)
        elif args.directories:
            for d in args.directories:
                _process_one_dir(d)
        else:
            parser.print_help()
    else:
        _run_gui()


if __name__ == "__main__":
    main()
