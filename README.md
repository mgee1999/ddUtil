# ddUtil — Disk Destroyer Util

Fast, zero-dependency macOS TUI for safely nuking stubborn external USB/SD drives back to **ExFAT (MBR)** (works natively on both **macOS and Windows**) and flashing bootable Linux ISOs — with a 3-column **Ranger-style ISO picker** and an **Ubuntu `apt`-style progress bar** over live verbose output.

Built purely with Python 3 stdlib (`curses`, `plistlib`, `subprocess`) — no virtualenvs, no `pip install`, instant startup.

## Why?
Bootable Linux USB drives (or interrupted Etcher writes) leave hybrid ISO9660/GPT/MBR headers that make macOS Disk Utility's GUI error out or refuse to reformat them. `ddUtil` wipes those headers cleanly and flashes new ISOs with macOS best practices (`/dev/rdiskN`, `bs=4m`, unmount, `sync`, eject) while making it impossible to accidentally target your internal SSD.

## Safety Guarantees
- **External physical whole disks only:** Queries `diskutil list -plist external physical` and enforces a 6-layer safety gate rejecting `disk0`, internal SSDs, root `/` + APFS physical stores, partition slices (`diskNsM`), virtual disks / DMGs, and network mounts.
- **Pre-flight fingerprint verification:** Immediately before any `dd` or `diskutil eraseDisk`, re-reads `diskutil info -plist` to confirm device identity (`MediaName` + `TotalSize` + `External` + `Physical` + `WholeDisk`) hasn't changed.
- **Explicit confirmation:** Requires pressing `y` (never accidental double-Enter) and cleanly prompts for `sudo -v` only when raw `/dev/rdiskN` access is needed.

## Install (macOS)

```bash
git clone https://github.com/mgee1999/ddUtil.git
cd ddUtil
./install.sh
```

Make sure `~/.local/bin` is on your `PATH`, then run:

```bash
ddutil          # Launch interactive TUI (also works as ddUtil on macOS)
ddutil --list   # Non-interactive list of safe external physical drives
```

## Controls
- **`↑`/`↓` or `j`/`k`** — Navigate drives
- **`r`** — Refresh drive list (plug in a new thumb drive and press `r`)
- **`Enter`** — Wipe & format selected drive:
  - Choose volume label (auto-sanitized for macOS + Windows ExFAT)
  - Choose wipe mode:
    1. **Quick Nuke (DD headers + ExFAT MBR)** — zeros first 10 MB + last 2 MB (destroys stubborn Etcher/ISO/MBR/GPT headers), then formats ExFAT MBR
    2. **Total Wipe (Full DD zero + ExFAT MBR)** — overwrites entire drive with zeros using `bs=4m` on `/dev/rdiskN`, then formats ExFAT MBR
    3. **Fast Repartition Only (ExFAT MBR)** — direct `diskutil eraseDisk`
- **`i`** — Open **Ranger-style 3-column ISO picker**:
  - Starts in `~/Downloads`, highlights `.iso`/`.img` files, previews live `file` magic info (`BOOTABLE`)
  - `↑`/`↓`/`j`/`k` move · `←`/`h` parent dir · `→`/`l`/`Enter` descend or pick · `/` filter · `1`–`4` quick jump (`~/Downloads`, `~/Desktop`, `~`, `/Volumes`)
  - Choose destination drive (automatically applies `/dev/rdiskN`, `bs=4m`, `unmountDisk force`, `sync`, and toggleable auto-eject with `e`)
- **`e`** — Safely eject highlighted drive
- **`q`** — Quit

During every operation, `ddUtil` streams **verbose live output** above a pinned **Ubuntu `apt`-style green progress bar** (`Progress: [ 42%] [####....]`) with live MB/s and ETA.

## License
MIT
