"""
winbackup_extract.py
--------------------
Extract and reconstruct files from Windows Backup zip sets (.zip volumes).

Windows Backup (Windows 7/8/10) splits large files across multiple zip volumes.
This script groups all chunks by original file path, sorts them by zip number
(ascending zip# = ascending byte offset), and concatenates them via streaming
into one correctly reconstructed file before applying dedup/categorization.

Categories extracted:
  Photos, Audio, Documents  -> deduplicated, written to DEST/<Category>/
  Videos                    -> classified as Camcorder (personal) or Cinema (downloads)
                               Camcorder videos are extracted; Cinema videos are skipped
                               if already present in an existing movies collection folder,
                               or if above the size threshold, or multi-part chunks.
  JavaArtifacts (.class/.jar/.java), Outlook PST (.pst),
  iPhoneBackups, Archives (.rar/.7z/.tar/.gz) -> extracted as-is (no dedup)
  Everything else -> skipped

Fully resumable: re-running after interruption skips already-extracted files.

Usage:
    python winbackup_extract.py --source DIR --dest DIR              # dry run
    python winbackup_extract.py --source DIR --dest DIR --execute
    python winbackup_extract.py --source DIR --dest DIR --execute --delete-zips
    python winbackup_extract.py --source DIR --dest DIR --execute --movies-dir DIR

Arguments:
    --source DIR       Root directory containing the Windows Backup .zip files
    --dest DIR         Destination directory for extracted files
    --movies-dir DIR   (Optional) Existing movies folder — Cinema files already
                       present here (by filename) will be skipped
    --execute          Actually extract files (default is dry run)
    --delete-zips      Delete source zips after a successful zero-error run
    --video-size-mb N  Skip videos larger than N MB (default: 700)

Requirements:
    Python 3.8+  (no third-party dependencies)
"""

import zipfile
import os
import re
import sys
import hashlib
from collections import defaultdict

CHUNK = 4 * 1024 * 1024  # 4 MB streaming buffer

DEDUP_CATEGORIES = {
    "Photos":    {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif", ".heic", ".webp", ".raw", ".cr2", ".nef"},
    "Videos":    {".mp4", ".avi", ".mov", ".wmv", ".mkv", ".flv", ".3gp", ".m4v", ".mpg", ".mpeg"},
    "Audio":     {".mp3", ".wav", ".wma", ".m4a", ".aac", ".ogg", ".flac", ".amr"},
    "Documents": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv", ".txt", ".rtf", ".xps", ".odt", ".ods", ".odp"},
}

RETAIN_CATEGORIES = {
    "JavaArtifacts": {".class", ".jar", ".java"},
    "Outlook_PST":   {".pst"},
    "iPhoneBackups": {".ipa", ".mbdb", ".mbdx"},
}

CAMCORDER_PATTERNS = [
    r"^IMG[_-]?\d{3,5}\.", r"^MVI[_-]?\d{3,5}\.", r"^DSC[N]?[_-]?\d{3,5}\.",
    r"^VID[_-]?\d{3,5}\.", r"^MOV[_-]?\d{3,5}\.", r"^P\d{6,7}\.",
]
CINEMA_SIGNALS = [
    r"\b(720p|1080p|480p|576p|BluRay|BRRip|BDRip|DVDRip|HDRip|HDTV|WEBRip|x264|XviD|x265|HEVC)\b",
    r"\bS\d{2}E\d{2}\b",
]
MULTIPART_RE = re.compile(
    r"\b(part[\s._-]?\d+|cd[\s._-]?\d+|disc[\s._-]?\d+|disk[\s._-]?\d+|"
    r"episode[\s._-]?\d+|ep[\s._-]?\d+|vol[\s._-]?\d+)\b",
    re.IGNORECASE
)
JUNK_NAMES      = {"sample.mp4", "sample.mkv", "wildlife.wmv"}
JUNK_PATH_HINTS = ["public/videos/sample videos"]


def is_archive_ext(ext):
    if ext in (".rar", ".7z", ".tar", ".gz", ".zip"):
        return True
    if ext.startswith(".r") and ext[2:].isdigit():
        return True
    return False


def categorize(name):
    if "mobilesync/backup/" in name.lower() or "mobilesync\\backup\\" in name.lower():
        return "iPhoneBackups", False
    ext = os.path.splitext(name)[1].lower()
    for cat, exts in DEDUP_CATEGORIES.items():
        if ext in exts:
            return cat, True
    for cat, exts in RETAIN_CATEGORIES.items():
        if ext in exts:
            return cat, False
    if is_archive_ext(ext):
        return "Archives", False
    return None, False


def classify_video(rel_path):
    fname   = os.path.basename(rel_path)
    fname_l = fname.lower()
    folder  = os.path.dirname(rel_path).lower()

    if fname_l in JUNK_NAMES or any(h in folder for h in JUNK_PATH_HINTS):
        return "Junk"

    cam_name    = any(re.search(p, fname, re.IGNORECASE) for p in CAMCORDER_PATTERNS)
    cinema_name = any(re.search(p, fname, re.IGNORECASE) for p in CINEMA_SIGNALS)

    if cam_name and not cinema_name:
        return "Camcorder"
    if cinema_name:
        return "Cinema"
    if "pictures" in folder or "dcim" in folder:
        return "Camcorder"
    if "videos" in folder or "downloads" in folder:
        return "Cinema"
    return "Camcorder"


def load_movies_filenames(movies_root):
    names = set()
    if not movies_root or not os.path.isdir(movies_root):
        return names
    video_ext = DEDUP_CATEGORIES["Videos"]
    for dirpath, _, files in os.walk(movies_root):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in video_ext:
                names.add(fname.lower())
    return names


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def safe_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 1
    while True:
        candidate = f"{base}_{i}{ext}"
        if not os.path.exists(candidate):
            return candidate
        i += 1


def zip_num(zip_path):
    m = re.search(r"(\d+)\.zip$", zip_path, re.IGNORECASE)
    return int(m.group(1)) if m else -1


def preload_existing_hashes(seen_hash, stats, dest_subdirs):
    for label, cat_dir in dest_subdirs:
        if not os.path.isdir(cat_dir):
            continue
        count = 0
        for fname in os.listdir(cat_dir):
            fp = os.path.join(cat_dir, fname)
            if os.path.isfile(fp):
                h = md5_file(fp)
                seen_hash[label][h] = fp
                stats[label]["extracted"] += 1
                stats[label]["bytes"] += os.path.getsize(fp)
                count += 1
        if count:
            print(f"  Preloaded {count:,} existing {label} files (resume mode)", flush=True)


if __name__ == "__main__":
    # Parse arguments
    def arg(flag, default=None):
        return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default

    ROOT         = arg("--source")
    DEST         = arg("--dest")
    MOVIES_ROOT  = arg("--movies-dir")
    execute      = "--execute" in sys.argv
    delete_zips  = "--delete-zips" in sys.argv
    video_size   = int(arg("--video-size-mb", 700)) * 1024 * 1024

    if not ROOT or not DEST:
        print(__doc__)
        sys.exit("Usage: python winbackup_extract.py --source DIR --dest DIR [--execute] [--delete-zips]")

    print("=" * 70, flush=True)
    print("EXECUTE MODE" if execute else "DRY RUN — add --execute to apply", flush=True)
    if delete_zips:
        print("ZIP DELETION ENABLED after successful extraction", flush=True)
    print("=" * 70, flush=True)

    movies_filenames = load_movies_filenames(MOVIES_ROOT)
    if movies_filenames:
        print(f"\nLoaded {len(movies_filenames):,} filenames from movies collection ({MOVIES_ROOT})", flush=True)

    zip_files = []
    for dirpath, _, files in os.walk(ROOT):
        for fname in files:
            if fname.lower().endswith(".zip"):
                zip_files.append(os.path.join(dirpath, fname))
    print(f"\nTotal zip files found: {len(zip_files)}", flush=True)

    # Phase 1: scan all zips, group chunks by original file path
    print("\nPhase 1: scanning zips to group split-file chunks...", flush=True)
    path_chunks = defaultdict(list)
    errors = []

    for zi, zp in enumerate(zip_files, 1):
        try:
            with zipfile.ZipFile(zp) as z:
                for info in z.infolist():
                    if info.is_dir():
                        continue
                    cat, _ = categorize(info.filename)
                    if cat is None:
                        continue
                    path_chunks[info.filename].append((zip_num(zp), zp, info.file_size))
        except (zipfile.BadZipFile, OSError) as e:
            errors.append((zp, "", str(e)))
        if zi % 100 == 0 or zi == len(zip_files):
            print(f"  scanned {zi}/{len(zip_files)} zips...", flush=True)

    multi_chunk = sum(1 for v in path_chunks.values() if len(v) > 1)
    print(f"\nDistinct files: {len(path_chunks):,}  (split across multiple zips: {multi_chunk:,})", flush=True)

    # Phase 2: reconstruct, deduplicate, and extract
    seen_hash = defaultdict(dict)
    stats = defaultdict(lambda: {
        "extracted": 0, "skipped_dup": 0, "skipped_existing": 0,
        "skipped_movie_match": 0, "skipped_junk": 0, "skipped_large": 0, "bytes": 0
    })

    dest_subdirs = []
    for cat in DEDUP_CATEGORIES:
        if cat == "Videos":
            dest_subdirs.append(("Camcorder", os.path.join(DEST, "Videos", "Camcorder")))
            dest_subdirs.append(("Cinema",    os.path.join(DEST, "Videos", "Cinema")))
        else:
            dest_subdirs.append((cat, os.path.join(DEST, cat)))

    if execute:
        preload_existing_hashes(seen_hash, stats, dest_subdirs)

    large_skipped = []
    print("\nPhase 2: reconstructing and extracting files...", flush=True)
    total_paths = len(path_chunks)

    for pi, (rel_path, chunks) in enumerate(sorted(path_chunks.items()), 1):
        cat, needs_dedup = categorize(rel_path)
        chunks.sort(key=lambda c: c[0])
        total_size = sum(c[2] for c in chunks)
        fname_only = os.path.basename(rel_path.replace("/", os.sep))
        if not fname_only:
            continue

        label = cat
        if cat == "Videos":
            vclass = classify_video(rel_path)
            if vclass == "Junk":
                stats["Videos"]["skipped_junk"] += 1
                continue
            label = vclass
            if vclass == "Cinema" and fname_only.lower() in movies_filenames:
                stats["Cinema"]["skipped_movie_match"] += 1
                continue
            if total_size >= video_size:
                stats[label]["skipped_large"] += 1
                large_skipped.append((rel_path, total_size))
                continue
            if MULTIPART_RE.search(fname_only):
                stats[label]["skipped_large"] += 1
                large_skipped.append((rel_path, total_size))
                continue

        if needs_dedup:
            dst_dir = os.path.join(DEST, "Videos", label) if cat == "Videos" else os.path.join(DEST, cat)

            if execute:
                existing = os.path.join(dst_dir, fname_only)
                if os.path.isfile(existing) and os.path.getsize(existing) == total_size:
                    stats[label]["skipped_existing"] += 1
                    continue

            h = hashlib.md5()
            ok = True
            tmp_path = None

            if execute:
                os.makedirs(dst_dir, exist_ok=True)
                tmp_path = os.path.join(dst_dir, f".tmp_{os.getpid()}_{pi}")
                try:
                    with open(tmp_path, "wb") as out:
                        for _, zp, _ in chunks:
                            try:
                                with zipfile.ZipFile(zp) as z, z.open(rel_path) as src:
                                    while True:
                                        buf = src.read(CHUNK)
                                        if not buf: break
                                        h.update(buf)
                                        out.write(buf)
                            except (zipfile.BadZipFile, RuntimeError, OSError, KeyError) as e:
                                errors.append((zp, rel_path, str(e)))
                                ok = False
                                break
                except OSError as e:
                    errors.append((rel_path, "", str(e)))
                    ok = False
            else:
                for _, zp, _ in chunks:
                    try:
                        with zipfile.ZipFile(zp) as z, z.open(rel_path) as src:
                            while True:
                                buf = src.read(CHUNK)
                                if not buf: break
                                h.update(buf)
                    except (zipfile.BadZipFile, RuntimeError, OSError, KeyError) as e:
                        errors.append((zp, rel_path, str(e)))
                        ok = False
                        break

            if not ok:
                if tmp_path and os.path.exists(tmp_path):
                    try: os.remove(tmp_path)
                    except: pass
                continue

            hash_hex = h.hexdigest()
            if hash_hex in seen_hash[label]:
                if tmp_path and os.path.exists(tmp_path):
                    try: os.remove(tmp_path)
                    except: pass
                stats[label]["skipped_dup"] += 1
                continue

            if execute and tmp_path:
                final_path = safe_path(os.path.join(dst_dir, fname_only))
                os.replace(tmp_path, final_path)
                seen_hash[label][hash_hex] = final_path
                stats[label]["bytes"] += os.path.getsize(final_path)
            else:
                seen_hash[label][hash_hex] = "(dry-run)"
                stats[label]["bytes"] += total_size

            stats[label]["extracted"] += 1

        else:
            dst = os.path.join(DEST, cat, rel_path.replace("/", os.sep))
            if execute and os.path.isfile(dst) and os.path.getsize(dst) == total_size:
                stats[cat]["skipped_existing"] += 1
                continue
            if execute:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                ok = True
                try:
                    with open(dst, "wb") as out:
                        for _, zp, _ in chunks:
                            try:
                                with zipfile.ZipFile(zp) as z, z.open(rel_path) as src:
                                    while True:
                                        buf = src.read(CHUNK)
                                        if not buf: break
                                        out.write(buf)
                            except (zipfile.BadZipFile, RuntimeError, OSError, KeyError) as e:
                                errors.append((zp, rel_path, str(e)))
                                ok = False
                                break
                except OSError as e:
                    errors.append((rel_path, "", str(e)))
                    ok = False
                if not ok:
                    continue
            stats[cat]["extracted"] += 1
            stats[cat]["bytes"] += total_size

        if pi % 200 == 0 or pi == total_paths:
            print(f"  processed {pi}/{total_paths} files...", flush=True)

    # Summary
    print(f"\n{'='*70}", flush=True)
    print("EXTRACTION SUMMARY" + (" (DRY RUN)" if not execute else ""), flush=True)
    print(f"{'='*70}", flush=True)
    all_labels = ["Photos", "Camcorder", "Cinema", "Audio", "Documents"] + list(RETAIN_CATEGORIES) + ["Archives"]
    for label in all_labels:
        s = stats.get(label)
        if not s: continue
        notes = []
        if s.get("skipped_dup"):          notes.append(f"{s['skipped_dup']:,} dups skipped")
        if s.get("skipped_existing"):     notes.append(f"{s['skipped_existing']:,} already present")
        if s.get("skipped_movie_match"):  notes.append(f"{s['skipped_movie_match']:,} already in movies collection")
        if s.get("skipped_junk"):         notes.append(f"{s['skipped_junk']:,} junk skipped")
        if s.get("skipped_large"):        notes.append(f"{s['skipped_large']:,} skipped (large/multi-part)")
        note_str = (", " + ", ".join(notes)) if notes else ""
        print(f"  {label}: {s['extracted']:,} files{note_str}, {s['bytes']/1048576:.1f} MB", flush=True)

    if large_skipped:
        print(f"\n=== Videos skipped (>{video_size//1048576} MB or multi-part) ===", flush=True)
        for rel_path, size in sorted(large_skipped, key=lambda x: -x[1])[:20]:
            print(f"  {size/1048576:>8.0f} MB  {rel_path}", flush=True)

    print(f"\nErrors: {len(errors)}", flush=True)
    for zp, fn, e in errors[:20]:
        print(f"  {zp} :: {fn} :: {e}", flush=True)

    if execute and delete_zips and not errors:
        print(f"\nDeleting {len(zip_files)} source zip files...", flush=True)
        deleted = 0
        for zp in zip_files:
            try:
                os.remove(zp)
                deleted += 1
            except OSError as e:
                print(f"  [ERROR] {zp}: {e}", flush=True)
        print(f"Deleted {deleted}/{len(zip_files)} zip files", flush=True)
    elif execute and delete_zips and errors:
        print("\nSkipping zip deletion — fix errors above and re-run.", flush=True)
