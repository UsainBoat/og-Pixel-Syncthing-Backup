# Pixel Immich Sync (Rootless ADB Orchestrator)

Syncs photos and videos from your Immich library to an OG Google Pixel XL over USB/ADB, triggers Android's MediaStore scanner so Google Photos immediately sees them, polls Google Photos until `Backup complete`, and triggers Google Photos' built-in **Free up space** so only verified-backed-up files are removed from the phone.

## Features
- **Rootless**: Works on bootloader-locked OG Pixel XL (`marlin`) using ADB + `uiautomator`.
- **Photos & Videos**: Supports `.jpg`, `.heic`, `.dng`, `.mp4`, `.mov`, etc.
- **Large Video Protection**: Checks actual `/sdcard` free space before each batch, preserves `min_free_mb` (default 3 GB), and marks any file larger than `max_single_file_mb` as `skipped_too_large` in SQLite so it never stalls the queue.
- **Crash-Safe SQLite State (`sync_state.db`)**: Tracks `pushed`, `verified_uploaded`, `skipped_too_large`, and `error`.
- **Watch Mode (`--watch`)**: Continuously polls for new media and syncs automatically in a Docker container.
- **ntfy Error Alerts**: Optional `ntfy_url` (with optional `ntfy_token` and `ntfy_cooldown_sec`, default 1 hour) sends a ping on errors and a recovery alert once syncing resumes.

## Setup
1. Copy `config.example.json` to `config.json` and fill in `source_directory` and `device_serial` (from `adb devices`).
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
   Requires `adb` (`android-tools`) on the host or inside the Docker container.

## Usage
```bash
# Check Pixel free space, Google Photos backup status, and DB counts
python3 sync.py --status

# Preview what would be synced without touching the phone
python3 sync.py --dry-run --limit 10

# Test end-to-end with 2 files
python3 sync.py --limit 2

# Run one batch (up to max_batch_mb)
python3 sync.py

# Catch up on the entire backlog batch-by-batch
python3 sync.py --loop

# Run continuously (polls every 300s)
python3 -u sync.py --watch
```

## Docker / Unraid Deployment
Build the image:
```bash
docker build -t pixel-immich-sync .
```

Run in watch mode with persistent ADB keys (important on Unraid so `/root/.android` isn't wiped on reboot):
```bash
docker run -d \
  --name pixel-immich-sync \
  --restart unless-stopped \
  --privileged \
  -v /dev/bus/usb:/dev/bus/usb \
  -v /path/to/persistent/.android:/root/.android \
  -v /path/to/app:/app \
  -v /path/to/immich/library:/path/to/immich/library \
  pixel-immich-sync python3 -u sync.py --watch
```

## Important Note on Existing Quota-Counting Photos
Google Photos deduplicates identical files. If a photo/video from another device is **already** in Google Photos counting against your quota, re-uploading it from the OG Pixel XL will **not** convert it to free storage unless you delete the quota-counting copy from Google Photos (and empty Google Photos Trash) first.
