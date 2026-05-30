#!/usr/bin/env python3
"""
video_optimizer.py -- Standalone video optimization tool with GUI and CLI.
Shrink 4K videos to 1080p, compress to H.265, or full optimize in one pass.
Supports dry-run, verify, repair, checkpoint resume, undo, and restore.
"""
import os
import sys
import subprocess
import shutil
import json
import threading
from pathlib import Path
from datetime import datetime

BACKUP_DIR_NAME = "_4k_originals"
COMPRESSED_BACKUP_DIR = "_compressed_originals"
CHECKPOINT_FILE = "shrink_checkpoint.json"
UNDO_FILE = "shrink_4k_undo.json"

VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".3gp"}

H264_SOFTWARE = "libx264"
H264_HARDWARE = "h264_nvenc"
H265_SOFTWARE = "libx265"

SHUTDOWN_REQUESTED = False


# ═══════════════════════════════════
#  BACKEND
# ═══════════════════════════════════

def get_encoder():
    result = subprocess.run(
        ["ffmpeg", "-encoders"], capture_output=True, text=True, timeout=30
    )
    if H264_HARDWARE in result.stdout:
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "nullsrc=s=1280x720:d=1",
                 "-c:v", H264_HARDWARE, "-t", "1", "-f", "null", "-"],
                capture_output=True, text=True, timeout=15
            )
            if r.returncode == 0:
                return H264_HARDWARE
        except Exception:
            pass
    return H264_SOFTWARE

def get_video_info(path):
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,codec_name,duration",
        "-of", "json",
        str(path)
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return None
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        return None
    try:
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        if not streams:
            return None
        s = streams[0]
        return {
            "width": s.get("width", 0),
            "height": s.get("height", 0),
            "codec": s.get("codec_name", ""),
            "duration": s.get("duration", "0"),
        }
    except (json.JSONDecodeError, KeyError):
        return None

def is_4k(info):
    return info and info.get("height", 0) >= 2160

def reencode_to_1080p(src_path, scan_root, backup_root, encoder, undo_ops, log=print):
    src = Path(src_path)
    rel = src.relative_to(scan_root)
    backup_path = backup_root / rel

    backup_path.parent.mkdir(parents=True, exist_ok=True)

    if backup_path.exists():
        return "skipped_backup_exists"

    shutil.move(str(src), str(backup_path))
    log(f"  Moved original to: {backup_path}")

    temp_path = backup_path.with_name(f"_{src.stem}_temp{src.suffix}")

    cmd = [
        "ffmpeg", "-y",
        "-i", str(backup_path),
        "-vf", "scale=-2:1080",
        "-c:v", encoder,
        "-preset", "p7" if encoder == H264_HARDWARE else "medium",
        "-crf", "23",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(temp_path)
    ]

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        for line in proc.stdout:
            pass
        proc.wait()
        if proc.returncode != 0:
            shutil.move(str(backup_path), str(src))
            temp_path.unlink(missing_ok=True)
            return "error:ffmpeg failed"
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

    undo_ops.append({
        "original": str(src),
        "backup": str(backup_path),
    })

    return {
        "file": src.name,
        "original_mb": round(orig_size / 1048576, 1),
        "new_mb": round(new_size / 1048576, 1),
        "saved_mb": round(savings / 1048576, 1),
        "saved_percent": round(savings / orig_size * 100, 1) if orig_size else 0,
    }

# ═══════════════════════════════════
#  UNDO / RESTORE
# ═══════════════════════════════════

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
    mode = last.get("mode", "shrink")
    log(f"Undoing {len(ops)} operations ({mode}) from {last.get('timestamp', '?')}...")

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
            op_mode = op.get("mode", mode)
            backup_root_name = COMPRESSED_BACKUP_DIR if op_mode == "compress" else BACKUP_DIR_NAME
            _cleanup_empty_dirs(backup.parent, Path(root_dir) / backup_root_name)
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

def restore_all(root_dir, backup_dir_name=BACKUP_DIR_NAME, log=print):
    backup_root = Path(root_dir) / backup_dir_name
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


# ═══════════════════════════════════
#  CHECKPOINT
# ═══════════════════════════════════

def _checkpoint_load(path):
    if not path.exists():
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None

def _checkpoint_save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)

def _checkpoint_delete(path):
    path.unlink(missing_ok=True)
    path.with_suffix(".tmp").unlink(missing_ok=True)

def _checkpoint_check_resume(path, mode, root_dirs):
    cp = _checkpoint_load(path)
    if not cp:
        return None
    if cp.get("mode") != mode:
        return None
    if cp.get("root_dirs") != [str(p) for p in root_dirs]:
        return None
    if cp.get("version") != 1:
        return None
    return cp


# ═══════════════════════════════════
#  SIGNAL HANDLER
# ═══════════════════════════════════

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


# ═══════════════════════════════════
#  CLEAN
# ═══════════════════════════════════

def clean_temp_files(root_dirs, log=print, progress=None):
    total = 0
    removed = 0
    for root in root_dirs:
        root = Path(root)
        if not root.exists():
            continue
        for f in sorted(root.rglob("_*_temp.*")):
            if f.suffix.lower() in VIDEO_EXTENSIONS:
                total += 1
                rel = f.relative_to(root)
                try:
                    f.unlink()
                    log(f"  Deleted: {rel}")
                    removed += 1
                except Exception as e:
                    log(f"  Failed to delete {rel}: {e}")
                if progress:
                    progress(removed, total)

    log(f"\nRemoved {removed} orphaned temp files")
    return removed


# ═══════════════════════════════════
#  REPAIR
# ═══════════════════════════════════

def repair_videos(root_dirs, log=print, progress=None):
    corrupt = verify_videos(root_dirs, log=log, progress=progress)
    h264_broken = [c for c in corrupt if "Invalid NAL unit size" in c.get("reason", "")]
    aac_broken = [c for c in corrupt if "Prediction is not allowed" in c.get("reason", "")]
    temp_files = [c for c in corrupt if "_temp." in c.get("rel", "")]
    other = [c for c in corrupt if c not in h264_broken and c not in aac_broken and c not in temp_files]

    log("")
    log("=" * 60)
    log("REPAIR PLAN")
    log("=" * 60)
    log(f"  H.264 corrupt (re-encode): {len(h264_broken)}")
    log(f"  AAC errors (re-encode):    {len(aac_broken)}")
    log(f"  Temp files (delete):       {len(temp_files)}")
    log(f"  Other (skip):              {len(other)}")

    to_repair = h264_broken + aac_broken
    if not to_repair:
        log("No files to repair!")
        return 0, 0

    encoder = get_encoder()
    log(f"Using encoder: {encoder}")

    repaired = 0
    failed = 0
    for i, c in enumerate(to_repair):
        src = Path(c["file"])
        rel = c["rel"]
        log(f"  [{i+1}/{len(to_repair)}] {rel}")

        backup_root = None
        for root in root_dirs:
            r = Path(root)
            try:
                src.relative_to(r)
                backup_root = r / BACKUP_DIR_NAME
                break
            except ValueError:
                continue

        if backup_root is None:
            log(f"    SKIP: could not determine backup root")
            failed += 1
            continue

        rel_path = src.relative_to(Path(root_dirs[0])) if len(root_dirs) == 1 else src.relative_to(Path(root_dirs[0]))
        backup_path = backup_root / rel_path
        backup_path.parent.mkdir(parents=True, exist_ok=True)

        temp_path = backup_path.with_name(f"_{src.stem}_repaired{src.suffix}")

        shutil.move(str(src), str(backup_path))
        log(f"    Backed up to: {backup_path}")

        cmd = [
            "ffmpeg", "-y",
            "-err_detect", "ignore_err",
            "-fflags", "+genpts",
            "-i", str(backup_path),
            "-c:v", encoder,
            "-preset", "p7" if encoder == H264_HARDWARE else "medium",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(temp_path)
        ]

        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            for line in proc.stdout:
                pass
            proc.wait()

            if proc.returncode != 0 or not temp_path.exists() or temp_path.stat().st_size < 1000:
                shutil.move(str(backup_path), str(src))
                temp_path.unlink(missing_ok=True)
                log(f"    FAILED: ffmpeg repair returned error, restored backup")
                failed += 1
            else:
                shutil.move(str(temp_path), str(src))
                log(f"    REPAIRED: re-encoded successfully")
                repaired += 1
        except Exception as e:
            shutil.move(str(backup_path), str(src))
            temp_path.unlink(missing_ok=True)
            log(f"    ERROR: {e}")
            failed += 1

        if progress:
            progress(i + 1, len(to_repair))

    log("")
    log("=" * 60)
    log("REPAIR RESULTS")
    log("=" * 60)
    log(f"  Repaired: {repaired}")
    log(f"  Failed:   {failed}")
    return repaired, failed


# ═══════════════════════════════════
#  VERIFY
# ═══════════════════════════════════

def verify_videos(root_dirs, log=print, progress=None):
    log("Checking all video files for corruption...")
    video_files = []
    for root in root_dirs:
        root = Path(root)
        if not root.exists():
            log(f"Warning: {root} does not exist, skipping")
            continue
        for f in sorted(root.rglob("*")):
            if f.suffix.lower() in VIDEO_EXTENSIONS and BACKUP_DIR_NAME not in f.parts:
                video_files.append((root, f))

    log(f"Found {len(video_files)} video files total")

    corrupt = []
    ok_count = 0
    for i, (scan_root, vf) in enumerate(video_files):
        rel = vf.relative_to(scan_root)
        log(f"[{i+1}/{len(video_files)}] {rel}")

        try:
            cmd = [
                "ffprobe", "-v", "error",
                "-show_entries", "stream=codec_type,codec_name:format=format_name",
                "-of", "json",
                str(vf)
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

            stderr_clean = result.stderr.strip() if result.stderr else ""

            if result.returncode != 0:
                corrupt.append({"file": str(vf), "rel": str(rel), "reason": "ffprobe returned error"})
                log(f"  CORRUPT: ffprobe returned error")
                if progress: progress(i + 1, len(video_files))
                continue

            if stderr_clean:
                msg = stderr_clean.split("\n")[0][:80]
                corrupt.append({"file": str(vf), "rel": str(rel), "reason": msg})
                log(f"  CORRUPT: {msg}")
                if progress: progress(i + 1, len(video_files))
                continue

            data = json.loads(result.stdout)
            streams = data.get("streams", [])
            has_video = any(s.get("codec_type") == "video" for s in streams)
            has_audio = any(s.get("codec_type") == "audio" for s in streams)

            if not has_video and not has_audio:
                corrupt.append({"file": str(vf), "rel": str(rel), "reason": "no usable streams"})
                log(f"  CORRUPT: no video or audio streams")
            elif not has_video:
                corrupt.append({"file": str(vf), "rel": str(rel), "reason": "no video stream"})
                log(f"  CORRUPT: no video stream")
            else:
                ok_count += 1

            if progress: progress(i + 1, len(video_files))

        except subprocess.TimeoutExpired:
            corrupt.append({"file": str(vf), "rel": str(rel), "reason": "ffprobe timed out"})
            log(f"  CORRUPT: ffprobe timed out")
        except Exception as e:
            corrupt.append({"file": str(vf), "rel": str(rel), "reason": str(e)})
            log(f"  CORRUPT: {e}")

    log("")
    log("=" * 60)
    log("VERIFICATION RESULTS")
    log("=" * 60)
    log(f"Total scanned:  {len(video_files)}")
    log(f"  OK:           {ok_count}")
    log(f"  Corrupt:      {len(corrupt)}")
    if corrupt:
        log("")
        log("Corrupt files:")
        for c in corrupt:
            log(f"  {c['rel']}  ({c['reason']})")

    return corrupt


# ═══════════════════════════════════════════
#  COMPRESS (re-encode to H.265 / H.264)
# ═══════════════════════════════════════════

def get_hevc_encoder():
    result = subprocess.run(
        ["ffmpeg", "-encoders"], capture_output=True, text=True, timeout=30
    )
    candidates = ["hevc_qsv", "hevc_amf", H265_SOFTWARE]
    for enc in candidates:
        if enc in result.stdout:
            if enc == H265_SOFTWARE:
                return enc
            try:
                r = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "nullsrc=s=1280x720:d=1",
                     "-c:v", enc, "-t", "1", "-f", "null", "-"],
                    capture_output=True, text=True, timeout=15
                )
                if r.returncode == 0:
                    return enc
            except Exception:
                continue
    return H265_SOFTWARE


def compress_to_hevc(src_path, scan_root, backup_root, encoder, crf, preset, undo_ops, log=print):
    src = Path(src_path)
    rel = src.relative_to(scan_root)
    backup_path = backup_root / rel

    backup_path.parent.mkdir(parents=True, exist_ok=True)

    if backup_path.exists():
        return "skipped_backup_exists"

    shutil.move(str(src), str(backup_path))
    log(f"  Moved original to: {backup_path}")

    temp_path = backup_path.with_name(f"_{src.stem}_temp{src.suffix}")

    cmd = [
        "ffmpeg", "-y",
        "-i", str(backup_path),
        "-c:v", encoder,
        "-preset", preset,
        "-crf", str(crf),
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(temp_path)
    ]

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        for line in proc.stdout:
            pass
        proc.wait()
        if proc.returncode != 0:
            shutil.move(str(backup_path), str(src))
            temp_path.unlink(missing_ok=True)
            return "error:ffmpeg failed"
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

    undo_ops.append({
        "original": str(src),
        "backup": str(backup_path),
        "mode": "compress",
    })

    return {
        "file": src.name,
        "original_mb": round(orig_size / 1048576, 1),
        "new_mb": round(new_size / 1048576, 1),
        "saved_mb": round(savings / 1048576, 1),
        "saved_percent": round(savings / orig_size * 100, 1) if orig_size else 0,
    }


def _classify_videos(root_dirs, mode, log=print, progress=None):
    exclude_dirs = {BACKUP_DIR_NAME, COMPRESSED_BACKUP_DIR}
    video_files = []
    for root in root_dirs:
        root = Path(root)
        if not root.exists():
            log(f"Warning: {root} does not exist, skipping")
            continue
        for f in sorted(root.rglob("*")):
            if f.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if any(p in exclude_dirs for p in f.parts):
                continue
            video_files.append((root, f))

    log(f"Found {len(video_files)} video files total")
    targets = []
    for i, (scan_root, vf) in enumerate(video_files):
        rel = vf.relative_to(scan_root)
        if progress:
            progress(i + 1, len(video_files), f"Scanning {rel}")
        info = get_video_info(vf)
        if not info:
            continue
        is_4k_flag = is_4k(info)
        if mode == "shrink" and not is_4k_flag:
            continue
        if mode == "compress" and is_4k_flag:
            continue
        if mode == "compress" and info.get("codec", "").lower() in ("hevc", "h265"):
            continue
        targets.append((scan_root, vf, info))
    return targets


def scan_and_shrink(root_dirs, dry_run=False, log=print, progress=None):
    encoder = get_encoder()
    log(f"Using encoder: {encoder}")
    log(f"Dry run: {'Yes' if dry_run else 'No'}")

    targets = _classify_videos(root_dirs, "shrink", log=log, progress=progress)
    log(f"4K videos to process: {len(targets)}")

    processed = 0
    skipped_backup = 0
    errors = []
    total_orig_mb = 0
    total_new_mb = 0
    total_savings = 0
    files_processed = []
    undo_ops = []
    per_folder = {}

    for i, (scan_root, vf, info) in enumerate(targets):
        rel = vf.relative_to(scan_root)
        log(f"[{i+1}/{len(targets)}] {rel}")
        log(f"  {info.get('width', '?')}x{info.get('height', '?')} - 4K detected")

        if dry_run:
            log(f"  DRY RUN: would re-encode")
            processed += 1
            if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")
            continue

        backup_root = scan_root / BACKUP_DIR_NAME
        result = reencode_to_1080p(vf, scan_root, backup_root, encoder, undo_ops, log=log)

        if result == "skipped_backup_exists":
            skipped_backup += 1
            log(f"  Backup exists, skipping (delete {rel} in _4k_originals to redo)")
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
            log(f"  {orig_mb}MB -> {new_mb}MB (saved {saved_mb}MB, {result['saved_percent']}%)")

        if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")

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
            "mode": "shrink",
            "root_dirs": [str(p) for p in root_dirs],
            "operations": undo_ops,
        })
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)
        log(f"Undo log saved to: {UNDO_FILE}")

    stats = _build_stats(processed, skipped_backup, errors, total_orig_mb, total_new_mb,
                         total_savings, per_folder, targets, root_dirs, dry_run,
                         files_processed)
    _print_summary(stats, log)
    return stats


def scan_and_compress(root_dirs, dry_run=False, checkpoint_path=None, codec="hevc",
                      crf=24, preset="medium", log=print, progress=None):
    if codec == "hevc":
        encoder = get_hevc_encoder()
        log(f"Using encoder: {encoder} (CRF {crf}, preset {preset})")
    else:
        encoder = get_encoder()
        log(f"Using encoder: {encoder} (CRF {crf}, preset {preset})")
    log(f"Dry run: {'Yes' if dry_run else 'No'}")

    resume_cp = None
    done_set = set()
    if checkpoint_path and checkpoint_path.exists():
        resume_cp = _checkpoint_check_resume(checkpoint_path, "compress", root_dirs)
        if resume_cp:
            done_set = set(resume_cp.get("done_files", []))
            log(f"Resuming: {len(done_set)} of {resume_cp['total_files']} files already done")
        else:
            _checkpoint_delete(checkpoint_path)

    _setup_signal_handler()

    targets = _classify_videos(root_dirs, "compress", log=log, progress=progress)
    log(f"Videos to compress: {len(targets)}")

    all_rel = [str(t[1].relative_to(t[0])) for t in targets]

    processed = 0
    skipped_backup = 0
    errors = []
    total_orig_mb = resume_cp["stats"]["total_orig_mb"] if resume_cp else 0
    total_new_mb = resume_cp["stats"]["total_new_mb"] if resume_cp else 0
    total_savings = resume_cp["stats"]["total_saved_mb"] if resume_cp else 0
    files_processed = resume_cp.get("files", []) if resume_cp else []
    undo_ops = []
    per_folder = resume_cp.get("per_folder", {}) if resume_cp else {}

    if checkpoint_path and not resume_cp and not dry_run:
        _checkpoint_save(checkpoint_path, {
            "version": 1,
            "mode": "compress",
            "root_dirs": [str(p) for p in root_dirs],
            "started_at": datetime.now().isoformat(),
            "total_files": len(targets),
            "all_files": all_rel,
            "done_files": [],
            "stats": {"processed": 0, "total_orig_mb": 0, "total_new_mb": 0, "total_saved_mb": 0},
            "files": [],
            "per_folder": {},
        })

    for i, (scan_root, vf, info) in enumerate(targets):
        rel = vf.relative_to(scan_root)

        if rel in done_set:
            log(f"[{i+1}/{len(targets)}] {rel} (already done, skipping)")
            processed += 1
            if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")
            continue

        if SHUTDOWN_REQUESTED:
            log("\nShutdown requested -- stopping after current file.")
            break

        log(f"[{i+1}/{len(targets)}] {rel}")

        if dry_run:
            log(f"  DRY RUN: would re-encode")
            processed += 1
            if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")
            continue

        backup_root = scan_root / COMPRESSED_BACKUP_DIR
        result = compress_to_hevc(vf, scan_root, backup_root, encoder, crf, preset, undo_ops, log=log)

        if result == "skipped_backup_exists":
            skipped_backup += 1
            log(f"  Backup exists, skipping (delete {rel} in _compressed_originals to redo)")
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
            log(f"  {orig_mb}MB -> {new_mb}MB (saved {saved_mb}MB, {result['saved_percent']}%)")

            if checkpoint_path and not dry_run:
                done_files = done_set | {str(vf.relative_to(scan_root))}
                _checkpoint_save(checkpoint_path, {
                    "version": 1,
                    "mode": "compress",
                    "root_dirs": [str(p) for p in root_dirs],
                    "started_at": resume_cp["started_at"] if resume_cp else datetime.now().isoformat(),
                    "total_files": len(targets),
                    "all_files": all_rel,
                    "done_files": sorted(done_files),
                    "stats": {
                        "processed": processed,
                        "total_orig_mb": total_orig_mb,
                        "total_new_mb": total_new_mb,
                        "total_saved_mb": total_savings,
                    },
                    "files": files_processed,
                    "per_folder": per_folder,
                    "last_updated": datetime.now().isoformat(),
                })

        if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")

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
            "mode": "compress",
            "root_dirs": [str(p) for p in root_dirs],
            "operations": undo_ops,
        })
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)
        log(f"Undo log saved to: {UNDO_FILE}")

    if checkpoint_path and not dry_run and not SHUTDOWN_REQUESTED:
        _checkpoint_delete(checkpoint_path)

    stats = _build_stats(processed, skipped_backup, errors, total_orig_mb, total_new_mb,
                         total_savings, per_folder, targets, root_dirs, dry_run,
                         files_processed)
    _print_summary_compress(stats, log)
    return stats


def _build_stats(processed, skipped_backup, errors, total_orig_mb, total_new_mb,
                 total_savings, per_folder, targets, root_dirs, dry_run,
                 files_processed=None):
    return {
        "scanned": len(targets),
        "processed": processed,
        "skipped_not_4k": 0,
        "skipped_backup": skipped_backup,
        "errors": len(errors),
        "total_orig_mb": total_orig_mb,
        "total_new_mb": total_new_mb,
        "total_saved_mb": total_savings,
        "saved_pct": total_savings / total_orig_mb * 100 if total_orig_mb else 0,
        "per_folder": per_folder,
        "files": files_processed or [],
    }


def _print_summary(stats, log):
    log("")
    log("=" * 60)
    log("SUMMARY -- 4K SHRINK")
    log("=" * 60)
    log(f"  4K files processed:  {stats['processed']}")
    if stats['total_orig_mb']:
        log(f"  Total original size: {stats['total_orig_mb']:.0f} MB ({stats['total_orig_mb']/1024:.1f} GB)")
        log(f"  Total new size:      {stats['total_new_mb']:.0f} MB ({stats['total_new_mb']/1024:.1f} GB)")
        log(f"  Total space saved:   {stats['total_saved_mb']:.0f} MB ({stats['total_saved_mb']/1024:.1f} GB)")
        log(f"  Overall reduction:   {stats['saved_pct']:.1f}%")
    if stats['per_folder']:
        log(f"  Per-folder breakdown:")
        for fname, fst in sorted(stats['per_folder'].items()):
            log(f"    {fname}: {fst['processed']} files, saved {fst['saved_mb']:.0f} MB ({fst['saved_mb']/1024:.1f} GB)")
    log(f"  Skipped (backup):    {stats['skipped_backup']}")
    log(f"  Errors:              {stats['errors']}")


def _print_summary_compress(stats, log):
    log("")
    log("=" * 60)
    log("SUMMARY -- COMPRESS")
    log("=" * 60)
    log(f"  Files compressed:    {stats['processed']}")
    if stats['total_orig_mb']:
        log(f"  Total original size: {stats['total_orig_mb']:.0f} MB ({stats['total_orig_mb']/1024:.1f} GB)")
        log(f"  Total new size:      {stats['total_new_mb']:.0f} MB ({stats['total_new_mb']/1024:.1f} GB)")
        log(f"  Total space saved:   {stats['total_saved_mb']:.0f} MB ({stats['total_saved_mb']/1024:.1f} GB)")
        log(f"  Overall reduction:   {stats['saved_pct']:.1f}%")
    if stats['per_folder']:
        log(f"  Per-folder breakdown:")
        for fname, fst in sorted(stats['per_folder'].items()):
            log(f"    {fname}: {fst['processed']} files, saved {fst['saved_mb']:.0f} MB ({fst['saved_mb']/1024:.1f} GB)")
    log(f"  Skipped (backup):    {stats['skipped_backup']}")
    log(f"  Errors:              {stats['errors']}")


# ═══════════════════════════════════════════
#  OPTIMIZE (one-pass: 4K->H.265 + H.264->H.265)
# ═══════════════════════════════════════════

def reencode_4k_to_hevc(src_path, scan_root, backup_root, encoder, crf, preset, undo_ops, log=print):
    src = Path(src_path)
    rel = src.relative_to(scan_root)
    backup_path = backup_root / rel

    backup_path.parent.mkdir(parents=True, exist_ok=True)

    if backup_path.exists():
        return "skipped_backup_exists"

    shutil.move(str(src), str(backup_path))
    log(f"  Moved original to: {backup_path}")

    temp_path = backup_path.with_name(f"_{src.stem}_temp{src.suffix}")

    cmd = [
        "ffmpeg", "-y",
        "-i", str(backup_path),
        "-vf", "scale=-2:1080",
        "-c:v", encoder,
        "-preset", preset,
        "-crf", str(crf),
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(temp_path)
    ]

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        for line in proc.stdout:
            pass
        proc.wait()
        if proc.returncode != 0:
            shutil.move(str(backup_path), str(src))
            temp_path.unlink(missing_ok=True)
            return "error:ffmpeg failed"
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

    undo_ops.append({
        "original": str(src),
        "backup": str(backup_path),
        "mode": "shrink",
    })

    return {
        "file": src.name,
        "original_mb": round(orig_size / 1048576, 1),
        "new_mb": round(new_size / 1048576, 1),
        "saved_mb": round(savings / 1048576, 1),
        "saved_percent": round(savings / orig_size * 100, 1) if orig_size else 0,
    }


def scan_and_optimize(root_dirs, dry_run=False, checkpoint_path=None, crf=24,
                      preset="medium", log=print, progress=None):
    encoder = get_hevc_encoder()
    log(f"Using encoder: {encoder} (CRF {crf}, preset {preset})")
    log(f"Dry run: {'Yes' if dry_run else 'No'}")

    resume_cp = None
    done_set = set()
    if checkpoint_path and checkpoint_path.exists():
        resume_cp = _checkpoint_check_resume(checkpoint_path, "optimize", root_dirs)
        if resume_cp:
            done_set = set(resume_cp.get("done_files", []))
            log(f"Resuming: {len(done_set)} of {resume_cp['total_files']} files already done")
        else:
            _checkpoint_delete(checkpoint_path)

    _setup_signal_handler()

    # ── Probe & classify all files in one pass ──
    exclude_dirs = {BACKUP_DIR_NAME, COMPRESSED_BACKUP_DIR}
    raw_files = []
    for root in root_dirs:
        root = Path(root)
        if not root.exists():
            log(f"Warning: {root} does not exist, skipping"); continue
        for f in sorted(root.rglob("*")):
            if f.suffix.lower() not in VIDEO_EXTENSIONS: continue
            if any(p in exclude_dirs for p in f.parts): continue
            raw_files.append((root, f))

    log(f"Found {len(raw_files)} video files total")

    targets = []
    for scan_root, vf in raw_files:
        rel = vf.relative_to(scan_root)
        if progress:
            progress(len(targets), len(raw_files), f"Probing {rel}")
        info = get_video_info(vf)
        if not info:
            continue
        codec = info.get("codec", "").lower()
        if codec in ("hevc", "h265"):
            continue
        action = "shrink" if is_4k(info) else "compress"
        label = "4K -> 1080p H.265" if action == "shrink" else "H.264 -> H.265"
        targets.append((scan_root, vf, info, action, label))

    log(f"Files to process: {len(targets)}")

    all_rel = [str(t[1].relative_to(t[0])) for t in targets]
    all_action = [t[3] for t in targets]

    processed = 0
    skipped_backup = 0
    errors = []
    total_orig_mb = resume_cp["stats"]["total_orig_mb"] if resume_cp else 0
    total_new_mb = resume_cp["stats"]["total_new_mb"] if resume_cp else 0
    total_savings = resume_cp["stats"]["total_saved_mb"] if resume_cp else 0
    files_processed = resume_cp.get("files", []) if resume_cp else []
    undo_ops_4k = []
    undo_ops_compress = []
    per_folder = resume_cp.get("per_folder", {}) if resume_cp else {}

    shrink_count = 0
    compress_count = 0
    for _, _, _, action, _ in targets:
        if action == "shrink": shrink_count += 1
        else: compress_count += 1
    log(f"  {shrink_count} will be shrunk (4K -> 1080p H.265), {compress_count} will be compressed (H.264 -> H.265)")

    if checkpoint_path and not resume_cp and not dry_run:
        _checkpoint_save(checkpoint_path, {
            "version": 1,
            "mode": "optimize",
            "root_dirs": [str(p) for p in root_dirs],
            "started_at": datetime.now().isoformat(),
            "total_files": len(targets),
            "all_files": all_rel,
            "all_actions": all_action,
            "done_files": [],
            "stats": {"processed": 0, "total_orig_mb": 0, "total_new_mb": 0, "total_saved_mb": 0},
            "files": [], "per_folder": {},
        })

    for i, (scan_root, vf, info, action, label) in enumerate(targets):
        rel = vf.relative_to(scan_root)

        if str(rel) in done_set:
            log(f"[{i+1}/{len(targets)}] {rel}  ({label})  -- already done, skipping")
            processed += 1
            if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")
            continue

        if SHUTDOWN_REQUESTED:
            log("\nShutdown requested -- stopping after current file.")
            break

        log(f"[{i+1}/{len(targets)}] {rel}  ({label})")

        if dry_run:
            log(f"  DRY RUN: would process")
            processed += 1
            if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")
            continue

        if action == "shrink":
            backup_root = scan_root / BACKUP_DIR_NAME
            result = reencode_4k_to_hevc(vf, scan_root, backup_root, encoder, crf, preset, undo_ops_4k, log=log)
        else:
            backup_root = scan_root / COMPRESSED_BACKUP_DIR
            result = compress_to_hevc(vf, scan_root, backup_root, encoder, crf, preset, undo_ops_compress, log=log)

        if result == "skipped_backup_exists":
            skipped_backup += 1
            log(f"  Backup exists, skipping")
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
                per_folder[folder_name] = {"processed": 0, "saved_mb": 0, "shrunk": 0, "compressed": 0}
            per_folder[folder_name]["processed"] += 1
            per_folder[folder_name]["saved_mb"] += saved_mb
            if action == "shrink":
                per_folder[folder_name]["shrunk"] += 1
            else:
                per_folder[folder_name]["compressed"] += 1
            log(f"  {orig_mb}MB -> {new_mb}MB (saved {saved_mb}MB, {result['saved_percent']}%)")

            if checkpoint_path and not dry_run:
                done_set.add(str(rel))
                _checkpoint_save(checkpoint_path, {
                    "version": 1,
                    "mode": "optimize",
                    "root_dirs": [str(p) for p in root_dirs],
                    "started_at": resume_cp["started_at"] if resume_cp else datetime.now().isoformat(),
                    "total_files": len(targets),
                    "all_files": all_rel,
                    "all_actions": all_action,
                    "done_files": sorted(done_set),
                    "stats": {
                        "processed": processed,
                        "total_orig_mb": total_orig_mb,
                        "total_new_mb": total_new_mb,
                        "total_saved_mb": total_savings,
                    },
                    "files": files_processed,
                    "per_folder": per_folder,
                    "last_updated": datetime.now().isoformat(),
                })

        if progress: progress(i + 1, len(targets), f"{i+1}/{len(targets)}")

    all_undo_ops = undo_ops_4k + undo_ops_compress
    if all_undo_ops:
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
            "mode": "optimize",
            "root_dirs": [str(p) for p in root_dirs],
            "operations": all_undo_ops,
        })
        with open(undo_path, "w") as f:
            json.dump(existing, f, indent=2)
        log(f"Undo log saved to: {UNDO_FILE}")

    if checkpoint_path and not dry_run and not SHUTDOWN_REQUESTED:
        _checkpoint_delete(checkpoint_path)

    stats = _build_stats(processed, skipped_backup, errors, total_orig_mb, total_new_mb,
                         total_savings, per_folder, targets, root_dirs, dry_run,
                         files_processed)
    _print_summary_optimize(stats, log)
    return stats


def _print_summary_optimize(stats, log):
    log("")
    log("=" * 60)
    log("SUMMARY -- OPTIMIZE")
    log("=" * 60)
    log(f"  Files processed:     {stats['processed']}")
    if stats['total_orig_mb']:
        log(f"  Total original size: {stats['total_orig_mb']:.0f} MB ({stats['total_orig_mb']/1024:.1f} GB)")
        log(f"  Total new size:      {stats['total_new_mb']:.0f} MB ({stats['total_new_mb']/1024:.1f} GB)")
        log(f"  Total space saved:   {stats['total_saved_mb']:.0f} MB ({stats['total_saved_mb']/1024:.1f} GB)")
        log(f"  Overall reduction:   {stats['saved_pct']:.1f}%")
    if stats['per_folder']:
        log(f"  Per-folder breakdown:")
        for fname, fst in sorted(stats['per_folder'].items()):
            parts = []
            if fst.get("shrunk"): parts.append(f"{fst['shrunk']} shrunk")
            if fst.get("compressed"): parts.append(f"{fst['compressed']} compressed")
            detail = f" ({', '.join(parts)})" if parts else ""
            log(f"    {fname}: {fst['processed']} files{detail}, saved {fst['saved_mb']:.0f} MB ({fst['saved_mb']/1024:.1f} GB)")
    log(f"  Skipped (backup):    {stats['skipped_backup']}")
    log(f"  Errors:              {stats['errors']}")


# ═══════════════════════════════════
#  GUI
# ═══════════════════════════════════

def _run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title("Video Optimizer")
            self.root.geometry("780x700")
            self.root.minsize(620, 520)
            self.running = False

            style = ttk.Style()
            style.theme_use("vista" if "vista" in style.theme_names() else "clam")

            main = ttk.Frame(root, padding=12)
            main.pack(fill=tk.BOTH, expand=True)

            # ── Folder selection ──
            ttk.Label(main, text="Folder(s) to process:").pack(anchor=tk.W)
            frow = ttk.Frame(main)
            frow.pack(fill=tk.X, pady=(2, 4))

            self.folders_list = tk.Listbox(frow, height=3, selectmode=tk.EXTENDED)
            self.folders_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 5))
            fbtn_frame = ttk.Frame(frow)
            fbtn_frame.pack(side=tk.RIGHT, fill=tk.Y)
            ttk.Button(fbtn_frame, text="Add Folder...", command=self.add_folder).pack(pady=(0, 3))
            ttk.Button(fbtn_frame, text="Remove Selected", command=self.remove_folder).pack()

            # ── Mode ──
            mode_frame = ttk.LabelFrame(main, text="Mode", padding=8)
            mode_frame.pack(fill=tk.X, pady=(8, 4))

            self.mode_var = tk.StringVar(value="optimize")
            ttk.Radiobutton(mode_frame, text="Optimize (best)  --  4K -> 1080p H.265 + H.264 -> H.265  in one pass",
                            variable=self.mode_var, value="optimize",
                            command=self._on_mode_change).pack(anchor=tk.W)
            ttk.Radiobutton(mode_frame, text="Shrink 4K to 1080p  --  scale 4K videos down",
                            variable=self.mode_var, value="shrink",
                            command=self._on_mode_change).pack(anchor=tk.W)
            ttk.Radiobutton(mode_frame, text="Compress (H.265)  --  re-encode 1080p videos smaller",
                            variable=self.mode_var, value="compress",
                            command=self._on_mode_change).pack(anchor=tk.W)

            # ── Settings (shown in optimize & compress modes) ──
            self.compress_opts = ttk.Frame(mode_frame)
            self.compress_crf_var = tk.IntVar(value=24)
            self.compress_preset_var = tk.StringVar(value="veryfast")
            self.compress_codec_var = tk.StringVar(value="hevc")

            ttk.Label(self.compress_opts, text="Settings:").pack(side=tk.LEFT, padx=(12, 4))
            ttk.Label(self.compress_opts, text="CRF:").pack(side=tk.LEFT, padx=(4, 2))
            ttk.Spinbox(self.compress_opts, from_=18, to=32, width=4,
                        textvariable=self.compress_crf_var).pack(side=tk.LEFT, padx=(0, 8))
            ttk.Label(self.compress_opts, text="Preset:").pack(side=tk.LEFT, padx=(4, 2))
            ttk.Combobox(self.compress_opts, textvariable=self.compress_preset_var,
                         values=["ultrafast", "superfast", "veryfast", "faster", "fast",
                                 "medium", "slow", "slower", "veryslow"],
                         width=10, state="readonly").pack(side=tk.LEFT)
            ttk.Label(self.compress_opts, text="Codec:").pack(side=tk.LEFT, padx=(4, 2))
            ttk.Combobox(self.compress_opts, textvariable=self.compress_codec_var,
                         values=["hevc", "h264"], width=6, state="readonly").pack(side=tk.LEFT)

            # ── Dry run ──
            opt = ttk.Frame(main)
            opt.pack(fill=tk.X, pady=(4, 6))
            self.dry_run_var = tk.BooleanVar()
            ttk.Checkbutton(opt, text="Dry run (preview only, no changes)",
                            variable=self.dry_run_var).pack(side=tk.LEFT, padx=(0, 15))

            # ── Action buttons ──
            action_frame = ttk.LabelFrame(main, text="Actions", padding=6)
            action_frame.pack(fill=tk.X, pady=(0, 4))
            action_row = ttk.Frame(action_frame)
            action_row.pack()
            self.process_btn = ttk.Button(action_row, text="Start Processing",
                                          command=self.start, width=22)
            self.process_btn.pack(side=tk.LEFT, padx=4)
            ttk.Button(action_row, text="Undo Last Operation",
                       command=self.undo, width=22).pack(side=tk.LEFT, padx=4)

            # ── Tool buttons ──
            tool_frame = ttk.LabelFrame(main, text="Tools", padding=6)
            tool_frame.pack(fill=tk.X, pady=(0, 6))
            tool_row = ttk.Frame(tool_frame)
            tool_row.pack()
            ttk.Button(tool_row, text="Verify Files", command=self.verify, width=18).pack(side=tk.LEFT, padx=3)
            ttk.Button(tool_row, text="Repair Videos", command=self.repair, width=18).pack(side=tk.LEFT, padx=3)
            ttk.Button(tool_row, text="Clean Temp Files", command=self.clean_temp, width=18).pack(side=tk.LEFT, padx=3)

            # ── Log area ──
            log_frame = ttk.LabelFrame(main, text="Log", padding=4)
            log_frame.pack(fill=tk.BOTH, expand=True)

            self.log_text = tk.Text(log_frame, wrap=tk.WORD, font=("Consolas", 10),
                                    bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4",
                                    relief=tk.SUNKEN, borderwidth=1, height=12)
            self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

            log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
            log_scroll.pack(side=tk.RIGHT, fill=tk.Y)
            self.log_text.configure(yscrollcommand=log_scroll.set)

            # ── Progress ──
            prog_frame = ttk.Frame(main)
            prog_frame.pack(fill=tk.X, pady=(6, 0))
            self.status_var = tk.StringVar(value="Ready")
            self.status_label = ttk.Label(prog_frame, textvariable=self.status_var, anchor=tk.W)
            self.status_label.pack(side=tk.LEFT)

            self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate", length=250)
            self.progress_bar.pack(side=tk.RIGHT)

            self._on_mode_change()

        def _on_mode_change(self):
            if self.mode_var.get() in ("optimize", "compress"):
                self.compress_opts.pack(fill=tk.X, pady=(4, 0))
            else:
                self.compress_opts.pack_forget()

        def add_folder(self):
            folder = filedialog.askdirectory(title="Select a folder containing videos")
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

            mode = self.mode_var.get()

            # Check for checkpoint resume
            if mode in ("optimize", "compress") and not self.dry_run_var.get():
                cp_path = Path(folders[0]) / CHECKPOINT_FILE
                cp = _checkpoint_load(cp_path)
                if cp and cp.get("mode") == mode:
                    done_count = len(cp.get("done_files", []))
                    total_count = cp.get("total_files", 0)
                    answer = messagebox.askyesnocancel(
                        "Resume Session",
                        f"Found incomplete session with {done_count} of {total_count} files done.\n\n"
                        "Yes = Resume from where it stopped\n"
                        "No = Start fresh (delete checkpoint)\n"
                        "Cancel = Abort"
                    )
                    if answer is None:
                        return
                    if answer is False:
                        _checkpoint_delete(cp_path)

            self.running = True
            self.process_btn.configure(state=tk.DISABLED, text="Processing...")
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Scanning...")
            self.root.update_idletasks()

            def task():
                try:
                    crf = self.compress_crf_var.get()
                    preset = self.compress_preset_var.get()
                    cp_path = Path(folders[0]) / CHECKPOINT_FILE if not self.dry_run_var.get() else None

                    if mode == "optimize":
                        stats = scan_and_optimize(
                            folders, dry_run=self.dry_run_var.get(),
                            checkpoint_path=cp_path, crf=crf, preset=preset,
                            log=lambda msg, end="\n": self.root.after(0, lambda: self.log(msg, end)),
                            progress=lambda cur, total, status=None: self.root.after(
                                0, lambda: self.set_progress(cur, total, status or f"{cur}/{total}")),
                        )
                    elif mode == "compress":
                        codec = self.compress_codec_var.get()
                        stats = scan_and_compress(
                            folders, dry_run=self.dry_run_var.get(),
                            checkpoint_path=cp_path, codec=codec, crf=crf, preset=preset,
                            log=lambda msg, end="\n": self.root.after(0, lambda: self.log(msg, end)),
                            progress=lambda cur, total, status=None: self.root.after(
                                0, lambda: self.set_progress(cur, total, status or f"{cur}/{total}")),
                        )
                    else:
                        stats = scan_and_shrink(
                            folders, dry_run=self.dry_run_var.get(),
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
            if not messagebox.askyesno("Confirm", "Undo the last operation in this folder?\n\n"
                                                  "Original files will be restored from backup."):
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.status_var.set("Undoing...")
            self.root.update_idletasks()

            def task():
                try:
                    restored, errors = undo_last(root_dir, log=lambda msg: self.root.after(0, lambda: self.log(msg)))
                    self.root.after(0, lambda: self.log(f"\nRestored: {restored}, Errors: {errors}"))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def verify(self):
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add at least one folder to verify.")
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Verifying...")
            self.root.update_idletasks()

            def task():
                try:
                    corrupt = verify_videos(
                        folders,
                        log=lambda msg: self.root.after(0, lambda: self.log(msg)),
                        progress=lambda cur, total: self.root.after(0, lambda: self.set_progress(cur, total, f"{cur}/{total}")),
                    )
                    if corrupt:
                        self.root.after(0, lambda: self.log(f"\nTotal corrupt: {len(corrupt)}"))
                    else:
                        self.root.after(0, lambda: self.log(f"\nAll files OK!"))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def clean_temp(self):
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add at least one folder to clean.")
                return
            if not messagebox.askyesno("Confirm", "Delete orphaned _temp files from interrupted runs?"):
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Cleaning...")
            self.root.update_idletasks()

            def task():
                try:
                    clean_temp_files(
                        folders,
                        log=lambda msg: self.root.after(0, lambda: self.log(msg)),
                        progress=lambda cur, total: self.root.after(0, lambda: self.set_progress(cur, total, f"{cur}/{total}")),
                    )
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def repair(self):
            folders = list(self.folders_list.get(0, tk.END))
            if not folders:
                messagebox.showerror("Error", "Add at least one folder to repair.")
                return
            if not messagebox.askyesno("Confirm", "Repair corrupt videos?\n\n"
                                                  "Originals will be backed up to _4k_originals first."):
                return

            self.running = True
            self.process_btn.configure(state=tk.DISABLED)
            self.log_text.delete("1.0", tk.END)
            self.progress_bar["value"] = 0
            self.status_var.set("Repairing...")
            self.root.update_idletasks()

            def task():
                try:
                    repaired, failed = repair_videos(
                        folders,
                        log=lambda msg: self.root.after(0, lambda: self.log(msg)),
                        progress=lambda cur, total: self.root.after(0, lambda: self.set_progress(cur, total, f"{cur}/{total}")),
                    )
                    self.root.after(0, lambda: self.log(f"\nRepaired: {repaired}, Failed: {failed}"))
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"\nERROR: {e}"))
                finally:
                    self.root.after(0, self.done)

            threading.Thread(target=task, daemon=True).start()

        def done(self, stats=None):
            self.running = False
            self.process_btn.configure(state=tk.NORMAL, text="Start Processing")
            self.status_var.set("Done")
            self.progress_bar["value"] = self.progress_bar["maximum"]
            if stats and stats["processed"]:
                mode_label = {"shrink": "Shrink", "compress": "Compression", "optimize": "Optimization"}.get(self.mode_var.get(), "Process")
                per_folder_lines = ""
                for fname, fstats in sorted(stats.get("per_folder", {}).items()):
                    per_folder_lines += f"\n  {fname}: {fstats['processed']} files, saved {fstats['saved_mb']:.0f} MB"
                msg = (
                    f"{mode_label} Complete\n"
                    f"{'=' * 30}\n\n"
                    f"  Files processed:    {stats['processed']}\n"
                    f"  Skipped (backup):   {stats['skipped_backup']}\n"
                    f"  Errors:             {stats['errors']}\n\n"
                    f"  Original size:      {stats['total_orig_mb']:.0f} MB ({stats['total_orig_mb']/1024:.1f} GB)\n"
                    f"  New size:           {stats['total_new_mb']:.0f} MB ({stats['total_new_mb']/1024:.1f} GB)\n"
                    f"  Space saved:        {stats['total_saved_mb']:.0f} MB ({stats['total_saved_mb']/1024:.1f} GB)\n"
                    f"  Reduction:          {stats['saved_pct']:.1f}%"
                )
                if per_folder_lines:
                    msg += f"\n\nPer folder:{per_folder_lines}"
                mode_map = {"shrink": "Shrink", "compress": "Compression", "optimize": "Optimization"}
                title = f"{mode_map.get(self.mode_var.get(), 'Process')} Complete"
                messagebox.showinfo(title, msg)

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
        parser = argparse.ArgumentParser(description="Video Optimizer -- Shrink 4K, compress, or full optimize")
        parser.add_argument("directories", nargs="*", help="Directories to scan")
        parser.add_argument("--shrink", action="store_true", help="Shrink 4K videos to 1080p (default)")
        parser.add_argument("--compress", action="store_true", help="Compress non-4K videos with H.265")
        parser.add_argument("--optimize", action="store_true", help="One-pass: 4K->1080p H.265 + H.264->H.265")
        parser.add_argument("--parent", action="store_true", help="Process all subdirectories (year folders) sequentially")
        parser.add_argument("--codec", choices=["hevc", "h264"], default="hevc", help="Codec for compress mode (default: hevc)")
        parser.add_argument("--crf", type=int, default=0, help="Quality: lower = better (default: 24 for HEVC, 20 for H.264)")
        parser.add_argument("--preset", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"], default="medium", help="Encoding preset (default: medium)")
        parser.add_argument("--dry-run", action="store_true", help="Preview only")
        parser.add_argument("--resume", action="store_true", help="Resume from checkpoint")
        parser.add_argument("--fresh", action="store_true", help="Delete checkpoint and start fresh")
        parser.add_argument("--undo", action="store_true", help="Undo last operation in the given directory")
        parser.add_argument("--restore", type=str, nargs="?", const="4k", choices=["4k", "compress"], help="Restore originals from backup directory")
        parser.add_argument("--verify", action="store_true", help="Scan for corrupt video files")
        parser.add_argument("--clean", action="store_true", help="Remove orphaned _temp files from failed runs")
        parser.add_argument("--repair", action="store_true", help="Re-encode corrupt video files with error resilience")
        args = parser.parse_args()

        if args.optimize:
            mode = "optimize"
        elif args.compress:
            mode = "compress"
        else:
            mode = "shrink"

        crf = args.crf if args.crf else (24 if mode in ("optimize", "compress") else 20)

        def _process_one_dir(d):
            if args.repair:
                repaired, failed = repair_videos([d])
                print(f"  {d}: repaired {repaired}, failed {failed}")
            elif args.clean:
                clean_temp_files([d])
            elif args.verify:
                corrupt = verify_videos([d])
                print(f"  {d}: {len(corrupt)} corrupt files")
            elif args.undo:
                restored, errors = undo_last(d)
                print(f"  {d}: restored {restored}, errors {errors}")
            elif args.restore:
                backup_dir = COMPRESSED_BACKUP_DIR if args.restore == "compress" else BACKUP_DIR_NAME
                restored, errors = restore_all(d, backup_dir_name=backup_dir)
                print(f"  {d}: restored {restored}, errors {errors}")
            elif mode == "optimize":
                cp_path = Path(d) / CHECKPOINT_FILE if not args.dry_run else None
                if not args.dry_run:
                    if args.fresh:
                        _checkpoint_delete(cp_path)
                    elif args.resume:
                        cp = _checkpoint_load(cp_path)
                        if not cp:
                            print(f"  {d}: No checkpoint found. Starting fresh.")
                        elif cp.get("mode") != "optimize":
                            print(f"  {d}: Checkpoint is from a different mode. Starting fresh.")
                            _checkpoint_delete(cp_path)
                    else:
                        cp = _checkpoint_load(cp_path)
                        if cp and cp.get("mode") == "optimize":
                            print(f"  {d}: Checkpoint found with {len(cp.get('done_files', []))} files done.")
                            print("  Use --resume to continue, --fresh to restart.")
                            sys.exit(0)
                scan_and_optimize([d], dry_run=args.dry_run, checkpoint_path=cp_path,
                                  crf=crf, preset=args.preset)
            elif mode == "compress":
                cp_path = Path(d) / CHECKPOINT_FILE if not args.dry_run else None
                if not args.dry_run:
                    if args.fresh:
                        _checkpoint_delete(cp_path)
                    elif args.resume:
                        cp = _checkpoint_load(cp_path)
                        if not cp:
                            print(f"  {d}: No checkpoint found. Starting fresh.")
                        elif cp.get("mode") != "compress":
                            print(f"  {d}: Checkpoint is from a different mode. Starting fresh.")
                            _checkpoint_delete(cp_path)
                    else:
                        cp = _checkpoint_load(cp_path)
                        if cp and cp.get("mode") == "compress":
                            print(f"  {d}: Checkpoint found with {len(cp.get('done_files', []))} files done.")
                            print("  Use --resume to continue, --fresh to restart.")
                            sys.exit(0)
                scan_and_compress([d], dry_run=args.dry_run, checkpoint_path=cp_path,
                                  codec=args.codec, crf=crf, preset=args.preset)
            else:
                scan_and_shrink([d], dry_run=args.dry_run)

        if args.parent:
            if not args.directories:
                print("Error: specify a parent directory with year subfolders"); sys.exit(1)
            parent = Path(args.directories[0])
            if not parent.exists():
                print(f"Error: {parent} does not exist"); sys.exit(1)
            year_dirs = sorted(d for d in parent.iterdir() if d.is_dir())
            if not year_dirs:
                print(f"No subdirectories found in {parent}")
                sys.exit(0)
            print(f"Processing {len(year_dirs)} subdirectories in {parent}:")
            for d in year_dirs:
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
