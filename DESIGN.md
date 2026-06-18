# winbackup-extractor — Design Notes

## Problem statement

Windows Backup (Windows 7/8/10) stores backup data as a set of numbered `.zip` files. Large files are split across multiple zip volumes in byte-offset order, with the zip number indicating the chunk's position in the stream. Naively extracting each zip independently produces truncated, corrupt output for split files. This tool reconstructs split files correctly, deduplicates across the full backup set, and categorizes output for practical use.

## Windows Backup zip format

### Volume naming

Backup zips are named with a sequential integer suffix, e.g.:

```
Backup Files (1).zip
Backup Files (2).zip
...
Backup Files (751).zip
```

The integer is the volume number and directly encodes byte order: lower number = earlier bytes in the file stream.

### Split-file encoding

When a file exceeds the zip volume size limit, Windows Backup writes the beginning of the file into one zip and continues in subsequent zips. Each chunk appears as a zip entry at the same internal path (`relative/path/to/file.ext`). To reconstruct the original file, all chunks must be concatenated in ascending zip-number order.

A file may span 2–10+ volumes depending on its size and the volume size limit used at backup time.

### Internal path structure

Paths inside the zip reflect the original Windows directory structure, e.g.:

```
Users/username/Pictures/vacation/IMG_0001.JPG
Users/username/AppData/Roaming/Apple Computer/MobileSync/Backup/<hash>/...
```

The domain/folder path is preserved and used for categorization heuristics (e.g., detecting whether a video came from a camera roll vs. a downloads folder).

## Two-phase architecture

Processing is split into two phases to avoid re-opening zips unnecessarily.

### Phase 1 — Scan and group

Walk all zip files, open each with `zipfile.ZipFile`, and for each entry record:
- The internal path (used as grouping key)
- The zip number (chunk order)
- The entry's stored size

Build a dict: `path → [(zip_num, zip_path, chunk_size), ...]`

After scanning all zips, sort each entry's chunk list by zip number. The total file size is `sum(chunk_size for each chunk)`.

### Phase 2 — Reconstruct and extract

For each grouped path:
1. Categorize by extension and path heuristics
2. Apply skip rules (large video, multi-part, already in movies collection, already extracted)
3. If dedup category: stream all chunks through MD5 while writing to a temp file, then compare hash against already-seen hashes
4. If new: rename temp file to final destination
5. If duplicate: delete temp file, increment duplicate counter

The temp file is named `.tmp_<pid>_<index>` in the destination directory to avoid collisions across parallel runs and to ensure atomic rename works (same volume).

## Categorization logic

### Primary categories

| Category       | Rule                                    | Deduped |
|----------------|-----------------------------------------|---------|
| Photos         | Extension in photo set                  | Yes     |
| Videos         | Extension in video set (further split)  | Yes     |
| Audio          | Extension in audio set                  | Yes     |
| Documents      | Extension in doc set                    | Yes     |
| JavaArtifacts  | `.class`, `.jar`, `.java`               | No      |
| Outlook_PST    | `.pst`                                  | No      |
| iPhoneBackups  | Path contains MobileSync/Backup         | No      |
| Archives       | `.rar`, `.7z`, `.tar`, `.gz`, `.r01`…   | No      |

Files that don't match any category are skipped entirely.

### Video sub-classification

Videos are further classified as **Camcorder** or **Cinema** before extraction:

**Camcorder signals** (personal camera roll):
- Filename matches `IMG_NNNN`, `MVI_NNNN`, `DSC_NNNN`, `VID_NNNN`, `MOV_NNNN`, `PNNNNNNNN`
- Folder path contains `pictures` or `dcim`

**Cinema signals** (downloaded/release content):
- Filename contains `720p`, `1080p`, `BluRay`, `BRRip`, `BDRip`, `DVDRip`, `HDRip`, `HDTV`, `WEBRip`, `x264`, `XviD`, `x265`, `HEVC`
- Filename matches TV episode pattern `S01E01`
- Folder path contains `videos` or `downloads`

If both signals are absent, the file defaults to Camcorder.

A special **Junk** class catches known sample files (`sample.mp4`, `wildlife.wmv`) and system video paths — these are silently discarded.

### Video skip rules

A video (either class) is skipped if any of the following apply:

1. **Size threshold** — total reconstructed size ≥ `--video-size-mb` (default 700 MB)
2. **Multi-part pattern** — filename matches `Part2`, `CD2`, `Disc3`, `Disk2`, `Ep04`, `Vol2`, etc. (case-insensitive)
3. **Movies collection match** — Cinema video whose filename (lowercased) is already present in the `--movies-dir` collection

Skipped files are logged with their size for review.

## Deduplication

For dedup categories (Photos, Videos, Audio, Documents), duplicate detection is MD5-based:

- A `seen_hash[label]` dict maps MD5 hex → destination path
- On resume, the dict is preloaded by hashing all files already present in the destination directory
- A file is a duplicate if its MD5 matches any already-seen hash in the same category
- Same-content files with different names are collapsed to the first-seen copy

MD5 is chosen for speed over SHA-256. Collision risk is negligible for personal media collections.

## Resumability

The script is fully resumable:

1. At startup, if `--execute` is set, all files already in the destination are hashed and loaded into `seen_hash` (preload step).
2. Before streaming a file, a size-match shortcut skips it if a file with the same name and size already exists.
3. The MD5 check catches any remaining already-seen content even if filenames differ.

Re-running after a crash or interruption produces the same final result as a clean run.

## Streaming and memory

Files are read and written in 4 MB chunks throughout. No file is ever loaded fully into memory. This allows extraction of multi-gigabyte files on machines with modest RAM.

The chunk loop pattern used everywhere:

```python
while True:
    buf = src.read(CHUNK)
    if not buf:
        break
    h.update(buf)
    out.write(buf)
```

## Error handling

Each chunk read is wrapped in a try/except catching `BadZipFile`, `RuntimeError` (encrypted zip), `OSError`, and `KeyError` (path not found in zip). Errors are collected and printed in the summary but do not abort the run. Partial temp files are cleaned up on error.

The `--delete-zips` flag only fires if the error list is empty after the full run.

## Archive extension detection

RAR multi-volume archives use extensions `.r00`, `.r01`, `.r02`, ... in addition to `.rar`. The `is_archive_ext()` function matches these with:

```python
ext.startswith(".r") and ext[2:].isdigit()
```

## Dependencies

None beyond the Python 3.8+ standard library: `zipfile`, `hashlib`, `os`, `re`, `sys`, `collections`.
