#!/usr/bin/env python3
"""Compare a Google Takeout (extracted or .zip) against Immich files in sync_state.db."""

import argparse
import csv
import os
import sqlite3
import zipfile
from collections import defaultdict
from typing import Dict, List, Set, Tuple

MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng", ".raw", ".webp", ".gif",
    ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".3gp", ".webm",
}


def scan_takeout(takeout_path: str) -> List[Tuple[str, int, str]]:
    """Return list of (basename, size_bytes, full_or_zip_path) from folder or zips."""
    items: List[Tuple[str, int, str]] = []
    for root, _, files in os.walk(takeout_path):
        for name in files:
            full = os.path.join(root, name)
            ext = os.path.splitext(name)[1].lower()
            if ext == ".zip":
                try:
                    with zipfile.ZipFile(full, "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            zext = os.path.splitext(info.filename)[1].lower()
                            if zext in MEDIA_EXTS:
                                items.append((os.path.basename(info.filename), info.file_size, f"{full}::{info.filename}"))
                except Exception as exc:
                    print(f"Warning: could not read zip {full}: {exc}")
            elif ext in MEDIA_EXTS:
                try:
                    items.append((name, os.path.getsize(full), full))
                except OSError:
                    pass
    return items


def write_manifest(takeout_path: str, out_tsv: str) -> None:
    items = scan_takeout(takeout_path)
    with open(out_tsv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["filename", "size_bytes", "location"])
        w.writerows(items)
    print(f"Wrote {len(items)} media items to {out_tsv}")


def compare_manifest(manifest_tsv: str, db_path: str, out_missing: str) -> None:
    conn = sqlite3.connect(db_path)
    by_name_size: Set[Tuple[str, int]] = set()
    by_size: Dict[int, List[str]] = defaultdict(list)
    by_name: Dict[str, List[int]] = defaultdict(list)

    for path, size in conn.execute("SELECT source_path, size_bytes FROM files"):
        name = os.path.basename(path).lower()
        by_name_size.add((name, size))
        by_size[size].append(path)
        by_name[name].append(size)
    conn.close()

    total = 0
    exact_match = 0
    size_match = 0
    name_only_match = 0
    missing: List[Tuple[str, int, str]] = []

    with open(manifest_tsv, "r", encoding="utf-8") as f:
        r = csv.DictReader(f, delimiter="\t")
        for row in r:
            total += 1
            name = row["filename"].lower()
            size = int(row["size_bytes"])
            loc = row["location"]

            if (name, size) in by_name_size:
                exact_match += 1
            elif size > 0 and size in by_size:
                size_match += 1
            elif name in by_name:
                name_only_match += 1
            else:
                missing.append((row["filename"], size, loc))

    with open(out_missing, "w", encoding="utf-8") as f:
        for fn, sz, loc in missing:
            f.write(f"{sz}\t{fn}\t{loc}\n")

    print(f"Total Takeout media items : {total}")
    print(f"Exact match (name + size) : {exact_match}")
    print(f"Size match (renamed)      : {size_match}")
    print(f"Name match (diff size)    : {name_only_match}")
    print(f"Missing from Immich DB    : {len(missing)} (written to {out_missing})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Takeout vs Immich sync_state.db")
    parser.add_argument("--make-manifest", metavar="TAKEOUT_DIR", help="Scan Takeout dir/zips into TSV")
    parser.add_argument("-o", "--output", default="takeout_manifest.tsv", help="Manifest TSV path")
    parser.add_argument("--compare", metavar="MANIFEST_TSV", help="Compare manifest TSV against DB")
    parser.add_argument("--db", default="sync_state.db", help="Path to sync_state.db")
    parser.add_argument("--missing-out", default="missing_from_immich.txt", help="Missing items output")
    args = parser.parse_args()

    if args.make_manifest:
        write_manifest(args.make_manifest, args.output)
    if args.compare:
        compare_manifest(args.compare, args.db, args.missing_out)
    if not args.make_manifest and not args.compare:
        parser.print_help()


if __name__ == "__main__":
    main()
