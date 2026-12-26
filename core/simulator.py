#!/usr/bin/env python3
"""
Встроенный учебный тренажёр (симуляция) для Geely Unlock Master.
Не содержит личных дампов; позволяет безопасно отработать все сценарии до похода в авто.
"""

import threading
import time
import uuid

from tui import (
    C_BOLD,
    C_CYAN,
    C_GRAY,
    C_GREEN,
    C_RED,
    C_RESET,
    C_WHITE,
    C_YELLOW,
    clear_screen,
    get_terminal_width,
    pad_box_line,
    print_banner,
    visible_len,
)


def safe_input(prompt, default=""):
    """Safe input handling EOF/Ctrl+C."""
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        return default


def make_lpdump(super_gb=21.0, slot_a_gb=9.0, slot_b_gb=0.0, scratch_gb=0.0):
    """Generate minimal valid lpdump output matching analyze_super_layout()."""
    gb = 1024 ** 3
    super_bytes = int(super_gb * gb)
    lines = [
        "Slot 0:",
        "Metadata version: 10.0",
        "Partition table:",
        "------------------------",
    ]
    sector = 2048

    def add_part(name, size_gb):
        nonlocal sector
        if size_gb <= 0:
            return
        sectors = int((size_gb * gb) // 512)
        end_s = sector + sectors - 1
        lines.extend([
            f"  Name: {name}",
            "  Group: default",
            "  Attributes: readonly",
            "  Extents:",
            f"    {sector} .. {end_s} linear super {sector}",
            "------------------------",
        ])
        sector = end_s + 1

    add_part("system_a", slot_a_gb)
    add_part("system_b", slot_b_gb)
    add_part("scratch", scratch_gb)

    lines.extend([
        "Block device table:",
        "------------------------",
        "  Partition name: super",
        f"  Size: {super_bytes} bytes",
        "------------------------",
    ])
    return "\n".join(lines)


# Профили отсортированы строго по возрастанию версии прошивки
BUILTIN_PROFILES = [
    {
        "name": "2.1.3.1 — Девственная с завода (ADB ЗАКРЫТ, перемычка, слот B пуст → после ADB появится [F])",
        "ver_tag": "2.1.3.1",
        "color": C_RED,
        "serial": "GEELY-2131-VIRGIN",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.260317 test-keys",
        "incremental": "260317",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": False,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.1.3.1 — Ранняя (тогл под user 10, ADB слетает после reboot, КЛУБ 93%)",
        "ver_tag": "2.1.3.1",
        "color": C_YELLOW,
        "serial": "GEELY-2131-TOGGLE",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.260317 test-keys",
        "incremental": "260317",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": False,
        "root_native": True,
        "root_forced": False,
        "verifier_active": False,
        "toggle_installed": True,
        "temporary_toggle_adb": True,
        "has_scratch": True,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 6.02,
    },
    {
        "name": "2.1.3.1 — Уже настроена (Parrot вшит, тогл стоит, КЛУБ 93%)",
        "ver_tag": "2.1.3.1",
        "color": C_YELLOW,
        "serial": "GEELY-2131-READY",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.260317 test-keys",
        "incremental": "260317",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": False,
        "toggle_installed": True,
        "temporary_toggle_adb": False,
        "has_scratch": True,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 6.02,
    },
    {
        "name": "2.1.3.4 — Заводская с завода (ADB ЗАКРЫТ, перемычка стоит, слот B пуст)",
        "ver_tag": "2.1.3.4",
        "color": C_RED,
        "serial": "GEELY-2134-VIRGIN",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.260922 test-keys",
        "incremental": "260922",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": False,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.1.3.4 — EX5 EM-i с ОТКРЫТЫМ ADB (слот B пуст — защита от «клуба 93%» и пасхалка [F])",
        "ver_tag": "2.1.3.4",
        "color": C_YELLOW,
        "serial": "GEELY-2134-OPEN",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.260922 test-keys",
        "incremental": "260922",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.1.3.4 — EX5 EV (e245_eu, слот B пуст — [F] должен быть СКРЫТ)",
        "ver_tag": "2.1.3.4",
        "color": C_YELLOW,
        "serial": "GEELY-2134-EV",
        "model": "Geely EX5 EV",
        "product_device": "antora1000_e245_eu",
        "display_id": "antora1000_e245_eu_car-userdebug 11 24.07.01.260922 test-keys",
        "incremental": "260922",
        "parrot_mode": "hardcoded",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.1.4.2 — Заводская (слот B пуст, app_verify=false — базовый ГТ/APK)",
        "ver_tag": "2.1.4.2",
        "color": C_CYAN,
        "serial": "GEELY-2142-VIRGIN",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.262130.262654 262654 test-keys",
        "incremental": "262654",
        "parrot_mode": "prop",
        "parrot_disabled": True,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": False,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.95,
        "slot_b_gb": 0.0,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.1.4.2 — После флешки (оба слота заполнены, remount безопасен)",
        "ver_tag": "2.1.4.2",
        "color": C_GREEN,
        "serial": "GEELY-2142-FLASH",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.262130.262654 262654 test-keys",
        "incremental": "262654",
        "parrot_mode": "prop",
        "parrot_disabled": False,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": True,
        "root_native": True,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": False,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.88,
        "slot_b_gb": 8.95,
        "scratch_gb": 0.0,
    },
    {
        "name": "2.2.0 — Сток после дилера (без GMC — подпись GMC НЕ должна появляться)",
        "ver_tag": "2.2.0",
        "color": C_GREEN,
        "serial": "GEELY-220-STOCK",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.263020.263924 263924 test-keys",
        "incremental": "263924",
        "parrot_mode": "absent",
        "parrot_disabled": True,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": False,
        "root_native": False,
        "root_forced": False,
        "verifier_active": True,
        "toggle_installed": False,
        "temporary_toggle_adb": False,
        "has_scratch": True,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.88,
        "slot_b_gb": 8.95,
        "scratch_gb": 1.58,
    },
    {
        "name": "2.2.0 — С установленной GMC (com.logstas.myregion — тест детектора GMC)",
        "ver_tag": "2.2.0",
        "color": C_GREEN,
        "serial": "GEELY-220-GMC",
        "model": "Geely EX5",
        "product_device": "antora1000_p145_eu",
        "display_id": "antora1000_p145_eu_car-userdebug 11 24.07.01.263020.263924 263924 test-keys",
        "incremental": "263924",
        "parrot_mode": "absent",
        "parrot_disabled": True,
        "veritymode": "disabled",
        "adb_open": True,
        "jumper_ok": False,
        "root_native": True,
        "root_forced": False,
        "verifier_active": False,
        "toggle_installed": True,
        "temporary_toggle_adb": False,
        "gmc_packages": ["com.logstas.myregion"],
        "has_scratch": True,
        "remount_needs_reboot": False,
        "super_gb": 21.0,
        "slot_a_gb": 8.88,
        "slot_b_gb": 8.95,
        "scratch_gb": 1.58,
    },
]


class EmulatorRig:
    """In-memory ADB simulator hooked into engine.run_adb."""

    def __init__(self, state):
        self.s = dict(state)
        self.s.setdefault("pems", {})
        self.s.setdefault("boot_id", str(uuid.uuid4()))
        self.s.setdefault("reboot_until", 0.0)
        if not self.s.get("lpdump_text"):
            self.s["lpdump_text"] = make_lpdump(
                self.s["super_gb"], self.s["slot_a_gb"], self.s["slot_b_gb"], self.s["scratch_gb"]
            )

    def simulate_flash_2142(self):
        """Simulate successful USB flash update to 2.1.4.2 (fills slot B, preserves ADB)."""
        self.s["display_id"] = "antora1000_p145_eu_car-userdebug 11 24.07.01.262130.262654 262654 test-keys"
        self.s["incremental"] = "262654"
        self.s["parrot_mode"] = "prop"
        self.s["parrot_disabled"] = False
        self.s["verifier_active"] = True
        self.s["adb_open"] = True
        self.s["has_scratch"] = False
        self.s["slot_a_gb"] = 8.88
        self.s["slot_b_gb"] = 8.95
        self.s["scratch_gb"] = 0.0
        self.s["lpdump_text"] = make_lpdump(
            self.s["super_gb"], self.s["slot_a_gb"], self.s["slot_b_gb"], 0.0
        )
        self.s["boot_id"] = str(uuid.uuid4())

    def _is_online(self):
        if time.time() < self.s.get("reboot_until", 0.0):
            return False
        return bool(self.s.get("adb_open", False))

    def run_adb(self, args, timeout=15):
        if not args:
            return 1, "", "no args"

        if args[0] in ("kill-server", "start-server"):
            return 0, "", ""
        if args[0] == "devices":
            if self._is_online():
                return 0, f"List of devices attached\n{self.s['serial']}\tdevice\n", ""
            return 0, "List of devices attached\n\n", ""
        if args[0] == "get-state":
            if self._is_online():
                return 0, "device", ""
            return 1, "", "error: no devices/emulators found"
        if args[0] == "wait-for-device":
            while time.time() < self.s.get("reboot_until", 0.0):
                time.sleep(0.2)
            return (0, "", "") if self._is_online() else (1, "", "timeout")

        if not self._is_online():
            return 1, "", "error: device not found"

        if args[0] == "root":
            if self.s["root_native"] or self.s["root_forced"]:
                return 0, "adbd is already running as root", ""
            return 0, "adbd cannot run as root in production builds", ""

        if args[0] == "remount":
            if not self.s["has_scratch"]:
                free_gb = max(0.0, self.s["super_gb"] - self.s["slot_a_gb"] - self.s["slot_b_gb"])
                self.s["scratch_gb"] = round(free_gb / 2.0, 2)
                self.s["has_scratch"] = True
                self.s["lpdump_text"] = make_lpdump(
                    self.s["super_gb"], self.s["slot_a_gb"], self.s["slot_b_gb"], self.s["scratch_gb"]
                )
                return 0, "Now reboot your device for settings to take effect\nremount succeeded", ""
            return 0, "remount succeeded", ""

        if args[0] == "reboot":
            self.s["boot_id"] = str(uuid.uuid4())
            self.s["reboot_until"] = time.time() + 2.0
            self.s["root_forced"] = False
            if self.s.get("temporary_toggle_adb"):
                self.s["adb_open"] = False
            return 0, "", ""

        if args[0] == "push" and len(args) >= 3:
            local_p, remote_p = args[1], args[2]
            if remote_p.startswith("/system/etc/security/parrot/"):
                try:
                    with open(local_p, "r", encoding="utf-8", errors="replace") as f:
                        self.s["pems"][remote_p] = f.read()
                except Exception:
                    pass
            return 0, f"{local_p}: 1 file pushed", ""

        if args[0] == "install":
            apk_p = args[-1]
            if "Toggle" in apk_p:
                self.s["toggle_installed"] = True
            return 0, "Success", ""

        if args[0] == "shell":
            cmd = " ".join(args[1:])
            if "echo slot=$(getprop ro.boot.slot_suffix)" in cmd:
                app_v = ""
                if self.s["parrot_mode"] == "prop":
                    app_v = "false" if self.s["parrot_disabled"] else "true"
                return 0, (
                    f"slot=_a\n"
                    f"verity={self.s['veritymode']}\n"
                    f"inc={self.s['incremental']}\n"
                    f"app_verify={app_v}\n"
                    f"selinux={self.s.get('selinux', 'Permissive')}\n"
                    f"build_type={self.s.get('build_type', 'userdebug')}"
                ), ""
            if cmd == "id -u":
                uid = "0" if (self.s["root_native"] or self.s["root_forced"]) else "2000"
                return 0, uid, ""
            if "service.adb.root 1" in cmd:
                self.s["root_forced"] = True
                return 0, "", ""
            if "cat /proc/sys/kernel/random/boot_id" in cmd:
                return 0, self.s["boot_id"], ""
            if "getprop sys.boot_completed" in cmd:
                return 0, "1", ""
            if "getprop ro.product.model" in cmd:
                return 0, self.s["model"], ""
            if "getprop ro.product.device" in cmd:
                return 0, self.s.get("product_device", "antora1000_p145_eu"), ""
            if "getprop ro.build.display.id" in cmd:
                return 0, self.s["display_id"], ""
            if "getprop ro.build.version.incremental" in cmd:
                return 0, self.s["incremental"], ""
            if "getprop ro.build.version.release" in cmd:
                return 0, "11", ""
            if "getenforce" in cmd and "ro.build.type" in cmd:
                se = self.s.get("selinux", "Permissive")
                bt = self.s.get("build_type", "userdebug")
                dbg = self.s.get("ro_debuggable", "1")
                return 0, f"selinux={se}\nbtype={bt}\ndbg={dbg}", ""
            if "getprop ro.vendor.ecarx.app_verify" in cmd:
                if self.s["parrot_mode"] == "prop":
                    return 0, "false" if self.s["parrot_disabled"] else "true", ""
                return 0, "", ""
            if "getprop ro.boot.veritymode" in cmd:
                return 0, self.s["veritymode"], ""
            if "[ -d /system/etc/security/parrot ]" in cmd:
                return 0, "0" if self.s["parrot_mode"] == "absent" else "1", ""
            if "[ -e /dev/block/mapper/scratch ]" in cmd:
                return (0, "", "") if self.s["has_scratch"] else (1, "", "")
            if "lpdump" in cmd:
                return 0, self.s["lpdump_text"], ""
            if "bootctl get-current-slot" in cmd:
                b1 = "0" if self.s.get("slot_b_gb", 0) > 0 else "1"
                return 0, f"cur=0\nb0=0\ns0=0\nb1={b1}\ns1={b1}\nmerge=none", ""
            if "dd if=/dev/block/by-name/vbmeta_" in cmd:
                import base64
                import struct
                fl = 1 if self.s.get("has_scratch") else 0
                hdr = b"AVB0" + (b"\x00" * 116) + struct.pack("<I", fl) + (b"\x00" * 4)
                return 0, base64.b64encode(hdr).decode("ascii"), ""
            if "mount | grep -q ' on /mnt/scratch '" in cmd:
                return (0, "", "") if self.s.get("has_scratch") else (1, "", "")
            if "dd if=/dev/block/mapper/odm_" in cmd:
                if self.s.get("slot_b_gb", 0) > 0:
                    prev_inc = "262654" if self.s["incremental"] == "263924" else "260922"
                    return 0, f"ro.odm.build.id=24.07.01.263020.{prev_inc}", ""
                return 0, "", ""
            if "device_serial=REDACTED" in cmd:
                uid = "0" if (self.s["root_native"] or self.s["root_forced"]) else "2000"
                return 0, f"device_serial=REDACTED\nuid={uid}", ""
            if "for k in ro.build.display.id" in cmd:
                return 0, (
                    f"[ro.build.display.id]: [{self.s['display_id']}]\n"
                    f"[ro.build.version.incremental]: [{self.s['incremental']}]\n"
                    f"[ro.product.model]: [{self.s['model']}]\n"
                    f"[ro.product.device]: [{self.s.get('product_device', 'antora1000_p145_eu')}]\n"
                    f"selinux={self.s.get('selinux', 'Permissive')}"
                ), ""
            if cmd == "df -h":
                lines = [
                    "Filesystem            Size  Used Avail Use% Mounted on",
                    "/dev/block/sda20       39G  3.9G   35G  10% /maps",
                    "/dev/block/sda24       16G  3.2G   13G  20% /data",
                ]
                if self.s.get("has_scratch"):
                    scr_g = max(1.0, self.s.get("scratch_gb", 1.6))
                    lines.append(f"/dev/block/dm-5       {scr_g:.1f}G  180M  {max(0.5, scr_g - 0.2):.1f}G  12% /mnt/scratch")
                return 0, "\n".join(lines), ""
            if "/mnt/scratch/overlay" in cmd:
                return 0, "", ""
            if cmd.startswith("cat '/system/etc/security/parrot/"):
                for k, v in self.s["pems"].items():
                    if k in cmd:
                        return 0, v, ""
                return 1, "", ""
            if "pidof adbd" in cmd:
                return 0, "1234", ""
            if "pm list packages -e" in cmd:
                return (0, "", "") if not self.s["verifier_active"] else (0, "package:com.ecarx.xsfinstallverifier", "")
            if "pm list packages" in cmd:
                pkgs = ["package:com.android.settings"]
                if self.s["toggle_installed"] and ("--user 10" in cmd or "-u" in cmd):
                    pkgs.append("package:com.yahooeu2k.ex5.adbtoggle")
                if "--user 10" in cmd or "-u" in cmd:
                    for gp in self.s.get("gmc_packages", []):
                        pkgs.append(f"package:{gp}")
                return 0, "\n".join(pkgs), ""
            if "pm disable-user" in cmd and "com.ecarx.xsfinstallverifier" in cmd:
                self.s["verifier_active"] = False
                return 0, "Package com.ecarx.xsfinstallverifier new state: disabled-user", ""
            if "557872680" in cmd:
                if not self.s["jumper_ok"]:
                    return 1, "VHAL: Jumper not detected", ""
                self.s["adb_open"] = True
                return 0, "Set property: 557872680 to i: 0 a: 0", ""
            if "gt-unlock.sh" in cmd or "unlock-hu.sh" in cmd:
                if self.s["parrot_mode"] == "hardcoded":
                    return 0, "Проверка подписи Parrot: на этой прошивке она включена всегда\nGT:PARROT", ""
                if self.s["parrot_mode"] == "prop" and not self.s.get("parrot_disabled"):
                    if self.s.get("has_scratch"):
                        self.s["parrot_disabled"] = True
                        return 0, "Проверка подписи Parrot: выключена\nGT:OK", ""
                    return 0, "Открываю системные разделы\nGT:REMOUNT", ""
                self.s["verifier_active"] = False
                return 0, "Проверка подписи Parrot: выключена\nGT:OK", ""
            return 0, "", ""

        return 0, "", ""


def _print_box(title, lines, border_color=C_CYAN):
    W = get_terminal_width()
    inner = W - 4
    t_str = f"┌─ {title} "
    dash = max(2, W - visible_len(t_str) - 1)
    print(f"{border_color}{t_str}{'─' * dash}┐{C_RESET}")
    for line in lines:
        p = pad_box_line(line, inner)
        print(f"{border_color}│{C_RESET} {p} {border_color}│{C_RESET}")
    print(f"{border_color}└{'─' * (W - 2)}┘{C_RESET}")


def choose_launch_mode():
    """Asks user at startup whether to run in real mode or training simulation mode."""
    while True:
        clear_screen()
        W = get_terminal_width()
        print_banner(W)
        print()
        lines = [
            f"{C_WHITE}Выберите режим работы перед началом:{C_RESET}",
            "",
            f"{C_GREEN}{C_BOLD}[1] Реальная работа с автомобилем{C_RESET} {C_GRAY}(Enter по умолчанию • кабель USB-A){C_RESET}",
            f"{C_YELLOW}{C_BOLD}[2] Тренажёр / Симуляция{C_RESET} {C_GRAY}(безопасное обучение на {len(BUILTIN_PROFILES)} сценариях без авто){C_RESET}",
            "",
            f"{C_GRAY}[0] Выход из программы{C_RESET}",
        ]
        _print_box("ВЫБОР РЕЖИМА ЗАПУСКА", lines, border_color=C_CYAN)
        ans = safe_input(f"\n{C_GREEN}{C_BOLD}Нажмите Enter (Реальная работа) или выберите [1, 2, 0] > {C_RESET}", default="1").strip()
        if ans in ("", "1"):
            return "real"
        if ans == "2":
            return "sim"
        if ans == "0":
            return "exit"


def choose_simulator_profile():
    """Renders training profile selection in the exact TUI style, sorted by firmware version."""
    clear_screen()
    W = get_terminal_width()
    print_banner(W)
    print()
    lines = [
        f"{C_YELLOW}{C_BOLD}Учебный режим:{C_RESET} {C_WHITE}все действия выполняются в памяти — автомобиль не требуется.{C_RESET}",
        f"{C_GRAY}Профили расположены по возрастанию версии прошивки:{C_RESET}",
        "",
    ]
    for idx, p in enumerate(BUILTIN_PROFILES, 1):
        col = p.get("color", C_WHITE)
        lines.append(f"{col}{C_BOLD}[{idx}]{C_RESET} {col}{p['name']}{C_RESET}")
    lines.extend(["", f"{C_GRAY}[0] Назад к выбору режима{C_RESET}"])
    _print_box("ТРЕНАЖЁР: ВЫБОР ПРОШИВКИ ГУ (ПО ВОЗРАСТАНИЮ)", lines, border_color=C_YELLOW)

    while True:
        ans = safe_input(f"\n{C_YELLOW}{C_BOLD}Выберите сценарий [1-{len(BUILTIN_PROFILES)}, 0 - Назад] > {C_RESET}", default="0").strip()
        if ans == "0":
            return None
        if ans.isdigit() and 1 <= int(ans) <= len(BUILTIN_PROFILES):
            return dict(BUILTIN_PROFILES[int(ans) - 1])


def activate_simulator(profile, engine_mod, main_mod, tui_mod):
    """Hooks EmulatorRig into engine/main in memory and turns on simulation banner."""
    rig = EmulatorRig(profile)
    engine_mod.run_adb = rig.run_adb
    main_mod.run_adb = rig.run_adb
    engine_mod.reclaim_adb_connection = lambda *a, **kw: True
    main_mod.reclaim_adb_connection = lambda *a, **kw: True

    orig_catch = engine_mod.worker_catch_factory_reset

    def sim_catch():
        if not rig.s["adb_open"]:
            def _open_soon():
                time.sleep(1.5)
                rig.s["adb_open"] = True
            threading.Thread(target=_open_soon, daemon=True).start()
        return orig_catch()

    engine_mod.worker_catch_factory_reset = sim_catch
    main_mod.worker_catch_factory_reset = sim_catch

    def sim_fw2142():
        clear_screen()
        print_banner()
        print(f"\n{C_YELLOW}{C_BOLD}┌─ РЕЖИМ ТРЕНАЖЁРА: ОБНОВЛЕНИЕ С ФЛЕШКИ 2.1.4.2 (ЗАГЛУШКА) ──────────────────────────────┐{C_RESET}")
        print(f"{C_YELLOW}│{C_RESET} В тренажёре ссылка, пароль и скачивание прошивки {C_RED}отключены{C_RESET}.")
        print(f"{C_YELLOW}│{C_RESET} {C_GREEN}На реальном автомобиле{C_RESET} (EX5 EM-i / Belgee X80, < 2.1.4.2, пустой слот B)")
        print(f"{C_YELLOW}│{C_RESET} здесь сработают ссылка на скачивание, проверка SHA256 и инструкция с флешки.")
        print(f"{C_YELLOW}└────────────────────────────────────────────────────────────────────────────────────────┘{C_RESET}")
        print()
        ans = safe_input(f"{C_YELLOW}[ТРЕНАЖЁР] Смоделировать прошивку с флешки до 2.1.4.2? [1 - Да, 0 - Нет] > {C_RESET}", default="0").strip()
        if ans == "1":
            print(f"\n  {C_WHITE}[Экран ГУ] «Your car has a new system to update» -> нажат Confirm{C_RESET}")
            time.sleep(0.7)
            print(f"  {C_YELLOW}[Экран ГУ] «USB Updating» — Держите P, не выключайте питание...{C_RESET}")
            print(f"  {C_CYAN}[Экран ГУ] Copying... 100%{C_RESET}")
            time.sleep(0.7)
            print(f"  {C_CYAN}[Экран ГУ] Installing... 100%{C_RESET}")
            time.sleep(0.7)
            print(f"  {C_GREEN}[Экран ГУ] Перезагрузка -> загружена 2.1.4.2 (262654), оба слота A/B заполнены!{C_RESET}")
            rig.simulate_flash_2142()
            engine_mod.STATE.last_test = None
            engine_mod.test_adb_connection()
            time.sleep(1.0)

    main_mod.run_fw2142_assistant = sim_fw2142
    tui_mod.SIMULATION_MODE = True
    return rig
