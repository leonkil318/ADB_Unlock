import base64
import os
import struct
import sys
import unittest
from unittest.mock import patch

CORE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core")
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

import engine  # noqa: E402
import simulator  # noqa: E402
import tui  # noqa: E402


class CoreSafetyTests(unittest.TestCase):
    def setUp(self):
        engine.STATE.logs.clear()
        engine.STATE.status = "idle"
        engine.STATE.last_error_details = None
        engine.STATE.error_raw = ""
        engine.STATE.device_serial = None
        engine.STATE.device_state = "disconnected"

    def test_safe_remount_blocks_empty_slot_b(self):
        lpdump_virgin = simulator.make_lpdump(21.0, 8.95, 0.0, 0.0)
        calls = []

        def fake_run(args, timeout=30):
            calls.append(args)
            if args == ["shell", "lpdump"]:
                return 0, lpdump_virgin, ""
            return 1, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run):
            proceed, rc, _, reason = engine.safe_remount()
        self.assertFalse(proceed)
        self.assertEqual(reason, "blocked_club93_risk")
        self.assertNotIn(["remount"], calls)

    def test_safe_remount_allows_existing_scratch(self):
        lpdump_scr = simulator.make_lpdump(21.0, 8.95, 0.0, 6.02)
        calls = []

        def fake_run(args, timeout=30):
            calls.append(args)
            if args == ["shell", "lpdump"]:
                return 0, lpdump_scr, ""
            if args == ["remount"]:
                return 0, "remount succeeded", ""
            return 0, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run):
            proceed, rc, _, _ = engine.safe_remount()
        self.assertTrue(proceed)
        self.assertEqual(rc, 0)
        self.assertIn(["remount"], calls)

    def test_safe_remount_allows_both_slots_filled(self):
        lpdump_both = simulator.make_lpdump(21.0, 9.65, 8.95, 0.0)
        calls = []

        def fake_run(args, timeout=30):
            calls.append(args)
            if args == ["shell", "lpdump"]:
                return 0, lpdump_both, ""
            if args == ["remount"]:
                return 0, "remount succeeded", ""
            return 1, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run):
            proceed, rc, _, _ = engine.safe_remount()
        self.assertTrue(proceed)
        self.assertEqual(rc, 0)
        self.assertIn(["remount"], calls)

    def test_safe_remount_blocks_partial_lpdump_and_adb_error(self):
        for fake_rc, fake_out in [(1, "error: device offline"), (0, ""), (0, "Size: 22548578304 bytes\n")]:
            calls = []

            def fake_run(args, timeout=30, _rc=fake_rc, _out=fake_out):
                calls.append(args)
                if args == ["shell", "lpdump"]:
                    return _rc, _out, "error"
                return 1, "", ""

            with patch.object(engine, "run_adb", side_effect=fake_run):
                proceed, _, _, reason = engine.safe_remount()
            self.assertFalse(proceed)
            self.assertEqual(reason, "unknown_super_layout")
            self.assertNotIn(["remount"], calls)

    def test_vbmeta_flags_offset_120(self):
        hdr = b"AVB0" + (b"\x00" * 116) + struct.pack("<I", 1) + (b"\x00" * 4)
        b64 = base64.b64encode(hdr).decode("ascii")
        with patch.object(engine, "run_adb", return_value=(0, b64, "")):
            res = engine._read_vbmeta_flags_ro("a")
        self.assertTrue(res["ok"])
        self.assertEqual(res["flags"], 1)
        self.assertEqual(res["hashtree_disabled"], 1)

    def test_diag_reports_unknown_on_adb_read_error(self):
        def fake_run(args, timeout=30):
            if args == ["devices"]:
                return 0, "List of devices attached\n0001061a00000000\tdevice\n", ""
            return 1, "", "error: device offline"

        with patch.object(engine, "run_adb", side_effect=fake_run), patch.object(engine, "ensure_root", return_value=False):
            res = engine.test_adb_connection()
        self.assertFalse(res["ok"])
        self.assertTrue(res["read_error"])
        self.assertEqual(res["parrot_status_desc"], "unknown")
        self.assertEqual(res["recommendation"], "retry_diag")

    def test_diag_blocks_multiple_devices(self):
        def fake_run(args, timeout=30):
            if args == ["devices"]:
                return 0, "List of devices attached\nDEV1\tdevice\nDEV2\tdevice\n", ""
            return 0, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run):
            res = engine.test_adb_connection()
        self.assertFalse(res["ok"])
        self.assertEqual(res["state"], "multiple")
        self.assertIsNone(engine.STATE.device_serial)

    def test_diag_sets_success_status_when_ok(self):
        import main as main_mod
        profs = [v for k, v in vars(simulator).items() if "PROFILE" in k.upper() and isinstance(v, list)][0]
        orig_run = engine.run_adb
        try:
            simulator.activate_simulator(profs[-1], engine, main_mod, tui)
            res = engine.test_adb_connection()
            self.assertTrue(res["ok"])
            self.assertEqual(engine.STATE.status, "success")
        finally:
            engine.run_adb = orig_run

    def test_run_interactive_task_captures_exception(self):
        def boom():
            raise ValueError("boom")

        with patch("tui.clear_screen"), patch("tui.print_banner"), patch("tui.print_error_card"), patch("tui.play_sound"), patch("builtins.input", return_value=""):
            tui.run_interactive_task(engine.STATE, boom, "Test Boom", auto_continue=True)
        self.assertEqual(engine.STATE.status, "error")
        self.assertIsNotNone(engine.STATE.last_error_details)


if __name__ == "__main__":
    unittest.main()
