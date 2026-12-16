# ddUtil — Disk Destroyer Util (`v1.1.0`)

Fast, zero-dependency macOS TUI for safely nuking stubborn external USB/SD drives back to **ExFAT (MBR)** (works natively on both **macOS and Windows**), flashing bootable Linux ISOs, and **natively creating & managing Ventoy multi-boot drives directly on macOS** (no VirtualBox, no Linux VM, no Windows PC needed).

Built purely with Python 3 stdlib (`curses`, `plistlib`, `subprocess`, `tarfile`, `lzma`, `struct`, `zlib`) — no virtualenvs, no `pip install`, instant startup.

## Why?
- Bootable Linux USB drives (or interrupted Etcher writes) leave hybrid ISO9660/GPT/MBR headers that make macOS Disk Utility's GUI error out or refuse to reformat them.
- **Ventoy** drives often behave strangely on macOS (data partition fails to mount, `VTOYEFI` mounts onto your Desktop, or you need a Windows/Linux box just to initialize a new Ventoy stick).
- `ddUtil` handles all three workflows cleanly in one terminal tool while making it impossible to accidentally target your internal SSD.

## Safety Guarantees
- **External physical whole disks only:** Queries `diskutil list -plist external physical` and enforces a 6-layer safety gate rejecting `disk0`, internal SSDs, root `/` + APFS physical stores, partition slices (`diskNsM`), virtual disks / DMGs, and network mounts.
- **Pre-flight fingerprint verification:** Immediately before any `dd`, `diskutil eraseDisk`, or raw Ventoy write (including inside the privileged helper), re-reads `diskutil info -plist` to confirm device identity (`MediaName` + `TotalSize` + `External` + `Physical` + `WholeDisk`) hasn't changed.
- **Explicit confirmation:** Requires pressing `y` (never accidental double-Enter) and cleanly prompts for `sudo -v` only when raw `/dev/rdiskN` access is needed.

## Install (macOS)

```bash
git clone https://github.com/mgee1999/ddUtil.git
cd ddUtil
./install.sh
```

Make sure `~/.local/bin` is on your `PATH`, then run:

```bash
ddutil            # Launch interactive TUI (also works as ddUtil on macOS)
ddutil --list     # Non-interactive list of safe external physical drives (with [VENTOY] badges)
ddutil --version  # Show version
```

## Controls & Workflows

### Main Screen
- **`↑`/`↓` or `j`/`k`** — Navigate external physical drives (Ventoy drives are automatically detected and badged **`[VENTOY]`**)
- **`r`** — Refresh drive list (plug in a new thumb drive and press `r`)
- **`Enter`** — Wipe & format selected drive to **ExFAT (MBR)** (macOS + Windows):
  1. **Quick Nuke (DD headers + ExFAT MBR)** — zeros first 10 MB + last 2 MB (destroys stubborn Etcher/ISO/MBR/GPT headers), then formats ExFAT MBR
  2. **Total Wipe (Full DD zero + ExFAT MBR)** — overwrites entire drive with zeros using `bs=4m` on `/dev/rdiskN`, then formats ExFAT MBR
  3. **Fast Repartition Only (ExFAT MBR)** — direct `diskutil eraseDisk`
- **`i`** — Open **Ranger-style 3-column ISO picker** & flash bootable ISO:
  - Starts in `~/Downloads`, highlights `.iso`/`.img` files, previews live `file` magic info (`[✓ BOOTABLE]`)
  - `↑`/`↓`/`j`/`k` move · `←`/`h` parent dir · `→`/`l`/`Enter` descend or pick · `/` filter · `1`–`4` quick jump (`~/Downloads`, `~/Desktop`, `~`, `/Volumes`)
  - Automatically applies `/dev/rdiskN`, `bs=4m`, `unmountDisk force`, `sync`, and toggleable auto-eject (`e`)
- **`v`** — **Ventoy Suite** (auto-detects whether the highlighted drive is already Ventoy!):
  - **If already a Ventoy drive → Ventoy Manager:**
    - Automatically fixes macOS mount quirks (mounts ExFAT data partition & hides `VTOYEFI`)
    - Lists all bootable ISOs/IMGs/WIMs on the drive + live free space
    - **`a`** Add ISO via the Ranger picker (4 MB chunked copy + `fsync` + Ubuntu `apt` progress bar)
    - **`d`** Delete highlighted ISO to free space
    - **`c`** Interactive **`ventoy/ventoy.json`** editor (Win11 TPM/RAM bypass, Win11 NRO/MSA bypass, Linux remount, List/Tree view, ISO folder, menu timeout)
    - **`m`** Fix macOS mounts (`mount` data partition, `unmount` `VTOYEFI`)
    - **`u`** Non-destructive Ventoy bootloader update (updates `boot.img` + `core.img` + `VTOYEFI` without touching your ISOs!)
    - **`w`** Fresh reinstall Ventoy (MBR or GPT)
  - **If NOT yet a Ventoy drive → Native macOS Ventoy Setup Wizard:**
    - Choose **MBR** (universal BIOS + UEFI) or **GPT** (required >2 TB), ExFAT volume label, and optional pro `ventoy.json` presets
    - Fetches & caches official Ventoy payloads from `github.com/ventoy/Ventoy` (`~/.cache/ddutil/ventoy/` — offline after first download)
    - Writes byte-exact official Ventoy MBR/GPT partition table, `boot.img`, `core.img`, and 32 MiB `VTOYEFI`, formats Partition 1 as ExFAT (`newfs_exfat`), mounts it, hides `VTOYEFI`, and drops you straight into the Ventoy Manager so you can immediately press `a` to add ISOs!
- **`e`** — Safely eject highlighted drive
- **`q`** — Quit

During every operation, `ddUtil` streams **verbose live output** above a pinned **Ubuntu `apt`-style green progress bar** (`Progress: [ 42%] [####....]`) with live MB/s and ETA.

## License
MIT
