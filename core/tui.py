"""
Geely Unlock Master - Zero-Dependency TUI / CLI Interface
Old-school hacker / patcher terminal style with pure ANSI escape codes.
Features dynamic terminal width detection and responsive word-wrapping.
Works out of the box on Windows (cmd/PowerShell/Windows Terminal), macOS, and Linux.
"""

import sys
import os
import json
import time
import re
import shutil
import textwrap
import threading
import unicodedata
from sound import play_sound, is_sound_enabled

# Terminal color and style definitions
C_RESET   = "\033[0m"
C_BOLD    = "\033[1m"
C_DIM     = "\033[2m"
C_CYAN    = "\033[96;1m"
C_GREEN   = "\033[92;1m"
C_YELLOW  = "\033[93;1m"
C_RED     = "\033[91;1m"
C_WHITE   = "\033[97;1m"
C_GRAY    = "\033[90m"

ANSI_REGEX = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]')


def get_char_width(c):
    """Returns visual terminal cell width of a character (0, 1, or 2)."""
    if c in ('\ufe0e', '\ufe0f') or unicodedata.combining(c):
        return 0
    w = unicodedata.east_asian_width(c)
    if w in ('F', 'W'):
        return 2
    return 1


def visible_len(s):
    """Calculates visible display cell width of a string ignoring ANSI color codes."""
    clean = ANSI_REGEX.sub('', s)
    return sum(get_char_width(c) for c in clean)


def get_terminal_width():
    """Returns dynamic terminal width matching the actual console window."""
    cols = 0
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            hOut = kernel32.CreateFileW("CONOUT$", 0x80000000 | 0x40000000, 3, None, 3, 0, None)
            if hOut != -1:
                class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
                    _fields_ = [
                        ('dwSize_X', ctypes.c_short), ('dwSize_Y', ctypes.c_short),
                        ('dwCursorPosition_X', ctypes.c_short), ('dwCursorPosition_Y', ctypes.c_short),
                        ('wAttributes', ctypes.c_ushort),
                        ('srWindow_Left', ctypes.c_short), ('srWindow_Top', ctypes.c_short),
                        ('srWindow_Right', ctypes.c_short), ('srWindow_Bottom', ctypes.c_short),
                        ('dwMaximumWindowSize_X', ctypes.c_short), ('dwMaximumWindowSize_Y', ctypes.c_short),
                    ]
                csbi = CONSOLE_SCREEN_BUFFER_INFO()
                if kernel32.GetConsoleScreenBufferInfo(hOut, ctypes.byref(csbi)):
                    cols = csbi.srWindow_Right - csbi.srWindow_Left + 1
                kernel32.CloseHandle(hOut)
        except Exception:
            pass
    if not cols:
        cols = shutil.get_terminal_size(fallback=(100, 24)).columns
    return max(65, min(cols - 2, 130))


def pad_box_line(text, inner_width):
    """Pads text with spaces so it precisely fills the inner box width in display cells."""
    vlen = visible_len(text)
    if vlen > inner_width:
        clean = ""
        cur = 0
        for ch in ANSI_REGEX.sub('', text):
            cw = get_char_width(ch)
            if cur + cw > inner_width:
                break
            clean += ch
            cur += cw
        return clean + (" " * (inner_width - cur))
    return text + (" " * (inner_width - vlen))


class _WinLegacyColorStream:
    """Translates ANSI SGR color codes to Win32 SetConsoleTextAttribute for Windows 7/8."""
    ANSI_SPLIT = re.compile(r'(\x1b\[[0-9;?]*[a-zA-Z])')

    def __init__(self, stream, kernel32, handle):
        self._stream = stream
        self._k32 = kernel32
        self._handle = handle
        self._default_attr = 0x0007
        self._cur_attr = 0x0007
        self._fg_map = {
            30: 0x0000, 31: 0x0004, 32: 0x0002, 33: 0x0006,
            34: 0x0001, 35: 0x0005, 36: 0x0003, 37: 0x0007,
            90: 0x0008, 91: 0x000C, 92: 0x000A, 93: 0x000E,
            94: 0x0009, 95: 0x000D, 96: 0x000B, 97: 0x000F,
        }

    def _apply_sgr(self, seq):
        params = seq[2:-1]
        if not params:
            codes = [0]
        else:
            codes = [int(p) for p in params.split(';') if p.isdigit()]
        if not codes:
            codes = [0]
        attr = self._cur_attr
        for c in codes:
            if c == 0:
                attr = self._default_attr
            elif c == 1:
                attr |= 0x0008
            elif c == 2:
                attr &= ~0x0008
            elif c in self._fg_map:
                attr = (attr & ~0x000F) | self._fg_map[c]
            elif c == 39:
                attr = (attr & ~0x000F) | (self._default_attr & 0x000F)
        if attr != self._cur_attr:
            self._cur_attr = attr
            self._k32.SetConsoleTextAttribute(self._handle, attr)

    def _write_text(self, text):
        if not text:
            return
        try:
            import ctypes
            written = ctypes.c_ulong(0)
            ok = self._k32.WriteConsoleW(
                self._handle,
                ctypes.c_wchar_p(text),
                len(text),
                ctypes.byref(written),
                None
            )
            if ok:
                return
        except Exception:
            pass
        try:
            self._stream.write(text)
        except OSError:
            try:
                safe = text.encode("ascii", "replace").decode("ascii")
                self._stream.write(safe)
            except Exception:
                pass

    def write(self, data):
        if not data:
            return 0
        parts = self.ANSI_SPLIT.split(data)
        for part in parts:
            if not part:
                continue
            if part.startswith('\x1b['):
                if part.endswith('m'):
                    self.flush()
                    self._apply_sgr(part)
                # Strip other CSI sequences (cursor/clear) cleanly on legacy console
            else:
                self._write_text(part)
        return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def isatty(self):
        return self._stream.isatty()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def init_terminal():
    """Initializes terminal encoding, enables ANSI/Win7 colors, and maximizes window on Windows."""
    is_win7_or_8 = (sys.platform == "win32" and sys.getwindowsversion().major < 10)
    if not is_win7_or_8:
        try:
            if hasattr(sys.stdout, 'reconfigure'):
                sys.stdout.reconfigure(encoding='utf-8', errors='replace')
                sys.stderr.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32

            if not is_win7_or_8:
                # Ensure UTF-8 console codepage on Win10+ even if launched directly via .exe
                try:
                    kernel32.SetConsoleOutputCP(65001)
                    kernel32.SetConsoleCP(65001)
                except Exception:
                    pass

            # 1. Maximize console window (SW_MAXIMIZE = 3) so all text, tables and UI fit cleanly
            hwnd = kernel32.GetConsoleWindow()
            if hwnd:
                user32.ShowWindow(hwnd, 3)
                time.sleep(0.08)
            else:
                os.system("mode con: cols=120 lines=42 >nul 2>&1")

            # 2. Enable virtual terminal processing (VT100 / ANSI colors) on Win10+, or fallback to Win32 colors on Win7/8
            hOut = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_ulong()
            kernel32.GetConsoleMode(hOut, ctypes.byref(mode))
            # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            vt_ok = bool(kernel32.SetConsoleMode(hOut, mode.value | 0x0004))
            if (not vt_ok or is_win7_or_8) and not isinstance(sys.stdout, _WinLegacyColorStream):
                sys.stdout = _WinLegacyColorStream(sys.stdout, kernel32, hOut)

            # 3. Disable QuickEdit Mode on stdin so accidental mouse clicks don't freeze console output ("Выбрать ...")
            try:
                hIn = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
                in_mode = ctypes.c_ulong()
                if kernel32.GetConsoleMode(hIn, ctypes.byref(in_mode)):
                    # Clear ENABLE_QUICK_EDIT_MODE (0x0040), keep ENABLE_EXTENDED_FLAGS (0x0080)
                    kernel32.SetConsoleMode(hIn, (in_mode.value & ~0x0040) | 0x0080)
            except Exception:
                pass
        except Exception:
            pass


def clear_screen():
    """Clears the terminal screen smoothly."""
    if sys.platform == "win32":
        os.system("cls")
    else:
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()


_SAVED_POSIX_SIGS = {}


def set_console_close_enabled(enabled: bool):
    """Prevents accidental window/terminal close: disables [X] on Win32, ignores SIGHUP/SIGTERM on macOS/Linux."""
    if sys.platform != "win32":
        try:
            import signal
            if threading.current_thread() is not threading.main_thread():
                return
            for sig_name in ("SIGHUP", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is None:
                    continue
                if enabled:
                    if sig in _SAVED_POSIX_SIGS:
                        signal.signal(sig, _SAVED_POSIX_SIGS.pop(sig))
                else:
                    if sig not in _SAVED_POSIX_SIGS:
                        _SAVED_POSIX_SIGS[sig] = signal.getsignal(sig)
                    signal.signal(sig, signal.SIG_IGN)
        except Exception:
            pass
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return
        if enabled:
            user32.GetSystemMenu(hwnd, True)
        else:
            h_menu = user32.GetSystemMenu(hwnd, False)
            if h_menu:
                # SC_CLOSE = 0xF060, MF_BYCOMMAND = 0x0000
                user32.DeleteMenu(h_menu, 0xF060, 0x0000)
        user32.DrawMenuBar(hwnd)
    except Exception:
        pass


SIMULATION_MODE = False


def print_banner(W=None):
    """Renders the cyan hacker-style header banner adaptively to window width."""
    if W is None:
        W = get_terminal_width()
    inner = W - 2

    top = f"{C_CYAN}╔" + ("═" * inner) + f"╗{C_RESET}"
    bot = f"{C_CYAN}╚" + ("═" * inner) + f"╝{C_RESET}"

    t1 = "GEELY UNLOCK MASTER  v4.2.1"
    t2 = "Flyme Auto / Ecarx Service Terminal • EX5 EM-i / X80 / Universal"

    def center_line(text, color):
        v = visible_len(text)
        left = max(0, (inner - v) // 2)
        right = max(0, inner - v - left)
        return f"{C_CYAN}║{C_RESET}{' ' * left}{color}{text}{C_RESET}{' ' * right}{C_CYAN}║{C_RESET}"

    print(top)
    print(center_line(t1, C_WHITE))
    print(center_line(t2, C_GRAY))
    if SIMULATION_MODE:
        print(center_line("[ РЕЖИМ ТРЕНАЖЁРА — СИМУЛЯЦИЯ БЕЗ РЕАЛЬНОГО АВТО ]", f"{C_YELLOW}{C_BOLD}"))
    print(bot)


def print_banner_decrypt(W=None):
    """Short 0.3s hacker decrypt animation for the startup banner."""
    if not sys.stdout.isatty():
        print_banner(W)
        return
    import random
    if W is None:
        W = get_terminal_width()
    inner = W - 2
    target = "GEELY UNLOCK MASTER  v4.2.1"
    glyphs = "0123456789ABCDEF#$*+/"
    top = f"{C_CYAN}╔" + ("═" * inner) + f"╗{C_RESET}"
    bot = f"{C_CYAN}╚" + ("═" * inner) + f"╝{C_RESET}"
    t2 = "Flyme Auto / Ecarx Service Terminal • EX5 EM-i / X80 / Universal"

    def _c(text, color):
        v = visible_len(text)
        left = max(0, (inner - v) // 2)
        right = max(0, inner - v - left)
        return f"{C_CYAN}║{C_RESET}{' ' * left}{color}{text}{C_RESET}{' ' * right}{C_CYAN}║{C_RESET}"

    for step in range(7):
        reveal = int((step / 6.0) * len(target))
        cur = "".join(
            ch if (i < reveal or ch == " ") else random.choice(glyphs)
            for i, ch in enumerate(target)
        )
        lines = [top, _c(cur, C_WHITE), _c(t2, C_GRAY)]
        if SIMULATION_MODE:
            lines.append(_c("[ РЕЖИМ ТРЕНАЖЁРА — СИМУЛЯЦИЯ БЕЗ РЕАЛЬНОГО АВТО ]", f"{C_YELLOW}{C_BOLD}"))
        lines.append(bot)
        sys.stdout.write("\033[H" + "\n".join(lines) + "\n")
        sys.stdout.flush()
        if step < 6:
            time.sleep(0.045)


def render_diagnostic_card(state):
    """Renders the live diagnostic status card adaptively."""
    W = get_terminal_width()
    inner = W - 4

    t = state.last_test
    has_test = bool(t)
    t = t or {}

    from engine import mask_serial
    connected = t.get("connected", state.device_state == "connected")
    raw_serial = t.get("serial") or state.device_serial or ""
    serial = mask_serial(raw_serial) if raw_serial else "Не обнаружено"
    model = t.get("model") or ("Штатное ГУ Geely" if connected else "-")
    os_info = t.get("os_info") or t.get("firmware") or ("ОС Android" if connected else "-")

    if connected:
        adb_badge = f"{C_GREEN}[ АКТИВЕН ]{C_RESET}"
    elif t.get("state") == "multiple" or state.device_state == "multiple":
        adb_badge = f"{C_RED}[ НЕСКОЛЬКО УСТРОЙСТВ ]{C_RESET}"
        os_info = f"{C_YELLOW}Отключите лишние телефоны/планшеты!{C_RESET}"
    elif t.get("state") == "unauthorized":
        adb_badge = f"{C_YELLOW}[ ТРЕБУЕТ ДОПУСК ]{C_RESET}"
    else:
        adb_badge = f"{C_RED}[ НЕ ПОДКЛЮЧЕН ]{C_RESET}"

    if connected and has_test:
        p_desc = t.get("parrot_status_desc")
        if t.get("parrot_locked"):
            if p_desc == "hardcoded":
                parrot_badge = f"{C_RED}[ ВШИТА (СТАРАЯ) ]{C_RESET}"
            else:
                parrot_badge = f"{C_YELLOW}[ БЛОКИРУЕТ ]{C_RESET}"
        elif p_desc == "absent":
            parrot_badge = f"{C_GREEN}[ ОТСУТСТВУЕТ ]{C_RESET}"
        elif p_desc == "disabled":
            parrot_badge = f"{C_GREEN}[ ВЫКЛЮЧЕНА ]{C_RESET}"
        elif p_desc == "unknown":
            parrot_badge = f"{C_YELLOW}[ НЕ ПРОЧИТАНО ]{C_RESET}"
        else:
            parrot_badge = f"{C_GREEN}[ СНЯТА ]{C_RESET}"

        if t.get("verifier_active"):
            verifier_badge = f"{C_YELLOW}[ АКТИВЕН ]{C_RESET}"
        else:
            verifier_badge = f"{C_GREEN}[ ОТКЛЮЧЕН ]{C_RESET}"

        if t.get("toggle_installed"):
            toggle_badge = f"{C_GREEN}[ УСТАНОВЛЕН ]{C_RESET}"
        elif t.get("read_error"):
            toggle_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"
        else:
            toggle_badge = f"{C_YELLOW}[ НЕ УСТАНОВЛЕН ]{C_RESET}"

        s_stat = t.get("super_status", "")
        s_text = t.get("super_badge", "")
        if s_stat == "club93":
            super_badge = f"{C_RED}[ {s_text} ]{C_RESET}"
        elif s_stat == "risk_virgin":
            super_badge = f"{C_YELLOW}[ {s_text} ]{C_RESET}"
        elif s_stat in ("ok_220", "ok_ota"):
            super_badge = f"{C_GREEN}[ {s_text} ]{C_RESET}"
        else:
            super_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"

        si = t.get("super_info") or {}
        super_detail = ""
        if si.get("super_bytes", 0) > 0:
            gb = 1024 ** 3
            free_gb = si.get("free_bytes", 0) / gb
            scratch_gb = si.get("scratch_bytes", 0) / gb
            if s_stat == "club93":
                super_detail = f" {C_GRAY}• scratch ~{scratch_gb:.2f} ГБ, свободно ~{free_gb:.2f} ГБ (слот B пуст){C_RESET}"
            elif s_stat == "risk_virgin":
                super_detail = f" {C_GRAY}• слот B пуст, scratch нет (свободно ~{free_gb:.2f} ГБ){C_RESET}"
            elif si.get("has_scratch"):
                super_detail = f" {C_GRAY}• scratch ~{scratch_gb:.2f} ГБ, свободно ~{free_gb:.2f} ГБ{C_RESET}"
            else:
                super_detail = f" {C_GRAY}• оба слота заполнены (свободно ~{free_gb:.2f} ГБ){C_RESET}"
    elif connected:
        parrot_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"
        verifier_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"
        toggle_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"
        super_badge = f"{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}"
        super_detail = ""
        os_info = f"{C_GRAY}Нажмите [3] для теста{C_RESET}"
    else:
        parrot_badge = f"{C_GRAY}[ - ]{C_RESET}"
        verifier_badge = f"{C_GRAY}[ - ]{C_RESET}"
        toggle_badge = f"{C_GRAY}[ - ]{C_RESET}"
        super_badge = f"{C_GRAY}[ - ]{C_RESET}"
        super_detail = ""

    emu_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".emulator_state.json")
    emu_info = ""
    if os.path.isfile(emu_file):
        try:
            with open(emu_file, "r", encoding="utf-8") as f:
                ed = json.load(f)
            if ed.get("active") and time.time() - ed.get("timestamp", 0) < 15.0:
                emu_info = f"🧪 СТЕНД-ЭМУЛЯТОР: {ed.get('profile', '')}"
        except Exception:
            pass

    if emu_info:
        title_str = f"┌─ СТАТУС ({emu_info}) "
    else:
        title_str = "┌─ СТАТУС ПОДКЛЮЧЕНИЯ И ДИАГНОСТИКА "
    time_suffix = f" Обновлено: {time.strftime('%H:%M:%S')} ─┐"
    dash_count = max(2, W - visible_len(title_str) - visible_len(time_suffix))
    print(f"{C_CYAN}{title_str}{'─' * dash_count}{time_suffix}{C_RESET}")

    if W >= 74:
        # Two-column layout
        half = inner // 2
        col1_w = half
        col2_w = inner - half

        def fit_col(text, max_w):
            if visible_len(text) <= max_w:
                return text
            plain = ANSI_REGEX.sub('', text)
            if len(plain) > max_w - 1:
                plain = plain[:max(1, max_w - 4)] + "..."
            return plain

        l1_c1 = fit_col(f"Связь ADB:     {adb_badge}", col1_w - 1)
        l1_c2 = fit_col(f"Серийник:    {C_WHITE}{serial}{C_RESET}", col2_w - 1)
        pad1 = " " * max(0, col1_w - visible_len(l1_c1))
        pad2 = " " * max(0, col2_w - visible_len(l1_c2))
        print(f"{C_CYAN}│{C_RESET} {l1_c1}{pad1}{l1_c2}{pad2} {C_CYAN}│{C_RESET}")

        l2_c1 = fit_col(f"Модель ГУ:     {C_WHITE}{model}{C_RESET}", col1_w - 1)
        l2_c2 = fit_col(f"ОС ГУ:       {C_CYAN}{os_info}{C_RESET}", col2_w - 1)
        pad1 = " " * max(0, col1_w - visible_len(l2_c1))
        pad2 = " " * max(0, col2_w - visible_len(l2_c2))
        print(f"{C_CYAN}│{C_RESET} {l2_c1}{pad1}{l2_c2}{pad2} {C_CYAN}│{C_RESET}")

        l3_c1 = fit_col(f"Защита Parrot: {parrot_badge}", col1_w - 1)
        l3_c2 = fit_col(f"Верификатор: {verifier_badge}", col2_w - 1)
        pad1 = " " * max(0, col1_w - visible_len(l3_c1))
        pad2 = " " * max(0, col2_w - visible_len(l3_c2))
        print(f"{C_CYAN}│{C_RESET} {l3_c1}{pad1}{l3_c2}{pad2} {C_CYAN}│{C_RESET}")

        if connected and has_test:
            l4_c1 = fit_col(f"SELinux:       {t.get('selinux_badge') or f'{C_GRAY}[ НЕ ПРОВЕРЕНО ]{C_RESET}'}", col1_w - 1)
            l4_c2 = fit_col(f"ADB-Toggle:  {toggle_badge}", col2_w - 1)
            pad1 = " " * max(0, col1_w - visible_len(l4_c1))
            pad2 = " " * max(0, col2_w - visible_len(l4_c2))
            print(f"{C_CYAN}│{C_RESET} {l4_c1}{pad1}{l4_c2}{pad2} {C_CYAN}│{C_RESET}")
        if connected and has_test and (t.get("maps_badge") or t.get("data_badge")):
            m_b = t.get("maps_badge") or f"{C_GRAY}нет данных{C_RESET}"
            d_b = t.get("data_badge") or f"{C_GRAY}нет данных{C_RESET}"
            l5_c1 = fit_col(f"Карты /maps:   {m_b}", col1_w - 1)
            l5_c2 = fit_col(f"Данные /data: {d_b}", col2_w - 1)
            pad1 = " " * max(0, col1_w - visible_len(l5_c1))
            pad2 = " " * max(0, col2_w - visible_len(l5_c2))
            print(f"{C_CYAN}│{C_RESET} {l5_c1}{pad1}{l5_c2}{pad2} {C_CYAN}│{C_RESET}")
        if connected and has_test and t.get("super_badge"):
            p_sup = pad_box_line(f"Память super:  {super_badge}{super_detail}", inner)
            print(f"{C_CYAN}│{C_RESET} {p_sup} {C_CYAN}│{C_RESET}")
        gmc_stat = t.get("gmc_status", "none") if (connected and has_test) else "none"
        if gmc_stat == "installed":
            p_gmc = pad_box_line(f"Прошивка GMC:  {C_YELLOW}[ УСТАНОВЛЕНА (com.logstas.myregion) ]{C_RESET}", inner)
            print(f"{C_CYAN}│{C_RESET} {p_gmc} {C_CYAN}│{C_RESET}")
        elif gmc_stat == "traces":
            gmc_list = ", ".join((t.get("gmc_packages") or [])[:3])
            p_gmc = pad_box_line(f"Прошивка GMC:  {C_YELLOW}[ СЛЕДЫ: {gmc_list} ]{C_RESET}", inner)
            print(f"{C_CYAN}│{C_RESET} {p_gmc} {C_CYAN}│{C_RESET}")
    else:
        # Stacked layout for compact terminal
        def print_single(text):
            p = pad_box_line(text, inner)
            print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

        print_single(f"Связь ADB:     {adb_badge}")
        print_single(f"Серийник:      {C_WHITE}{serial}{C_RESET}")
        print_single(f"Модель ГУ:     {C_WHITE}{model}{C_RESET}")
        print_single(f"ОС ГУ:         {C_CYAN}{os_info}{C_RESET}")
        print_single(f"Защита Parrot: {parrot_badge}")
        print_single(f"Верификатор:   {verifier_badge}")
        if connected and has_test:
            if t.get("selinux_badge"):
                print_single(f"SELinux/Сборка: {t['selinux_badge']}")
            print_single(f"ADB-Toggle:    {toggle_badge}")
        if connected and has_test and t.get("maps_badge"):
            print_single(f"Карты /maps:   {t['maps_badge']}")
        if connected and has_test and t.get("data_badge"):
            print_single(f"Данные /data:  {t['data_badge']}")
        if connected and has_test and t.get("super_badge"):
            print_single(f"Память super:  {super_badge}{super_detail}")
        gmc_stat = t.get("gmc_status", "none") if (connected and has_test) else "none"
        if gmc_stat == "installed":
            print_single(f"Прошивка GMC:  {C_YELLOW}[ УСТАНОВЛЕНА ]{C_RESET}")
        elif gmc_stat == "traces":
            print_single(f"Прошивка GMC:  {C_YELLOW}[ СЛЕДЫ ]{C_RESET}")

    # Verdict line (1-glance answer: can I proceed?)
    if t.get("state") == "multiple" or state.device_state == "multiple":
        verdict_line = f"ВЕРДИКТ: {C_RED}Подключено несколько устройств — отключите телефон/планшет.{C_RESET}"
    elif not connected:
        verdict_line = f"ВЕРДИКТ: {C_YELLOW}Связи нет — подключите кабель (или откройте ADB через [1]).{C_RESET}"
    elif not has_test:
        verdict_line = f"ВЕРДИКТ: {C_CYAN}ГУ на связи — нажмите [3] для проверки состояния.{C_RESET}"
    elif t.get("read_error"):
        verdict_line = f"ВЕРДИКТ: {C_RED}Ошибка чтения ADB — проверьте кабель и повторите [3].{C_RESET}"
    elif t.get("super_status") == "risk_virgin":
        if t.get("parrot_status_desc") == "hardcoded":
            verdict_line = f"ВЕРДИКТ: {C_YELLOW}Parrot блокирует — сначала обновитесь ([F] или ОД 2.2.0+).{C_RESET}"
        elif t.get("parrot_status_desc") == "locked":
            verdict_line = f"ВЕРДИКТ: {C_YELLOW}Parrot блокирует APK — сначала обновитесь у ОД (2.2.0 / 2.2.0.1).{C_RESET}"
        else:
            verdict_line = f"ВЕРДИКТ: {C_YELLOW}Только базовый ГТ / APK — remount заблокирован (слот B пустой).{C_RESET}"
    elif t.get("needs_unlock"):
        verdict_line = f"ВЕРДИКТ: {C_CYAN}Нужна разблокировка — нажмите Enter / [1].{C_RESET}"
    elif t.get("parrot_status_desc") == "hardcoded":
        verdict_line = f"ВЕРДИКТ: {C_GREEN}Всё готово — можно открывать GeelyTune [1] или Parrot Trust [2].{C_RESET}"
    else:
        verdict_line = f"ВЕРДИКТ: {C_GREEN}Всё готово — можно открывать GeelyTune или магазин.{C_RESET}"

    # 4-stage transparent Roadmap
    prot_ok = connected and has_test and ((not t.get("parrot_locked")) or t.get("parrot_status_desc") == "hardcoded") and (not t.get("verifier_active"))
    tog_ok = connected and has_test and bool(t.get("toggle_installed"))
    all_ok = connected and has_test and (not t.get("needs_unlock", True))
    s1 = f"{C_GREEN}[+] USB/ADB{C_RESET}" if connected else f"{C_YELLOW}[●] USB/ADB{C_RESET}"
    s2 = f"{C_GREEN}[+] Снятие защиты{C_RESET}" if prot_ok else (f"{C_YELLOW}[●] Снятие защиты{C_RESET}" if connected else f"{C_GRAY}[ ] Снятие защиты{C_RESET}")
    s3 = f"{C_GREEN}[+] ADB-Toggle{C_RESET}" if tog_ok else (f"{C_YELLOW}[●] ADB-Toggle{C_RESET}" if prot_ok else f"{C_GRAY}[ ] ADB-Toggle{C_RESET}")
    s4 = f"{C_GREEN}[+] Готово{C_RESET}" if all_ok else f"{C_GRAY}[ ] Готово{C_RESET}"
    roadmap_line = f"Этап: {s1} -> {s2} -> {s3} -> {s4}"
    print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")
    p_vd = pad_box_line(verdict_line, inner)
    print(f"{C_CYAN}│{C_RESET} {p_vd} {C_CYAN}│{C_RESET}")
    p_rm = pad_box_line(roadmap_line, inner)
    print(f"{C_CYAN}│{C_RESET} {p_rm} {C_CYAN}│{C_RESET}")

    print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)


def render_menu(state, classic_mode=False):
    """Renders the smart hybrid action menu (or classic manual menu)."""
    W = get_terminal_width()
    inner = W - 4

    t = state.last_test or {}
    connected = t.get("connected", state.device_state == "connected")
    needs_unlock = t.get("needs_unlock", True)
    p_desc = t.get("parrot_status_desc", "")
    is_213 = (p_desc == "hardcoded")
    is_virgin = (t.get("super_status") == "risk_virgin")

    if connected and is_virgin:
        title_str = "┌─ УМНОЕ МЕНЮ (ADB ОТКРЫТ • СЛОТ B ПУСТ — REMOUNT ЗАБЛОКИРОВАН) "
    elif connected and needs_unlock:
        title_str = "┌─ УМНОЕ МЕНЮ (ADB НА СВЯЗИ — ТРЕБУЕТСЯ РАЗБЛОКИРОВКА) "
    elif connected:
        title_str = "┌─ УМНОЕ МЕНЮ (ГУ ПОЛНОСТЬЮ ГОТОВО!) "
    else:
        title_str = "┌─ УМНОЕ МЕНЮ (АВТОМОБИЛЬ НЕ ПОДКЛЮЧЁН) "
    dash_count = max(2, W - visible_len(title_str) - 1)
    print(f"{C_CYAN}{title_str}{'─' * dash_count}┐{C_RESET}")

    def print_menu_item(text):
        p = pad_box_line(text, inner)
        print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    sound_badge = f"{C_GREEN}[ВКЛ]{C_RESET}" if is_sound_enabled() else f"{C_GRAY}[ВЫКЛ]{C_RESET}"
    help_badge = f"{C_GREEN}[ВКЛ]{C_RESET}" if is_startup_help_enabled() else f"{C_GRAY}[ВЫКЛ]{C_RESET}"

    if connected and is_virgin:
        parrot_blocks = (p_desc in ("hardcoded", "locked"))
        print_menu_item(f"{C_YELLOW}{C_BOLD}[!] Слот B пустой (0 ГБ): remount заблокирован во избежание «клуба 93%».{C_RESET}")
        if parrot_blocks:
            if is_213:
                print_menu_item(f"    {C_WHITE}Parrot блокирует APK. Сначала обновитесь с флешки (2.1.4.2) или у ОД (2.2.0+)!{C_RESET}")
            else:
                print_menu_item(f"    {C_WHITE}Parrot блокирует APK/ГТ без remount. Сначала обновитесь у ОД (2.2.0 / 2.2.0.1)!{C_RESET}")
            if not t.get("toggle_installed"):
                print_menu_item(f"    {C_YELLOW}ADB-Toggle не стоит — НЕ выключайте ADB (проверка: флешка в USB не видна).{C_RESET}")
            print_menu_item(f"{C_GREEN}{C_BOLD}[Enter / 1] Проверить статус ГУ (Диагностика){C_RESET}")
            print_menu_item(f"{C_WHITE}[2]{C_RESET} Перезапустить службу ADB / переподключить USB")
        else:
            print_menu_item(f"    {C_WHITE}Ставьте только базовый GeelyTune / APK (БЕЗ Нижней панели и GMB до обновы!).{C_RESET}")
            if not t.get("toggle_installed"):
                print_menu_item(f"    {C_YELLOW}ADB-Toggle не стоит — перед ОД проверьте флешкой, что ADB включён.{C_RESET}")
            print_menu_item(f"{C_GREEN}{C_BOLD}[Enter / 1] Открыть GeelyTune в браузере (только сам ГТ, без панели/GMB){C_RESET}")
            if not t.get("verifier_active"):
                print_menu_item(f"{C_CYAN}[2] Открыть магазин EX5 Apps (установка обычных APK){C_RESET}")
                print_menu_item(f"{C_WHITE}[3]{C_RESET} Проверить статус ГУ (Диагностика)")
                print_menu_item(f"{C_WHITE}[4]{C_RESET} Перезапустить службу ADB")
            else:
                print_menu_item(f"{C_WHITE}[2]{C_RESET} Проверить статус ГУ (Диагностика)")
                print_menu_item(f"{C_WHITE}[3]{C_RESET} Перезапустить службу ADB")
        if t.get("eligible_fw2142"):
            print_menu_item(f"{C_CYAN}{C_BOLD}[F] Подготовка флешки с 2.1.4.2 (ссылка + пароль + проверка SHA256){C_RESET}")
        print_menu_item(f"[S] Звук: {sound_badge}  |  [N] Автосправка: {help_badge}  |  [D] Диагностика  |  [?] Справка  |  {C_GRAY}[0] Выход{C_RESET}")
    elif connected and needs_unlock:
        print_menu_item(f"{C_GREEN}{C_BOLD}[Enter / 1] Завершить настройку автоматически (Снять защиту + Поставить ADB-Toggle){C_RESET}")
        print_menu_item(f"{C_WHITE}[2]{C_RESET} Проверить статус ГУ (Диагностика связи и блокировок)")
        print_menu_item(f"{C_WHITE}[3]{C_RESET} Перезапустить службу ADB / переподключить USB")
        if is_213:
            print_menu_item(f"{C_YELLOW}{C_BOLD}[T] Установить APK через Parrot Trust (для 2.1.3.x){C_RESET}")
        print_menu_item(f"[S] Звук: {sound_badge}  |  [N] Автосправка: {help_badge}  |  [D] Диагностика  |  [?] Справка  |  {C_GRAY}[0] Выход{C_RESET}")
    elif connected:
        print_menu_item(f"{C_GREEN}{C_BOLD}[Enter / 1] Открыть GeelyTune в браузере (компоненты и помощник ГУ){C_RESET}")
        if is_213:
            print_menu_item(f"{C_YELLOW}{C_BOLD}[2] Установить APK через Parrot Trust (для 2.1.3.x){C_RESET}")
        else:
            print_menu_item(f"{C_CYAN}{C_BOLD}[2] Открыть магазин EX5 Apps (очередь галочками и автоустановка){C_RESET}")
        print_menu_item(f"{C_WHITE}[3]{C_RESET} Проверить статус ГУ (Диагностика связи и блокировок)")
        print_menu_item(f"{C_WHITE}[4]{C_RESET} Перезапустить службу ADB")
        print_menu_item(f"[S] Звук: {sound_badge}  |  [N] Автосправка: {help_badge}  |  [D] Диагностика  |  [?] Справка  |  {C_GRAY}[0] Выход{C_RESET}")
    else:
        print_menu_item(f"{C_GREEN}{C_BOLD}[1] Делаю впервые — порт закрыт с завода (Перемычка + Сброс + Настройка){C_RESET}")
        print_menu_item(f"{C_YELLOW}{C_BOLD}[2] ADB уже открывал раньше / после дилера — найти USB (Жду кабель){C_RESET}")
        print_menu_item(f"    {C_GRAY}(Проверьте, что в Toggle/ГТ не включён режим «Накопитель/Флешка»){C_RESET}")
        print_menu_item(f"{C_WHITE}[3]{C_RESET} Перезапустить службу ADB и поискать машину снова")
        print_menu_item(f"{C_WHITE}[4]{C_RESET} Открыть магазин EX5 Apps {C_GRAY}(просмотр каталога / подготовка очереди){C_RESET}")
        print_menu_item(f"[S] Звук: {sound_badge}  |  [N] Автосправка: {help_badge}  |  [?] Справка  |  {C_GRAY}[0] Выход{C_RESET}")

    print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)


def render_recent_logs(state, count=5):
    """Prints recent log entries with responsive multi-line word-wrapping."""
    W = get_terminal_width()
    inner = W - 4

    title_str = "┌─ ЖУРНАЛ СООБЩЕНИЙ "
    dash_count = max(2, W - visible_len(title_str) - 1)
    print(f"{C_CYAN}{title_str}{'─' * dash_count}┐{C_RESET}")

    recent = state.logs[-count:] if state.logs else []
    if not recent:
        p = pad_box_line(f"{C_GRAY}Журнал пуст. Выберите действие в меню выше.{C_RESET}", inner)
        print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")
    else:
        for entry in recent:
            level = entry.get("level", "info")
            color = {
                "cmd": C_CYAN,
                "success": C_GREEN,
                "warning": C_YELLOW,
                "error": C_RED,
                "info": C_WHITE
            }.get(level, C_WHITE)
            
            raw_text = entry.get("formatted", entry.get("text", ""))
            clean_text = ANSI_REGEX.sub('', raw_text)

            # Responsive word wrapping inside box
            wrapped_lines = textwrap.wrap(clean_text, width=inner, subsequent_indent="   ")
            for sub_line in wrapped_lines:
                colored_sub = f"{color}{sub_line}{C_RESET}"
                p = pad_box_line(colored_sub, inner)
                print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)


def print_error_card(err):
    """Renders a structured, clear diagnostic error card with actionable advice."""
    W = get_terminal_width()
    inner = W - 4

    title_str = "┌─ ДИАГНОСТИКА И ПРИЧИНА СБОЯ "
    dash_count = max(2, W - visible_len(title_str) - 1)
    print(f"\n{C_RED}{title_str}{'─' * dash_count}┐{C_RESET}")

    def print_line(styled_text):
        p = pad_box_line(styled_text, inner)
        print(f"{C_RED}│{C_RESET} {p} {C_RED}│{C_RESET}")

    def print_empty():
        print(f"{C_RED}│{C_RESET} {' ' * inner} {C_RED}│{C_RESET}")

    # Title
    title = err.get("title", "Сбой выполнения операции")
    print_line(f"{C_RED}{C_BOLD}[!] СБОЙ: {title}{C_RESET}")
    print(f"{C_RED}├{'─' * (W - 2)}┤{C_RESET}")

    # Reason
    reason = err.get("reason", "")
    if reason:
        print_line(f"{C_YELLOW}{C_BOLD}• Суть проблемы простыми словами:{C_RESET}")
        for r_line in textwrap.wrap(reason, width=inner - 4):
            print_line(f"  {r_line}")
        print_empty()

    # Steps
    steps = err.get("steps", [])
    if steps:
        print_line(f"{C_GREEN}{C_BOLD}• Что нужно сделать по шагам:{C_RESET}")
        for i, step in enumerate(steps, 1):
            wrapped = textwrap.wrap(f"{i}. {step}", width=inner - 4, subsequent_indent="   ")
            for s_line in wrapped:
                print_line(f"  {s_line}")
        print_empty()

    # Technical ADB details (if available and different from title and reason)
    raw = err.get("raw", "")
    if raw and raw != "blocked_club93_risk" and raw.strip() not in [title.strip(), reason.strip()]:
        print_line(f"{C_GRAY}• Технический код ошибки (для справки):{C_RESET}")
        clean_raw = ANSI_REGEX.sub('', str(raw)).strip()
        for raw_line in clean_raw.splitlines()[:2]:
            for w_r in textwrap.wrap(raw_line, width=inner - 4):
                print_line(f"  {C_GRAY}{w_r}{C_RESET}")

    print(f"{C_RED}└{'─' * (W - 2)}┘{C_RESET}")


def flush_input_buffer():
    """Discard any keypresses buffered while a background task/spinner was running."""
    try:
        if os.name == "nt":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            if sys.stdin.isatty():
                termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def _radar_bar(tick, width=12):
    """Return crisp hacker scanner bar like [..>>>.......]."""
    pos = tick % width
    cells = ["."] * width
    for off in range(3):
        cells[(pos + off) % width] = ">"
    return "[" + "".join(cells) + "]"


def _render_phase_panel(title, state, elapsed_sec, W, anim_tick=0):
    """Render sticky process status panel at the top of interactive tasks."""
    inner = max(36, W - 4)
    is_crit = getattr(state, "critical_section", False)
    if is_crit:
        col = f"{C_RED}{C_BOLD}" if (anim_tick % 4 < 2) else "\033[31m"
        hdr_txt = "ЗАПИСЬ В ПАМЯТЬ ГУ — НЕ ВЫКЛЮЧАТЬ ПИТАНИЕ!"
    else:
        col = C_CYAN
        hdr_txt = title.upper()
    hdr = f"┌─ {hdr_txt} "
    dashes = max(2, W - visible_len(hdr) - 1)
    print(f"{col}{hdr}{'─' * dashes}┐{C_RESET}")

    mins, secs = divmod(int(max(0, elapsed_sec)), 60)
    phase_msg = state.status_message or title
    eta_hint = "Обычно ~40–60 секунд (при ребуте экран гаснет — это норма)" if is_crit else "Нажмите Ctrl+C для отмены"
    p1 = pad_box_line(f"Фаза:   {C_WHITE}{phase_msg}{C_RESET}", inner)
    p2 = pad_box_line(f"Время:  {C_CYAN}{mins}:{secs:02d}{C_RESET}   |   {C_GRAY}{eta_hint}{C_RESET}", inner)
    print(f"{col}│{C_RESET} {p1} {col}│{C_RESET}")
    print(f"{col}│{C_RESET} {p2} {col}│{C_RESET}")
    if is_crit:
        p3 = pad_box_line(f"{C_RED}{C_BOLD}Важно:  НЕ выключайте питание авто и НЕ выдёргивайте USB-кабель!{C_RESET}", inner)
        print(f"{col}│{C_RESET} {p3} {col}│{C_RESET}")
    print(f"{col}└{'─' * (W - 2)}┘{C_RESET}\n")


def _startup_help_marker_path():
    cfg_base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    marker_dir = os.path.join(cfg_base, "GeelyUnlock") if os.name == "nt" else os.path.join(os.path.expanduser("~"), ".config", "geely_unlock")
    return os.path.join(marker_dir, ".no_startup_help")


def is_startup_help_enabled():
    return not os.path.isfile(_startup_help_marker_path())


def set_startup_help_enabled(enabled):
    p = _startup_help_marker_path()
    try:
        if enabled:
            if os.path.isfile(p):
                os.remove(p)
        else:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write("disabled\n")
    except Exception:
        pass
    return is_startup_help_enabled()


def toggle_startup_help():
    return set_startup_help_enabled(not is_startup_help_enabled())


def prompt_first_run_help_choice():
    """Show clean centered bold prompt at startup with pulsing red border: Enter -> Help, Esc -> Actions, N -> Disable."""
    W = get_terminal_width()
    inner = max(36, W - 4)
    clear_screen()
    flush_input_buffer()

    def _draw_box(frame_col):
        import io
        buf = io.StringIO()
        old_out = sys.stdout
        sys.stdout = buf
        try:
            print_banner(W)
            print("\n" * 3)
            hdr_label = " СПРАВКА ПЕРЕД НАЧАЛОМ РАБОТЫ "
            total_dashes = max(4, W - 2 - len(hdr_label))
            d_left = total_dashes // 2
            d_right = total_dashes - d_left
            print(f"{frame_col}┌{'─' * d_left}{C_RED}{C_BOLD}{hdr_label}{C_RESET}{frame_col}{'─' * d_right}┐{C_RESET}")

            def center_row(text):
                vis = visible_len(text)
                left = max(0, (inner - vis) // 2)
                right = max(0, inner - vis - left)
                print(f"{frame_col}│{C_RESET} {' ' * left}{text}{' ' * right} {frame_col}│{C_RESET}")

            center_row("")
            center_row(f"{C_WHITE}{C_BOLD}ЧИТАЕМ СПРАВКУ ИЛИ ПЕРЕХОДИМ К ДЕЙСТВИЯМ?{C_RESET}")
            center_row("")
            center_row(f"{C_GREEN}{C_BOLD}[ Enter ] — Открыть подробную справку{C_RESET}")
            center_row(f"{C_YELLOW}{C_BOLD}[  Esc  ] — Перейти сразу к действиям{C_RESET}")
            center_row(f"{C_RED}{C_BOLD}[   N   ] — Не показывать это окно (можно вернуть в меню по [N]){C_RESET}")
            center_row("")
            center_row(f"{C_CYAN}{C_BOLD}Если всё пройдёт успешно — черкани в чат пару слов (машина, прошивка, отзыв)!{C_RESET}")
            center_row("")
            print(f"{frame_col}└{'─' * (W - 2)}┘{C_RESET}")
        finally:
            sys.stdout = old_out
        rendered = buf.getvalue().replace("\n", "\033[K\n")
        sys.stdout.write("\033[H" + rendered + "\033[K\033[J")
        sys.stdout.flush()

    if os.name == "nt":
        import msvcrt
        pulse = 0
        last_flip = 0.0
        while True:
            now = time.time()
            if now - last_flip >= 0.45:
                last_flip = now
                col = f"{C_RED}{C_BOLD}" if (pulse % 2 == 0) else "\033[31m"
                _draw_box(col)
                pulse += 1
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    return True
                if ch == "\x1b":
                    return False
                if ch.lower() in ("n", "т"):
                    set_startup_help_enabled(False)
                    return False
                if ch in ("\x00", "\xe0") and msvcrt.kbhit():
                    msvcrt.getwch()
            time.sleep(0.05)
    else:
        _draw_box(f"{C_RED}{C_BOLD}")
        ans = input(f"\n{C_CYAN}Нажмите Enter (Справка), 0 (К действиям) или N (Не показывать) > {C_RESET}").strip().lower()
        if ans in ("n", "т"):
            set_startup_help_enabled(False)
            return False
        return ans != "0"


def _wait_or_enter(seconds, label):
    """Wait up to `seconds` with live countdown, allowing instant skip on Enter."""
    flush_input_buffer()
    deadline = time.time() + seconds
    last_rem = -1
    while True:
        rem = int(max(0, deadline - time.time()) + 0.99)
        if rem != last_rem:
            last_rem = rem
            sys.stdout.write(f"\r{C_GRAY}{label} через {rem} сек (Enter — сразу)...   {C_RESET}")
            sys.stdout.flush()
        if time.time() >= deadline:
            break
        try:
            if os.name == "nt":
                import msvcrt
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\r", "\n"):
                        break
            else:
                import select
                if sys.stdin.isatty() and select.select([sys.stdin], [], [], 0)[0]:
                    sys.stdin.readline()
                    break
        except Exception:
            pass
        time.sleep(0.1)
    print()


def run_interactive_task(state, task_fn, title="Выполнение операции", auto_continue=False):
    """Runs a background task while streaming live logs and an animated spinner adaptively."""
    W = get_terminal_width()
    t0 = time.time()
    clear_screen()
    print_banner(W)
    _render_phase_panel(title, state, 0, W)

    prev_t = getattr(state, "_active_worker", None)
    if prev_t is not None and prev_t.is_alive():
        state.stop_worker = True
        prev_t.join(timeout=3.0)
        if prev_t.is_alive():
            state.set_error("Предыдущая операция ещё завершается", "Подождите пару секунд, пока завершится прерванная ADB-команда.")
            print_error_card(state.last_error_details)
            return

    if hasattr(state, "begin_job"):
        _, job_ev = state.begin_job()
    else:
        state.stop_worker = False
        job_ev = None
    state.status = "running"
    state.last_error_details = None
    state._in_interactive_task = True
    state._confirm_payload = None
    state._confirm_event = None
    worker_finished = threading.Event()
    play_sound("step")

    def runner():
        try:
            task_fn()
        except Exception as e:
            state.log(f"Исключение в процессе: {e}", "error")
            if state.status != "error":
                state.set_error("Ошибка выполнения операции", str(e), raw=repr(e))
        finally:
            worker_finished.set()

    t = threading.Thread(target=runner, daemon=True)
    state._active_worker = t
    t.start()

    spinner_frames = ["-", "\\", "|", "/"]
    idx = 0
    last_log_count = len(state.logs)
    start_log_idx = last_log_count
    last_phase_sig = (getattr(state, "critical_section", False), state.status_message)
    last_bucket = -1
    ctrl_c_notice = None
    ctrl_c_pressed = False
    last_crit_btn = False

    def _redraw_live_view(elapsed_s, frame_ch, anim_t):
        import io
        buf = io.StringIO()
        old_out = sys.stdout
        sys.stdout = buf
        try:
            print_banner(W)
            _render_phase_panel(title, state, elapsed_s, W, anim_tick=anim_t)
            recent_logs = state.logs[start_log_idx:][-6:]
            for entry in recent_logs:
                lvl = entry.get("level", "info")
                col = {"cmd": C_CYAN, "success": C_GREEN, "warning": C_YELLOW, "error": C_RED, "info": C_WHITE}.get(lvl, C_WHITE)
                raw_text = entry.get("formatted", entry.get("text", ""))
                clean_text = ANSI_REGEX.sub("", raw_text)
                for wl in textwrap.wrap(clean_text, width=max(40, W - 4), subsequent_indent="   "):
                    print(f" {col}{wl}{C_RESET}")
            mins_s, secs_s = divmod(int(max(0, elapsed_s)), 60)
            st_txt = (state.status_message or "")[:max(10, W - 24)]
            if ctrl_c_notice:
                n_col, n_txt = ctrl_c_notice
                print(f"\n {C_CYAN}[{frame_ch}] {mins_s}:{secs_s:02d}{C_RESET} {C_GRAY}{st_txt}{C_RESET}")
                print(f"\n {n_col}{n_txt}{C_RESET}")
            else:
                print(f"\n {C_CYAN}[{frame_ch}] {mins_s}:{secs_s:02d}{C_RESET} {C_GRAY}{st_txt}{C_RESET}", end="")
        finally:
            sys.stdout = old_out
        rendered = buf.getvalue().replace("\n", "\033[K\n")
        sys.stdout.write("\033[H" + rendered + "\033[K\033[J")
        sys.stdout.flush()

    try:
        while not worker_finished.is_set():
            try:
                elapsed_now = time.time() - t0
                cur_crit = bool(getattr(state, "critical_section", False))
                if cur_crit != last_crit_btn:
                    last_crit_btn = cur_crit
                    set_console_close_enabled(not cur_crit)
                cur_bucket = int(elapsed_now)
                cur_phase_sig = (getattr(state, "critical_section", False), state.status_message, ctrl_c_notice)
                current_len = len(state.logs)
                confirm_payload = getattr(state, "_confirm_payload", None)
                confirm_ev = getattr(state, "_confirm_event", None)

                if sys.stdout.isatty() and confirm_payload is None:
                    if cur_bucket != last_bucket or cur_phase_sig != last_phase_sig or current_len != last_log_count:
                        last_bucket = cur_bucket
                        last_phase_sig = cur_phase_sig
                        last_log_count = current_len
                        _redraw_live_view(elapsed_now, spinner_frames[idx % len(spinner_frames)], cur_bucket)
                    elif ctrl_c_notice is None:
                        sys.stdout.write(f"\r {C_CYAN}[{spinner_frames[idx % len(spinner_frames)]}]{C_RESET}")
                        sys.stdout.flush()
                else:
                    if current_len > last_log_count:
                        for entry in state.logs[last_log_count:current_len]:
                            lvl = entry.get("level", "info")
                            col = {"cmd": C_CYAN, "success": C_GREEN, "warning": C_YELLOW, "error": C_RED, "info": C_WHITE}.get(lvl, C_WHITE)
                            raw_text = entry.get("formatted", entry.get("text", ""))
                            clean_text = ANSI_REGEX.sub("", raw_text)
                            for wl in textwrap.wrap(clean_text, width=max(40, W - 4), subsequent_indent="   "):
                                print(f" {col}{wl}{C_RESET}")
                        last_log_count = current_len
                if confirm_payload is not None and confirm_ev is not None:
                    if sys.stdout.isatty():
                        sys.stdout.write("\r" + (" " * (W + 2)) + "\r")
                        sys.stdout.flush()
                    if len(confirm_payload) == 3:
                        c_title, c_lines, expected_ans = confirm_payload
                    else:
                        c_title, c_lines = confirm_payload
                        expected_ans = None
                    play_sound("step")

                    inner_box = max(36, W - 4)
                    hdr = f"┌─ ⛔ {c_title} "
                    dashes = max(2, W - visible_len(hdr) - 1)
                    print(f"\n{C_RED}{C_BOLD}{hdr}{'─' * dashes}┐{C_RESET}")
                    for ln in c_lines:
                        for wl in textwrap.wrap(ln, width=inner_box, subsequent_indent="  "):
                            p = pad_box_line(f"{C_WHITE}{wl}{C_RESET}", inner_box)
                            print(f"{C_RED}│{C_RESET} {p} {C_RED}│{C_RESET}")
                    print(f"{C_RED}├{'─' * (W - 2)}┤{C_RESET}")

                    if expected_ans:
                        q1 = pad_box_line(f"{C_GREEN}{C_BOLD}[Enter / 0] ОТМЕНА (безопасно — не трогать super/scratch){C_RESET}", inner_box)
                        q2 = pad_box_line(f"{C_YELLOW}Чтобы всё равно сделать remount, ответьте на вопрос:{C_RESET}", inner_box)
                        q3 = pad_box_line(f"{C_WHITE}Сколько ГБ сейчас заберёт scratch? (введите число из текста выше){C_RESET}", inner_box)
                        print(f"{C_RED}│{C_RESET} {q1} {C_RED}│{C_RESET}")
                        print(f"{C_RED}│{C_RESET} {q2} {C_RED}│{C_RESET}")
                        print(f"{C_RED}│{C_RESET} {q3} {C_RED}│{C_RESET}")
                        print(f"{C_RED}└{'─' * (W - 2)}┘{C_RESET}\n")
                        try:
                            ans = input(f" {C_CYAN}Введите число ГБ (или Enter для отмены) > {C_RESET}").strip()
                        except (KeyboardInterrupt, EOFError):
                            ans = ""
                        norm_ans = ans.replace(",", ".")
                        ok = (norm_ans == expected_ans)
                        if not ok and ans == "1":
                            print(f" {C_YELLOW}🛡️ Сработал предохранитель: нажатие «1» не подтверждает remount — отмена!{C_RESET}")
                        state._confirm_result = ok
                    else:
                        p1 = pad_box_line(f"{C_YELLOW}[1]{C_RESET} Продолжить и выполнить remount (риск понятен)", inner_box)
                        p0 = pad_box_line(f"{C_GREEN}[0]{C_RESET} Отмена — вернуться в меню (безопасно)", inner_box)
                        print(f"{C_RED}│{C_RESET} {p1} {C_RED}│{C_RESET}")
                        print(f"{C_RED}│{C_RESET} {p0} {C_RED}│{C_RESET}")
                        print(f"{C_RED}└{'─' * (W - 2)}┘{C_RESET}\n")
                        try:
                            ans = input(f" {C_CYAN}Ваш выбор [0/1] > {C_RESET}").strip()
                        except (KeyboardInterrupt, EOFError):
                            ans = "0"
                        state._confirm_result = (ans == "1")

                    state._confirm_payload = None
                    confirm_ev.set()
                    continue

                # Soft, musical sonar progress beacon every ~2.5 seconds (25 ticks * 0.1s)
                if idx > 0 and idx % 25 == 0:
                    play_sound("radar")

                idx += 1
                time.sleep(0.1)
            except KeyboardInterrupt:
                play_sound("step")
                ctrl_c_pressed = True
                if getattr(state, "critical_section", False):
                    msg_c = "[!] Идёт запись в память ГУ — прерывать нельзя! Ожидаю безопасного завершения..."
                    ctrl_c_notice = (C_RED, msg_c)
                    if not sys.stdout.isatty():
                        print(f"\n{C_RED}{msg_c}{C_RESET}")
                else:
                    state.stop_worker = True
                    if job_ev is not None:
                        job_ev.set()
                    msg_c = "[!] Запрошена отмена — ожидаю безопасного завершения текущей команды..."
                    ctrl_c_notice = (C_YELLOW, msg_c)
                    if not sys.stdout.isatty():
                        print(f"\n{C_YELLOW}{msg_c}{C_RESET}")
                last_bucket = -1

        if ctrl_c_pressed and state.status not in ("success", "error"):
            state.status = "cancelled"

        # Clear spinner line completely
        if sys.stdout.isatty():
            sys.stdout.write("\r" + (" " * (W + 2)) + "\r")
            sys.stdout.flush()

        # Print remaining logs
        current_len = len(state.logs)
        if current_len > last_log_count:
            for entry in state.logs[last_log_count:current_len]:
                lvl = entry.get("level", "info")
                col = {
                    "cmd": C_CYAN,
                    "success": C_GREEN,
                    "warning": C_YELLOW,
                    "error": C_RED,
                    "info": C_WHITE
                }.get(lvl, C_WHITE)

                raw_text = entry.get('formatted', entry.get('text', ''))
                clean_text = ANSI_REGEX.sub('', raw_text)
                for wrapped_line in textwrap.wrap(clean_text, width=max(40, W - 4), subsequent_indent="   "):
                    print(f" {col}{wrapped_line}{C_RESET}")

        if state.status == "success":
            play_sound("success")
            print(f"\n{C_GREEN}{C_BOLD}[OK] ОПЕРАЦИЯ УСПЕШНО ЗАВЕРШЕНА!{C_RESET}")
        elif state.status == "cancelled":
            play_sound("step")
            state.log("Операция отменена пользователем (память ГУ не тронута).", "warning")
            print(f"\n{C_YELLOW}{C_BOLD}[!] ОПЕРАЦИЯ ОТМЕНЕНА ПОЛЬЗОВАТЕЛЕМ (ПАМЯТЬ ГУ НЕ ТРОНУТА).{C_RESET}")
        elif state.status == "error":
            play_sound("error")
            err = getattr(state, "last_error_details", None)
            if err and err.get("raw") == "blocked_club93_risk":
                _wait_or_enter(7, "Переход в меню")
                return
            if err:
                print_error_card(err)
            else:
                title = state.status_message
                print(f"\n{C_RED}{C_BOLD}[!] ПРОИЗОШЛА ОШИБКА: {title}{C_RESET}")

    except KeyboardInterrupt:
        play_sound("step")
        if getattr(state, "critical_section", False):
            print(f"\n\n{C_RED}[!] Идёт запись в память ГУ — прерывать нельзя! Ожидаю безопасного завершения...{C_RESET}")
        else:
            state.stop_worker = True
            if job_ev is not None:
                job_ev.set()
            print(f"\n\n{C_YELLOW}[!] Запрошена отмена — ожидаю безопасного завершения текущей команды...{C_RESET}")
        while t.is_alive():
            try:
                t.join(timeout=0.2)
            except KeyboardInterrupt:
                if getattr(state, "critical_section", False):
                    print(f"{C_RED}[!] Операция записи ещё идёт — дождитесь окончания!{C_RESET}")
        if state.status not in ("success", "error"):
            state.status = "cancelled"
        if state.status == "cancelled":
            state.log("Операция прервана пользователем (Ctrl+C).", "warning")
    finally:
        set_console_close_enabled(True)
        state._in_interactive_task = False
        flush_input_buffer()

    if state.status == "success":
        _wait_or_enter(7, "Готово — переход далее")
        return

    if state.status == "cancelled":
        time.sleep(0.5)
        return

    print()
    try:
        input(f"{C_CYAN}Нажмите Enter для возврата в меню...{C_RESET}")
    except (KeyboardInterrupt, EOFError):
        pass


def render_firmware_version_table(W=None):
    """Renders the community firmware identification table."""
    if W is None:
        W = get_terminal_width()
    inner = W - 4

    t = "┌─ [МАСКА T1.0.0] КАК ОПРЕДЕЛИТЬ ПРОШИВКУ ДО РАЗБОРКИ "
    dash = max(2, W - visible_len(t) - 1)
    print(f"\n{C_CYAN}{t}{'─' * dash}┐{C_RESET}")

    def row(styled_text):
        p = pad_box_line(styled_text, inner)
        print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    def wrap_row(text, color=C_WHITE):
        clean = ANSI_REGEX.sub('', text)
        for wl in textwrap.wrap(clean, width=inner, subsequent_indent="  "):
            row(f"{color}{wl}{C_RESET}")

    wrap_row("В настройках ГУ везде пишется «T1.0.0», но точную ветку видно по строке сборки в «Настройки» и значкам:", C_WHITE)

    if W >= 102:
        c1, c2 = 16, 21
        c3 = inner - c1 - c2 - 6  # separators " | "
        sep_top = f"{C_CYAN}├{'─' * (c1 + 2)}┬{'─' * (c2 + 2)}┬{'─' * (c3 + 2)}┤{C_RESET}"
        sep_mid = f"{C_CYAN}├{'─' * (c1 + 2)}┼{'─' * (c2 + 2)}┼{'─' * (c3 + 2)}┤{C_RESET}"
        sep_bot = f"{C_CYAN}├{'─' * (c1 + 2)}┴{'─' * (c2 + 2)}┴{'─' * (c3 + 2)}┤{C_RESET}"

        def tbl_row(col1, col2, col3, col_color=C_WHITE):
            p1 = pad_box_line(f"{col_color}{col1}{C_RESET}", c1)
            p2 = pad_box_line(f"{C_WHITE}{col2}{C_RESET}", c2)
            p3 = pad_box_line(f"{col_color}{col3}{C_RESET}", c3)
            print(f"{C_CYAN}│{C_RESET} {p1} {C_CYAN}│{C_RESET} {p2} {C_CYAN}│{C_RESET} {p3} {C_CYAN}│{C_RESET}")

        print(sep_top)
        tbl_row("Версия", "В «Настройки» ГУ", "Перемычка, признаки и установка APK", C_CYAN + C_BOLD)
        print(sep_mid)
        tbl_row("2.1.3.1–2.1.3.2", "v26.02.12.4033", "Перемычка: ДА  | Нужен [T] Parrot Trust (ошибка в Wingus)", C_YELLOW)
        tbl_row("2.1.3.3–2.1.3.4", "V26.03.17.4060.RC6", "Перемычка: ДА  | Голосовой ок, [T] или app_verify (261323)", C_YELLOW)
        tbl_row("2.1.4", "v26.04.17.4200.RC7", "Перемычка: ДА  | Апрель/Май 2026", C_GREEN)
        tbl_row("2.1.4.1", "V26.05.11.4105.RC8", "Перемычка: ДА  | Появились иконки обогрева в нижнем баре", C_GREEN)
        tbl_row("2.1.4.2", "V26.06.16.4247.RC9", "Перемычка: ДА  | Магазин Wingus без проблем с сертиф.", C_GREEN)
        tbl_row("2.1.4.5–2.1.4.6", "v26.07.16.4445.RC10", "Перемычка: ДА  | Закрыто инж. меню через номеронабиратель", C_GREEN)
        tbl_row("2.2.0 (с 03.11)", "v26.09.20.4843.RC11", "Перемычка: НЕТ | Root и перемычка ЗАКРЫТЫ! (@eucsoft)", C_RED)
        print(sep_bot)
    else:
        print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")
        wrap_row("• 2.1.3.1–2.1.3.2 (v26.02.12.4033)     — Перемычка: ДА | Нужен [T] Parrot Trust", C_YELLOW)
        wrap_row("• 2.1.3.3–2.1.3.4 (V26.03.17.4060.RC6) — Перемычка: ДА | Голосовой ок, [T] / 261323", C_YELLOW)
        wrap_row("• 2.1.4           (v26.04.17.4200.RC7) — Перемычка: ДА | Апрель/Май 2026", C_GREEN)
        wrap_row("• 2.1.4.1         (V26.05.11.4105.RC8) — Перемычка: ДА | Иконки обогрева в баре", C_GREEN)
        wrap_row("• 2.1.4.2         (V26.06.16.4247.RC9) — Перемычка: ДА | Wingus без сертификата", C_GREEN)
        wrap_row("• 2.1.4.5–2.1.4.6 (v26.07.16.4445.RC10)— Перемычка: ДА | Закрыто инж. меню", C_GREEN)
        wrap_row("• 2.2.0           (v26.09.20.4843.RC11)— Перемычка: НЕТ! Закрыты root/перемычка (@eucsoft)", C_RED)
        print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")

    wrap_row("[!] ВАЖНО ДЛЯ BELGEE X80: на 2.2.0 (RC11) лимитер скорости есть на EX5 EM-i, но на Belgee X80 его НЕТ!", C_YELLOW)
    wrap_row("    Поэтому обязательно проверяйте строку v26.09.20.4843.RC11 в Настройках — на ней салон не разбирать!", C_RED)
    wrap_row("    Также на 2.2.0 добавили магазин и навигатор, но они могут пропадать из списка приложений.", C_GRAY)
    wrap_row("Таблица составлена по данным сообщества владельцев Geely EX5.", C_CYAN)
    print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)


def render_help_screen():
    """Renders a friendly, easy-to-understand explanation of what the program does with the car."""
    clear_screen()
    print_banner()
    W = get_terminal_width()
    inner = W - 4

    def box_title(title):
        t = f"┌─ {title} "
        dash = max(2, W - visible_len(t) - 1)
        print(f"\n{C_CYAN}{t}{'─' * dash}┐{C_RESET}")

    def box_line(text, color=C_WHITE):
        clean = ANSI_REGEX.sub('', text)
        for line in textwrap.wrap(clean, width=inner, subsequent_indent="  "):
            p = pad_box_line(f"{color}{line}{C_RESET}", inner)
            print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    def box_bottom():
        print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)

    box_title("[1] СУТЬ ПРОГРАММЫ: ЧТО МЫ ДЕЛАЕМ С МАШИНОЙ?")
    box_line("Экран мультимедиа Geely — это обычный Android-планшет. Но с завода он", C_WHITE)
    box_line("заперт в «бронированный сейф»:", C_WHITE)
    box_line(" 1. Разъём USB заблокирован: провод от ноутбука его не видит.", C_YELLOW)
    box_line(" 2. Свои приложения (Яндекс.Навигатор, YouTube) ставить нельзя — стоят 2 «охранника».", C_YELLOW)
    box_line(" 3. Любые временные изменения сбрасываются при перезапуске автомобиля.", C_YELLOW)
    box_line("Наша программа — это безопасный цифровой ключ, который всё настраивает.", C_GREEN)
    box_bottom()

    render_firmware_version_table(W)

    box_title("[!] В ЧЁМ РАЗНИЦА: ПУНКТ 1 ИЛИ ПУНКТ 2?")
    box_line("• Пункт [1] — Открыть ADB с нуля (порт закрыт с завода):", C_GREEN)
    box_line("  Если машина новая и ноутбук не видит ГУ по кабелю. Нужна перемычка и сброс ГУ.", C_WHITE)
    box_line("  Программа сама откроет постоянный ADB, снимет защиту и установит тумблер ADB-Toggle.", C_GREEN)
    box_line("  (Работает на прошивках до 2.2.0 — где нет «Лимита скорости» в меню).", C_CYAN)
    box_line("  Если слот B пустой (0 ГБ), программа сама заблокирует remount (защита от 93%):", C_YELLOW)
    box_line("  ADB уже открыт — можно обновиться с флешки (2.1.4.2) или у ОД (2.2.0).", C_YELLOW)
    box_line("• Пункт [2] — Снятие защиты после обновления у ОД (+ Тумблер ADB-Toggle):", C_YELLOW)
    box_line("  ВАЖНО: Пункт [2] НЕ открывает закрытый порт ADB! Он нужен, если провод УЖЕ видит ГУ", C_RED)
    box_line("  (открывали ранее, либо обновились у дилера с включенным ADB и стёрся тумблер).", C_WHITE)
    box_line("  Перемычка и сброс НЕ нужны: скрипт сам снимет все защиты и вернёт тумблер ADB-Toggle.", C_GREEN)
    box_bottom()

    print()
    try:
        input(f"{C_CYAN}Стр. 1/3 — Нажмите Enter, чтобы перейти далее (Шаги 1–3)...{C_RESET}")
    except (KeyboardInterrupt, EOFError):
        return
    clear_screen()
    print_banner()

    box_title("[ШАГ 1] ОТКРЫВАЕМ СЛУЖЕБНУЮ СВЯЗЬ (ADB)")
    box_line("• Зачем перемычка? Завод оставил для инженеров тайную лазейку. При замыкании", C_WHITE)
    box_line("  двух контактов планшет думает: «Я на сервисе, нужно приоткрыть сервисный порт».", C_WHITE)
    box_line("• Зачем сброс настроек? При сбросе к заводским настройкам (в меню авто)", C_WHITE)
    box_line("  планшет перезагружается и ровно на 20 секунд открывает служебное окно.", C_WHITE)
    box_line("• Что делает программа? Компьютер ловит эти 20 секунд и молниеносно отправляет", C_CYAN)
    box_line("  команду фиксации VHAL: «Включить постоянный ADB!». Планшет сохраняет флаг.", C_CYAN)
    box_line("  ВАЖНО: перемычку НЕ вынимаем до самого конца! Только ПОСЛЕ GeelyTune и компонентов", C_YELLOW)
    box_line("  выключаем питание через меню ГУ (ждём 1 мин до погасания экрана) и снимаем её.", C_GREEN)
    box_line("  (Питание авто при настройке включается кратковременным нажатием на тормоз).", C_WHITE)
    box_bottom()

    box_title("[ШАГ 2] УСЫПЛЯЕМ «ОХРАННИКОВ», ЗАПРЕЩАЮЩИХ УСТАНОВКУ")
    box_line("1. Охранник «Parrot» (Попугай) — проверка цифровой подписи завода Geely:", C_WHITE)
    box_line("   • На ранних 2.1.3.x выключателя нет — APK ставятся через [T] Parrot Trust (нужен remount).", C_YELLOW)
    box_line("   • На 2.1.4.1–2.1.4.4 программа меняет app_verify=false (для правки нужен remount).", C_CYAN)
    box_line("   • На 2.1.4.5+, 2.2.0 и GMC Parrot уже снят заводом — для обычных APK remount не нужен,", C_GREEN)
    box_line("     он требуется только ради Нижней панели, Медиамоста (GMB) и изоляции старых слоёв.", C_GREEN)
    box_line("     (Если второй слот пустой и едете на 2.2.0 — Нижнюю панель и GMB ставьте ПОСЛЕ обновы!)", C_YELLOW)
    box_line("2. Охранник «AutoInstallVerifier» — системный робот, блокирующий установку APK.", C_WHITE)
    box_line("   Программа отключает этого робота для всех профилей пользователей ГУ (без remount).", C_GREEN)
    box_bottom()

    box_title("[ШАГ 3] ТУМБЛЕР (ADB TOGGLE), КОМПОНЕНТЫ GEELYTUNE И ПРИЛОЖЕНИЯ")
    box_line("• На экран ГУ ставится тумблер ADB Toggle: в один клик можно переключать разъём", C_WHITE)
    box_line("  между обычной флешкой с музыкой и кабелем отладки.", C_WHITE)
    box_line("• Открывается GeelyTune для установки помощника ГУ и нужных компонентов.", C_CYAN)
    box_line("  На 2.1.3 при предупреждении нажмите на сайте «Разрешить GeelyTune на этой прошивке».", C_YELLOW)
    box_line("• Приложения на 2.1.4.5+ и 2.2.0 ставятся свободно с https://ex5app.wingie.ru/ (автор @wingus).", C_GREEN)
    box_line("  На ветке 2.1.3 магазин не поддерживает подпись — ставьте любые APK через пункт [T] в нашей программе.", C_YELLOW)
    box_bottom()

    print()
    try:
        input(f"{C_CYAN}Стр. 2/3 — Нажмите Enter, чтобы перейти далее (Клуб 93%, Памятка и Безопасность)...{C_RESET}")
    except (KeyboardInterrupt, EOFError):
        return
    clear_screen()
    print_banner()

    box_title("[КЛУБ 93% И REMOUNT] ПОЧЕМУ ПРОГРАММА ТОРМОЗИТ ПЕРЕД REMOUNT")
    box_line("• Вся память прошивки (super) — 22.5 ГБ. Внутри две «квартиры»: слот A и слот B.", C_WHITE)
    box_line("• При ПЕРВОМ adb remount Android автоматом отрезает под «кладовку» (scratch) ПОЛОВИНУ", C_YELLOW)
    box_line("  свободного места:", C_YELLOW)
    box_line("  - Нетронутая с завода 2.1.3.x (слот B пустой): свободно ~12.9 ГБ -> scratch ~6.5 ГБ.", C_RED)
    box_line("    Обновление 2.2.0 требует ~9.6 ГБ — у дилера на 93% не хватит места («клуб 93%»)!", C_RED)
    box_line("  - Машина уже обновлялась (оба слота заняты): свободно ~3.3 ГБ -> scratch ~1.6–1.7 ГБ.", C_GREEN)
    box_line("    Дилерское обновление 2.2.0 перезаписывает старый слот и проходит спокойно.", C_GREEN)
    box_line("• Сброс до заводских и удаление карт Европы (35–37 ГБ, отдельный раздел) НЕ помогают!", C_YELLOW)
    box_line("• Правильные маршруты при пустом слоте B: либо Пункт [1] (ОТМЕНИТЬ remount!) -> ОД 2.2.0 -> Пункт [2],", C_CYAN)
    box_line("  либо сначала обновиться с флешки до 2.1.4.2 -> потом полный анлок (scratch выйдет ~1.7 ГБ).", C_CYAN)
    box_line("• Нижняя панель и Медиамост (GMB) требуют remount! Пока слот B пустой (0 ГБ), ставьте", C_YELLOW)
    box_line("  только базовый GeelyTune / обычные APK, а Нижнюю панель и GMB — после флешки или 2.2.0.", C_YELLOW)
    box_line("  (Если машина уже обновлялась с флешки или у ОД до выдачи — оба слота заняты, можно сразу!)", C_GREEN)
    box_line("• Защита от дурака: если слот B пустой, программа ЖЁСТКО БЛОКИРУЕТ adb remount,", C_GREEN)
    box_line("  чтобы исключить попадание в «клуб 93%» (постоянный ADB при этом остаётся открытым!).", C_GREEN)
    box_bottom()

    box_title("[ПАМЯТКА] ПРАВИЛА ПОЕЗДКИ К ДИЛЕРУ И ОБНОВЛЕНИЯ ДО 2.2.0")
    box_line("1. НЕ делайте сброс до заводских без острой нужды (особенно если включён режим «Накопитель»)!", C_RED)
    box_line("   Перед сбросом/визитом к дилеру ОБЯЗАТЕЛЬНО оставьте «Отладку» в ГТ или «USB: ADB» в тогл!", C_YELLOW)
    box_line("   Проверка за 2 сек: воткните флешку в USB — если НЕ определяется, значит порт в режиме ADB.", C_CYAN)
    box_line("   Если при сбросе или прошивке на 2.2.0 порт переключён в «Накопитель» — ADB закроется навсегда!", C_RED)
    box_line("2. ПЕРЕД обновлением до 2.2.0 удалите компоненты GeelyTune (в меню GeelyTune).", C_YELLOW)
    box_line("   Это предотвратит конфликт старых оверлеев с новой прошивкой.", C_WHITE)
    box_line("3. Владельцам кастомных прошивок GMC:", C_YELLOW)
    box_line("   Обновляйтесь у авторов GMC или просите дилера удалить её, иначе слетит ADB.", C_WHITE)
    box_line("4. ПОСЛЕ обновления у дилера до 2.2.0 / GMC — СРАЗУ запустите Пункт [2] нашей программы!", C_GREEN)
    box_line("   Он отодвинет старые слои в scratch, снимет блокировки и заново установит тумблер ADB-Toggle.", C_GREEN)
    box_bottom()

    box_title("[БЕЗОПАСНОСТЬ] ЧТО С МАШИНОЙ И ПЛАНШЕТОМ?")
    box_line("• Мы НЕ трогаем прошивку двигателя, тормозов, рулевого управления или подушек.", C_WHITE)
    box_line("• Перед каждым remount программа проверяет lpdump/super (safe_remount) и не даст случайно", C_GREEN)
    box_line("  разрезать пустой второй слот. Ручной снос scratch в программу НЕ добавляется (риск кирпича).", C_GREEN)
    box_line("• Программа безопасна: она НИКОГДА не включает dm-verity обратно (этой команды здесь нет).", C_GREEN)
    box_line("  Предупреждение для вас: не вводите adb enable-verity вручную, через чужие скрипты или", C_RED)
    box_line("  по советам нейросетей — после любых правок ГУ это кирпич до старта USB (~$500)!", C_RED)
    box_line("• Системные разделы защищены: изменения накладываются через виртуальный слой (overlay).", C_WHITE)
    box_bottom()

    box_title("[ОБ АВТОРЕ СБОРКИ И ИСТОРИИ ПРОЕКТА (@leonkil318)]")
    box_line("• Сразу уточню: автором этих скриптов я не являюсь. В нашей ветке ADB за всё", C_WHITE)
    box_line("  время её существования накопилось немало скриптов и наработок. Я лишь собрал", C_WHITE)
    box_line("  их воедино, добавил встроенный ADB и обернул в удобную консольную оболочку.", C_WHITE)
    box_line("• Все сообщения об ошибках переведены на человеческий русский язык.", C_CYAN)
    box_line("• Программа завершается корректно через пункт [0] Меню или сочетанием клавиш Ctrl+C.", C_WHITE)
    box_line("• Если есть конструктивные предложения или замечания — пишите @leonkil318.", C_GREEN)
    box_bottom()

    print()
    try:
        input(f"{C_CYAN}Стр. 3/3 — Нажмите Enter для перехода в главное меню приложения...{C_RESET}")
    except (KeyboardInterrupt, EOFError):
        pass


def scroll_to_top():
    """Scrolls the Windows console viewport to the top (0, 0) so the first line is visible."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        hOut = kernel32.CreateFileW("CONOUT$", 0x80000000 | 0x40000000, 3, None, 3, 0, None)
        if hOut != -1:
            class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
                _fields_ = [
                    ('dwSize_X', ctypes.c_short), ('dwSize_Y', ctypes.c_short),
                    ('dwCursorPosition_X', ctypes.c_short), ('dwCursorPosition_Y', ctypes.c_short),
                    ('wAttributes', ctypes.c_ushort),
                    ('srWindow_Left', ctypes.c_short), ('srWindow_Top', ctypes.c_short),
                    ('srWindow_Right', ctypes.c_short), ('srWindow_Bottom', ctypes.c_short),
                    ('dwMaximumWindowSize_X', ctypes.c_short), ('dwMaximumWindowSize_Y', ctypes.c_short),
                ]
            class SMALL_RECT(ctypes.Structure):
                _fields_ = [('Left', ctypes.c_short), ('Top', ctypes.c_short),
                            ('Right', ctypes.c_short), ('Bottom', ctypes.c_short)]

            csbi = CONSOLE_SCREEN_BUFFER_INFO()
            if kernel32.GetConsoleScreenBufferInfo(hOut, ctypes.byref(csbi)):
                w = csbi.srWindow_Right - csbi.srWindow_Left
                h = csbi.srWindow_Bottom - csbi.srWindow_Top
                rect = SMALL_RECT(0, 0, w, h)
                kernel32.SetConsoleWindowInfo(hOut, True, ctypes.byref(rect))
            kernel32.CloseHandle(hOut)
    except Exception:
        pass


def render_author_disclaimer(W=None):
    """Renders author's note and disclaimer before program start with full original text and aligned borders."""
    if W is None:
        W = get_terminal_width()
    inner = W - 4

    def box_title(title):
        t = f"┌─ {title} "
        dash = max(2, W - visible_len(t) - 1)
        print(f"{C_CYAN}{t}{'─' * dash}┐{C_RESET}")

    def box_line(text, color=C_WHITE):
        clean = ANSI_REGEX.sub('', text)
        if not clean:
            p = " " * inner
            print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")
            return
        for line in textwrap.wrap(clean, width=inner, subsequent_indent="  "):
            p = pad_box_line(f"{color}{line}{C_RESET}", inner)
            print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    def box_bottom():
        print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)

    box_title("ВАЖНОЕ ОБРАЩЕНИЕ ОТ АВТОРА СБОРКИ (@leonkil318)")
    box_line("Сразу уточню: автором этих скриптов я не являюсь. В нашей ветке ADB за всё", C_WHITE)
    box_line("время её существования, по мере появления разных версий машин, накопилось", C_WHITE)
    box_line("немало различных скриптов и наработок. Я лишь собрал их воедино, добавил", C_WHITE)
    box_line("необходимые зависимости и сделал из этого удобный инструмент для тех, кто", C_WHITE)
    box_line("не хочет или не умеет самостоятельно разбираться в командной строке.", C_WHITE)
    box_line("", C_WHITE)
    box_line("По сути, я просто обернул штатные ADB-операции в понятную оболочку, а сообщения", C_CYAN)
    box_line("об ошибках, где это было необходимо, перевёл на человеческий русский язык,", C_CYAN)
    box_line("чтобы было понятно, что происходит и что делать дальше.", C_CYAN)
    box_line("", C_WHITE)
    box_line("Скрипт собирался со всеми необходимыми зависимостями — ничего дополнительно", C_WHITE)
    box_line("скачивать из интернета или устанавливать отдельно, в том числе ADB, не требуется.", C_WHITE)
    box_line("Никакого лишнего функционала вроде Fastboot там нет.", C_WHITE)
    box_line("", C_WHITE)
    box_line("Обкладывать его проверками на все возможные сценарии, включая закрытие CMD", C_YELLOW)
    box_line("крестиком, я не вижу смысла. Это консольное приложение, и способ его корректного", C_YELLOW)
    box_line("завершения был отдельно указан: только через пункт [0] Меню или Ctrl+C.", C_YELLOW)
    box_line("", C_WHITE)
    box_line("Скрипт свою задачу выполняет. Если не соблюдать указанный порядок работы,", C_WHITE)
    box_line("некорректное завершение процесса вполне ожидаемо. Это не означает, что сам", C_WHITE)
    box_line("инструмент нуждается в дополнительных проверках на все случаи жизни.", C_WHITE)
    box_line("", C_WHITE)
    box_line("Если есть конкретные предложения по улучшению или замечания по работе —", C_GREEN)
    box_line("пишите. Если они действительно имеют смысл, я доработаю.", C_GREEN)
    box_line("", C_WHITE)
    box_line("[!] ПРЕДУПРЕЖДЕНИЕ И ОТКАЗ ОТ ОТВЕТСТВЕННОСТИ (DISCLAIMER):", C_RED)
    box_line("Всё, что вы делаете со своим автомобилем, мультимедиа-системой и электронными", C_YELLOW)
    box_line("блоками, вы делаете ИСКЛЮЧИТЕЛЬНО НА СВОЙ СТРАХ И РИСК!", C_RED)
    box_line("Ни автор этой сборки (@leonkil318), ни авторы оригинальных скриптов не несут", C_YELLOW)
    box_line("никакой ответственности за возможные последствия: потерю заводской гарантии,", C_YELLOW)
    box_line("сбои в работе ГУ, зависания, окирпичивание («кирпич»), закрытие портов или", C_YELLOW)
    box_line("любой иной ущерб вашему имуществу. Если вы не уверены в своих действиях или", C_YELLOW)
    box_line("не понимаете, что делаете — немедленно закройте программу и обратитесь к специалистам.", C_YELLOW)
    box_bottom()
    scroll_to_top()


def render_exit_screen(seconds=2, force_feedback=False):
    """Displays exit screen: 10s unskippable red feedback prompt after real success, else quick 2s green exit."""
    clear_screen()
    W = get_terminal_width()
    inner = max(40, min(W - 4, 90))

    if force_feedback:
        frame_c = f"{C_RED}{C_BOLD}"
        banner_lines = [
            "",
            f"{C_RED}{C_BOLD}***  ОБРАТНАЯ СВЯЗЬ И ПОДДЕРЖКА  ***{C_RESET}",
            "",
            f"{C_WHITE}{C_BOLD}ЕСЛИ ВСЁ ПРОШЛО УСПЕШНО — ЧЕРКАНИ В ЧАТ ПАРУ СЛОВ:{C_RESET}",
            f"{C_CYAN}{C_BOLD}КАКАЯ МАШИНА, ПРОШИВКА И КАК ПРОШЛО.{C_RESET}",
            "",
            f"{C_YELLOW}{C_BOLD}ВАШИ ОТЗЫВЫ И БЛАГОДАРНОСТЬ В ЧАТЕ{C_RESET}",
            f"{C_RED}{C_BOLD}РЕАЛЬНО ПОМОГАЮТ РАЗВИВАТЬ УТИЛИТУ ДАЛЬШЕ!{C_RESET}",
            "",
            "Берегите себя и свой Geely! Спасибо за доверие и взаимное уважение!",
            "",
        ]
    else:
        frame_c = C_GREEN
        banner_lines = [
            "",
            "* * *   ПРИЯТНЫХ ПОЕЗДОК И УДАЧИ НА ДОРОГАХ!   * * *",
            "",
            "Берегите себя и свой Geely! Пусть каждая поездка приносит радость.",
            "Спасибо за доверие и взаимное уважение в сообществе!",
            "",
            f"До новых встреч на трассе! Закрытие через {seconds} сек (любая клавиша — сразу)...",
            ""
        ]

    # Vertical centering padding
    pad_top = max(1, (24 - len(banner_lines) - 5) // 2)
    sys.stdout.write("\n" * pad_top)

    # Horizontal centering of box
    margin = " " * max(0, (W - inner - 2) // 2)

    print(f"{margin}{frame_c}╔" + ("═" * inner) + f"╗{C_RESET}")
    for line in banner_lines:
        v = visible_len(line)
        left = max(0, (inner - v) // 2)
        right = max(0, inner - v - left)
        print(f"{margin}{frame_c}║{C_RESET}{' ' * left}{C_WHITE}{C_BOLD}{line}{C_RESET}{' ' * right}{frame_c}║{C_RESET}")
    print(f"{margin}{frame_c}╚" + ("═" * inner) + f"╝{C_RESET}\n")

    if force_feedback:
        set_console_close_enabled(False)
        try:
            for rem in range(int(seconds), 0, -1):
                msg = f"Закрытие окна через {rem} сек..."
                pad_m = " " * max(0, (W - len(msg)) // 2)
                sys.stdout.write(f"\r{pad_m}{C_RED}{C_BOLD}{msg}{C_RESET}   ")
                sys.stdout.flush()
                end_t = time.time() + 1.0
                while time.time() < end_t:
                    try:
                        if os.name == "nt":
                            import msvcrt
                            while msvcrt.kbhit():
                                msvcrt.getch()
                        time.sleep(0.1)
                    except KeyboardInterrupt:
                        pass
            sys.stdout.write("\n")
            sys.stdout.flush()
        finally:
            set_console_close_enabled(True)
    else:
        sys.stdout.flush()
        try:
            deadline = time.time() + seconds
            if os.name == "nt":
                import msvcrt
                while msvcrt.kbhit():
                    msvcrt.getch()
                while time.time() < deadline:
                    if msvcrt.kbhit():
                        msvcrt.getch()
                        break
                    time.sleep(0.05)
            else:
                time.sleep(seconds)
        except KeyboardInterrupt:
            pass


def render_browser_session_screen(url, site_name, is_geelytune=False):
    """Renders a clean, structured TUI screen for GeelyTune / EX5 Apps WebUSB browser sessions."""
    clear_screen()
    W = get_terminal_width()
    print_banner(W)
    inner = W - 4

    def box_top(title_text, color=C_CYAN):
        t_str = f"┌─ {title_text} "
        dash = max(2, W - visible_len(t_str) - 1)
        print(f"{color}{t_str}{'─' * dash}┐{C_RESET}")

    def box_row(text, border_color=C_CYAN):
        p = pad_box_line(text, inner)
        print(f"{border_color}│{C_RESET} {p} {border_color}│{C_RESET}")

    def box_wrap(text, color=C_WHITE, border_color=C_CYAN, indent=""):
        if not text:
            box_row("", border_color)
            return
        for wl in textwrap.wrap(text, width=max(30, inner - 2), subsequent_indent=indent):
            box_row(f"{color}{wl}{C_RESET}", border_color)

    def box_end(color=C_CYAN):
        print(f"{color}└{'─' * (W - 2)}┘{C_RESET}\n")

    # 1. USB Port status box
    box_top(f"ВЕБ-РЕЖИМ: {site_name.upper()}", C_GREEN)
    box_wrap("[OK] Служба ADB остановлена (adb kill-server выполнен автоматически).", C_GREEN, C_GREEN)
    box_wrap("[OK] USB-порт полностью свободен и передан браузеру (WebUSB).", C_GREEN, C_GREEN)
    box_wrap(f"Адрес: {url}", C_CYAN, C_GREEN)
    box_end(C_GREEN)

    # 2. Step-by-step instruction tailored to GeelyTune or EX5 Apps
    if is_geelytune:
        box_top("ИНСТРУКЦИЯ ПО УСТАНОВКЕ GEELYTUNE НА АВТОМОБИЛЬ", C_CYAN)
        box_wrap("1. Откройте сайт в браузере Chrome или Edge (Safari/Firefox не поддерживают WebUSB).", C_WHITE, C_CYAN, "   ")
        box_wrap("2. Включите автомобиль (если экран ГУ уснул — кратковременно нажмите педаль тормоза).", C_WHITE, C_CYAN, "   ")
        box_wrap("3. На странице нажмите синюю кнопку «Подключить автомобиль» и выберите ГУ в окне браузера.", C_CYAN + C_BOLD, C_CYAN, "   ")
        box_wrap("4. Установите помощник ГУ и нужные вам компоненты прямо из интерфейса сайта.", C_WHITE, C_CYAN, "   ")
        box_wrap("", C_WHITE, C_CYAN)
        box_wrap("Для ранних прошивок (< 2.1.4.5): при появлении красного окна нажмите на сайте «Разрешить GeelyTune на этой прошивке» -> «Попробовать снова».", C_YELLOW, C_CYAN, "   ")
        box_end(C_CYAN)

        box_top("ВАЖНОЕ ПРАВИЛО ПО ИЗВЛЕЧЕНИЮ ПЕРЕМЫЧКИ (ЕСЛИ ОТКРЫВАЛИ С НУЛЯ)", C_YELLOW)
        box_wrap("Если вы открывали ADB через пункт [1] — сервисная перемычка всё ещё остаётся в разъёме.", C_WHITE, C_YELLOW)
        box_wrap("ТОЛЬКО ПОСЛЕ установки GeelyTune и всех нужных компонентов:", C_GREEN + C_BOLD, C_YELLOW)
        box_wrap("  1) Выключите питание автомобиля через меню экрана ГУ («Выключить питание»).", C_WHITE, C_YELLOW, "     ")
        box_wrap("  2) Подождите 1 минуту до полного погасания экрана и обесточивания блоков.", C_WHITE, C_YELLOW, "     ")
        box_wrap("  3) Аккуратно извлеките перемычку из разъёма и соберите панель.", C_WHITE, C_YELLOW, "     ")
        box_end(C_YELLOW)
    else:
        box_top("ИНСТРУКЦИЯ ПО КАТАЛОГУ EX5 APPS (@WINGUS)", C_CYAN)
        box_wrap("1. Откройте сайт в браузере Chrome или Edge и нажмите кнопку подключения к авто.", C_WHITE, C_CYAN, "   ")
        box_wrap("2. Убедитесь, что питание автомобиля включено (при засыпании — нажмите педаль тормоза).", C_WHITE, C_CYAN, "   ")
        box_wrap("3. Выберите нужные приложения и устанавливайте их прямо из браузера.", C_WHITE, C_CYAN, "   ")
        box_wrap("", C_WHITE, C_CYAN)
        box_wrap("Для ранних прошивок (< 2.1.4.5): при ошибке подписи Parrot скачайте APK на ПК и установите его через пункт [T] нашего меню.", C_YELLOW, C_CYAN, "   ")
        box_end(C_CYAN)

    # 3. Return instructions
    box_top("ДАЛЬНЕЙШИЕ ДЕЙСТВИЯ", C_GRAY)
    box_wrap("1. Нажмите [1], чтобы открыть сайт в браузере (USB-порт уже свободен для WebUSB).", C_WHITE, C_GRAY)
    box_wrap("2. После завершения работы на сайте ЗАКРОЙТЕ вкладку браузера (или нажмите «Отключиться») и нажмите [2], чтобы вернуться в меню и перехватить ADB.", C_WHITE, C_GRAY)
    box_end(C_GRAY)
    scroll_to_top()


def render_diagnostic_menu(state):
    """Render read-only diagnostic mode menu."""
    clear_screen()
    W = get_terminal_width()
    inner = W - 4
    print_banner(W)
    render_diagnostic_card(state)

    title_str = "┌─ РЕЖИМ ДИАГНОСТИКИ (ТОЛЬКО ЧТЕНИЕ — В ГУ НИЧЕГО НЕ ЗАПИСЫВАЕТСЯ) "
    dash_count = max(2, W - visible_len(title_str) - 1)
    print(f"{C_GREEN}{title_str}{'─' * dash_count}┐{C_RESET}")

    def item(text):
        p = pad_box_line(text, inner)
        print(f"{C_GREEN}│{C_RESET} {p} {C_GREEN}│{C_RESET}")

    item(f"{C_CYAN}{C_BOLD}[1] Собрать обезличенный ZIP-отчёт для чата (GeelyDiag_Anon_*.zip){C_RESET}")
    item(f"    {C_GRAY}Без ПД: серийник, VIN, XDSN, IMEI, MAC и личные приложения НЕ собираются.{C_RESET}")
    item(f"{C_WHITE}[2] Инспектор системы и готовности к дилеру (слоты, память, чек-лист ОД){C_RESET}")
    item(f"{C_GRAY}[0 / Enter] Назад в главное меню{C_RESET}")
    print(f"{C_GREEN}└{'─' * (W - 2)}┘{C_RESET}")


def render_layers_inspector_view(res):
    """Render read-only super/vbmeta/scratch inspector + dealer readiness checklist."""
    clear_screen()
    W = get_terminal_width()
    inner = W - 4
    print_banner(W)

    title_str = "┌─ ИНСПЕКТОР СИСТЕМЫ И ГОТОВНОСТИ К ДИЛЕРУ (READ-ONLY) "
    dash_count = max(2, W - visible_len(title_str) - 1)
    print(f"{C_CYAN}{title_str}{'─' * dash_count}┐{C_RESET}")

    def row(text):
        p = pad_box_line(text, inner)
        print(f"{C_CYAN}│{C_RESET} {p} {C_CYAN}│{C_RESET}")

    if not res.get("ok"):
        row(f"{C_RED}[!] {res.get('error', 'Ошибка чтения')}{C_RESET}")
        print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
        if sys.stdout.isatty():
            time.sleep(0.02)
        return

    b = res.get("bootctl", {})

    def _slot_human(b_key, s_key):
        bv, sv = b.get(b_key), b.get(s_key)
        if bv == "0" and sv == "0":
            return f"{C_GREEN}рабочий (ОК){C_RESET}"
        if bv == "0":
            return f"{C_YELLOW}загружается (не подтверждён){C_RESET}"
        if bv or sv:
            return f"{C_GRAY}пустой / не грузится{C_RESET}"
        return f"{C_GRAY}нет данных{C_RESET}"

    def _vbmeta_human(vb):
        if not vb or not vb.get("ok"):
            return f"{C_GRAY}{vb.get('text', 'нет данных') if vb else 'нет данных'}{C_RESET}"
        fl = vb.get("flags", 0)
        if fl == 0:
            return f"{C_WHITE}штатная (заводская){C_RESET}"
        if fl == 1:
            return f"{C_GREEN}отключена (под правки){C_RESET}"
        return f"{C_YELLOW}отключена полностью{C_RESET}"

    ver_c = C_GREEN if res.get("veritymode") != "enforcing" else C_YELLOW
    sel_raw = res.get("selinux") or "?"
    sel_c = C_GREEN if sel_raw.lower() == "permissive" else C_RED
    sel_hint = "доступ открыт" if sel_raw.lower() == "permissive" else ("строгий запрет" if sel_raw.lower() == "enforcing" else "")
    sel_txt = f"{sel_c}{sel_raw}{C_RESET}" + (f" ({sel_hint})" if sel_hint else "")

    act_s = res.get("slot_suffix") or "?"
    oth_s = res.get("other_slot") or "?"
    act_fw = res.get("active_fw_human") or res.get("incremental") or "?"
    oth_fw = res.get("other_fw_human") or "?"
    row(f"Активная версия:  Слот {C_WHITE}{act_s}{C_RESET} — {C_CYAN}{act_fw}{C_RESET}   |   Предыдущая (слот {oth_s}): {C_WHITE}{oth_fw}{C_RESET}")
    row(f"Режим доступа:    SELinux — {sel_txt}   |   veritymode — {ver_c}{res.get('veritymode') or '?'}{C_RESET}")
    if res.get("root_ok"):
        merge_raw = (b.get("merge") or "").strip()
        merge_txt = f"{C_GREEN}нет{C_RESET}" if merge_raw in ("", "none") else f"{C_YELLOW}{merge_raw}{C_RESET}"
        row(f"Загрузка слотов:  Слот A — {_slot_human('b0', 's0')}  |  Слот B — {_slot_human('b1', 's1')}  |  OTA merge: {merge_txt}")
        row(f"Защита разделов (verity):  Слот A — {_vbmeta_human(res.get('vbmeta_a'))}  |  Слот B — {_vbmeta_human(res.get('vbmeta_b'))}")
        print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")
        if res.get("has_super"):
            row(f"Разметка super ({res['super_gb']:.2f} GiB): Слот A={res['slot_a_gb']:.2f}G  |  Слот B={res['slot_b_gb']:.2f}G  |  scratch={res['scratch_gb']:.2f}G  |  свободно={res['free_gb']:.2f}G")
        else:
            row(f"{C_YELLOW}Разметка super: нет данных lpdump{C_RESET}")
        mnt_txt = f"{C_GREEN}СМОНТИРОВАН{C_RESET}" if res.get("scratch_mounted") else f"{C_YELLOW}НЕ СМОНТИРОВАН{C_RESET}"
        row(f"Состояние /mnt/scratch: {mnt_txt}   |   Нижняя панель: {'ДА' if res.get('has_panel') else 'нет'}   |   Медиамост GMB: {'ДА' if res.get('has_gmb') else 'нет'}")
        if res.get("overlay_inc") or res.get("panel_from"):
            row(f"Оверлей build.prop: {res.get('overlay_inc') or '-'}   |   Панель собрана под: {res.get('panel_from') or '-'}")
        if res.get("old_dirs"):
            row(f"Архивы old-* в scratch: {', '.join(res['old_dirs'][:3])}")
    else:
        row(f"{C_YELLOW}[!] Нет прав adb root — разделы super/vbmeta/scratch недоступны.{C_RESET}")

    if res.get("warnings"):
        print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")
        for w in res["warnings"]:
            row(f"{C_YELLOW}[!] {w}{C_RESET}")

    print(f"{C_CYAN}├{'─' * (W - 2)}┤{C_RESET}")
    row(f"{C_WHITE}{C_BOLD}Чек-лист перед поездкой к дилеру (ОД):{C_RESET}")
    row(f"  {C_GREEN}[+]{C_RESET} ADB сейчас активен (перед визитом проверьте флешкой с музыкой — не должна определяться).")
    if res.get("has_panel") or res.get("has_gmb"):
        row(f"  {C_RED}[X]{C_RESET} В scratch остались компоненты GeelyTune (Панель/GMB) — удалите их в ГТ перед ОД!")
    else:
        row(f"  {C_GREEN}[+]{C_RESET} Компоненты GeelyTune (Панель/GMB) в scratch не обнаружены.")
    if res.get("scratch_gb", 0) > 4.0:
        row(f"  {C_RED}[X]{C_RESET} Крупный scratch ({res['scratch_gb']:.2f} GiB) — Клуб 93%: обнова 2.2.0 у ОД не влезет в super!")
    elif res.get("has_super") and res.get("slot_b_gb", 0) <= 0.01:
        row(f"  {C_YELLOW}[!]{C_RESET} Слот B пустой (0 ГБ) — не делайте remount и не ставьте Панель/GMB до обновления у ОД!")
    elif res.get("has_super"):
        row(f"  {C_GREEN}[+]{C_RESET} Разметка super в норме (scratch {res['scratch_gb']:.2f} GiB) — места под обновление 2.2.0 хватает.")

    print(f"{C_CYAN}└{'─' * (W - 2)}┘{C_RESET}")
    if sys.stdout.isatty():
        time.sleep(0.02)



