"""ddUtil (Disk Destroyer Util) — fast macOS TUI for safely nuking/formatting
external drives to ExFAT (macOS + Windows) and flashing bootable ISOs.

Features:
  * External physical disks only (internal SSDs, partitions, virtual & network drives blocked)
  * Live refresh with [r]
  * Wipe & format wizard (Quick Nuke DD + ExFAT, Total DD Wipe + ExFAT, Fast ExFAT)
  * 3-column Ranger-style ISO file picker ([i]) with live `file` magic preview
  * Ubuntu `apt`-style pinned bottom progress bar + scrolling verbose command output
"""
import curses
from datetime import datetime
import os
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

import disks
import ventoy

VERSION = "1.1.0"

# Color pair IDs
C_HEADER = 1
C_SEL = 2
C_GREEN = 3
C_YELLOW = 4
C_RED = 5
C_CYAN = 6
C_DIM = 7
C_APT_BADGE = 8
C_APT_FILL = 9
C_DANGER_HDR = 10


def _init_colors():
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(C_HEADER, curses.COLOR_BLACK, curses.COLOR_CYAN)
    curses.init_pair(C_SEL, curses.COLOR_BLACK, curses.COLOR_GREEN)
    curses.init_pair(C_GREEN, curses.COLOR_GREEN, -1)
    curses.init_pair(C_YELLOW, curses.COLOR_YELLOW, -1)
    curses.init_pair(C_RED, curses.COLOR_RED, -1)
    curses.init_pair(C_CYAN, curses.COLOR_CYAN, -1)
    curses.init_pair(C_DIM, curses.COLOR_WHITE, -1)
    curses.init_pair(C_APT_BADGE, curses.COLOR_BLACK, curses.COLOR_GREEN)
    curses.init_pair(C_APT_FILL, curses.COLOR_GREEN, -1)
    curses.init_pair(C_DANGER_HDR, curses.COLOR_WHITE, curses.COLOR_RED)


def safe_add(win, y: int, x: int, text: str, attr: int = 0, max_w: Optional[int] = None):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = w - x
    if max_w is not None:
        avail = min(avail, max_w)
    if y == h - 1:
        avail = min(avail, w - x - 1)
    if avail <= 0:
        return
    try:
        win.addnstr(y, x, text, avail, attr)
    except curses.error:
        pass


def draw_header(win, title: str, right: str = "", danger: bool = False):
    _, w = win.getmaxyx()
    attr = curses.color_pair(C_DANGER_HDR if danger else C_HEADER) | curses.A_BOLD
    safe_add(win, 0, 0, " " * max(0, w - 1), attr)
    safe_add(win, 0, 1, title, attr)
    if right and w - len(right) - 2 > len(title) + 2:
        safe_add(win, 0, w - len(right) - 2, right, attr)


def draw_footer(win, text: str):
    h, w = win.getmaxyx()
    if h < 2:
        return
    attr = curses.A_REVERSE
    safe_add(win, h - 1, 0, " " * max(0, w - 1), attr)
    safe_add(win, h - 1, 1, text, attr)


def draw_apt_progress_bar(
    win,
    pct: float,
    status_text: str = "",
    indeterminate: bool = False,
    pulse_tick: int = 0,
    failed: bool = False,
):
    """Draw Ubuntu apt-get Dpkg::Progress-Fancy style progress bar pinned to bottom 2 rows."""
    h, w = win.getmaxyx()
    if h < 4 or w < 30:
        return

    # Row h-2: metrics / phase line
    safe_add(win, h - 2, 0, " " * (w - 1), 0)
    if status_text:
        st_attr = curses.color_pair(C_RED) | curses.A_BOLD if failed else curses.color_pair(C_YELLOW)
        safe_add(win, h - 2, 1, status_text, st_attr)

    # Row h-1: Progress: [ 42%] [###################.........................]
    safe_add(win, h - 1, 0, " " * (w - 1), 0)
    clamped = max(0.0, min(100.0, pct))
    if failed:
        badge = "Progress: [FAIL]"
        badge_attr = curses.color_pair(C_DANGER_HDR) | curses.A_BOLD
    elif indeterminate:
        badge = "Progress: [....]"
        badge_attr = curses.color_pair(C_APT_BADGE) | curses.A_BOLD
    else:
        badge = f"Progress: [{int(clamped):3d}%]"
        badge_attr = curses.color_pair(C_APT_BADGE) | curses.A_BOLD

    safe_add(win, h - 1, 0, badge, badge_attr)

    bar_x = len(badge) + 1
    bar_w = w - bar_x - 3  # leave room for [ ... ] and last cell
    if bar_w < 6:
        return

    safe_add(win, h - 1, bar_x, "[", curses.A_BOLD)
    inner_x = bar_x + 1
    if failed:
        safe_add(win, h - 1, inner_x, "!" * bar_w, curses.color_pair(C_RED) | curses.A_BOLD)
    elif indeterminate:
        seg = max(4, bar_w // 5)
        span = max(1, bar_w - seg)
        pos = pulse_tick % (span * 2)
        if pos > span:
            pos = span * 2 - pos
        track = "." * pos + "#" * seg + "." * (bar_w - pos - seg)
        safe_add(win, h - 1, inner_x, track, curses.color_pair(C_DIM) | curses.A_DIM)
        safe_add(win, h - 1, inner_x + pos, "#" * seg, curses.color_pair(C_APT_FILL) | curses.A_BOLD)
    else:
        filled = int(round((clamped / 100.0) * bar_w))
        if filled > 0:
            safe_add(win, h - 1, inner_x, "#" * filled, curses.color_pair(C_APT_FILL) | curses.A_BOLD)
        if bar_w - filled > 0:
            safe_add(win, h - 1, inner_x + filled, "." * (bar_w - filled), curses.color_pair(C_DIM) | curses.A_DIM)
    safe_add(win, h - 1, inner_x + bar_w, "]", curses.A_BOLD)


def acquire_sudo(stdscr) -> bool:
    """Ensure sudo timestamp is cached; cleanly suspend curses for password prompt if needed."""
    if disks.sudo_is_cached():
        return True
    curses.def_prog_mode()
    curses.endwin()
    print("\n[ddUtil] Administrator privileges are required for raw /dev/rdisk access.")
    print("[ddUtil] Enter your macOS password (or Touch ID) to continue:\n")
    r = subprocess.run(["sudo", "-v"])
    curses.reset_prog_mode()
    curses.curs_set(0)
    stdscr.clear()
    stdscr.refresh()
    return r.returncode == 0


class DDUtilApp:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        self.disks: List[disks.DiskInfo] = []
        self.ventoy_map: Dict[str, ventoy.VentoyInfo] = {}
        self.sel = 0
        self.last_refresh = ""
        self.flash_msg = ""
        self.flash_err = False
        self._magic_cache: Dict[str, str] = {}

    def set_flash(self, msg: str, err: bool = False):
        self.flash_msg = msg
        self.flash_err = err

    def refresh_disks(self, announce: bool = False):
        prev_id = self.disks[self.sel].identifier if self.disks and self.sel < len(self.disks) else None
        self.disks = disks.list_external_disks()
        self.ventoy_map = {d.identifier: ventoy.inspect_ventoy(d) for d in self.disks}
        self.last_refresh = datetime.now().strftime("%H:%M:%S")
        if prev_id:
            idx = next((i for i, d in enumerate(self.disks) if d.identifier == prev_id), 0)
            self.sel = idx
        else:
            self.sel = min(self.sel, max(0, len(self.disks) - 1))
        if announce:
            n = len(self.disks)
            vn = sum(1 for v in self.ventoy_map.values() if v.is_ventoy)
            vnote = f" ({vn} Ventoy)" if vn else ""
            self.set_flash(
                f"Refreshed at {self.last_refresh}: {n} external physical drive"
                + ("" if n == 1 else "s")
                + f"{vnote} found."
            )

    # ------------------------------------------------------------ Main screen
    def run(self):
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        curses.curs_set(0)
        self.stdscr.keypad(True)
        _init_colors()
        self.refresh_disks(announce=False)

        while True:
            self._draw_main()
            ch = self.stdscr.getch()
            if ch in (ord("q"), ord("Q")):
                break
            elif ch in (ord("r"), ord("R")):
                self.refresh_disks(announce=True)
            elif ch in (curses.KEY_UP, ord("k")):
                if self.disks:
                    self.sel = (self.sel - 1) % len(self.disks)
            elif ch in (curses.KEY_DOWN, ord("j")):
                if self.disks:
                    self.sel = (self.sel + 1) % len(self.disks)
            elif ch in (10, 13, curses.KEY_ENTER):
                if not self.disks:
                    self.set_flash("No external drives connected — plug one in and press [r].", err=True)
                else:
                    self.flow_wipe_drive(self.disks[self.sel])
                    self.refresh_disks(announce=False)
            elif ch in (ord("i"), ord("I")):
                self.flow_flash_iso()
                self.refresh_disks(announce=False)
            elif ch in (ord("v"), ord("V")):
                if not self.disks:
                    self.set_flash("No external drives connected — plug one in, press [r], then [v] for Ventoy.", err=True)
                else:
                    self.flow_ventoy(self.disks[self.sel])
                    self.refresh_disks(announce=False)
            elif ch in (ord("e"), ord("E")):
                if self.disks:
                    self._quick_eject(self.disks[self.sel])
            elif ch == curses.KEY_RESIZE:
                pass

    def _quick_eject(self, d: disks.DiskInfo):
        self.set_flash(f"Ejecting {d.device_node} ({d.media_name})…")
        self._draw_main()
        r = subprocess.run(["diskutil", "eject", d.device_node], capture_output=True, text=True)
        if r.returncode == 0:
            self.set_flash(f"Safely ejected {d.device_node} ({d.media_name}).")
        else:
            msg = (r.stderr or r.stdout or "eject failed").strip().splitlines()[-1]
            self.set_flash(f"Eject failed: {msg}", err=True)
        self.refresh_disks(announce=False)

    def _draw_main(self):
        win = self.stdscr
        win.erase()
        h, w = win.getmaxyx()

        draw_header(
            win,
            f"ddUtil v{VERSION} // Disk Destroyer Util",
            "SAFE: EXTERNAL PHYSICAL ONLY",
        )

        # Status / safety strip
        safe_add(
            win,
            2,
            2,
            f"External physical drives: {len(self.disks)}   ·   Last scan: {self.last_refresh}",
            curses.A_BOLD,
        )
        safe_add(
            win,
            3,
            2,
            "Internal SSDs, disk0, APFS containers, disk images & network shares are strictly blocked.",
            curses.color_pair(C_DIM) | curses.A_DIM,
        )

        if self.flash_msg:
            f_attr = curses.color_pair(C_RED if self.flash_err else C_GREEN) | curses.A_BOLD
            safe_add(win, 4, 2, self.flash_msg, f_attr)

        table_y = 6
        if not self.disks:
            safe_add(
                win,
                table_y + 1,
                4,
                "No external physical drives detected.",
                curses.color_pair(C_YELLOW) | curses.A_BOLD,
            )
            safe_add(
                win,
                table_y + 3,
                4,
                "• Plug in a USB thumb drive, SD card, or external SSD",
                0,
            )
            safe_add(
                win,
                table_y + 4,
                4,
                "• Press [r] to refresh the drive list",
                0,
            )
            safe_add(
                win,
                table_y + 5,
                4,
                "• Press [i] to browse ISOs with the Ranger picker  ·  [v] for Ventoy setup & ISO manager",
                0,
            )
        else:
            # Column headers
            hdr = f"  {'DEVICE':<11} {'NAME':<24} {'SIZE':>10}  {'BUS':<7} {'SCHEME':<6}  {'VOLUMES / PARTITIONS'}"
            safe_add(win, table_y, 1, hdr, curses.color_pair(C_CYAN) | curses.A_BOLD)
            safe_add(win, table_y + 1, 1, "─" * max(0, w - 2), curses.color_pair(C_DIM) | curses.A_DIM)

            max_rows = max(1, h - table_y - 5)
            for idx, d in enumerate(self.disks[:max_rows]):
                y = table_y + 2 + idx
                is_sel = idx == self.sel
                vinfo = self.ventoy_map.get(d.identifier)
                tags = []
                if vinfo and vinfo.is_ventoy:
                    tags.append("[VENTOY]")
                if not d.writable:
                    tags.append("[RO]")
                tag_s = (" " + " ".join(tags)) if tags else ""
                name_s = (d.media_name + tag_s)[:24]
                line = (
                    f"{'>' if is_sel else ' '} {d.device_node:<11} {name_s:<24} "
                    f"{disks.human_bytes(d.size_bytes):>10}  {d.bus_protocol[:7]:<7} "
                    f"{d.short_scheme:<6}  {d.summary_volumes}"
                )
                if is_sel:
                    attr = curses.color_pair(C_SEL) | curses.A_BOLD
                    safe_add(win, y, 1, line.ljust(max(0, w - 2)), attr)
                else:
                    attr = curses.color_pair(C_RED) if not d.writable else (
                        curses.color_pair(C_GREEN) if (vinfo and vinfo.is_ventoy) else 0
                    )
                    safe_add(win, y, 1, line, attr)

            # Detail card for highlighted drive
            sel_d = self.disks[self.sel]
            sel_v = self.ventoy_map.get(sel_d.identifier)
            det_y = table_y + 3 + min(len(self.disks), max_rows)
            if det_y + 3 < h - 2:
                safe_add(win, det_y, 1, "─" * max(0, w - 2), curses.color_pair(C_DIM) | curses.A_DIM)
                vbadge = "  ·  [VENTOY READY — press 'v' to manage ISOs]" if (sel_v and sel_v.is_ventoy) else ""
                safe_add(
                    win,
                    det_y + 1,
                    2,
                    f"Selected: {sel_d.device_node} (raw: {sel_d.raw_node})  ·  {sel_d.media_name}  ·  "
                    f"{disks.human_bytes(sel_d.size_bytes)}{vbadge}",
                    curses.color_pair(C_GREEN) | curses.A_BOLD,
                )
                if sel_d.partitions:
                    parts_txt = "  |  ".join(
                        f"{p.identifier}: {p.name or p.content or '?'} ({disks.human_bytes(p.size_bytes)})"
                        for p in sel_d.partitions[:4]
                    )
                    safe_add(win, det_y + 2, 2, "Partitions: " + parts_txt, curses.color_pair(C_DIM))

        draw_footer(
            win,
            " [↑/↓] Select  [Enter] Wipe/ExFAT  [i] Flash ISO  [v] Ventoy  [e] Eject  [r] Refresh  [q] Quit ",
        )
        win.refresh()

    # ---------------------------------------------------- Wipe & Format flow
    def _prompt_volume_name(self, d: disks.DiskInfo) -> Optional[str]:
        """Interactive volume label input screen."""
        default_name = "USB"
        buf = list(default_name)
        curses.curs_set(1)
        try:
            while True:
                win = self.stdscr
                win.erase()
                h, w = win.getmaxyx()
                draw_header(win, "ddUtil // Wipe & Format to ExFAT (Step 1 of 3)", d.device_node)

                safe_add(
                    win,
                    2,
                    2,
                    f"Target Drive:  {d.device_node}  ·  {d.media_name}  ·  {disks.human_bytes(d.size_bytes)} ({d.bus_protocol})",
                    curses.color_pair(C_GREEN) | curses.A_BOLD,
                )
                safe_add(
                    win,
                    4,
                    2,
                    "Enter new volume name (ExFAT MBR — opens natively on macOS & Windows):",
                    curses.A_BOLD,
                )
                typed = "".join(buf)
                sanitized = disks.sanitize_volume_name(typed, default="USB")
                box_y, box_x = 6, 4
                safe_add(win, box_y, box_x, f" Volume Name: [ {typed:<15} ] ", curses.A_REVERSE)
                safe_add(
                    win,
                    8,
                    4,
                    f"Formatted label will be:  {sanitized}",
                    curses.color_pair(C_CYAN),
                )
                safe_add(
                    win,
                    9,
                    4,
                    "Tip: Keep it <= 11 chars (letters/numbers/spaces/hyphens) for best Mac + Windows compatibility.",
                    curses.color_pair(C_DIM) | curses.A_DIM,
                )
                draw_footer(win, " [Enter] Continue  [Ctrl+U] Clear  [Backspace] Delete  [Esc] Cancel ")
                try:
                    win.move(box_y, min(w - 1, box_x + 16 + len(typed)))
                except curses.error:
                    pass
                win.refresh()

                ch = win.getch()
                if ch == 27:  # Esc
                    return None
                elif ch in (10, 13, curses.KEY_ENTER):
                    return sanitized
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif ch == 21:  # Ctrl+U
                    buf.clear()
                elif 32 <= ch <= 126 and len(buf) < 15:
                    c = chr(ch)
                    if c not in '\\/:*?"<>|':
                        buf.append(c)
        finally:
            curses.curs_set(0)

    def _prompt_wipe_mode(self, d: disks.DiskInfo, vol_name: str) -> Optional[str]:
        modes = [
            (
                "quick_nuke",
                "Quick Nuke (DD headers + ExFAT MBR)  [Recommended]",
                "Unmounts, zeros first 10 MB + last 2 MB with dd (kills stubborn Etcher/ISO/GPT headers), "
                "then formats ExFAT (MBR) for macOS & Windows. Takes ~5 seconds.",
            ),
            (
                "total_wipe",
                "Total Wipe (Full DD zero entire drive + ExFAT MBR)",
                f"Overwrites all {disks.human_bytes(d.size_bytes)} with zeros using dd bs=4m on {d.raw_node} "
                "(live apt progress bar), then formats ExFAT (MBR). Thorough but takes several minutes.",
            ),
            (
                "repartition_only",
                "Fast Repartition Only (ExFAT MBR — no DD)",
                "Runs diskutil eraseDisk ExFAT MBRFormat directly (fastest, no sudo needed, "
                "may fail if Etcher left broken headers).",
            ),
        ]
        sel = 0
        while True:
            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            draw_header(win, "ddUtil // Wipe & Format to ExFAT (Step 2 of 3)", d.device_node)

            safe_add(
                win,
                2,
                2,
                f"Target:  {d.device_node} ({d.media_name}, {disks.human_bytes(d.size_bytes)})   →   ExFAT [{vol_name}]",
                curses.color_pair(C_GREEN) | curses.A_BOLD,
            )
            safe_add(win, 4, 2, "Choose wipe method:", curses.A_BOLD)

            y = 6
            for i, (_, title, desc) in enumerate(modes):
                is_sel = i == sel
                prefix = " > " if is_sel else "   "
                t_attr = curses.color_pair(C_SEL) | curses.A_BOLD if is_sel else curses.A_BOLD
                safe_add(win, y, 2, (prefix + title).ljust(min(w - 4, 78)) if is_sel else prefix + title, t_attr)
                # Wrap description neatly
                max_col = max(30, w - 10)
                words = desc.split()
                line = ""
                dy = y + 1
                for wd in words:
                    if len(line) + len(wd) + 1 > max_col:
                        safe_add(win, dy, 6, line, curses.color_pair(C_DIM))
                        dy += 1
                        line = wd
                    else:
                        line = (line + " " + wd).strip()
                if line:
                    safe_add(win, dy, 6, line, curses.color_pair(C_DIM))
                    dy += 1
                y = dy + 1

            draw_footer(win, " [↑/↓] Choose Method  [Enter] Review & Confirm  [Esc] Cancel ")
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                return None
            elif ch in (curses.KEY_UP, ord("k")):
                sel = (sel - 1) % len(modes)
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = (sel + 1) % len(modes)
            elif ch in (10, 13, curses.KEY_ENTER):
                return modes[sel][0]

    def _confirm_screen(
        self,
        title: str,
        lines: List[Tuple[str, int]],
        prompt: str,
        extra_toggle_hint: str = "",
        on_extra_key=None,
    ) -> bool:
        while True:
            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            draw_header(win, f"ddUtil // CONFIRM DESTRUCTIVE ACTION — {title}", "POINT OF NO RETURN", danger=True)

            y = 2
            for text, attr in lines:
                if y >= h - 4:
                    break
                safe_add(win, y, 2, text, attr)
                y += 1

            safe_add(win, min(h - 3, y + 1), 2, prompt, curses.color_pair(C_RED) | curses.A_BOLD)
            footer = " [y] YES — Proceed   [n / Esc] Cancel "
            if extra_toggle_hint:
                footer += "  " + extra_toggle_hint
            draw_footer(win, footer)
            win.refresh()

            ch = win.getch()
            if ch in (ord("y"), ord("Y")):
                return True
            if ch in (ord("n"), ord("N"), 27, ord("q")):
                return False
            if on_extra_key and on_extra_key(ch):
                return False

    def flow_wipe_drive(self, d: disks.DiskInfo):
        if not d.writable:
            self.set_flash(f"{d.device_node} is hardware read-only and cannot be wiped.", err=True)
            return

        vol_name = self._prompt_volume_name(d)
        if not vol_name:
            return
        mode = self._prompt_wipe_mode(d, vol_name)
        if not mode:
            return

        need_sudo = mode in ("quick_nuke", "total_wipe")
        plan_lines: List[Tuple[str, int]] = [
            ("ALL DATA ON THIS EXTERNAL DRIVE WILL BE PERMANENTLY ERASED:", curses.color_pair(C_RED) | curses.A_BOLD),
            ("", 0),
            (f"  Device:       {d.device_node}  (raw: {d.raw_node})", curses.A_BOLD),
            (f"  Media Name:   {d.media_name}", curses.A_BOLD),
            (f"  Size:         {disks.human_bytes(d.size_bytes)}  ({d.size_bytes:,} bytes)", curses.color_pair(C_YELLOW) | curses.A_BOLD),
            (f"  Bus / Scheme: {d.bus_protocol}  ·  currently {d.short_scheme} ({d.summary_volumes})", 0),
            (f"  New Format:   ExFAT (MBR) — Volume Name: \"{vol_name}\" (macOS & Windows ready)", curses.color_pair(C_GREEN) | curses.A_BOLD),
            ("", 0),
            ("Steps to execute:", curses.color_pair(C_CYAN) | curses.A_BOLD),
            (f"  1. Re-verify {d.device_node} identity & external/physical safety checks", 0),
            (f"  2. diskutil unmountDisk force {d.device_node}", 0),
        ]
        if mode == "quick_nuke":
            plan_lines.append((f"  3. sudo dd if=/dev/zero of={d.raw_node} bs=1m count=10 status=progress  (wipe start headers)", 0))
            plan_lines.append((f"  4. sudo dd if=/dev/zero of={d.raw_node} bs=1m seek=<end-2MB> count=2     (wipe backup GPT)", 0))
            plan_lines.append((f"  5. diskutil eraseDisk ExFAT {vol_name} MBRFormat {d.device_node}", 0))
        elif mode == "total_wipe":
            plan_lines.append((f"  3. sudo dd if=/dev/zero of={d.raw_node} bs=4m status=progress  (full {disks.human_bytes(d.size_bytes)} zero wipe)", 0))
            plan_lines.append(("  4. sync", 0))
            plan_lines.append((f"  5. diskutil eraseDisk ExFAT {vol_name} MBRFormat {d.device_node}", 0))
        else:
            plan_lines.append((f"  3. diskutil eraseDisk ExFAT {vol_name} MBRFormat {d.device_node}", 0))

        if not self._confirm_screen(
            "WIPE & FORMAT",
            plan_lines,
            f"Press [y] to NUKE & FORMAT {d.device_node} ({d.media_name}) to ExFAT [{vol_name}], or [n] to cancel.",
        ):
            self.set_flash("Wipe cancelled.")
            return

        if need_sudo and not acquire_sudo(self.stdscr):
            self.set_flash("sudo authentication failed — cancelled.", err=True)
            return

        # Build operation pipeline
        total_mib = d.size_bytes // (1024 * 1024)
        steps = [
            {
                "label": f"Unmounting {d.device_node}",
                "cmd": ["diskutil", "unmountDisk", "force", d.device_node],
                "total_bytes": 0,
            }
        ]
        if mode == "quick_nuke":
            head_mb = min(10, max(1, total_mib))
            steps.append(
                {
                    "label": f"Zeroing start headers ({head_mb} MB) on {d.raw_node}",
                    "cmd": ["sudo", "dd", "if=/dev/zero", f"of={d.raw_node}", "bs=1m", f"count={head_mb}", "status=progress"],
                    "total_bytes": head_mb * 1024 * 1024,
                }
            )
            if total_mib > 16:
                tail_seek = total_mib - 2
                steps.append(
                    {
                        "label": f"Zeroing backup GPT at tail (2 MB @ {tail_seek} MiB)",
                        "cmd": ["sudo", "dd", "if=/dev/zero", f"of={d.raw_node}", "bs=1m", f"seek={tail_seek}", "count=2", "status=progress"],
                        "total_bytes": 2 * 1024 * 1024,
                    }
                )
            steps.append({"label": "Flushing disk caches (sync)", "cmd": ["sync"], "total_bytes": 0})
        elif mode == "total_wipe":
            steps.append(
                {
                    "label": f"Full zero-wipe ({disks.human_bytes(d.size_bytes)}) on {d.raw_node} [bs=4m]",
                    "cmd": ["sudo", "dd", "if=/dev/zero", f"of={d.raw_node}", "bs=4m", "status=progress"],
                    "total_bytes": d.size_bytes,
                    "allow_enospc": True,
                }
            )
            steps.append({"label": "Flushing disk caches (sync)", "cmd": ["sync"], "total_bytes": 0})

        steps.append(
            {
                "label": f"Formatting {d.device_node} as ExFAT (MBR) named '{vol_name}'",
                "cmd": ["diskutil", "eraseDisk", "ExFAT", vol_name, "MBRFormat", d.device_node],
                "total_bytes": 0,
            }
        )

        ok = self.run_operation_screen(
            title=f"WIPING {d.device_node} ({d.media_name}) → ExFAT [{vol_name}]",
            target_disk=d,
            steps=steps,
        )
        if ok:
            self.set_flash(f"Formatted {d.device_node} ({d.media_name}) as ExFAT [{vol_name}] — ready for macOS & Windows!")
        else:
            self.set_flash(f"Operation on {d.device_node} did not complete — see log above.", err=True)

    # ---------------------------------------------- Ranger-style ISO Picker
    def _dir_entries(self, path: str, show_hidden: bool, filt: str = "") -> List[Tuple[str, str, bool, int]]:
        """Return list of (name, full_path, is_dir, size_bytes) sorted dirs-first."""
        try:
            names = os.listdir(path)
        except OSError:
            return []
        out = []
        fl = filt.lower().strip()
        for n in names:
            if not show_hidden and n.startswith("."):
                continue
            if fl and fl not in n.lower():
                continue
            fp = os.path.join(path, n)
            try:
                st = os.lstat(fp)
                is_dir = os.path.isdir(fp)
                sz = 0 if is_dir else st.st_size
            except OSError:
                continue
            out.append((n, fp, is_dir, sz))
        out.sort(key=lambda x: (0 if x[2] else 1, x[0].lower()))
        return out

    def _is_image_file(self, name: str) -> bool:
        _, ext = os.path.splitext(name.lower())
        return ext in disks.ISO_EXTENSIONS

    def _file_magic(self, path: str) -> str:
        if path not in self._magic_cache:
            self._magic_cache[path] = disks.probe_file_magic(path)
        return self._magic_cache[path]

    def ranger_pick_iso(self, start_dir: Optional[str] = None) -> Optional[str]:
        """3-column Ranger-style file picker for choosing an ISO/IMG file."""
        cur_dir = start_dir or os.path.expanduser("~/Downloads")
        if not os.path.isdir(cur_dir):
            cur_dir = os.path.expanduser("~")
        cur_dir = os.path.realpath(cur_dir)

        show_hidden = False
        filt = ""
        filtering = False
        sel = 0
        scroll = 0
        notice = ""

        # Auto-focus newest ISO/IMG in starting directory if present
        init_entries = self._dir_entries(cur_dir, show_hidden)
        img_indices = [
            (os.path.getmtime(e[1]), idx)
            for idx, e in enumerate(init_entries)
            if not e[2] and self._is_image_file(e[0])
        ]
        if img_indices:
            img_indices.sort(reverse=True)
            sel = img_indices[0][1]

        while True:
            entries = self._dir_entries(cur_dir, show_hidden, filt)
            if entries:
                sel = max(0, min(sel, len(entries) - 1))
            else:
                sel = 0

            parent_dir = os.path.dirname(cur_dir)
            parent_entries = self._dir_entries(parent_dir, show_hidden) if parent_dir != cur_dir else []
            cur_base = os.path.basename(cur_dir)

            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()

            draw_header(
                win,
                f"ddUtil // ISO Picker (Ranger) — {cur_dir}",
                "Pick .iso / .img",
            )

            # Quick-jump / filter strip
            jump_bar = "[1] ~/Downloads  [2] ~/Desktop  [3] ~  [4] /Volumes  [.] Hidden  [/] Filter"
            if filtering:
                safe_add(win, 1, 1, f" Filter: /{filt}_  (Enter apply, Esc clear)", curses.color_pair(C_YELLOW) | curses.A_BOLD)
            elif filt:
                safe_add(win, 1, 1, f" Filter active: '{filt}'  ([/] edit, [Esc] clear)   {jump_bar}", curses.color_pair(C_YELLOW))
            else:
                safe_add(win, 1, 1, " " + jump_bar, curses.color_pair(C_DIM) | curses.A_DIM)

            if notice:
                safe_add(win, 1, max(1, w - len(notice) - 2), notice, curses.color_pair(C_RED) | curses.A_BOLD)

            # 3-column geometry
            top_y = 3
            body_h = max(3, h - top_y - 2)
            left_w = max(14, int(w * 0.22))
            mid_w = max(24, int(w * 0.44))
            right_x = left_w + mid_w + 2
            right_w = max(14, w - right_x - 1)

            # Column titles
            safe_add(win, 2, 1, " PARENT ", curses.color_pair(C_DIM) | curses.A_DIM, left_w)
            safe_add(win, 2, left_w + 1, " CURRENT DIRECTORY ", curses.color_pair(C_CYAN) | curses.A_BOLD, mid_w)
            safe_add(win, 2, right_x, " PREVIEW ", curses.color_pair(C_CYAN) | curses.A_BOLD, right_w)

            # Vertical dividers
            for row in range(top_y, top_y + body_h):
                safe_add(win, row, left_w, "│", curses.color_pair(C_DIM) | curses.A_DIM)
                safe_add(win, row, left_w + mid_w + 1, "│", curses.color_pair(C_DIM) | curses.A_DIM)

            # Left pane: parent directory
            p_idx = next((i for i, e in enumerate(parent_entries) if e[0] == cur_base), 0)
            p_scroll = max(0, p_idx - body_h // 2)
            for row_i in range(body_h):
                ei = p_scroll + row_i
                if ei >= len(parent_entries):
                    break
                name, _, is_dir, _ = parent_entries[ei]
                lbl = (name + "/") if is_dir else name
                if name == cur_base:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif is_dir:
                    attr = curses.color_pair(C_CYAN)
                else:
                    attr = curses.color_pair(C_DIM) | curses.A_DIM
                safe_add(win, top_y + row_i, 1, lbl[: left_w - 2].ljust(left_w - 2) if name == cur_base else lbl, attr, left_w - 2)

            # Center pane: current directory
            if sel < scroll:
                scroll = sel
            elif sel >= scroll + body_h:
                scroll = sel - body_h + 1

            if not entries:
                safe_add(win, top_y, left_w + 2, "(empty)", curses.color_pair(C_DIM) | curses.A_DIM, mid_w - 2)
            else:
                for row_i in range(body_h):
                    ei = scroll + row_i
                    if ei >= len(entries):
                        break
                    name, fp, is_dir, sz = entries[ei]
                    is_sel = ei == sel
                    is_img = (not is_dir) and self._is_image_file(name)
                    sz_str = "DIR" if is_dir else disks.human_bytes(sz)
                    name_max = max(8, mid_w - len(sz_str) - 4)
                    disp_name = ((name + "/") if is_dir else name)[:name_max]
                    row_txt = f" {disp_name:<{name_max}} {sz_str:>{len(sz_str)}} "
                    if is_sel:
                        attr = curses.color_pair(C_SEL) | curses.A_BOLD
                    elif is_img:
                        attr = curses.color_pair(C_GREEN) | curses.A_BOLD
                    elif is_dir:
                        attr = curses.color_pair(C_CYAN)
                    else:
                        attr = curses.color_pair(C_DIM) | curses.A_DIM
                    safe_add(win, top_y + row_i, left_w + 1, row_txt, attr, mid_w)

            # Right pane: preview
            if entries and right_w >= 12:
                name, fp, is_dir, sz = entries[sel]
                if is_dir:
                    children = self._dir_entries(fp, show_hidden)
                    safe_add(win, top_y, right_x, f"{len(children)} item(s)", curses.color_pair(C_YELLOW), right_w)
                    for ci, (cname, _, cdir, csz) in enumerate(children[: max(0, body_h - 2)]):
                        clbl = (cname + "/") if cdir else cname
                        cattr = (
                            curses.color_pair(C_GREEN) | curses.A_BOLD
                            if (not cdir and self._is_image_file(cname))
                            else (curses.color_pair(C_CYAN) if cdir else curses.color_pair(C_DIM) | curses.A_DIM)
                        )
                        safe_add(win, top_y + 2 + ci, right_x, clbl, cattr, right_w)
                else:
                    is_img = self._is_image_file(name)
                    safe_add(
                        win,
                        top_y,
                        right_x,
                        "BOOTABLE IMAGE CANDIDATE" if is_img else "FILE (non-ISO)",
                        curses.color_pair(C_GREEN if is_img else C_YELLOW) | curses.A_BOLD,
                        right_w,
                    )
                    safe_add(win, top_y + 2, right_x, f"Name: {name}", curses.A_BOLD, right_w)
                    safe_add(win, top_y + 3, right_x, f"Size: {disks.human_bytes(sz)}", curses.color_pair(C_YELLOW), right_w)
                    safe_add(win, top_y + 4, right_x, f"Bytes: {sz:,}", curses.color_pair(C_DIM), right_w)
                    try:
                        mtime = datetime.fromtimestamp(os.path.getmtime(fp)).strftime("%Y-%m-%d %H:%M")
                        safe_add(win, top_y + 5, right_x, f"Date: {mtime}", curses.color_pair(C_DIM), right_w)
                    except OSError:
                        pass
                    if is_img:
                        magic = self._file_magic(fp)
                        safe_add(win, top_y + 7, right_x, "Image analysis:", curses.color_pair(C_CYAN) | curses.A_BOLD, right_w)
                        if "bootable" in magic.lower():
                            safe_add(win, top_y + 8, right_x, "[✓ BOOTABLE]", curses.color_pair(C_GREEN) | curses.A_BOLD, right_w)
                            my = top_y + 9
                        else:
                            my = top_y + 8
                        # Wrap magic text
                        words = (magic or "unknown").split()
                        line = ""
                        for wd in words:
                            if my >= top_y + body_h:
                                break
                            if len(line) + len(wd) + 1 > right_w:
                                safe_add(win, my, right_x, line, 0, right_w)
                                my += 1
                                line = wd
                            else:
                                line = (line + " " + wd).strip()
                        if line and my < top_y + body_h:
                            safe_add(win, my, right_x, line, 0, right_w)
                    else:
                        safe_add(
                            win,
                            top_y + 7,
                            right_x,
                            "Press Enter to pick only if this is a raw disk image.",
                            curses.color_pair(C_DIM) | curses.A_DIM,
                            right_w,
                        )

            draw_footer(
                win,
                " [↑/↓ j/k] Move  [←/h] Up  [→/l/Enter] Open / Pick ISO  [/] Filter  [g/G] Top/End  [Esc/q] Back ",
            )
            win.refresh()

            ch = win.getch()
            notice = ""

            if filtering:
                if ch == 27:
                    filt = ""
                    filtering = False
                elif ch in (10, 13, curses.KEY_ENTER):
                    filtering = False
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    filt = filt[:-1]
                elif 32 <= ch <= 126:
                    filt += chr(ch)
                sel = 0
                scroll = 0
                continue

            if ch == 27:
                if filt:
                    filt = ""
                    sel = 0
                    scroll = 0
                else:
                    return None
            elif ch in (ord("q"), ord("Q")):
                return None
            elif ch == ord("/"):
                filtering = True
            elif ch == ord("."):
                show_hidden = not show_hidden
                sel = 0
                scroll = 0
            elif ch in (curses.KEY_UP, ord("k")):
                if entries:
                    sel = max(0, sel - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                if entries:
                    sel = min(len(entries) - 1, sel + 1)
            elif ch == curses.KEY_PPAGE:
                sel = max(0, sel - body_h)
            elif ch == curses.KEY_NPAGE:
                if entries:
                    sel = min(len(entries) - 1, sel + body_h)
            elif ch == ord("g"):
                sel = 0
                scroll = 0
            elif ch == ord("G"):
                if entries:
                    sel = len(entries) - 1
            elif ch in (curses.KEY_LEFT, ord("h")):
                if parent_dir != cur_dir:
                    old_base = cur_base
                    cur_dir = parent_dir
                    filt = ""
                    new_entries = self._dir_entries(cur_dir, show_hidden)
                    sel = next((i for i, e in enumerate(new_entries) if e[0] == old_base), 0)
                    scroll = max(0, sel - body_h // 2)
            elif ch in (curses.KEY_RIGHT, ord("l"), 10, 13, curses.KEY_ENTER):
                if not entries:
                    continue
                name, fp, is_dir, sz = entries[sel]
                if is_dir:
                    if os.access(fp, os.R_OK | os.X_OK):
                        cur_dir = fp
                        filt = ""
                        sel = 0
                        scroll = 0
                    else:
                        notice = "Permission denied"
                else:
                    if sz <= 0:
                        notice = "File is 0 bytes"
                    elif not self._is_image_file(name) and ch in (curses.KEY_RIGHT, ord("l")):
                        notice = "Use [Enter] to select a non-.iso file"
                    else:
                        return fp
            elif ch == ord("1"):
                p = os.path.expanduser("~/Downloads")
                if os.path.isdir(p):
                    cur_dir, filt, sel, scroll = os.path.realpath(p), "", 0, 0
            elif ch == ord("2"):
                p = os.path.expanduser("~/Desktop")
                if os.path.isdir(p):
                    cur_dir, filt, sel, scroll = os.path.realpath(p), "", 0, 0
            elif ch == ord("3"):
                cur_dir, filt, sel, scroll = os.path.realpath(os.path.expanduser("~")), "", 0, 0
            elif ch == ord("4"):
                if os.path.isdir("/Volumes"):
                    cur_dir, filt, sel, scroll = "/Volumes", "", 0, 0

    # ---------------------------------------------------- Flash ISO flow
    def _pick_destination_drive(self, iso_path: str, iso_size: int, magic: str) -> Optional[disks.DiskInfo]:
        sel = 0
        self.refresh_disks(announce=False)
        note = ""
        while True:
            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            draw_header(win, "ddUtil // Flash ISO — Choose Destination Drive", "EXTERNAL PHYSICAL ONLY")

            safe_add(
                win,
                2,
                2,
                f"ISO:  {os.path.basename(iso_path)}  ({disks.human_bytes(iso_size)})",
                curses.color_pair(C_GREEN) | curses.A_BOLD,
            )
            safe_add(win, 3, 2, f"Path: {iso_path}", curses.color_pair(C_DIM))
            if magic:
                safe_add(win, 4, 2, f"Type: {magic}", curses.color_pair(C_CYAN))
            if note:
                safe_add(win, 5, 2, note, curses.color_pair(C_RED) | curses.A_BOLD)

            table_y = 7
            if not self.disks:
                safe_add(
                    win,
                    table_y + 1,
                    4,
                    "No external physical drives detected — plug in your USB stick and press [r] to refresh.",
                    curses.color_pair(C_YELLOW) | curses.A_BOLD,
                )
            else:
                sel = max(0, min(sel, len(self.disks) - 1))
                hdr = f"  {'DEVICE':<11} {'NAME':<24} {'SIZE':>10}  {'BUS':<7} {'FIT':<10}  {'VOLUMES'}"
                safe_add(win, table_y, 1, hdr, curses.color_pair(C_CYAN) | curses.A_BOLD)
                safe_add(win, table_y + 1, 1, "─" * max(0, w - 2), curses.color_pair(C_DIM) | curses.A_DIM)
                for idx, d in enumerate(self.disks[: max(1, h - table_y - 4)]):
                    y = table_y + 2 + idx
                    is_sel = idx == sel
                    fits = d.size_bytes >= iso_size and d.writable
                    fit_lbl = "OK" if fits else ("READ-ONLY" if not d.writable else "TOO SMALL")
                    line = (
                        f"{'>' if is_sel else ' '} {d.device_node:<11} {d.media_name[:24]:<24} "
                        f"{disks.human_bytes(d.size_bytes):>10}  {d.bus_protocol[:7]:<7} "
                        f"{fit_lbl:<10}  {d.summary_volumes}"
                    )
                    if is_sel:
                        attr = curses.color_pair(C_SEL if fits else C_DANGER_HDR) | curses.A_BOLD
                        safe_add(win, y, 1, line.ljust(max(0, w - 2)), attr)
                    else:
                        attr = 0 if fits else curses.color_pair(C_RED)
                        safe_add(win, y, 1, line, attr)

            draw_footer(win, " [↑/↓] Choose Drive  [Enter] Select Destination  [r] Refresh Drives  [b / Esc] Back to ISO Picker ")
            win.refresh()

            ch = win.getch()
            note = ""
            if ch in (27, ord("b"), ord("B"), ord("q")):
                return None
            elif ch in (ord("r"), ord("R")):
                self.refresh_disks(announce=False)
                note = f"Refreshed at {self.last_refresh} ({len(self.disks)} drive(s))"
            elif ch in (curses.KEY_UP, ord("k")):
                if self.disks:
                    sel = (sel - 1) % len(self.disks)
            elif ch in (curses.KEY_DOWN, ord("j")):
                if self.disks:
                    sel = (sel + 1) % len(self.disks)
            elif ch in (10, 13, curses.KEY_ENTER):
                if not self.disks:
                    note = "Plug in an external drive and press [r]."
                    continue
                chosen = self.disks[sel]
                if not chosen.writable:
                    note = f"{chosen.device_node} is hardware read-only."
                    continue
                if chosen.size_bytes < iso_size:
                    note = (
                        f"{chosen.device_node} ({disks.human_bytes(chosen.size_bytes)}) "
                        f"is smaller than the ISO ({disks.human_bytes(iso_size)})!"
                    )
                    continue
                return chosen

    def flow_flash_iso(self):
        last_dir = os.path.expanduser("~/Downloads")
        while True:
            iso_path = self.ranger_pick_iso(start_dir=last_dir)
            if not iso_path:
                return
            last_dir = os.path.dirname(iso_path)
            try:
                iso_size = os.path.getsize(iso_path)
            except OSError as e:
                self.set_flash(f"Cannot read ISO: {e}", err=True)
                return
            magic = self._file_magic(iso_path)

            target = self._pick_destination_drive(iso_path, iso_size, magic)
            if not target:
                continue  # back to Ranger picker

            auto_eject = True
            while True:
                eject_txt = "ON  (safely ejects after sync)" if auto_eject else "OFF (leaves drive attached)"
                lines: List[Tuple[str, int]] = [
                    ("THIS WILL OVERWRITE THE ENTIRE TARGET DRIVE WITH THE ISO IMAGE:", curses.color_pair(C_RED) | curses.A_BOLD),
                    ("", 0),
                    (f"  Source ISO:    {os.path.basename(iso_path)}  ({disks.human_bytes(iso_size)})", curses.color_pair(C_GREEN) | curses.A_BOLD),
                    (f"  Full Path:     {iso_path}", curses.color_pair(C_DIM)),
                    (f"  Image Info:    {magic or 'raw disk image'}", curses.color_pair(C_CYAN)),
                    ("", 0),
                    (f"  Destination:   {target.device_node}  →  {target.raw_node}  (raw unbuffered I/O)", curses.A_BOLD),
                    (f"  Media Name:    {target.media_name}  ·  {disks.human_bytes(target.size_bytes)} ({target.bus_protocol})", curses.color_pair(C_YELLOW) | curses.A_BOLD),
                    ("", 0),
                    ("Best practices applied automatically:", curses.color_pair(C_CYAN) | curses.A_BOLD),
                    (f"  • Raw device:  {target.raw_node} (5–10× faster than {target.device_node})", 0),
                    ("  • Block size:  bs=4m (4 MB optimal transfer chunks)", 0),
                    ("  • Live stats:  status=progress + Ubuntu apt-style progress bar + verbose output", 0),
                    (f"  • Pre-flash:   diskutil unmountDisk force {target.device_node}", 0),
                    ("  • Post-flash:  sync (flush write buffers)", 0),
                    (f"  • Auto-eject:  {eject_txt}   [press 'e' to toggle]", curses.color_pair(C_YELLOW)),
                ]

                toggled = [False]

                def _on_key(ch):
                    if ch in (ord("e"), ord("E")):
                        toggled[0] = True
                        return True
                    return False

                confirmed = self._confirm_screen(
                    "FLASH BOOTABLE ISO",
                    lines,
                    f"Press [y] to FLASH {os.path.basename(iso_path)} onto {target.device_node} ({target.media_name}), or [n] to cancel.",
                    extra_toggle_hint="[e] Toggle Auto-Eject",
                    on_extra_key=_on_key,
                )
                if toggled[0]:
                    auto_eject = not auto_eject
                    continue
                if not confirmed:
                    self.set_flash("ISO flash cancelled.")
                    return
                break

            if not acquire_sudo(self.stdscr):
                self.set_flash("sudo authentication failed — flash cancelled.", err=True)
                return

            steps = [
                {
                    "label": f"Unmounting {target.device_node}",
                    "cmd": ["diskutil", "unmountDisk", "force", target.device_node],
                    "total_bytes": 0,
                },
                {
                    "label": f"Flashing {os.path.basename(iso_path)} → {target.raw_node} (bs=4m)",
                    "cmd": [
                        "sudo",
                        "dd",
                        f"if={iso_path}",
                        f"of={target.raw_node}",
                        "bs=4m",
                        "status=progress",
                    ],
                    "total_bytes": iso_size,
                },
                {
                    "label": "Flushing write buffers (sync)",
                    "cmd": ["sync"],
                    "total_bytes": 0,
                },
            ]
            if auto_eject:
                steps.append(
                    {
                        "label": f"Safely ejecting {target.device_node}",
                        "cmd": ["diskutil", "eject", target.device_node],
                        "total_bytes": 0,
                    }
                )

            ok = self.run_operation_screen(
                title=f"FLASHING {os.path.basename(iso_path)} → {target.raw_node} ({target.media_name})",
                target_disk=target,
                steps=steps,
            )
            if ok:
                msg = f"Flashed {os.path.basename(iso_path)} onto {target.device_node} ({target.media_name})!"
                if auto_eject:
                    msg += " Safely ejected — ready to boot."
                self.set_flash(msg)
            else:
                self.set_flash(f"Flash to {target.device_node} failed or was cancelled.", err=True)
            return

    # ---------------------------- Execution Screen (Verbose + apt bar)
    def run_operation_screen(
        self,
        title: str,
        target_disk: disks.DiskInfo,
        steps: List[dict],
    ) -> bool:
        win = self.stdscr
        logs: List[Tuple[str, int]] = []
        started = time.time()
        cancelled = False
        failed = False
        done = False

        cur_pct = 0.0
        cur_indeterminate = True
        cur_status = "Verifying target disk safety…"
        pulse = 0

        def add_log(text: str, attr: int = 0):
            if not attr:
                if text.startswith("$ "):
                    attr = curses.color_pair(C_CYAN) | curses.A_BOLD
                elif text.startswith("✓"):
                    attr = curses.color_pair(C_GREEN) | curses.A_BOLD
                elif text.startswith("✗") or text.startswith("!"):
                    attr = curses.color_pair(C_RED) | curses.A_BOLD
                elif text.startswith("==>"):
                    attr = curses.color_pair(C_YELLOW) | curses.A_BOLD
            logs.append((text, attr))
            if len(logs) > 2000:
                del logs[:500]

        def redraw(scroll_offset: int = 0):
            win.erase()
            h, w = win.getmaxyx()
            elapsed = disks.human_eta(time.time() - started)
            draw_header(win, f"ddUtil // {title}", f"Elapsed: {elapsed}", danger=failed)

            log_top = 2
            log_h = max(1, h - 5)
            total_logs = len(logs)
            end_i = max(0, total_logs - scroll_offset)
            start_i = max(0, end_i - log_h)
            for row_i, (txt, attr) in enumerate(logs[start_i:end_i]):
                safe_add(win, log_top + row_i, 1, txt, attr, w - 2)

            draw_apt_progress_bar(
                win,
                pct=cur_pct,
                status_text=cur_status,
                indeterminate=cur_indeterminate,
                pulse_tick=pulse,
                failed=failed,
            )
            win.refresh()

        def poll_cancel() -> bool:
            nonlocal cancelled
            win.nodelay(True)
            try:
                ch = win.getch()
                if ch == 3:  # Ctrl+C
                    cancelled = True
            finally:
                win.nodelay(False)
            return cancelled

        # Pre-flight safety re-verification
        add_log(f"==> Pre-flight safety verification on {target_disk.device_node} ({target_disk.media_name})…")
        redraw()
        safe_ok, safe_reason = disks.verify_disk_before_write(target_disk)
        if not safe_ok:
            add_log(f"✗ ABORTED: {safe_reason}")
            failed = True
            cur_indeterminate = False
            cur_status = f"ABORTED — {safe_reason}"
            redraw()
            self._wait_after_op(logs, redraw)
            return False
        add_log(
            f"✓ Verified {target_disk.device_node}: external physical whole disk, "
            f"{target_disk.media_name}, {disks.human_bytes(target_disk.size_bytes)}"
        )
        redraw()

        # Execute steps sequentially (supports shell `cmd` OR Python `fn` steps)
        total_steps = len(steps)
        for s_idx, step in enumerate(steps, 1):
            label = step["label"]
            cmd = step.get("cmd")
            fn = step.get("fn")
            step_total = int(step.get("total_bytes") or 0)
            allow_enospc = bool(step.get("allow_enospc"))

            add_log("")
            add_log(f"==> [{s_idx}/{total_steps}] {label}")
            cur_indeterminate = step_total <= 0
            cur_pct = 0.0
            cur_status = f"[{s_idx}/{total_steps}] {label}…"
            redraw()

            dd_start = time.time()
            last_bytes = 0

            def on_progress(b_done: int, secs: float, spd: str, override_total: int = 0):
                nonlocal cur_pct, cur_indeterminate, cur_status, last_bytes
                last_bytes = b_done
                tot = override_total or step_total
                if tot > 0:
                    cur_indeterminate = False
                    cur_pct = min(100.0, (b_done / tot) * 100.0)
                    rate = b_done / max(0.05, secs or (time.time() - dd_start))
                    eta = (tot - b_done) / rate if rate > 0 and b_done < tot else 0
                    cur_status = (
                        f"[{s_idx}/{total_steps}] {disks.human_bytes(b_done)} / {disks.human_bytes(tot)} "
                        f"· {spd} · ETA {disks.human_eta(eta)}"
                    )
                else:
                    cur_status = f"[{s_idx}/{total_steps}] {disks.human_bytes(b_done)} · {spd}"

            def on_tick():
                nonlocal pulse
                pulse += 1
                redraw()

            if fn is not None:
                try:
                    rc = int(fn(lambda line: (add_log("  " + line), redraw()), on_progress, poll_cancel, on_tick))
                except Exception as exc:
                    add_log(f"✗ Error: {exc}")
                    rc = 1
            else:
                rc = disks.run_streaming_command(
                    cmd,
                    on_line=lambda line: (add_log("  " + line), redraw()),
                    on_progress=on_progress,
                    poll_cancel=poll_cancel,
                    on_tick=on_tick,
                )

            # Full-disk dd of=/dev/rdiskN naturally ends with ENOSPC when hitting end of device
            if rc != 0 and allow_enospc and last_bytes >= int(step_total * 0.99):
                add_log("✓ Reached end of disk (full device zeroed).")
                rc = 0

            if cancelled or rc == 130:
                failed = True
                cur_indeterminate = False
                add_log("✗ Operation cancelled by user.")
                cur_status = "CANCELLED — press [Enter] or [q] to return (↑/↓ to scroll log)"
                break
            if rc != 0:
                failed = True
                cur_indeterminate = False
                add_log(f"✗ Step failed with exit code {rc}.")
                cur_status = f"FAILED (exit {rc}) — press [Enter] or [q] to return (↑/↓ to scroll log)"
                break

            if step_total > 0:
                cur_pct = 100.0
                cur_indeterminate = False
            add_log(f"✓ Completed: {label}")
            redraw()

        if not failed:
            done = True
            cur_pct = 100.0
            cur_indeterminate = False
            elapsed_total = disks.human_eta(time.time() - started)
            add_log("")
            add_log(f"✓ ALL STEPS COMPLETED SUCCESSFULLY in {elapsed_total}!")
            cur_status = f"DONE in {elapsed_total} — press [Enter] or [q] to return (↑/↓ to scroll log)"
            redraw()

        self._wait_after_op(logs, redraw)
        return done and not failed

    def _wait_after_op(self, logs, redraw):
        scroll = 0
        win = self.stdscr
        while True:
            ch = win.getch()
            if ch in (10, 13, curses.KEY_ENTER, ord("q"), ord("Q"), 27, ord(" ")):
                break
            elif ch in (curses.KEY_UP, ord("k")):
                scroll = min(max(0, len(logs) - 5), scroll + 1)
                redraw(scroll)
            elif ch in (curses.KEY_DOWN, ord("j")):
                scroll = max(0, scroll - 1)
                redraw(scroll)
            elif ch == curses.KEY_PPAGE:
                scroll = min(max(0, len(logs) - 5), scroll + 10)
                redraw(scroll)
            elif ch == curses.KEY_NPAGE:
                scroll = max(0, scroll - 10)
                redraw(scroll)
            elif ch == curses.KEY_RESIZE:
                redraw(scroll)

    # ------------------------------------------------- Ventoy Suite ([v])
    def _reload_single_disk(self, did: str) -> Optional[disks.DiskInfo]:
        self.refresh_disks(announce=False)
        return next((x for x in self.disks if x.identifier == did), None)

    def flow_ventoy(self, d: disks.DiskInfo):
        """Entry point for [v]: manages an existing Ventoy drive or walks through creating one."""
        vinfo = ventoy.inspect_ventoy(d)
        if vinfo.is_ventoy:
            self.flow_ventoy_manager(d)
        else:
            created = self.flow_ventoy_setup(d)
            if created:
                fresh = self._reload_single_disk(d.identifier)
                if fresh and ventoy.inspect_ventoy(fresh).is_ventoy:
                    self.flow_ventoy_manager(fresh)

    def _prompt_ventoy_setup_options(self, d: disks.DiskInfo) -> Optional[Tuple[str, str, bool]]:
        """Wizard screen for fresh Ventoy setup: (style, label, write_pro_json)."""
        need_gpt = (d.size_bytes // 512) > 0xFFFFFFFF
        style = "GPT" if need_gpt else "MBR"
        label_buf = list("Ventoy")
        pro_json = True
        focus = 0  # 0=style, 1=label, 2=pro_json, 3=continue
        cached = ventoy.cached_ventoy_versions()
        cache_txt = f"Cached locally: Ventoy {cached[0][0]}" if cached else "Will fetch latest official release from github.com/ventoy/Ventoy (~20 MB)"

        while True:
            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            draw_header(win, "ddUtil // Setup Ventoy Drive (Native macOS Installer)", d.device_node)

            safe_add(
                win,
                2,
                2,
                f"Target:  {d.device_node}  ·  {d.media_name}  ·  {disks.human_bytes(d.size_bytes)} ({d.bus_protocol})",
                curses.color_pair(C_GREEN) | curses.A_BOLD,
            )
            safe_add(
                win,
                3,
                2,
                "This drive is not yet set up as Ventoy. Configure options below (no VM needed!):",
                curses.color_pair(C_DIM),
            )
            safe_add(win, 4, 2, cache_txt, curses.color_pair(C_CYAN))

            # Row 0: Partition Style
            r0_attr = curses.color_pair(C_SEL) | curses.A_BOLD if focus == 0 else curses.A_BOLD
            style_desc = "MBR (Universal Legacy BIOS + UEFI)" if style == "MBR" else "GPT (UEFI + BIOS, required for >2 TB)"
            safe_add(win, 6, 3, f"{'>' if focus == 0 else ' '} 1. Partition Style:   [ {style} ]  — {style_desc}", r0_attr)
            if focus == 0:
                safe_add(win, 7, 7, "Press [Space] or [←/→] to switch MBR / GPT", curses.color_pair(C_DIM))

            # Row 1: Volume Label
            r1_attr = curses.color_pair(C_SEL) | curses.A_BOLD if focus == 1 else curses.A_BOLD
            typed_lbl = "".join(label_buf)
            clean_lbl = disks.sanitize_volume_name(typed_lbl, default="Ventoy")
            safe_add(win, 9, 3, f"{'>' if focus == 1 else ' '} 2. ExFAT Label:       [ {typed_lbl:<11} ]  (sanitized: {clean_lbl})", r1_attr)
            if focus == 1:
                safe_add(win, 10, 7, "Type to edit label (Backspace to delete, max 11 chars)", curses.color_pair(C_DIM))

            # Row 2: Pro ventoy.json defaults
            r2_attr = curses.color_pair(C_SEL) | curses.A_BOLD if focus == 2 else curses.A_BOLD
            pj_s = "ON  (Win11 TPM/RAM + MSA bypass, Linux remount)" if pro_json else "OFF (stock Ventoy defaults)"
            safe_add(win, 12, 3, f"{'>' if focus == 2 else ' '} 3. Pro ventoy.json:   [ {'✓' if pro_json else ' '} ]  {pj_s}", r2_attr)
            if focus == 2:
                safe_add(win, 13, 7, "Press [Space] to toggle tech-pro ventoy.json presets", curses.color_pair(C_DIM))

            # Row 3: Continue
            r3_attr = curses.color_pair(C_SEL) | curses.A_BOLD if focus == 3 else (curses.color_pair(C_GREEN) | curses.A_BOLD)
            safe_add(win, 15, 3, f"{'>' if focus == 3 else ' '} [ Continue to Review & Install Ventoy ]", r3_attr)

            draw_footer(win, " [↑/↓ Tab] Move  [Space/←/→] Toggle  [Enter] Next / Review  [Esc] Cancel ")
            curses.curs_set(1 if focus == 1 else 0)
            if focus == 1:
                try:
                    win.move(9, min(w - 1, 28 + len(typed_lbl)))
                except curses.error:
                    pass
            win.refresh()

            ch = win.getch()
            if ch == 27:
                curses.curs_set(0)
                return None
            elif ch in (curses.KEY_UP,):
                focus = (focus - 1) % 4
            elif ch in (curses.KEY_DOWN, 9):  # Down or Tab
                focus = (focus + 1) % 4
            elif focus == 0 and ch in (ord(" "), curses.KEY_LEFT, curses.KEY_RIGHT):
                if not need_gpt:
                    style = "GPT" if style == "MBR" else "MBR"
            elif focus == 2 and ch in (ord(" "), curses.KEY_LEFT, curses.KEY_RIGHT):
                pro_json = not pro_json
            elif focus == 1 and ch in (curses.KEY_BACKSPACE, 127, 8):
                if label_buf:
                    label_buf.pop()
            elif focus == 1 and ch == 21:  # Ctrl+U
                label_buf.clear()
            elif focus == 1 and 32 <= ch <= 126 and len(label_buf) < 11:
                c = chr(ch)
                if c not in '\\/:*?"<>|':
                    label_buf.append(c)
            elif ch in (10, 13, curses.KEY_ENTER):
                if focus < 3:
                    focus += 1
                else:
                    curses.curs_set(0)
                    return style, clean_lbl, pro_json
            elif focus != 1 and ch in (ord("k"),):
                focus = (focus - 1) % 4
            elif focus != 1 and ch in (ord("j"),):
                focus = (focus + 1) % 4

    def flow_ventoy_setup(self, d: disks.DiskInfo) -> bool:
        if not d.writable:
            self.set_flash(f"{d.device_node} is hardware read-only and cannot be set up as Ventoy.", err=True)
            return False

        opts = self._prompt_ventoy_setup_options(d)
        if not opts:
            return False
        style, vol_label, pro_json = opts

        try:
            _, p1_start, p1_end, p2_start, p2_end = ventoy.compute_layout(d.size_bytes, style)
        except ValueError as e:
            self.set_flash(str(e), err=True)
            return False

        p1_bytes = (p1_end - p1_start + 1) * 512
        cluster_sectors = 256 if d.size_bytes > 32 * 1024 * 1024 * 1024 else 64

        plan_lines: List[Tuple[str, int]] = [
            ("ALL EXISTING DATA ON THIS DRIVE WILL BE ERASED TO INSTALL VENTOY:", curses.color_pair(C_RED) | curses.A_BOLD),
            ("", 0),
            (f"  Target Drive:   {d.device_node}  (raw: {d.raw_node})", curses.A_BOLD),
            (f"  Media Name:     {d.media_name}  ·  {disks.human_bytes(d.size_bytes)} ({d.bus_protocol})", curses.color_pair(C_YELLOW) | curses.A_BOLD),
            (f"  Ventoy Style:   {style}  ·  Partition 1: ExFAT [{vol_label}] ({disks.human_bytes(p1_bytes)})", curses.color_pair(C_GREEN) | curses.A_BOLD),
            (f"  Boot Partition: Partition 2: VTOYEFI (32 MiB FAT16 @ LBA {p2_start}..{p2_end})", curses.color_pair(C_CYAN)),
            (f"  Pro ventoy.json:{' Enabled (Win11 TPM/NRO bypass + Linux remount)' if pro_json else ' Disabled'}", 0),
            ("", 0),
            ("Steps to execute:", curses.color_pair(C_CYAN) | curses.A_BOLD),
            ("  1. Ensure official Ventoy release payloads are cached (~/.cache/ddutil/ventoy/)", 0),
            (f"  2. diskutil unmountDisk force {d.device_node}", 0),
            (f"  3. Write official Ventoy {style} table + boot.img + core.img + 32 MiB VTOYEFI to {d.raw_node}", 0),
            (f"  4. Format /dev/r{d.identifier}s1 as ExFAT [{vol_label}] (-c {cluster_sectors})", 0),
            (f"  5. Mount /dev/{d.identifier}s1, hide VTOYEFI (/dev/{d.identifier}s2)" + (" & write ventoy.json" if pro_json else ""), 0),
        ]

        if not self._confirm_screen(
            f"INSTALL VENTOY ({style})",
            plan_lines,
            f"Press [y] to WIPE & INSTALL VENTOY ({style}) onto {d.device_node} ({d.media_name}), or [n] to cancel.",
        ):
            self.set_flash("Ventoy setup cancelled.")
            return False

        if not acquire_sudo(self.stdscr):
            self.set_flash("sudo authentication failed — Ventoy setup cancelled.", err=True)
            return False

        state = {"ver": "", "cache_dir": ""}
        ventoy_py = os.path.join(os.path.dirname(os.path.realpath(__file__)), "ventoy.py")

        def step_fetch(log, on_prog, poll_cancel, on_tick):
            ver, cdir = ventoy.fetch_latest_ventoy_payloads(
                on_line=log,
                on_progress=lambda got, tot, spd: (on_prog(got, 1.0, spd, override_total=tot), on_tick()),
                prefer_cache=True,
            )
            state["ver"] = ver
            state["cache_dir"] = cdir
            return 0

        def step_write_raw(log, on_prog, poll_cancel, on_tick):
            cmd = [
                "sudo",
                sys.executable,
                ventoy_py,
                "--write-raw",
                d.identifier,
                style,
                state["cache_dir"],
                str(d.size_bytes),
                d.media_name,
            ]
            return disks.run_streaming_command(
                cmd,
                on_line=log,
                on_progress=lambda b, s, sp: on_prog(b, s, sp, override_total=ventoy.VENTOY_EFI_BYTES),
                poll_cancel=poll_cancel,
                on_tick=on_tick,
            )

        def step_format_and_mount(log, on_prog, poll_cancel, on_tick):
            part1 = f"/dev/{d.identifier}s1"
            rpart1 = f"/dev/r{d.identifier}s1"
            part2 = f"/dev/{d.identifier}s2"
            log(f"Waiting for macOS to detect {part1} after partition table write…")
            subprocess.run(["diskutil", "unmountDisk", "force", d.device_node], capture_output=True)
            deadline = time.time() + 12.0
            while time.time() < deadline:
                if os.path.exists(rpart1):
                    break
                on_tick()
                time.sleep(0.3)
            if not os.path.exists(rpart1):
                # Trigger an explicit re-probe via diskutil list
                subprocess.run(["diskutil", "list", d.device_node], capture_output=True)
                time.sleep(1.0)
            if not os.path.exists(rpart1):
                log(f"✗ {rpart1} did not appear — try unplugging & replugging the USB drive.")
                return 1

            subprocess.run(["diskutil", "unmountDisk", "force", d.device_node], capture_output=True)
            fmt_cmd = ["sudo", "newfs_exfat", "-v", vol_label, "-c", str(cluster_sectors), rpart1]
            rc = disks.run_streaming_command(fmt_cmd, on_line=log, poll_cancel=poll_cancel, on_tick=on_tick)
            if rc != 0:
                return rc

            subprocess.run(["sync"], capture_output=True)
            time.sleep(0.8)
            log(f"Mounting {part1} and hiding VTOYEFI ({part2})…")
            subprocess.run(["diskutil", "unmount", part2], capture_output=True)
            r_mnt = subprocess.run(["diskutil", "mount", part1], capture_output=True, text=True)
            if r_mnt.stdout.strip():
                log(r_mnt.stdout.strip())
            if r_mnt.returncode != 0:
                log(f"! Warning: {part1} did not auto-mount immediately ({r_mnt.stderr.strip()})")
                return 0

            # Find mount point and write optional ventoy.json
            if pro_json:
                fresh = disks.list_external_disks()
                fdisk = next((x for x in fresh if x.identifier == d.identifier), None)
                fv = ventoy.inspect_ventoy(fdisk) if fdisk else None
                if fv and fv.data_mount:
                    jp = ventoy.save_ventoy_control(fv.data_mount, dict(ventoy.DEFAULT_CONTROL_SETTINGS))
                    log(f"✓ Wrote pro defaults to {jp}")
            subprocess.run(["sync"], capture_output=True)
            return 0

        steps = [
            {"label": "Fetching / verifying official Ventoy payloads", "fn": step_fetch, "total_bytes": 0},
            {"label": f"Unmounting {d.device_node}", "cmd": ["diskutil", "unmountDisk", "force", d.device_node], "total_bytes": 0},
            {"label": f"Writing Ventoy {style} bootloader & 32 MiB VTOYEFI", "fn": step_write_raw, "total_bytes": ventoy.VENTOY_EFI_BYTES},
            {"label": f"Formatting Partition 1 as ExFAT [{vol_label}] & mounting", "fn": step_format_and_mount, "total_bytes": 0},
        ]

        ok = self.run_operation_screen(
            title=f"INSTALLING VENTOY ({style}) → {d.device_node} ({d.media_name})",
            target_disk=d,
            steps=steps,
        )
        if ok:
            self.set_flash(f"Ventoy {state['ver']} ({style}) installed on {d.device_node}! Opening Ventoy Manager…")
        else:
            self.set_flash(f"Ventoy setup on {d.device_node} failed.", err=True)
        return ok

    def flow_ventoy_manager(self, d: disks.DiskInfo):
        """Interactive manager for an existing Ventoy USB drive: add/remove ISOs, edit ventoy.json, fix macOS mounts, upgrade bootloader."""
        did = d.identifier
        sel = 0
        scroll = 0
        note = ""
        note_err = False
        auto_mount_tried = False

        while True:
            cur_disk = self._reload_single_disk(did)
            if not cur_disk:
                self.set_flash(f"{d.device_node} was disconnected or ejected.")
                return
            vinfo = ventoy.inspect_ventoy(cur_disk)
            if not vinfo.is_ventoy:
                self.set_flash(f"{cur_disk.device_node} is no longer a Ventoy drive.")
                return

            # Auto-fix classic macOS quirk on entry: mount data partition & hide VTOYEFI
            if not auto_mount_tried and (not vinfo.data_mount or vinfo.efi_mount):
                auto_mount_tried = True
                ok_m, m_msg = ventoy.fix_macos_ventoy_mounts(vinfo)
                note = ("Auto-fixed macOS mounts: " + m_msg) if ok_m else m_msg
                note_err = not ok_m
                cur_disk = self._reload_single_disk(did)
                if not cur_disk:
                    return
                vinfo = ventoy.inspect_ventoy(cur_disk)

            isos = vinfo.isos
            if isos:
                sel = max(0, min(sel, len(isos) - 1))
            else:
                sel = 0

            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            ver_s = f"v{vinfo.ventoy_version} " if vinfo.ventoy_version else ""
            draw_header(
                win,
                f"ddUtil // Ventoy Manager {ver_s}— {cur_disk.device_node} ({cur_disk.media_name})",
                f"{vinfo.scheme} · {disks.human_bytes(cur_disk.size_bytes)}",
            )

            # Status panel
            if vinfo.data_mount:
                mnt_line = (
                    f"Data Partition: /dev/{vinfo.data_part} [{vinfo.data_label}]  ·  Mounted at {vinfo.data_mount}  ·  "
                    f"Free: {disks.human_bytes(vinfo.free_bytes)} / {disks.human_bytes(vinfo.total_data_bytes)}"
                )
                safe_add(win, 2, 2, mnt_line, curses.color_pair(C_GREEN) | curses.A_BOLD)
            else:
                safe_add(
                    win,
                    2,
                    2,
                    f"Data Partition: /dev/{vinfo.data_part} ({vinfo.data_fs or 'unknown'}) is NOT mounted — press [m] to mount!",
                    curses.color_pair(C_YELLOW) | curses.A_BOLD,
                )

            efi_state = f"mounted at {vinfo.efi_mount} (press [m] to hide)" if vinfo.efi_mount else "cleanly hidden ✓"
            has_json = bool(vinfo.data_mount and os.path.isfile(ventoy.ventoy_json_path(vinfo.data_mount)))
            safe_add(
                win,
                3,
                2,
                f"VTOYEFI: /dev/{vinfo.efi_part} ({efi_state})   ·   ventoy.json: {'configured ✓' if has_json else 'not set (press [c])'}",
                curses.color_pair(C_DIM),
            )
            if note:
                safe_add(win, 4, 2, note, curses.color_pair(C_RED if note_err else C_CYAN) | curses.A_BOLD)

            # ISO Table
            table_y = 6
            body_h = max(3, h - table_y - 3)
            if not vinfo.data_mount:
                safe_add(
                    win,
                    table_y + 1,
                    4,
                    "Mount the Ventoy data partition with [m] to view and add ISOs.",
                    curses.color_pair(C_YELLOW),
                )
                safe_add(
                    win,
                    table_y + 2,
                    4,
                    "(If the drive is NTFS, macOS mounts it read-only — press [w] to re-setup cleanly as ExFAT.)",
                    curses.color_pair(C_DIM),
                )
            elif not isos:
                safe_add(
                    win,
                    table_y + 1,
                    4,
                    "No bootable ISOs on this Ventoy drive yet!",
                    curses.color_pair(C_YELLOW) | curses.A_BOLD,
                )
                safe_add(
                    win,
                    table_y + 2,
                    4,
                    "Press [a] to open the Ranger ISO picker and copy an ISO onto this drive.",
                    0,
                )
            else:
                hdr = f"  {'BOOTABLE IMAGE (ON VENTOY DRIVE)':<56} {'SIZE':>10}"
                safe_add(win, table_y, 1, hdr, curses.color_pair(C_CYAN) | curses.A_BOLD)
                safe_add(win, table_y + 1, 1, "─" * max(0, w - 2), curses.color_pair(C_DIM) | curses.A_DIM)
                list_h = max(1, body_h - 2)
                if sel < scroll:
                    scroll = sel
                elif sel >= scroll + list_h:
                    scroll = sel - list_h + 1
                for row_i in range(list_h):
                    idx = scroll + row_i
                    if idx >= len(isos):
                        break
                    iso = isos[idx]
                    is_sel = idx == sel
                    name_w = max(20, w - 18)
                    line = f"{'>' if is_sel else ' '} {iso.rel_path[:name_w]:<{name_w}} {disks.human_bytes(iso.size_bytes):>10}"
                    attr = curses.color_pair(C_SEL) | curses.A_BOLD if is_sel else 0
                    safe_add(win, table_y + 2 + row_i, 1, line.ljust(max(0, w - 2)) if is_sel else line, attr)

            draw_footer(
                win,
                " [a] Add ISO (Ranger)  [d] Delete ISO  [c] ventoy.json  [m] Fix Mounts  [u] Update Boot  [w] Re-Setup  [e] Eject  [Esc] Back ",
            )
            win.refresh()

            ch = win.getch()
            note = ""
            note_err = False

            if ch in (27, ord("q"), ord("Q")):
                return
            elif ch in (ord("r"), ord("R")):
                note = "Refreshed Ventoy drive status."
            elif ch in (curses.KEY_UP, ord("k")):
                if isos:
                    sel = (sel - 1) % len(isos)
            elif ch in (curses.KEY_DOWN, ord("j")):
                if isos:
                    sel = (sel + 1) % len(isos)
            elif ch in (ord("m"), ord("M")):
                ok_m, m_msg = ventoy.fix_macos_ventoy_mounts(vinfo)
                note, note_err = m_msg, not ok_m
            elif ch in (ord("a"), ord("A")):
                if not vinfo.data_mount:
                    note, note_err = "Mount the data partition first with [m].", True
                    continue
                if not os.access(vinfo.data_mount, os.W_OK):
                    note, note_err = f"{vinfo.data_mount} is read-only (NTFS?). Press [w] to re-setup as ExFAT.", True
                    continue
                self._ventoy_add_iso(cur_disk, vinfo)
            elif ch in (ord("d"), ord("D")):
                if not isos:
                    continue
                victim = isos[sel]
                if self._confirm_screen(
                    "DELETE ISO FROM VENTOY",
                    [
                        ("Remove this ISO from your Ventoy drive?", curses.color_pair(C_YELLOW) | curses.A_BOLD),
                        ("", 0),
                        (f"  File:  {victim.rel_path}", curses.A_BOLD),
                        (f"  Size:  {disks.human_bytes(victim.size_bytes)}", 0),
                        (f"  Drive: {cur_disk.device_node} ({vinfo.data_mount})", curses.color_pair(C_DIM)),
                    ],
                    f"Press [y] to DELETE {victim.name}, or [n] to cancel.",
                ):
                    try:
                        os.remove(victim.full_path)
                        subprocess.run(["sync"], capture_output=True)
                        note = f"Deleted {victim.name} ({disks.human_bytes(victim.size_bytes)} freed)."
                    except OSError as e:
                        note, note_err = f"Delete failed: {e}", True
            elif ch in (ord("c"), ord("C")):
                if not vinfo.data_mount:
                    note, note_err = "Mount the data partition first with [m].", True
                    continue
                saved = self._ventoy_edit_config(cur_disk, vinfo)
                if saved:
                    note = f"Saved {saved}"
            elif ch in (ord("u"), ord("U")):
                self._ventoy_update_bootloader(cur_disk, vinfo)
            elif ch in (ord("w"), ord("W")):
                self.flow_ventoy_setup(cur_disk)
            elif ch in (ord("e"), ord("E")):
                self._quick_eject(cur_disk)
                return

    def _ventoy_add_iso(self, d: disks.DiskInfo, vinfo: ventoy.VentoyInfo):
        iso_path = self.ranger_pick_iso(start_dir=os.path.expanduser("~/Downloads"))
        if not iso_path:
            return
        try:
            iso_size = os.path.getsize(iso_path)
        except OSError as e:
            self.set_flash(f"Cannot read file: {e}", err=True)
            return

        fname = os.path.basename(iso_path)
        if vinfo.free_bytes and iso_size > vinfo.free_bytes - 32 * 1024 * 1024:
            self._confirm_screen(
                "NOT ENOUGH SPACE ON VENTOY",
                [
                    ("The selected ISO is larger than the free space on your Ventoy partition:", curses.color_pair(C_RED) | curses.A_BOLD),
                    ("", 0),
                    (f"  ISO:        {fname} ({disks.human_bytes(iso_size)})", curses.A_BOLD),
                    (f"  Free space: {disks.human_bytes(vinfo.free_bytes)} on {vinfo.data_mount}", curses.color_pair(C_YELLOW)),
                    ("", 0),
                    ("Delete an existing ISO with [d] first to make room.", 0),
                ],
                "Press [n] or [Esc] to return.",
            )
            return

        # Respect VTOY_DEFAULT_SEARCH_ROOT if set in ventoy.json
        ctrl = ventoy.load_ventoy_control(vinfo.data_mount)
        sub = (ctrl.get("VTOY_DEFAULT_SEARCH_ROOT") or "").strip().strip("/")
        dest_dir = os.path.join(vinfo.data_mount, sub) if sub else vinfo.data_mount
        dest_file = os.path.join(dest_dir, fname)

        if os.path.exists(dest_file):
            if not self._confirm_screen(
                "ISO ALREADY ON VENTOY",
                [
                    (f"{fname} already exists at {dest_file}!", curses.color_pair(C_YELLOW) | curses.A_BOLD),
                    ("", 0),
                    (f"  Existing size: {disks.human_bytes(os.path.getsize(dest_file))}", 0),
                    (f"  New ISO size:  {disks.human_bytes(iso_size)}", 0),
                ],
                f"Press [y] to OVERWRITE {fname}, or [n] to cancel.",
            ):
                return

        def step_copy(log, on_prog, poll_cancel, on_tick):
            ok, _ = ventoy.copy_iso_to_ventoy(
                iso_path,
                dest_dir,
                on_line=log,
                on_progress=lambda b, s, sp: on_prog(b, s, sp, override_total=iso_size),
                poll_cancel=poll_cancel,
                on_tick=on_tick,
            )
            return 0 if ok else 1

        self.run_operation_screen(
            title=f"ADDING {fname} → VENTOY ({vinfo.data_label})",
            target_disk=d,
            steps=[{"label": f"Copying {fname} to {dest_dir} (4 MB chunks + fsync)", "fn": step_copy, "total_bytes": iso_size}],
        )

    def _ventoy_edit_config(self, d: disks.DiskInfo, vinfo: ventoy.VentoyInfo) -> Optional[str]:
        """Interactive TUI editor for <Ventoy>/ventoy/ventoy.json control settings."""
        cfg = ventoy.load_ventoy_control(vinfo.data_mount)
        fields = [
            ("VTOY_WIN11_BYPASS_CHECK", "Windows 11 TPM / RAM / SecureBoot Bypass", "bool"),
            ("VTOY_WIN11_BYPASS_NRO", "Windows 11 Online Account (NRO) Bypass", "bool"),
            ("VTOY_LINUX_REMOUNT", "Allow Linux Live OS to Access Ventoy Partition", "bool"),
            ("VTOY_DEFAULT_MENU_MODE", "Default Boot Menu View", "menu_mode"),
            ("VTOY_DEFAULT_SEARCH_ROOT", "ISO Search Folder", "search_root"),
            ("VTOY_MENU_TIMEOUT", "Auto-Boot Menu Timeout", "timeout"),
        ]
        sel = 0
        while True:
            win = self.stdscr
            win.erase()
            h, w = win.getmaxyx()
            draw_header(win, f"ddUtil // ventoy.json Settings — {vinfo.data_label}", d.device_node)
            safe_add(win, 2, 2, f"File: {ventoy.ventoy_json_path(vinfo.data_mount)}", curses.color_pair(C_DIM))

            for idx, (key, title, kind) in enumerate(fields):
                y = 4 + idx * 2
                is_sel = idx == sel
                val = cfg.get(key, "")
                if kind == "bool":
                    disp = "[ON]  Enabled" if val == "1" else "[OFF] Disabled"
                elif kind == "menu_mode":
                    disp = "TreeView (1)" if val == "1" else "ListView (0)"
                elif kind == "search_root":
                    disp = val if val else "/ (scan entire drive)"
                else:
                    disp = f"{val}s" if val and val != "0" else "Disabled (0s)"
                line = f"{'>' if is_sel else ' '} {title:<48}  {disp}"
                attr = curses.color_pair(C_SEL) | curses.A_BOLD if is_sel else 0
                safe_add(win, y, 2, line.ljust(min(w - 4, 78)) if is_sel else line, attr)

            draw_footer(win, " [↑/↓] Move  [Space/Enter] Cycle Value  [s] Save ventoy.json  [Esc] Cancel ")
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                return None
            elif ch in (curses.KEY_UP, ord("k")):
                sel = (sel - 1) % len(fields)
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = (sel + 1) % len(fields)
            elif ch in (ord(" "), 10, 13, curses.KEY_ENTER, curses.KEY_LEFT, curses.KEY_RIGHT):
                key, _, kind = fields[sel]
                cur = cfg.get(key, "")
                if kind == "bool":
                    cfg[key] = "0" if cur == "1" else "1"
                elif kind == "menu_mode":
                    cfg[key] = "0" if cur == "1" else "1"
                elif kind == "search_root":
                    opts_r = ["", "/ISOs", "/ISO"]
                    cfg[key] = opts_r[(opts_r.index(cur) + 1) % len(opts_r)] if cur in opts_r else ""
                elif kind == "timeout":
                    opts_t = ["0", "5", "10", "30"]
                    cfg[key] = opts_t[(opts_t.index(cur) + 1) % len(opts_t)] if cur in opts_t else "0"
            elif ch in (ord("s"), ord("S")):
                try:
                    path = ventoy.save_ventoy_control(vinfo.data_mount, cfg)
                    subprocess.run(["sync"], capture_output=True)
                    return path
                except OSError as e:
                    self.set_flash(f"Failed saving ventoy.json: {e}", err=True)
                    return None

    def _ventoy_update_bootloader(self, d: disks.DiskInfo, vinfo: ventoy.VentoyInfo):
        """Non-destructive Ventoy bootloader upgrade: preserves Partition 1 ISOs!"""
        lines = [
            ("NON-DESTRUCTIVE VENTOY BOOTLOADER UPDATE:", curses.color_pair(C_GREEN) | curses.A_BOLD),
            ("", 0),
            (f"  Target Drive:   {d.device_node} ({d.media_name})  ·  Style: {vinfo.scheme}", curses.A_BOLD),
            (f"  Data Partition: /dev/{vinfo.data_part} [{vinfo.data_label}] — WILL NOT BE TOUCHED (your ISOs are safe!)", curses.color_pair(C_GREEN)),
            (f"  Boot Partition: /dev/{vinfo.efi_part} (VTOYEFI) + MBR/core.img — updated to latest official Ventoy", curses.color_pair(C_CYAN)),
        ]
        if not self._confirm_screen(
            "UPDATE VENTOY BOOTLOADER",
            lines,
            f"Press [y] to update Ventoy bootloader on {d.device_node} (ISOs preserved), or [n] to cancel.",
        ):
            return
        if not acquire_sudo(self.stdscr):
            self.set_flash("sudo authentication failed — update cancelled.", err=True)
            return

        state = {"ver": "", "cache_dir": ""}
        ventoy_py = os.path.join(os.path.dirname(os.path.realpath(__file__)), "ventoy.py")

        def step_fetch(log, on_prog, poll_cancel, on_tick):
            ver, cdir = ventoy.fetch_latest_ventoy_payloads(
                on_line=log,
                on_progress=lambda got, tot, spd: (on_prog(got, 1.0, spd, override_total=tot), on_tick()),
                prefer_cache=False,
            )
            state["ver"], state["cache_dir"] = ver, cdir
            return 0

        def step_update(log, on_prog, poll_cancel, on_tick):
            cmd = [
                "sudo",
                sys.executable,
                ventoy_py,
                "--write-raw",
                d.identifier,
                vinfo.scheme or "MBR",
                state["cache_dir"],
                str(d.size_bytes),
                d.media_name,
                "--update-only",
            ]
            return disks.run_streaming_command(
                cmd,
                on_line=log,
                on_progress=lambda b, s, sp: on_prog(b, s, sp, override_total=ventoy.VENTOY_EFI_BYTES),
                poll_cancel=poll_cancel,
                on_tick=on_tick,
            )

        def step_remount(log, on_prog, poll_cancel, on_tick):
            subprocess.run(["sync"], capture_output=True)
            time.sleep(0.5)
            ok_m, m_msg = ventoy.fix_macos_ventoy_mounts(vinfo)
            log(m_msg)
            return 0 if ok_m else 0

        self.run_operation_screen(
            title=f"UPDATING VENTOY BOOTLOADER → {d.device_node}",
            target_disk=d,
            steps=[
                {"label": "Fetching latest official Ventoy release", "fn": step_fetch, "total_bytes": 0},
                {"label": f"Unmounting {d.device_node}", "cmd": ["diskutil", "unmountDisk", "force", d.device_node], "total_bytes": 0},
                {"label": "Updating boot.img, core.img, and VTOYEFI (ISOs untouched)", "fn": step_update, "total_bytes": ventoy.VENTOY_EFI_BYTES},
                {"label": "Remounting Ventoy data partition & hiding VTOYEFI", "fn": step_remount, "total_bytes": 0},
            ],
        )


def main():
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(lambda stdscr: DDUtilApp(stdscr).run())
    except KeyboardInterrupt:
        pass
