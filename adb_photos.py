"""ADB & Google Photos UI automation helpers (rootless)."""

import logging
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

PHOTOS_PACKAGE = "com.google.android.apps.photos"
PHOTOS_HOME = f"{PHOTOS_PACKAGE}/.home.HomeActivity"
DUMP_PATH = "/sdcard/window_dump.xml"


@dataclass
class UINode:
    resource_id: str
    text: str
    desc: str
    bounds: Tuple[int, int, int, int]
    clickable: bool

    @property
    def center(self) -> Tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return ((x1 + x2) // 2, (y1 + y2) // 2)


class ADBPhotosClient:
    """Controls Pixel XL over ADB and reads Google Photos state via uiautomator."""

    def __init__(self, serial: str = ""):
        self.serial = serial.strip()

    def _adb(self, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["adb"]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, text=True, check=check)

    def shell(self, command: str, check: bool = True) -> str:
        res = self._adb(["shell", command], check=check)
        return res.stdout.strip()

    def ensure_device(self) -> None:
        self._adb(["start-server"], check=False)
        for _ in range(5):
            state = self._adb(["get-state"], check=False)
            if state.returncode == 0 and state.stdout.strip() == "device":
                return
            if "authorizing" in (state.stderr or "").lower():
                time.sleep(1.5)
                continue
            break
        raise RuntimeError(
            f"ADB device not ready (serial={self.serial or 'default'}): "
            f"{state.stdout.strip()} {state.stderr.strip()}"
        )

    def get_free_space_mb(self, path: str = "/sdcard") -> int:
        out = self.shell(f"df -k {shlex.quote(path)}")
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[3].isdigit():
                return int(parts[3]) // 1024
        raise RuntimeError(f"Could not parse free space from df output:\n{out}")

    def ensure_dir(self, remote_dir: str) -> None:
        self.shell(f"mkdir -p {shlex.quote(remote_dir)}")

    def list_remote_files(self, remote_dir: str) -> Set[str]:
        out = self.shell(f"ls -1A {shlex.quote(remote_dir)} 2>/dev/null", check=False)
        return {line.strip() for line in out.splitlines() if line.strip()}

    def push_file(self, local_path: str, remote_path: str) -> None:
        self._adb(["push", local_path, remote_path], check=True)

    def set_remote_mtime(self, remote_path: str, dt) -> None:
        """Set file modification time on Android (YYYYMMDDhhmm.ss) before MediaStore scan."""
        stamp = dt.strftime("%Y%m%d%H%M.%S")
        self.shell(f"touch -t {stamp} {shlex.quote(remote_path)}", check=False)

    def scan_media_file(self, remote_path: str) -> None:
        uri = f"file://{remote_path}"
        self.shell(
            f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote(uri)}"
        )

    def delete_remote_file(self, remote_path: str) -> None:
        self.shell(f"rm -f {shlex.quote(remote_path)}")

    def wake_and_keep_screen(self) -> None:
        # Wake screen if asleep and dismiss swipe-to-unlock keyguard
        power = self.shell("dumpsys power | grep 'Display Power: state='", check=False)
        if "state=OFF" in power:
            self.shell("input keyevent 26")
            time.sleep(1)
        self.shell("wm dismiss-keyguard", check=False)
        time.sleep(0.5)

    def sleep_screen(self) -> None:
        """Turn the screen off to prevent OLED burn-in when idle."""
        self.shell("svc power stayon false", check=False)
        power = self.shell("dumpsys power | grep 'Display Power: state='", check=False)
        if "state=ON" in power:
            self.shell("input keyevent 26")

    def _dump_ui(self) -> List[UINode]:
        self.shell(f"uiautomator dump {DUMP_PATH}")
        xml_text = self.shell(f"cat {DUMP_PATH}")
        root = ET.fromstring(xml_text)
        nodes: List[UINode] = []
        for elem in root.iter("node"):
            b_str = elem.attrib.get("bounds", "")
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b_str)
            if not m:
                continue
            bounds = tuple(int(g) for g in m.groups())  # type: ignore[assignment]
            nodes.append(
                UINode(
                    resource_id=elem.attrib.get("resource-id", ""),
                    text=elem.attrib.get("text", ""),
                    desc=elem.attrib.get("content-desc", ""),
                    bounds=bounds,
                    clickable=elem.attrib.get("clickable") == "true",
                )
            )
        return nodes

    def _tap(self, x: int, y: int) -> None:
        self.shell(f"input tap {x} {y}")

    def open_photos_account_menu(self) -> List[UINode]:
        self.wake_and_keep_screen()
        self.shell(f"am start -n {PHOTOS_HOME}")
        time.sleep(2.5)
        nodes = self._dump_ui()
        # If already in account menu, return immediately
        if any(n.resource_id == f"{PHOTOS_PACKAGE}:id/og_bento_toolbar_close_button" for n in nodes):
            return nodes
        for n in nodes:
            if n.resource_id == f"{PHOTOS_PACKAGE}:id/selected_account_disc":
                self._tap(*n.center)
                time.sleep(1.5)
                return self._dump_ui()
        # Try pressing Back once in case a dialog was open, then retry
        self.shell("input keyevent 4")
        time.sleep(1)
        nodes = self._dump_ui()
        for n in nodes:
            if n.resource_id == f"{PHOTOS_PACKAGE}:id/selected_account_disc":
                self._tap(*n.center)
                time.sleep(1.5)
                return self._dump_ui()
        raise RuntimeError("Could not find Google Photos account disc in UI")

    def get_backup_status(self) -> str:
        """Return the Google Photos backup status subtitle (e.g. 'Backup complete')."""
        nodes = self.open_photos_account_menu()
        for n in nodes:
            if n.resource_id == f"{PHOTOS_PACKAGE}:id/og_bento_card_subtitle" and n.text:
                return n.text.strip()
        for n in nodes:
            if "backup" in n.text.lower() or "backing up" in n.text.lower():
                return n.text.strip()
        return "Unknown"

    def _get_wlan0_tx_bytes(self) -> Optional[int]:
        out = self.shell("grep wlan0 /proc/net/dev", check=False)
        for line in out.splitlines():
            if "wlan0:" in line:
                parts = line.split("wlan0:", 1)[1].split()
                if len(parts) >= 9 and parts[8].isdigit():
                    return int(parts[8])
        return None

    def is_backup_actively_running_headless(self) -> Tuple[bool, float, bool]:
        """Check upload activity without waking the screen (returns active, mb_per_sec, job_active)."""
        tx1 = self._get_wlan0_tx_bytes()
        svc = self.shell(
            f"dumpsys activity services {PHOTOS_PACKAGE} | grep -c AutobackupJobService",
            check=False,
        )
        job_active = svc.strip().isdigit() and int(svc.strip()) > 0
        time.sleep(5)
        tx2 = self._get_wlan0_tx_bytes()
        mb_per_sec = 0.0
        if tx1 is not None and tx2 is not None and tx2 >= tx1:
            mb_per_sec = (tx2 - tx1) / (5.0 * 1024 * 1024)
        # Consider active if TX > 50 KB/s or AutobackupJobService is running
        active = job_active or mb_per_sec >= 0.05
        return active, mb_per_sec, job_active

    def wait_for_backup_complete(
        self, poll_interval_sec: int = 30, timeout_sec: int = 7200
    ) -> bool:
        """Wait headlessly (screen OFF) while uploading, then verify 'Backup complete' in UI."""
        max_polls = max(1, timeout_sec // max(1, poll_interval_sec))
        self.sleep_screen()
        # Give MediaStore + Google Photos a moment to kick off AutobackupJobService
        time.sleep(15)

        idle_headless_polls = 0
        consecutive_complete = 0
        last_status = ""
        stale_polls = 0

        for _ in range(max_polls):
            active, mb_s, job_active = self.is_backup_actively_running_headless()
            if active:
                idle_headless_polls = 0
                stale_polls = 0
                logging.info(
                    "Headless upload active (screen OFF): %.2f MB/s, AutobackupJobService=%s",
                    mb_s,
                    job_active,
                )
                time.sleep(max(5, poll_interval_sec - 5))
                continue

            idle_headless_polls += 1
            if idle_headless_polls < 2:
                logging.info("Headless check idle (%.2f MB/s); waiting one more cycle before waking UI...", mb_s)
                time.sleep(max(5, poll_interval_sec - 5))
                continue

            # Upload appears idle -> wake screen once to check Google Photos UI
            try:
                status = self.get_backup_status()
            except Exception as exc:
                logging.warning("UI status check failed (%s); retrying...", exc)
                self.sleep_screen()
                time.sleep(poll_interval_sec)
                continue

            logging.info("Google Photos status: %s", status)
            lower = status.lower()
            if "backup complete" in lower or "backed up" in lower:
                consecutive_complete += 1
                if consecutive_complete >= 1:
                    return True
            else:
                consecutive_complete = 0
                # Still backing up / preparing -> sleep screen again and resume headless polling
                self.sleep_screen()
                idle_headless_polls = 0

            if status != last_status:
                last_status = status
                stale_polls = 0
            else:
                stale_polls += 1
                if stale_polls >= max_polls:
                    return False

            time.sleep(poll_interval_sec)
        return False

    def trigger_free_up_space(self) -> str:
        """Tap 'Free up space on this device' and confirm if prompted."""
        nodes = self.open_photos_account_menu()
        target = None
        for n in nodes:
            if "free up space" in n.text.lower():
                target = n
                break
        if not target:
            return "button_not_found"

        self._tap(*target.center)
        time.sleep(2.5)
        nodes = self._dump_ui()

        # Check for "No photos to free up" / "Nothing to free up"
        for n in nodes:
            t = n.text.lower()
            if "nothing to free up" in t or "no items to delete" in t or "already freed" in t:
                self.shell("input keyevent 4")
                return "nothing_to_free"

        # Look for confirmation button ("Free up <size>" or "Delete" or "Got it" or "OK")
        for n in nodes:
            t = n.text.strip().lower()
            if t.startswith("free up") or t in ("delete", "ok", "allow", "continue"):
                self._tap(*n.center)
                time.sleep(4)
                return "freed"

        return "no_confirm_dialog"
