"""macOS physical external disk discovery, multi-layer safety guards, and dd/diskutil runner.

Safety contract (non-negotiable):
  * ONLY whole, physical, external drives are ever listed or accepted.
  * Internal SSDs, disk0, APFS containers, DMG/virtual disks, network mounts,
    and individual partition slices (diskNsM) are strictly rejected.
  * Every destructive action re-verifies the target disk's identity
    (external + physical + whole + MediaName + TotalSize) immediately before
    touching the device.
"""
from dataclasses import dataclass, field
import os
import plistlib
import re
import select
import shlex
import subprocess
import time
from typing import Callable, List, Optional, Set, Tuple

WHOLE_EXTERNAL_RE = re.compile(r"^disk([1-9]\d*)$")
DD_PROGRESS_RE = re.compile(
    r"^\s*(\d+)\s+bytes\b.*?transferred\s+([0-9.]+)s,\s*([0-9.]+\s*[A-Za-z/]+)"
)
DD_FINAL_RE = re.compile(
    r"^\s*(\d+)\s+bytes\s+transferred\s+in\s+([0-9.]+)\s+secs\s+\((\d+)\s+bytes/sec\)"
)
DISALLOWED_PROTOCOLS = {"Disk Image", "Apple Fabric"}
PROTECTED_MOUNTS = {"/", "/System", "/System/Volumes/Data", "/Users", "/private/var"}

ISO_EXTENSIONS = {".iso", ".img", ".raw", ".bin", ".dmg"}


@dataclass
class PartitionInfo:
    identifier: str
    name: str
    content: str
    size_bytes: int
    mount_point: str = ""


@dataclass
class DiskInfo:
    identifier: str          # e.g. "disk4"
    device_node: str         # e.g. "/dev/disk4"
    raw_node: str            # e.g. "/dev/rdisk4"
    media_name: str          # e.g. "STORE N GO"
    size_bytes: int
    bus_protocol: str        # e.g. "USB"
    content: str             # e.g. "FDisk_partition_scheme" / "GUID_partition_scheme"
    writable: bool
    ejectable: bool
    removable: bool
    partitions: List[PartitionInfo] = field(default_factory=list)

    @property
    def summary_volumes(self) -> str:
        if not self.partitions:
            return "(unpartitioned)"
        bits = []
        for p in self.partitions:
            lbl = p.name or p.content or p.identifier
            if p.mount_point:
                lbl += f" [{os.path.basename(p.mount_point)}]"
            bits.append(lbl)
        return ", ".join(bits[:3]) + (f" (+{len(bits) - 3})" if len(bits) > 3 else "")

    @property
    def short_scheme(self) -> str:
        c = (self.content or "").lower()
        if "guid" in c:
            return "GPT"
        if "fdisk" in c:
            return "MBR"
        if "apple_partition" in c:
            return "APM"
        return self.content[:12] if self.content else "RAW"


def human_bytes(n: int) -> str:
    n = max(0, int(n or 0))
    if n >= 1e12:
        return f"{n / 1e12:.2f} TB"
    if n >= 1e9:
        return f"{n / 1e9:.2f} GB"
    if n >= 1e6:
        return f"{n / 1e6:.1f} MB"
    if n >= 1e3:
        return f"{n / 1e3:.0f} KB"
    return f"{n} B"


def human_eta(seconds: float) -> str:
    sec = int(max(0, round(seconds or 0)))
    if sec <= 0 or sec > 86400 * 7:
        return "--"
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def sanitize_volume_name(raw: str, default: str = "USB") -> str:
    """Clean a volume name so it works cleanly on both macOS and Windows (ExFAT)."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "", (raw or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    # ExFAT allows up to 11-15 ASCII chars cleanly across macOS diskutil + Windows
    cleaned = cleaned[:11].strip()
    return cleaned or default


def _run_plist(cmd: List[str]) -> dict:
    r = subprocess.run(cmd, capture_output=True, timeout=15)
    if r.returncode != 0 or not r.stdout:
        return {}
    try:
        data = plistlib.loads(r.stdout)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_protected_whole_disks() -> Set[str]:
    """Identify every whole disk backing macOS root/system volumes so it can never be targeted."""
    protected: Set[str] = {"disk0"}
    for mp in ("/", "/System/Volumes/Data", "/Users"):
        if not os.path.exists(mp):
            continue
        info = _run_plist(["diskutil", "info", "-plist", mp])
        if not info:
            continue
        pwd = info.get("ParentWholeDisk")
        if pwd:
            protected.add(str(pwd))
        did = info.get("DeviceIdentifier")
        if did:
            m = re.match(r"^(disk\d+)", str(did))
            if m:
                protected.add(m.group(1))
        for store in info.get("APFSPhysicalStores") or []:
            sid = store.get("APFSPhysicalStore", "") if isinstance(store, dict) else str(store)
            m = re.match(r"^(disk\d+)", sid)
            if m:
                protected.add(m.group(1))
    return protected


def is_safe_external_physical(
    did: str,
    info: dict,
    protected: Set[str],
    partitions: Optional[List[PartitionInfo]] = None,
) -> Tuple[bool, str]:
    """Six-layer safety gate: returns (ok, reason_if_blocked)."""
    if not did or not WHOLE_EXTERNAL_RE.match(did):
        return False, f"Invalid or protected device identifier: {did!r}"
    if did in protected:
        return False, f"{did} backs macOS system storage"
    if not info:
        return False, f"Could not read diskutil info for {did}"
    if info.get("WholeDisk") is not True:
        return False, f"{did} is a partition, not a whole disk"
    if info.get("Internal") is not False:
        return False, f"{did} is internal (Internal={info.get('Internal')!r})"
    if info.get("OSInternal") is True:
        return False, f"{did} is OS-internal"
    if info.get("RemovableMediaOrExternalDevice") is not True:
        return False, f"{did} is not flagged as external/removable"
    if str(info.get("VirtualOrPhysical") or "").lower() == "virtual":
        return False, f"{did} is a virtual disk"
    bus = str(info.get("BusProtocol") or "")
    if bus in DISALLOWED_PROTOCOLS or "disk image" in bus.lower():
        return False, f"{did} has disallowed bus protocol: {bus}"
    if int(info.get("TotalSize") or 0) <= 0:
        return False, f"{did} reports 0 bytes"
    for p in partitions or []:
        if p.mount_point in PROTECTED_MOUNTS:
            return False, f"{did} contains protected mount {p.mount_point}"
    return True, ""


def list_external_disks() -> List[DiskInfo]:
    """List ONLY safe, whole, physical external disks connected to this Mac."""
    protected = get_protected_whole_disks()
    listing = _run_plist(["diskutil", "list", "-plist", "external", "physical"])
    if not listing:
        return []

    out: List[DiskInfo] = []
    for entry in listing.get("AllDisksAndPartitions") or []:
        did = str(entry.get("DeviceIdentifier") or "")
        info = _run_plist(["diskutil", "info", "-plist", did])
        parts: List[PartitionInfo] = []
        for p in entry.get("Partitions") or []:
            parts.append(
                PartitionInfo(
                    identifier=str(p.get("DeviceIdentifier") or ""),
                    name=str(p.get("VolumeName") or ""),
                    content=str(p.get("Content") or ""),
                    size_bytes=int(p.get("Size") or 0),
                    mount_point=str(p.get("MountPoint") or ""),
                )
            )
        safe, _ = is_safe_external_physical(did, info, protected, parts)
        if not safe:
            continue
        media_name = str(
            info.get("MediaName")
            or info.get("IORegistryEntryName")
            or "External Drive"
        ).strip()
        out.append(
            DiskInfo(
                identifier=did,
                device_node=f"/dev/{did}",
                raw_node=f"/dev/r{did}",
                media_name=media_name,
                size_bytes=int(info.get("TotalSize") or entry.get("Size") or 0),
                bus_protocol=str(info.get("BusProtocol") or "External"),
                content=str(info.get("Content") or entry.get("Content") or ""),
                writable=bool(info.get("WritableMedia", True)),
                ejectable=bool(info.get("Ejectable", True)),
                removable=bool(info.get("RemovableMedia", True)),
                partitions=parts,
            )
        )
    out.sort(key=lambda d: int(d.identifier.replace("disk", "")))
    return out


def verify_disk_before_write(expected: DiskInfo) -> Tuple[bool, str]:
    """Re-inspect the target disk right before destructive I/O to guard against drive swaps."""
    protected = get_protected_whole_disks()
    info = _run_plist(["diskutil", "info", "-plist", expected.identifier])
    safe, reason = is_safe_external_physical(expected.identifier, info, protected)
    if not safe:
        return False, f"Safety check failed: {reason}"
    cur_size = int(info.get("TotalSize") or 0)
    cur_name = str(
        info.get("MediaName") or info.get("IORegistryEntryName") or "External Drive"
    ).strip()
    if cur_size != expected.size_bytes:
        return (
            False,
            f"Disk size changed on {expected.device_node} "
            f"(expected {expected.size_bytes}, saw {cur_size}) — aborting!",
        )
    if cur_name != expected.media_name:
        return (
            False,
            f"Disk identity changed on {expected.device_node} "
            f"(expected {expected.media_name!r}, saw {cur_name!r}) — aborting!",
        )
    if not bool(info.get("WritableMedia", True)):
        return False, f"{expected.device_node} is hardware read-only (write-protected)."
    return True, ""


def sudo_is_cached() -> bool:
    if os.geteuid() == 0:
        return True
    r = subprocess.run(["sudo", "-n", "true"], capture_output=True)
    return r.returncode == 0


def probe_file_magic(path: str) -> str:
    try:
        r = subprocess.run(["file", "-b", path], capture_output=True, text=True, timeout=3)
        return (r.stdout or "").strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def parse_dd_line(line: str) -> Optional[Tuple[int, float, str]]:
    """Parse macOS BSD dd status=progress or final summary line -> (bytes, secs, speed_str)."""
    m = DD_PROGRESS_RE.match(line)
    if m:
        return int(m.group(1)), float(m.group(2)), m.group(3).strip()
    m = DD_FINAL_RE.match(line)
    if m:
        b = int(m.group(1))
        secs = float(m.group(2))
        bps = int(m.group(3))
        return b, secs, f"{bps / 1e6:.1f} MB/s"
    return None


def fmt_cmd(cmd: List[str]) -> str:
    return " ".join(shlex.quote(c) for c in cmd)


def run_streaming_command(
    cmd: List[str],
    on_line: Callable[[str], None],
    on_progress: Optional[Callable[[int, float, str], None]] = None,
    poll_cancel: Optional[Callable[[], bool]] = None,
    on_tick: Optional[Callable[[], None]] = None,
) -> int:
    """Run a command, streaming stdout/stderr split on both \\r and \\n with live UI ticks."""
    on_line("$ " + fmt_cmd(cmd))
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buf = bytearray()

    def flush_segment(raw_seg: bytes):
        text = raw_seg.decode("utf-8", errors="replace").strip()
        if not text:
            return
        parsed = parse_dd_line(text)
        if parsed and on_progress:
            on_progress(*parsed)
        on_line(text)

    try:
        while True:
            if poll_cancel and poll_cancel():
                on_line("! Cancellation requested — terminating process…")
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return 130

            ready, _, _ = select.select([fd], [], [], 0.12)
            if ready:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                for byte in chunk:
                    if byte in (10, 13):  # \n or \r
                        if buf:
                            flush_segment(bytes(buf))
                            buf.clear()
                    else:
                        buf.append(byte)
            if on_tick:
                on_tick()
            if proc.poll() is not None and not ready:
                # Drain any remaining bytes
                while True:
                    r2, _, _ = select.select([fd], [], [], 0.02)
                    if not r2:
                        break
                    tail = os.read(fd, 4096)
                    if not tail:
                        break
                    for byte in tail:
                        if byte in (10, 13):
                            if buf:
                                flush_segment(bytes(buf))
                                buf.clear()
                        else:
                            buf.append(byte)
                break
        if buf:
            flush_segment(bytes(buf))
        return proc.wait()
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
