#!/usr/bin/env python3
"""Immich -> Pixel XL -> Google Photos rootless ADB orchestrator."""

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from PIL import Image, ExifTags

from adb_photos import ADBPhotosClient
from db import SyncDB

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("pixel_sync.log"),
        logging.StreamHandler(sys.stdout),
    ],
)

EXIF_DATE_TAGS = {"DateTimeOriginal", "DateTimeDigitized", "DateTime"}


class NtfyNotifier:
    """Optional ntfy error notifier with per-error cooldown to avoid watch-loop spam."""

    def __init__(self, url: str = "", token: str = "", cooldown_sec: int = 3600):
        self.url = (url or "").strip()
        self.token = (token or "").strip()
        self.cooldown_sec = cooldown_sec
        self._last_error: Optional[str] = None
        self._last_sent_at: float = 0.0
        self._in_error_state: bool = False

    def _send(self, title: str, message: str, priority: str = "default", tags: str = "") -> None:
        if not self.url:
            return
        headers = {
            "Title": title,
            "Priority": priority,
        }
        if tags:
            headers["Tags"] = tags
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(
            self.url,
            data=message.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception as exc:
            logging.warning("Failed to send ntfy notification: %s", exc)

    def notify_error(self, message: str, title: str = "Pixel Immich Sync Error") -> None:
        self._in_error_state = True
        now = time.monotonic()
        if message == self._last_error and (now - self._last_sent_at) < self.cooldown_sec:
            return
        self._last_error = message
        self._last_sent_at = now
        self._send(title=title, message=message, priority="high", tags="warning")

    def notify_recovered(self, message: str = "Watch cycle succeeded; sync recovered.") -> None:
        if not self._in_error_state:
            return
        self._in_error_state = False
        self._last_error = None
        self._last_sent_at = 0.0
        self._send(
            title="Pixel Immich Sync Recovered",
            message=message,
            priority="default",
            tags="white_check_mark",
        )


def get_date_taken(file_path: str, mtime: float) -> datetime:
    """Return EXIF DateTimeOriginal, else filename/Immich-folder date, else mtime."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".dng", ".raw"}:
        try:
            with Image.open(file_path) as img:
                exif = img.getexif()
                if exif:
                    exif_ifd = exif.get_ifd(0x8769)
                    for source in (exif_ifd, exif):
                        for tag_id, val in source.items():
                            tag = ExifTags.TAGS.get(tag_id, tag_id)
                            if tag in EXIF_DATE_TAGS and isinstance(val, str):
                                clean = val.strip().split("\x00")[0]
                                return datetime.strptime(clean, "%Y:%m:%d %H:%M:%S")
        except Exception:
            pass

    name = os.path.basename(file_path)
    m_fn = re.search(r"(?:19|20)\d{2}[01]\d[0-3]\d[_-][0-2]\d[0-5]\d[0-5]\d", name)
    if m_fn:
        digits = re.sub(r"[^0-9]", "", m_fn.group(0))
        try:
            return datetime.strptime(digits, "%Y%m%d%H%M%S")
        except ValueError:
            pass

    m_dir = re.search(r"/((?:19|20)\d{2}-[01]\d-[0-3]\d)/", file_path)
    if m_dir:
        try:
            return datetime.strptime(m_dir.group(1) + " 12:00:00", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass

    return datetime.fromtimestamp(mtime)


def load_config(path: str) -> Dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def reconcile_pushed(db: SyncDB, adb: ADBPhotosClient, remote_dir: str) -> int:
    """Mark any 'pushed' files that are no longer on the phone as 'verified_uploaded'."""
    pushed = db.get_pushed_files()
    if not pushed:
        return 0
    remote_files = adb.list_remote_files(remote_dir)
    still_on_phone = 0
    for row in pushed:
        remote_name = os.path.basename(row["remote_path"] or "")
        if remote_name and remote_name not in remote_files:
            db.mark_status(row["source_path"], "verified_uploaded", "Cleared by Google Photos")
        else:
            still_on_phone += 1
    return still_on_phone


def refresh_scan_cache(config: Dict, db: SyncDB, oldest_date: datetime) -> None:
    """Walk source_directory and cache new/modified media metadata in SQLite."""
    source_dir = config["source_directory"]
    exts = {e.lower() for e in config["media_extensions"]}
    min_age = config.get("min_file_age_sec", 30)
    now_ts = time.time()
    cached = db.get_cached_map()
    pending_rows: List[tuple] = []
    new_count = 0
    skipped_cached = 0

    logging.info("Scanning %s (cached entries: %d)...", source_dir, len(cached))
    for root, dirs, files in os.walk(source_dir):
        # Fast-skip top-level year folders older than oldest_date.year (e.g. 2005..2017)
        if root == source_dir:
            dirs[:] = [
                d for d in dirs
                if not (d.isdigit() and len(d) == 4 and int(d) < oldest_date.year)
            ]
        for name in files:
            if os.path.splitext(name)[1].lower() not in exts:
                continue
            full_path = os.path.join(root, name)
            try:
                st = os.stat(full_path)
            except OSError as exc:
                logging.warning("Skipping unreadable file %s: %s", full_path, exc)
                continue

            if min_age > 0 and (now_ts - st.st_mtime) < min_age:
                continue

            entry = cached.get(full_path)
            if entry and entry[0] == st.st_size and abs(entry[1] - st.st_mtime) <= 1.0:
                skipped_cached += 1
                continue

            dt = get_date_taken(full_path, st.st_mtime)
            status = "queued" if dt >= oldest_date else "before_oldest_date"
            pending_rows.append((full_path, st.st_size, st.st_mtime, dt.isoformat(), status))
            new_count += 1

            if len(pending_rows) >= 500:
                db.bulk_upsert_scan(pending_rows)
                pending_rows.clear()

    if pending_rows:
        db.bulk_upsert_scan(pending_rows)

    logging.info(
        "Scan complete: %d new/updated files cached, %d unchanged skipped via cache.",
        new_count,
        skipped_cached,
    )


def get_queued_candidates(
    db: SyncDB, oldest_date: datetime, limit: Optional[int] = None
) -> List[Tuple[datetime, str, int, float]]:
    """Fetch queued media >= oldest_date from SQLite cache."""
    rows = db.get_queued(oldest_date.isoformat(), limit=limit)
    candidates = [
        (
            datetime.fromisoformat(r["date_taken"]),
            r["source_path"],
            r["size_bytes"],
            r["mtime"],
        )
        for r in rows
    ]
    logging.info("Queued eligible files in cache: %d", len(candidates))
    return candidates


def unique_remote_name(filename: str, existing: set) -> str:
    if filename not in existing:
        existing.add(filename)
        return filename
    base, ext = os.path.splitext(filename)
    idx = 1
    while f"{base}_{idx}{ext}" in existing:
        idx += 1
    candidate = f"{base}_{idx}{ext}"
    existing.add(candidate)
    return candidate


def finish_pending_on_phone(
    db: SyncDB, adb: ADBPhotosClient, config: Dict
) -> None:
    """Wait for Google Photos to finish backing up and run Free up space."""
    remote_dir = config["remote_dir"]
    logging.info("Waiting for Google Photos to finish backing up...")
    ok = adb.wait_for_backup_complete(
        poll_interval_sec=config.get("poll_interval_sec", 30),
        timeout_sec=config.get("upload_timeout_sec", 7200),
    )
    if not ok:
        raise TimeoutError("Timed out waiting for Google Photos 'Backup complete'")

    res = adb.trigger_free_up_space()
    logging.info("Google Photos 'Free up space' result: %s", res)
    adb.sleep_screen()
    remaining = reconcile_pushed(db, adb, remote_dir)
    if remaining:
        logging.warning(
            "%d pushed file(s) still remain in %s after Free up space.",
            remaining,
            remote_dir,
        )


def run_batch(
    config: Dict,
    db: SyncDB,
    adb: ADBPhotosClient,
    dry_run: bool = False,
    limit: Optional[int] = None,
    do_scan: bool = True,
    notifier: Optional[NtfyNotifier] = None,
) -> int:
    """Run one sync batch. Returns number of files pushed."""
    remote_dir = config["remote_dir"]
    oldest_date = datetime.strptime(config["oldest_date"], "%Y-%m-%d")

    if do_scan:
        refresh_scan_cache(config, db, oldest_date)

    candidates = get_queued_candidates(db, oldest_date, limit=limit)
    has_pushed = len(db.get_pushed_files()) > 0

    if not candidates and not has_pushed:
        logging.info("Nothing left to sync!")
        return 0

    max_batch_mb = config.get("max_batch_mb", 6144)
    min_free_mb = config.get("min_free_mb", 3072)
    max_single_mb = config.get("max_single_file_mb", 12288)

    if not dry_run:
        adb.ensure_device()
        adb.ensure_dir(remote_dir)
        pending = reconcile_pushed(db, adb, remote_dir)
        if pending > 0:
            logging.info("%d file(s) from a previous batch are still on the phone.", pending)
            finish_pending_on_phone(db, adb, config)

        if not candidates:
            logging.info("Nothing left to sync!")
            return 0

        free_mb = adb.get_free_space_mb("/sdcard")
        available_mb = max(0, free_mb - min_free_mb)
        usable_mb = min(max_batch_mb, available_mb)
        if available_mb <= 50:
            raise RuntimeError(
                f"Insufficient free space on Pixel (/sdcard has {free_mb} MB free, "
                f"min_free_mb={min_free_mb} MB)"
            )
        logging.info(
            "Pixel /sdcard free: %d MB (available: %d MB, batch budget: %d MB)",
            free_mb,
            available_mb,
            usable_mb,
        )
        existing_remote = adb.list_remote_files(remote_dir)
    else:
        available_mb = max_single_mb
        usable_mb = max_batch_mb
        existing_remote = set()

    max_single_bytes = max_single_mb * 1024 * 1024
    available_bytes = available_mb * 1024 * 1024
    budget_bytes = usable_mb * 1024 * 1024

    batch: List[Tuple[datetime, str, int, float]] = []
    batch_bytes = 0

    for dt, path, size, mtime in candidates:
        size_mb = size / (1024 * 1024)
        if size > max_single_bytes:
            logging.warning(
                "Skipping file larger than max_single_file_mb (%.1f MB > %d MB): %s",
                size_mb,
                max_single_mb,
                path,
            )
            if not dry_run:
                db.upsert_file(
                    path,
                    size,
                    mtime,
                    status="skipped_too_large",
                    date_taken=dt.isoformat(),
                    note=f"{size_mb:.1f} MB exceeds max_single_file_mb ({max_single_mb} MB)",
                )
            continue

        # Temporarily too large for current free space -> leave queued for later
        if size > available_bytes:
            logging.info(
                "Deferring large file (%.1f MB > %d MB currently available): %s",
                size_mb,
                available_mb,
                os.path.basename(path),
            )
            continue

        # Larger than normal batch budget, but fits on the phone -> run as a solo batch
        if size > budget_bytes:
            if not batch:
                logging.info(
                    "Scheduling large file (%.1f MB) as a solo batch: %s",
                    size_mb,
                    os.path.basename(path),
                )
                batch.append((dt, path, size, mtime))
                batch_bytes += size
            break

        if batch_bytes + size > budget_bytes:
            break

        batch.append((dt, path, size, mtime))
        batch_bytes += size

    if not batch:
        logging.info("No files fit in the current batch budget.")
        return 0

    logging.info(
        "Batch selected: %d file(s), %.2f MB",
        len(batch),
        batch_bytes / (1024 * 1024),
    )
    if dry_run:
        for dt, path, size, _ in batch[:20]:
            logging.info("[DRY-RUN] %s | %.2f MB | %s", dt.date(), size / (1024 * 1024), path)
        if len(batch) > 20:
            logging.info("[DRY-RUN] ... and %d more", len(batch) - 20)
        return len(batch)

    pushed_count = 0
    for dt, path, size, mtime in batch:
        remote_name = unique_remote_name(os.path.basename(path), existing_remote)
        remote_path = f"{remote_dir}/{remote_name}"
        try:
            adb.push_file(path, remote_path)
            adb.set_remote_mtime(remote_path, dt)
            adb.scan_media_file(remote_path)
            db.upsert_file(
                path,
                size,
                mtime,
                status="pushed",
                date_taken=dt.isoformat(),
                remote_path=remote_path,
            )
            pushed_count += 1
            logging.info("Pushed (%d/%d): %s", pushed_count, len(batch), remote_name)
        except Exception as exc:
            logging.error("Failed to push %s: %s", path, exc)
            if notifier:
                notifier.notify_error(f"Failed to push {os.path.basename(path)}: {exc}")
            db.upsert_file(
                path,
                size,
                mtime,
                status="error",
                date_taken=dt.isoformat(),
                note=str(exc),
            )

    if pushed_count > 0:
        finish_pending_on_phone(db, adb, config)

    return pushed_count


def main() -> None:
    parser = argparse.ArgumentParser(description="Immich -> Pixel XL -> Google Photos sync")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--dry-run", action="store_true", help="Show batch without pushing")
    parser.add_argument("--limit", type=int, default=None, help="Max files to consider")
    parser.add_argument("--loop", action="store_true", help="Keep running batches until caught up")
    parser.add_argument("--status", action="store_true", help="Show DB & Pixel status and exit")
    parser.add_argument(
        "--finish-pending",
        action="store_true",
        help="Only finish/clean up files already pushed to the phone",
    )
    parser.add_argument(
        "--no-scan",
        action="store_true",
        help="Skip NAS walk and push directly from cached SQLite queue",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Continuously watch Immich directory for new files and sync them",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    db = SyncDB(config["database_file"])
    adb = ADBPhotosClient(config.get("device_serial", ""))
    notifier = NtfyNotifier(
        url=config.get("ntfy_url", ""),
        token=config.get("ntfy_token", ""),
        cooldown_sec=config.get("ntfy_cooldown_sec", 3600),
    )

    try:
        if args.status:
            adb.ensure_device()
            free_mb = adb.get_free_space_mb("/sdcard")
            remote_files = adb.list_remote_files(config["remote_dir"])
            gphotos = adb.get_backup_status()
            print(f"Pixel /sdcard free: {free_mb} MB")
            print(f"Files in {config['remote_dir']}: {len(remote_files)}")
            print(f"Google Photos status: {gphotos}")
            print(f"DB summary: {db.summary()}")
            return

        if args.finish_pending:
            adb.ensure_device()
            pending = reconcile_pushed(db, adb, config["remote_dir"])
            if pending > 0:
                finish_pending_on_phone(db, adb, config)
            else:
                logging.info("No pending files on phone.")
            print(f"DB summary: {db.summary()}")
            return

        if args.watch:
            interval = config.get("watch_interval_sec", 300)
            logging.info("Starting watch mode (polling every %ds)...", interval)
            while True:
                try:
                    do_scan = True
                    while True:
                        pushed = run_batch(
                            config,
                            db,
                            adb,
                            dry_run=args.dry_run,
                            limit=args.limit,
                            do_scan=do_scan,
                            notifier=notifier,
                        )
                        do_scan = False
                        if pushed == 0:
                            break
                    notifier.notify_recovered()
                except Exception as exc:
                    logging.error("Watch cycle error: %s", exc)
                    notifier.notify_error(f"Watch cycle error: {exc}")
                time.sleep(interval)

        do_scan = not args.no_scan
        while True:
            pushed = run_batch(
                config,
                db,
                adb,
                dry_run=args.dry_run,
                limit=args.limit,
                do_scan=do_scan,
                notifier=notifier,
            )
            do_scan = False
            if not args.loop or args.dry_run or pushed == 0:
                break
    except Exception as exc:
        logging.error("Fatal sync error: %s", exc)
        notifier.notify_error(f"Fatal sync error: {exc}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
