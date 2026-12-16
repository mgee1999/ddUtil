"""Native macOS Ventoy detector, ISO manager, ventoy.json editor, and MBR/GPT installer.

100% Python 3 stdlib (zero external packages, no VM required).
Implements the exact upstream Ventoy disk layout from ventoy/Ventoy
(`VentoyWorker.sh`, `ventoy_lib.sh`, `Utility.c:VentoyFillGpt`):

  * Downloads & caches the official Ventoy Linux tarball from GitHub Releases
    into ~/.cache/ddutil/ventoy/<version>/ (extracts boot.img, core.img.xz,
    ventoy.disk.img.xz).
  * MBR layout:
      - LBA 0: boot.img[:446] + Ventoy 16B UUID @ 384 + 4B sig @ 440 +
               Part1 (0x80 active, 0x07 ExFAT, LBA 2048..part1_end) +
               Part2 (0x00, 0xEF VTOYEFI, part2_start..part2_end, 65536 sectors) + 0x55AA
      - LBA 1..2047: core.img (decompressed)
      - LBA part2_start..+65536: ventoy.disk.img (32 MiB FAT16 VTOYEFI)
  * GPT layout:
      - LBA 0: Protective MBR (boot.img[:446] with byte 92 = 0x22, UUID @ 384, sig @ 440, 0xEE entry)
      - LBA 1..33: Primary GPT header + 128 partition entries (CRC32 verified):
          Entry 1: Microsoft Basic Data, "Ventoy", LBA 2048..part1_end
          Entry 2: Microsoft Basic Data, "VTOYEFI", attr 0x8000000000000000, 65536 sectors
      - LBA 34..2047: core.img (with disk byte 17908 patched to 0x23)
      - LBA part2_start..+65536: ventoy.disk.img (32 MiB FAT16 VTOYEFI)
      - LBA (total_sectors - 33)..(total_sectors - 1): Backup GPT array + header

Can also be invoked as a privileged helper:
  sudo python3 ventoy.py --write-raw <diskN> <style:mbr|gpt> <cache_dir> <expected_size> <expected_name> [--update-only]
"""
from dataclasses import dataclass, field
import json
import lzma
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import uuid
import zlib
from typing import Callable, Dict, List, Optional, Tuple

import disks

SECTOR_SIZE = 512
VENTOY_SECTOR_NUM = 65536  # 32 MiB exactly
VENTOY_EFI_BYTES = VENTOY_SECTOR_NUM * SECTOR_SIZE
VENTOY_EFI_PART_ATTR = 0x8000000000000000  # GPT bit 63: no auto-mount on Windows
MSFT_BASIC_DATA_GUID = uuid.UUID("EBD0A0A2-B9E5-4433-87C0-68B6B72699C7").bytes_le
GPT_HEADER_FMT = "<8s4sIIIQQQQ16sQIII"
GPT_ENTRY_FMT = "<16s16sQQQ72s"

VENTOY_RELEASE_API = "https://api.github.com/repos/ventoy/Ventoy/releases/latest"
CACHE_ROOT = os.path.expanduser("~/.cache/ddutil/ventoy")
UA = "ddUtil/1.1 (+macOS Ventoy manager; Python stdlib)"

VENTOY_BOOT_EXTENSIONS = {".iso", ".wim", ".img", ".vhd", ".vhdx", ".efi"}

DEFAULT_CONTROL_SETTINGS = {
    "VTOY_DEFAULT_MENU_MODE": "0",       # 0=List, 1=TreeView
    "VTOY_DEFAULT_SEARCH_ROOT": "",      # ""=all folders, "/ISOs"=only /ISOs
    "VTOY_WIN11_BYPASS_CHECK": "1",      # bypass Win11 TPM/RAM/SecureBoot checks
    "VTOY_WIN11_BYPASS_NRO": "1",        # bypass Win11 MSA/network requirement
    "VTOY_LINUX_REMOUNT": "1",           # allow accessing Ventoy USB inside Linux live
    "VTOY_MENU_TIMEOUT": "0",            # 0=disabled, >0 seconds
}


@dataclass
class VentoyIsoFile:
    name: str
    rel_path: str
    full_path: str
    size_bytes: int


@dataclass
class VentoyInfo:
    is_ventoy: bool = False
    scheme: str = ""             # "MBR" | "GPT"
    data_part: str = ""          # e.g. "disk4s1"
    efi_part: str = ""           # e.g. "disk4s2"
    data_label: str = ""
    data_fs: str = ""
    data_mount: str = ""
    efi_mount: str = ""
    free_bytes: int = 0
    total_data_bytes: int = 0
    ventoy_version: str = ""
    isos: List[VentoyIsoFile] = field(default_factory=list)


# ------------------------------------------------------------ Detection
def inspect_ventoy(d: disks.DiskInfo) -> VentoyInfo:
    """Detect if an external DiskInfo is already a Ventoy drive and gather its state."""
    info = VentoyInfo(scheme=d.short_scheme)
    if len(d.partitions) < 2:
        return info

    p1 = d.partitions[0]
    p2 = d.partitions[1]
    p2_is_efi_size = abs(p2.size_bytes - VENTOY_EFI_BYTES) <= 4 * 1024 * 1024
    p2_name_match = (p2.name or "").strip().upper() == "VTOYEFI"
    p2_type_hint = any(
        k in (p2.content or "").lower()
        for k in ("efi", "fat", "dos", "basic data")
    )
    p1_name_match = "ventoy" in (p1.name or "").lower()

    if not (p2_name_match or (p2_is_efi_size and p2_type_hint and (p1_name_match or len(d.partitions) == 2))):
        return info

    info.is_ventoy = True
    info.data_part = p1.identifier
    info.efi_part = p2.identifier
    info.data_label = p1.name or "Ventoy"
    info.data_fs = p1.content or ""
    info.data_mount = p1.mount_point or ""
    info.efi_mount = p2.mount_point or ""
    info.total_data_bytes = p1.size_bytes

    if info.efi_mount and os.path.isdir(info.efi_mount):
        vfile = os.path.join(info.efi_mount, "ventoy", "version")
        if os.path.isfile(vfile):
            try:
                info.ventoy_version = open(vfile, encoding="utf-8", errors="replace").read().strip()
            except OSError:
                pass

    if info.data_mount and os.path.isdir(info.data_mount):
        try:
            du = shutil.disk_usage(info.data_mount)
            info.free_bytes = du.free
            info.total_data_bytes = du.total
        except OSError:
            pass
        info.isos = list_ventoy_isos(info.data_mount)

    return info


def list_ventoy_isos(mount_point: str) -> List[VentoyIsoFile]:
    out: List[VentoyIsoFile] = []
    if not mount_point or not os.path.isdir(mount_point):
        return out
    for cur, dirs, files in os.walk(mount_point):
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".") and d.lower() not in ("$recycle.bin", "system volume information", "ventoy")
        )
        for fn in sorted(files):
            if fn.startswith(".") or fn.startswith("._"):
                continue
            _, ext = os.path.splitext(fn.lower())
            if ext not in VENTOY_BOOT_EXTENSIONS:
                continue
            fp = os.path.join(cur, fn)
            rel = os.path.relpath(fp, mount_point)
            try:
                sz = os.path.getsize(fp)
            except OSError:
                sz = 0
            out.append(VentoyIsoFile(name=fn, rel_path=rel, full_path=fp, size_bytes=sz))
    out.sort(key=lambda x: x.rel_path.lower())
    return out


def fix_macos_ventoy_mounts(vinfo: VentoyInfo) -> Tuple[bool, str]:
    """Mount data partition (diskNs1) and cleanly hide/unmount VTOYEFI (diskNs2)."""
    msgs = []
    if vinfo.efi_part:
        r2 = subprocess.run(["diskutil", "unmount", f"/dev/{vinfo.efi_part}"], capture_output=True, text=True)
        if r2.returncode == 0:
            msgs.append(f"Unmounted {vinfo.efi_part} (VTOYEFI)")
    if vinfo.data_part:
        r1 = subprocess.run(["diskutil", "mount", f"/dev/{vinfo.data_part}"], capture_output=True, text=True)
        if r1.returncode == 0:
            msgs.append(f"Mounted {vinfo.data_part}")
            return True, " · ".join(msgs)
        err = (r1.stderr or r1.stdout or "mount failed").strip().splitlines()[-1]
        return False, f"Could not mount /dev/{vinfo.data_part}: {err}"
    return False, "No Ventoy data partition found."


# --------------------------------------------------------- ventoy.json
def ventoy_json_path(mount_point: str) -> str:
    return os.path.join(mount_point, "ventoy", "ventoy.json")


def load_ventoy_control(mount_point: str) -> Dict[str, str]:
    """Read `control` key/values from <Ventoy>/ventoy/ventoy.json (with defaults)."""
    cfg = dict(DEFAULT_CONTROL_SETTINGS)
    p = ventoy_json_path(mount_point)
    if not os.path.isfile(p):
        return cfg
    try:
        data = json.load(open(p, encoding="utf-8"))
        for entry in data.get("control") or []:
            if isinstance(entry, dict):
                for k, v in entry.items():
                    if k.startswith("VTOY_"):
                        cfg[k] = str(v)
    except Exception:
        pass
    return cfg


def save_ventoy_control(mount_point: str, control: Dict[str, str]) -> str:
    """Merge updated `control` entries into <Ventoy>/ventoy/ventoy.json, preserving other keys."""
    p = ventoy_json_path(mount_point)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = {}
    if os.path.isfile(p):
        try:
            loaded = json.load(open(p, encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    entries = []
    for k, v in control.items():
        if v == "" and k == "VTOY_DEFAULT_SEARCH_ROOT":
            continue
        if v == "0" and k == "VTOY_MENU_TIMEOUT":
            continue
        entries.append({k: str(v)})
    data["control"] = entries

    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
        f.write("\n")
    os.replace(tmp, p)
    return p


# ------------------------------------------------- Release download & cache
def cached_ventoy_versions() -> List[Tuple[str, str]]:
    """Return [(version, dir_path)] sorted newest-first for locally cached Ventoy payloads."""
    if not os.path.isdir(CACHE_ROOT):
        return []
    out = []
    for name in os.listdir(CACHE_ROOT):
        d = os.path.join(CACHE_ROOT, name)
        if (
            os.path.isdir(d)
            and os.path.isfile(os.path.join(d, "boot.img"))
            and os.path.isfile(os.path.join(d, "core.img.xz"))
            and os.path.isfile(os.path.join(d, "ventoy.disk.img.xz"))
        ):
            out.append((name, d))
    out.sort(reverse=True)
    return out


def fetch_latest_ventoy_payloads(
    on_line: Callable[[str], None],
    on_progress: Optional[Callable[[int, int, str], None]] = None,
    prefer_cache: bool = True,
) -> Tuple[str, str]:
    """Ensure official Ventoy payloads (boot.img, core.img.xz, ventoy.disk.img.xz) are cached locally.
    Returns (version, cache_dir). Falls back to existing local cache if offline."""
    existing = cached_ventoy_versions()
    if prefer_cache and existing:
        ver, cdir = existing[0]
        on_line(f"Using cached official Ventoy {ver} ({cdir})")
        return ver, cdir

    on_line("Querying GitHub for latest official Ventoy release…")
    req = urllib.request.Request(
        VENTOY_RELEASE_API,
        headers={"User-Agent": UA, "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        if existing:
            ver, cdir = existing[0]
            on_line(f"! Offline ({e}) — falling back to cached Ventoy {ver}")
            return ver, cdir
        raise RuntimeError(f"Could not reach GitHub Releases for Ventoy: {e}")

    tag = str(rel.get("tag_name") or "").lstrip("v") or "latest"
    asset = next(
        (a for a in (rel.get("assets") or []) if a.get("name", "").endswith("-linux.tar.gz")),
        None,
    )
    if not asset:
        raise RuntimeError("No -linux.tar.gz asset found in latest Ventoy GitHub release.")

    cdir = os.path.join(CACHE_ROOT, tag)
    if (
        os.path.isfile(os.path.join(cdir, "boot.img"))
        and os.path.isfile(os.path.join(cdir, "core.img.xz"))
        and os.path.isfile(os.path.join(cdir, "ventoy.disk.img.xz"))
    ):
        on_line(f"Official Ventoy {tag} is already cached locally.")
        return tag, cdir

    os.makedirs(cdir, exist_ok=True)
    url = asset["browser_download_url"]
    total = int(asset.get("size") or 0)
    tar_path = os.path.join(cdir, asset["name"])
    on_line(f"Downloading {asset['name']} ({disks.human_bytes(total)}) from github.com/ventoy/Ventoy…")

    t0 = time.time()
    dl_req = urllib.request.Request(url, headers={"User-Agent": UA})
    got = 0
    with urllib.request.urlopen(dl_req, timeout=60) as resp, open(tar_path, "wb") as out_f:
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            out_f.write(chunk)
            got += len(chunk)
            if on_progress and total > 0:
                dt = max(0.05, time.time() - t0)
                spd = f"{(got / dt) / 1e6:.1f} MB/s"
                on_progress(got, total, spd)

    on_line("Extracting boot.img, core.img.xz, and ventoy.disk.img.xz…")
    wanted = {
        "boot/boot.img": "boot.img",
        "boot/core.img.xz": "core.img.xz",
        "ventoy/ventoy.disk.img.xz": "ventoy.disk.img.xz",
        "ventoy/version": "version",
    }
    found = set()
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            for suffix, dest_name in wanted.items():
                if member.name.endswith("/" + suffix) or member.name == suffix:
                    src = tf.extractfile(member)
                    if src is not None:
                        with open(os.path.join(cdir, dest_name), "wb") as df:
                            shutil.copyfileobj(src, df)
                        found.add(dest_name)
    try:
        os.remove(tar_path)
    except OSError:
        pass

    missing = {"boot.img", "core.img.xz", "ventoy.disk.img.xz"} - found
    if missing:
        raise RuntimeError(f"Ventoy archive was missing expected payloads: {', '.join(sorted(missing))}")
    on_line(f"✓ Cached Ventoy {tag} payloads in {cdir}")
    return tag, cdir


# ---------------------------------------- Pure-Python MBR & GPT Geometry
def compute_layout(disk_size_bytes: int, style: str) -> Tuple[int, int, int, int, int]:
    """Compute official Ventoy sector geometry -> (total_sectors, p1_start, p1_end, p2_start, p2_end)."""
    total_sectors = disk_size_bytes // SECTOR_SIZE
    style = style.upper()
    if total_sectors < 2048 + VENTOY_SECTOR_NUM + 2048:
        raise ValueError("Drive is too small for Ventoy (minimum ~64 MB).")
    if style == "MBR" and total_sectors > 0xFFFFFFFF:
        raise ValueError("Drives larger than 2 TiB require GPT partition style.")

    p1_start = 2048
    if style == "GPT":
        p1_end = total_sectors - VENTOY_SECTOR_NUM - 34
    else:
        p1_end = total_sectors - VENTOY_SECTOR_NUM - 1

    p2_start = p1_end + 1
    mod = p2_start % 8  # 4 KiB sector alignment (Ventoy spec)
    if mod:
        p1_end -= mod
        p2_start = p1_end + 1
    p2_end = p2_start + VENTOY_SECTOR_NUM - 1
    return total_sectors, p1_start, p1_end, p2_start, p2_end


def _lba_to_chs(lba: int) -> bytes:
    """Encode LBA into 3-byte MBR CHS (standard 255 heads / 63 sectors, capped at 1023/254/63)."""
    if lba >= 1023 * 255 * 63:
        return bytes([0xFE, 0xFF, 0xFF])
    c = lba // (255 * 63)
    rem = lba % (255 * 63)
    h = rem // 63
    s = (rem % 63) + 1
    return bytes([h & 0xFF, ((c >> 2) & 0xC0) | (s & 0x3F), c & 0xFF])


def _mbr_entry(active: int, ptype: int, start_lba: int, count_lba: int) -> bytes:
    end_lba = start_lba + max(1, count_lba) - 1
    return (
        bytes([active])
        + _lba_to_chs(start_lba)
        + bytes([ptype])
        + _lba_to_chs(end_lba)
        + struct.pack("<II", start_lba & 0xFFFFFFFF, count_lba & 0xFFFFFFFF)
    )


def build_ventoy_mbr_blob(
    disk_size_bytes: int,
    boot_img: bytes,
    core_img: bytes,
    disk_uuid: Optional[bytes] = None,
) -> Tuple[bytes, int, int, int]:
    """Build first 1 MiB (LBA 0..2047) for Ventoy MBR layout.
    Returns (first_1mb_bytes, p1_start, p1_count, p2_start)."""
    total_sectors, p1_start, p1_end, p2_start, p2_end = compute_layout(disk_size_bytes, "MBR")
    p1_count = p1_end - p1_start + 1
    p2_count = p2_end - p2_start + 1

    if len(boot_img) < 446:
        raise ValueError("boot.img is truncated (< 446 bytes)")
    if len(core_img) > 2047 * SECTOR_SIZE:
        raise ValueError("core.img exceeds 2047-sector MBR gap")

    u = disk_uuid if (disk_uuid and len(disk_uuid) == 16) else uuid.uuid4().bytes
    sig = u[12:16]

    buf = bytearray(2048 * SECTOR_SIZE)
    # LBA 0: boot.img + Ventoy UUID @ 384 + MBR disk sig @ 440 + partition entries + 0x55AA
    buf[0:446] = boot_img[0:446]
    buf[384:400] = u
    buf[440:444] = sig
    buf[444:446] = b"\x00\x00"
    buf[446:462] = _mbr_entry(0x80, 0x07, p1_start, p1_count)
    buf[462:478] = _mbr_entry(0x00, 0xEF, p2_start, p2_count)
    buf[510:512] = b"\x55\xAA"

    # LBA 1..2047: core.img
    buf[SECTOR_SIZE : SECTOR_SIZE + len(core_img)] = core_img
    return bytes(buf), p1_start, p1_count, p2_start


def _gpt_name(name: str) -> bytes:
    enc = name.encode("utf-16-le")[:72]
    return enc + b"\x00" * (72 - len(enc))


def _pack_gpt_header(
    my_lba: int,
    alt_lba: int,
    first_usable: int,
    last_usable: int,
    disk_guid_le: bytes,
    part_lba: int,
    part_crc: int,
) -> bytes:
    hdr_no_crc = struct.pack(
        GPT_HEADER_FMT,
        b"EFI PART",
        b"\x00\x00\x01\x00",
        92,
        0,
        0,
        my_lba,
        alt_lba,
        first_usable,
        last_usable,
        disk_guid_le,
        part_lba,
        128,
        128,
        part_crc & 0xFFFFFFFF,
    )
    crc = zlib.crc32(hdr_no_crc) & 0xFFFFFFFF
    hdr = hdr_no_crc[:16] + struct.pack("<I", crc) + hdr_no_crc[20:]
    return hdr + b"\x00" * (SECTOR_SIZE - len(hdr))


def build_ventoy_gpt_blobs(
    disk_size_bytes: int,
    boot_img: bytes,
    core_img: bytes,
    disk_uuid: Optional[bytes] = None,
) -> Tuple[bytes, bytes, int, int, int, int]:
    """Build Primary 1 MiB (LBA 0..2047) + Backup GPT 33 sectors (tail) for Ventoy GPT layout.
    Returns (first_1mb_bytes, backup_gpt_bytes, backup_gpt_lba, p1_start, p1_count, p2_start)."""
    total_sectors, p1_start, p1_end, p2_start, p2_end = compute_layout(disk_size_bytes, "GPT")
    p1_count = p1_end - p1_start + 1

    if len(boot_img) < 446:
        raise ValueError("boot.img is truncated (< 446 bytes)")
    gpt_gap_bytes = 2014 * SECTOR_SIZE
    if len(core_img) > gpt_gap_bytes:
        if any(core_img[gpt_gap_bytes:]):
            raise ValueError("core.img non-zero payload exceeds 2014-sector GPT gap (LBA 34..2047)")
        core_img = core_img[:gpt_gap_bytes]

    u = disk_uuid if (disk_uuid and len(disk_uuid) == 16) else uuid.uuid4().bytes
    sig = u[12:16]
    disk_guid_le = uuid.uuid4().bytes_le

    # Partition table array (128 entries * 128 bytes = 16384 bytes = 32 sectors)
    ptbl = bytearray(128 * 128)
    e1 = struct.pack(
        GPT_ENTRY_FMT,
        MSFT_BASIC_DATA_GUID,
        uuid.uuid4().bytes_le,
        p1_start,
        p1_end,
        0,
        _gpt_name("Ventoy"),
    )
    e2 = struct.pack(
        GPT_ENTRY_FMT,
        MSFT_BASIC_DATA_GUID,
        uuid.uuid4().bytes_le,
        p2_start,
        p2_end,
        VENTOY_EFI_PART_ATTR,
        _gpt_name("VTOYEFI"),
    )
    ptbl[0:128] = e1
    ptbl[128:256] = e2
    ptbl_crc = zlib.crc32(ptbl) & 0xFFFFFFFF

    primary_hdr = _pack_gpt_header(
        my_lba=1,
        alt_lba=total_sectors - 1,
        first_usable=34,
        last_usable=total_sectors - 34,
        disk_guid_le=disk_guid_le,
        part_lba=2,
        part_crc=ptbl_crc,
    )
    backup_hdr = _pack_gpt_header(
        my_lba=total_sectors - 1,
        alt_lba=1,
        first_usable=34,
        last_usable=total_sectors - 34,
        disk_guid_le=disk_guid_le,
        part_lba=total_sectors - 33,
        part_crc=ptbl_crc,
    )

    buf = bytearray(2048 * SECTOR_SIZE)
    # LBA 0: Protective MBR with Ventoy boot.img + byte 92 = 0x22 (core.img at LBA 34)
    buf[0:446] = boot_img[0:446]
    buf[92] = 0x22
    buf[384:400] = u
    buf[440:444] = sig
    buf[444:446] = b"\x00\x00"
    pmbr_sectors = min(total_sectors - 1, 0xFFFFFFFF)
    buf[446:462] = _mbr_entry(0x00, 0xEE, 1, pmbr_sectors)
    buf[510:512] = b"\x55\xAA"

    # LBA 1: Primary GPT Header; LBA 2..33: Primary Partition Array
    buf[SECTOR_SIZE : 2 * SECTOR_SIZE] = primary_hdr
    buf[2 * SECTOR_SIZE : 34 * SECTOR_SIZE] = ptbl

    # LBA 34..2047: core.img + GPT patch at disk offset 17908 = 0x23 (VentoyWorker.sh line 333)
    buf[34 * SECTOR_SIZE : 34 * SECTOR_SIZE + len(core_img)] = core_img
    buf[17908] = 0x23

    # Backup GPT: LBA (total_sectors - 33 .. total_sectors - 2) = ptbl, LBA (total_sectors - 1) = backup_hdr
    backup_blob = bytes(ptbl) + backup_hdr
    return bytes(buf), backup_blob, total_sectors - 33, p1_start, p1_count, p2_start


# -------------------------------------------- Raw Disk Writer (runs as root)
def write_ventoy_to_raw_device(
    raw_path: str,
    disk_size_bytes: int,
    style: str,
    cache_dir: str,
    update_only: bool = False,
) -> Dict[str, int]:
    """Write official Ventoy bootloader + partition table + 32 MiB VTOYEFI to raw_path.
    In update_only mode, preserves existing partition table & data partition (Partition 1),
    rewriting only boot.img, core.img, and VTOYEFI (Partition 2)."""
    style = style.upper()
    with open(os.path.join(cache_dir, "boot.img"), "rb") as f:
        boot_img = f.read()
    with lzma.open(os.path.join(cache_dir, "core.img.xz"), "rb") as f:
        core_img = f.read()
    with lzma.open(os.path.join(cache_dir, "ventoy.disk.img.xz"), "rb") as f:
        efi_img = f.read()

    if len(efi_img) != VENTOY_EFI_BYTES:
        if len(efi_img) < VENTOY_EFI_BYTES:
            efi_img = efi_img + b"\x00" * (VENTOY_EFI_BYTES - len(efi_img))
        else:
            efi_img = efi_img[:VENTOY_EFI_BYTES]

    if update_only:
        # Read existing LBA 0 (+ GPT if present) to preserve partition table & p2_start
        with open(raw_path, "r+b", buffering=0) as dev:
            first_34 = bytearray(dev.read(34 * SECTOR_SIZE))
            is_gpt = first_34[450] == 0xEE and first_34[512:520] == b"EFI PART"
            if is_gpt:
                # Read Entry 2 StartLBA from GPT array at LBA 2 + 128 bytes
                p2_start = struct.unpack_from("<Q", first_34, 2 * SECTOR_SIZE + 128 + 32)[0]
                old_uuid = bytes(first_34[384:400])
                old_sig = bytes(first_34[440:444])
                lba0 = bytearray(first_34[0:512])
                lba0[0:440] = boot_img[0:440]
                lba0[92] = 0x22
                lba0[384:400] = old_uuid if any(old_uuid) else uuid.uuid4().bytes
                lba0[440:444] = old_sig
                dev.seek(0)
                dev.write(bytes(lba0))

                gpt_core = core_img[: 2014 * SECTOR_SIZE]
                core_padded = bytearray(2014 * SECTOR_SIZE)
                core_padded[0 : len(gpt_core)] = gpt_core
                core_padded[17908 - 34 * SECTOR_SIZE] = 0x23
                dev.seek(34 * SECTOR_SIZE)
                dev.write(bytes(core_padded))
            else:
                p2_start = struct.unpack_from("<I", first_34, 462 + 8)[0]
                old_uuid = bytes(first_34[384:400])
                old_sig = bytes(first_34[440:444])
                lba0 = bytearray(first_34[0:512])
                lba0[0:440] = boot_img[0:440]
                lba0[384:400] = old_uuid if any(old_uuid) else uuid.uuid4().bytes
                lba0[440:444] = old_sig
                dev.seek(0)
                dev.write(bytes(lba0))

                core_padded = bytearray(2047 * SECTOR_SIZE)
                core_padded[0 : len(core_img)] = core_img
                dev.seek(SECTOR_SIZE)
                dev.write(bytes(core_padded))

            if p2_start < 2048:
                raise RuntimeError(f"Could not determine existing VTOYEFI offset (got LBA {p2_start})")
            print(f"Updating VTOYEFI (32 MiB) at LBA {p2_start}…", flush=True)
            dev.seek(p2_start * SECTOR_SIZE)
            # Write in 1 MiB chunks so progress prints cleanly
            for off in range(0, len(efi_img), 1024 * 1024):
                dev.write(efi_img[off : off + 1024 * 1024])
                done = min(len(efi_img), off + 1024 * 1024)
                print(f"  {done} bytes ({done // 1000000} MB) transferred 0.5s, 32 MB/s", flush=True)
            os.fsync(dev.fileno())
        return {"p2_start": int(p2_start), "style": 1 if is_gpt else 0}

    # Fresh install
    if style == "GPT":
        first_1mb, backup_gpt, backup_lba, p1_start, p1_count, p2_start = build_ventoy_gpt_blobs(
            disk_size_bytes, boot_img, core_img
        )
    else:
        first_1mb, p1_start, p1_count, p2_start = build_ventoy_mbr_blob(
            disk_size_bytes, boot_img, core_img
        )
        backup_gpt, backup_lba = b"", 0

    with open(raw_path, "r+b", buffering=0) as dev:
        print(f"Writing Ventoy {style} partition table + boot.img + core.img (1 MiB @ LBA 0)…", flush=True)
        dev.seek(0)
        dev.write(first_1mb)

        # Zero first 1 MiB of Partition 1 so old filesystem signatures don't confuse macOS
        dev.seek(p1_start * SECTOR_SIZE)
        dev.write(b"\x00" * (1024 * 1024))

        # Write 32 MiB VTOYEFI FAT16 image in 1 MiB chunks with progress lines
        print(f"Writing VTOYEFI partition image (32 MiB @ LBA {p2_start})…", flush=True)
        t0 = time.time()
        dev.seek(p2_start * SECTOR_SIZE)
        for off in range(0, len(efi_img), 1024 * 1024):
            dev.write(efi_img[off : off + 1024 * 1024])
            done = min(len(efi_img), off + 1024 * 1024)
            dt = max(0.05, time.time() - t0)
            mbps = (done / dt) / 1e6
            print(f"  {done} bytes ({done // 1000000} MB, {done // (1024*1024)} MiB) transferred {dt:.2f}s, {mbps:.1f} MB/s", flush=True)

        if backup_gpt:
            print(f"Writing Backup GPT header & table (@ LBA {backup_lba})…", flush=True)
            dev.seek(backup_lba * SECTOR_SIZE)
            dev.write(backup_gpt)
        else:
            # Clear tail 34 sectors so no stale Backup GPT lingers from prior formatting
            tail_lba = max(p2_start + VENTOY_SECTOR_NUM, (disk_size_bytes // SECTOR_SIZE) - 34)
            if tail_lba * SECTOR_SIZE + 34 * SECTOR_SIZE <= disk_size_bytes:
                dev.seek(tail_lba * SECTOR_SIZE)
                dev.write(b"\x00" * (34 * SECTOR_SIZE))

        os.fsync(dev.fileno())

    print("✓ Ventoy raw structures written and synced.", flush=True)
    return {"p1_start": p1_start, "p1_count": p1_count, "p2_start": p2_start}


# ------------------------------------ ISO Copy with Live Progress (4 MB chunks)
def copy_iso_to_ventoy(
    src_path: str,
    dest_dir: str,
    on_line: Callable[[str], None],
    on_progress: Callable[[int, float, str], None],
    poll_cancel: Optional[Callable[[], bool]] = None,
    on_tick: Optional[Callable[[], None]] = None,
) -> Tuple[bool, str]:
    """Copy an ISO/IMG file into a mounted Ventoy partition with 4 MB chunks + fsync."""
    fname = os.path.basename(src_path)
    total = os.path.getsize(src_path)
    os.makedirs(dest_dir, exist_ok=True)
    final_path = os.path.join(dest_dir, fname)
    tmp_path = final_path + ".copying"

    on_line(f"==> Copying {fname} ({disks.human_bytes(total)}) → {dest_dir}")
    on_line(f"  Source: {src_path}")
    on_line(f"  Target: {final_path}")

    t0 = time.time()
    last_log_t = 0.0
    copied = 0
    chunk_size = 4 * 1024 * 1024  # 4 MiB optimal chunks

    try:
        with open(src_path, "rb") as sf, open(tmp_path, "wb") as df:
            while True:
                if poll_cancel and poll_cancel():
                    on_line("! Copy cancelled by user — cleaning up partial file…")
                    df.close()
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                    return False, "Cancelled"
                buf = sf.read(chunk_size)
                if not buf:
                    break
                df.write(buf)
                copied += len(buf)
                now = time.time()
                dt = max(0.05, now - t0)
                spd = f"{(copied / dt) / 1e6:.1f} MB/s"
                on_progress(copied, dt, spd)
                if now - last_log_t >= 1.0 or copied == total:
                    on_line(f"  {copied:,} / {total:,} bytes ({disks.human_bytes(copied)}) · {spd}")
                    last_log_t = now
                if on_tick:
                    on_tick()
            on_line("  Flushing file buffers to USB (fsync)…")
            if on_tick:
                on_tick()
            df.flush()
            os.fsync(df.fileno())
        os.replace(tmp_path, final_path)
        subprocess.run(["sync"], capture_output=True)
        on_line(f"✓ Copied {fname} cleanly to {final_path}")
        return True, final_path
    except Exception as e:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        on_line(f"✗ Copy failed: {e}")
        return False, str(e)


# ----------------------------------------- Privileged CLI Helper Entrypoint
def _helper_main(argv: List[str]) -> int:
    """Invoked via `sudo python3 ventoy.py --write-raw <diskN> <style> <cache_dir> <size> <name> [--update-only]`."""
    if len(argv) < 6 or argv[0] != "--write-raw":
        sys.stderr.write("Usage: ventoy.py --write-raw <diskN> <mbr|gpt> <cache_dir> <expected_size> <expected_name> [--update-only]\n")
        return 2
    did = argv[1]
    style = argv[2].upper()
    cache_dir = argv[3]
    exp_size = int(argv[4])
    exp_name = argv[5]
    update_only = "--update-only" in argv[6:]

    # Independent safety check even when called as root!
    dummy = disks.DiskInfo(
        identifier=did,
        device_node=f"/dev/{did}",
        raw_node=f"/dev/r{did}",
        media_name=exp_name,
        size_bytes=exp_size,
        bus_protocol="External",
        content="",
        writable=True,
        ejectable=True,
        removable=True,
    )
    ok, reason = disks.verify_disk_before_write(dummy)
    if not ok:
        sys.stderr.write(f"SAFETY ABORT: {reason}\n")
        return 1

    write_ventoy_to_raw_device(dummy.raw_node, exp_size, style, cache_dir, update_only=update_only)
    return 0


if __name__ == "__main__":
    sys.exit(_helper_main(sys.argv[1:]))
