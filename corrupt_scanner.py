#!/usr/bin/env python3
"""
corrupt_scanner.py — Scan folders for corrupt video files (h264 NAL corruption / HEVC decoder crashes).

Corruption detected:
  - Invalid NAL unit size errors (h264, from mutagen save corruption)
  - HEVC decoder thread termination (from mutagen save corruption)
  - Missing video streams / empty files

Usage:
    python corrupt_scanner.py              # GUI mode
    python corrupt_scanner.py <folder> --cli  # CLI mode
"""

import os
import sys
import subprocess
import threading
import csv
from datetime import datetime

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except ImportError:
    tk = None

VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}


def check_video(path):
    """Returns (status, detail) where status is one of:
        'ok'          — plays fine
        'nal_error'   — h264 Invalid NAL unit size errors
        'decoder_crash' — HEVC/h264 decoder crashed
        'no_stream'   — no video stream found
        'error'       — ffmpeg itself failed
    """
    try:
        r = subprocess.run(
            ["ffmpeg", "-i", str(path), "-t", "1", "-f", "null", "-", "-v", "error"],
            capture_output=True, text=True, timeout=30
        )
        stderr = r.stderr
        if "Terminating thread" in stderr:
            return "decoder_crash", stderr[:120]
        if "Invalid NAL" in stderr:
            count = stderr.count("Invalid NAL unit size")
            return "nal_error", f"{count} NAL errors"
        if "Could not find codec" in stderr or "Error opening" in stderr:
            return "error", stderr[:80]
        if "No video stream" in stderr:
            return "no_stream", "no video stream"
        if r.returncode != 0:
            return "error", stderr[:80]
        return "ok", ""
    except subprocess.TimeoutExpired:
        return "error", "timeout"
    except Exception as e:
        return "error", str(e)[:80]


def scan_folder(folder, log=print, progress=None):
    """Scan folder for corrupted videos. Yields (path, status, detail)."""
    folder = os.path.abspath(folder)
    files = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not d.startswith("_")]
        for f in filenames:
            ext = os.path.splitext(f)[1].lower()
            if ext in VIDEO_EXTENSIONS:
                files.append(os.path.join(dirpath, f))

    total = len(files)
    log(f"Found {total} video files")
    bad = 0
    for idx, fp in enumerate(files):
        status, detail = check_video(fp)
        if status != "ok":
            bad += 1
            yield fp, status, detail
        if progress:
            progress(idx + 1, total)
    log(f"\nDone — {bad}/{total} corrupt files found")


def format_result(fp, status, detail):
    rel = fp  # show full path for CLI
    label = {"ok": "OK", "nal_error": "NAL", "decoder_crash": "DEC", "no_stream": "NONE", "error": "ERR"}.get(status, "?")
    return f"[{label}] {rel}  —  {detail}"


def write_csv(results, csv_path):
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["path", "status", "detail", "size_bytes", "modified"])
        for fp, status, detail in results:
            try:
                sz = os.path.getsize(fp)
                mt = datetime.fromtimestamp(os.path.getmtime(fp)).isoformat()
            except Exception:
                sz = mt = ""
            w.writerow([fp, status, detail, sz, mt])


# ═══════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════

def run_cli(folder):
    if not os.path.isdir(folder):
        print(f"ERROR: folder not found: {folder}")
        return
    results = list(scan_folder(folder, log=print))
    for fp, status, detail in results:
        print(format_result(fp, status, detail))
    csv_path = os.path.join(folder, "corrupt_scanner_results.csv")
    write_csv(results, csv_path)
    print(f"\nResults saved to: {csv_path}")


# ═══════════════════════════════════════════
#  GUI
# ═══════════════════════════════════════════

def run_gui():
    root = tk.Tk()
    root.title("Video Corruption Scanner")
    root.geometry("850x600")
    root.minsize(600, 400)

    style = ttk.Style()
    style.theme_use("vista" if "vista" in style.theme_names() else "clam")

    main = ttk.Frame(root, padding=12)
    main.pack(fill=tk.BOTH, expand=True)

    # Folder selection
    ttk.Label(main, text="Scan folder:").pack(anchor=tk.W)
    frow = ttk.Frame(main)
    frow.pack(fill=tk.X, pady=(2, 8))
    folder_var = tk.StringVar()
    folder_entry = ttk.Entry(frow, textvariable=folder_var)
    folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))

    def browse():
        f = filedialog.askdirectory(title="Select folder to scan")
        if f:
            folder_var.set(f)

    ttk.Button(frow, text="Browse...", command=browse).pack(side=tk.RIGHT)

    # Buttons
    btn_row = ttk.Frame(main)
    btn_row.pack(fill=tk.X, pady=(0, 6))
    scan_btn = ttk.Button(btn_row, text="Start Scan", command=lambda: start_scan())

    def stop_scan():
        pass  # placeholder — threaded tasks will check a flag

    scan_btn.pack(side=tk.LEFT, padx=(0, 5))

    export_btn = ttk.Button(btn_row, text="Export CSV", command=lambda: export_csv())
    export_btn.pack(side=tk.LEFT)

    # Results tree
    tree_frame = ttk.LabelFrame(main, text="Results", padding=4)
    tree_frame.pack(fill=tk.BOTH, expand=True)

    columns = ("status", "path", "detail")
    tree = ttk.Treeview(tree_frame, columns=columns, show="headings", selectmode="extended")
    tree.heading("status", text="Status")
    tree.heading("path", text="File")
    tree.heading("detail", text="Detail")
    tree.column("status", width=60, anchor=tk.CENTER)
    tree.column("path", width=600)
    tree.column("detail", width=200)

    vsb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=tree.yview)
    hsb = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=tree.xview)
    tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    vsb.pack(side=tk.RIGHT, fill=tk.Y)
    hsb.pack(side=tk.BOTTOM, fill=tk.X)

    # Color tags
    tree.tag_configure("nal_error", foreground="#e06c75")
    tree.tag_configure("decoder_crash", foreground="#d19a66")
    tree.tag_configure("error", foreground="#be5046")
    tree.tag_configure("no_stream", foreground="#c678dd")
    tree.tag_configure("ok", foreground="#98c379")

    # Status bar + progress
    status_frame = ttk.Frame(main)
    status_frame.pack(fill=tk.X, pady=(6, 0))
    status_var = tk.StringVar(value="Ready")
    status_label = ttk.Label(status_frame, textvariable=status_var, anchor=tk.W)
    status_label.pack(side=tk.LEFT)
    count_var = tk.StringVar(value="0 corrupt")
    count_label = ttk.Label(status_frame, textvariable=count_var, anchor=tk.E)
    count_label.pack(side=tk.RIGHT)

    progress_bar = ttk.Progressbar(main, mode="determinate")
    progress_bar.pack(fill=tk.X, pady=(2, 0))

    # State
    results_data = []
    scanning = threading.Event()

    def add_result(fp, status, detail):
        tag = status
        rel = os.path.relpath(fp, folder_var.get()) if folder_var.get() else fp
        tree.insert("", tk.END, values=(status.upper(), rel, detail), tags=(tag,))
        results_data.append((fp, status, detail))
        count_var.set(f"{len(results_data)} corrupt")

    def start_scan():
        folder = folder_var.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showerror("Error", "Select a valid folder")
            return
        if scanning.is_set():
            return
        for item in tree.get_children():
            tree.delete(item)
        results_data.clear()
        scanning.set()
        scan_btn.configure(state=tk.DISABLED, text="Scanning...")
        status_var.set("Scanning...")
        count_var.set("0 corrupt")
        progress_bar["value"] = 0

        def task():
            try:
                def progress(cur, total):
                    root.after(0, lambda: progress_bar.configure(maximum=total, value=cur))
                    root.after(0, lambda: status_var.set(f"{cur}/{total} files"))

                for fp, status, detail in scan_folder(folder, log=lambda msg: root.after(0, lambda: status_var.set(msg)), progress=progress):
                    root.after(0, lambda fp=fp, s=status, d=detail: add_result(fp, s, d))
            finally:
                scanning.clear()
                root.after(0, lambda: scan_btn.configure(state=tk.NORMAL, text="Start Scan"))
                root.after(0, lambda: status_var.set("Done"))

        threading.Thread(target=task, daemon=True).start()

    def export_csv():
        if not results_data:
            messagebox.showinfo("No data", "Nothing to export")
            return
        f = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV files", "*.csv")])
        if f:
            write_csv(results_data, f)
            messagebox.showinfo("Exported", f"Results saved to:\n{f}")

    root.mainloop()


# ═══════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════

def main():
    if "--cli" in sys.argv:
        idx = sys.argv.index("--cli")
        sys.argv.pop(idx)
        import argparse
        parser = argparse.ArgumentParser(description="Scan folders for corrupt video files")
        parser.add_argument("folder", nargs="?", help="Folder to scan")
        args = parser.parse_args()
        if args.folder:
            run_cli(args.folder)
        else:
            parser.print_help()
    elif tk is None:
        print("ERROR: tkinter not available. Install python3-tk or use --cli mode.")
        sys.exit(1)
    else:
        run_gui()


if __name__ == "__main__":
    main()
