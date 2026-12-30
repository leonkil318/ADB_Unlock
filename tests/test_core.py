import base64
import os
import struct
import sys
import unittest
from unittest.mock import patch

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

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
        engine.STATE.last_test = None
        engine.STATE.stop_worker = False
        engine.STATE.critical_section = False
        import threading as _th
        engine.STATE.cancel_event = _th.Event()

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

    def test_safe_remount_blocks_tiny_slots(self):
        lpdump_tiny = simulator.make_lpdump(21.0, 0.001, 0.001, 0.0)

        def fake_run(args, timeout=30):
            if args == ["shell", "lpdump"]:
                return 0, lpdump_tiny, ""
            return 1, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run):
            proceed, _, _, reason = engine.safe_remount()
        self.assertFalse(proceed)
        self.assertEqual(reason, "unknown_super_layout")

    def test_diag_read_error_when_pm_packages_fails(self):
        def fake_run(args, timeout=30):
            if args == ["devices"]:
                return 0, "List of devices attached\n0001061a00000000\tdevice\n", ""
            cmd = " ".join(args)
            if "app_verify" in cmd:
                return 0, "false", ""
            if "/system/etc/security/parrot" in cmd:
                return 0, "0", ""
            if "pm list packages -e" in cmd:
                return 0, "", ""
            if "pm list packages" in cmd:
                return 1, "", "error: device offline"
            return 0, "", ""

        with patch.object(engine, "run_adb", side_effect=fake_run), patch.object(engine, "ensure_root", return_value=True):
            res = engine.test_adb_connection()
        self.assertFalse(res["ok"])
        self.assertTrue(res["read_error"])
        self.assertEqual(res["recommendation"], "retry_diag")

    def test_unlock_fails_if_toggle_not_installed(self):
        def fake_run(args, timeout=30):
            cmd = " ".join(args)
            if args == ["devices"]:
                return 0, "List of devices attached\n0001061a00000000\tdevice\n", ""
            if args == ["get-state"]:
                return 0, "device", ""
            if args[0] == "push":
                return 0, "1 file pushed", ""
            if "gt-unlock.sh" in cmd:
                return 0, "GT:OK", ""
            if "pm list packages -e" in cmd:
                return 0, "", ""
            if "pm list packages" in cmd:
                return 0, "package:com.android.settings", ""
            if "app_verify" in cmd:
                return 0, "false", ""
            if args[0] == "install":
                return 1, "Failure [INSTALL_FAILED_INTERNAL_ERROR]", ""
            return 0, "", ""

        with patch.object(engine, "ensure_root", return_value=True), \
             patch.object(engine, "run_adb", side_effect=fake_run), \
             patch("os.path.isfile", return_value=True):
            engine.worker_unlock_and_install()
        self.assertEqual(engine.STATE.status, "error")
        self.assertTrue(engine.STATE.last_test["needs_unlock"])

    def test_humanize_device_serial_not_found(self):
        title, _, _ = engine.humanize_adb_error("adb.exe: error: device 'ABC123' not found")
        self.assertIn("не обнаружен", title)

    def test_cancelled_status_not_overwritten_by_late_success(self):
        _, ev = engine.STATE.begin_job()
        ev.set()
        engine.STATE.status = "cancelled"
        engine.STATE.set_status("success", "late finish")
        self.assertEqual(engine.STATE.status, "cancelled")

    def test_sticky_ctrl_c_waits_for_worker_and_flushes_input(self):
        import threading
        finished = threading.Event()

        def slow_critical():
            engine.STATE.critical_section = True
            try:
                threading.Event().wait(0.15)
                finished.set()
                engine.STATE.set_status("success", "done")
            finally:
                engine.STATE.critical_section = False

        sleep_calls = {"n": 0}

        def fake_sleep(_sec):
            sleep_calls["n"] += 1
            if sleep_calls["n"] == 1:
                raise KeyboardInterrupt()

        with patch("tui.clear_screen"), patch("tui.print_banner"), patch("tui.play_sound"), \
             patch("tui.flush_input_buffer") as mock_flush, patch("tui.time.sleep", side_effect=fake_sleep):
            tui.run_interactive_task(engine.STATE, slow_critical, "Critical Write", auto_continue=True)

        self.assertTrue(finished.is_set())
        self.assertFalse(engine.STATE.is_busy())
        self.assertFalse(engine.STATE.stop_worker)
        self.assertEqual(engine.STATE.status, "success")
        self.assertGreaterEqual(mock_flush.call_count, 1)

    def test_nested_critical_guard_preserves_outer_flag(self):
        with engine.STATE.critical_guard():
            self.assertTrue(engine.STATE.critical_section)
            with engine.STATE.critical_guard():
                self.assertTrue(engine.STATE.critical_section)
            self.assertTrue(engine.STATE.critical_section)
        self.assertFalse(engine.STATE.critical_section)

    def test_store_proxy_wait_idle_returns_bool(self):
        import store_proxy
        import threading
        mgr = store_proxy._QueueManager()
        ev = threading.Event()
        t = threading.Thread(target=lambda: ev.wait(2.0), daemon=True)
        mgr._worker_thread = t
        t.start()
        self.assertFalse(mgr.wait_idle(timeout=0.05))
        ev.set()
        self.assertTrue(mgr.wait_idle(timeout=None))

    def test_store_proxy_wait_idle_waits_for_dl_threads(self):
        import store_proxy
        import threading
        mgr = store_proxy._QueueManager()
        ev = threading.Event()
        dl_t = threading.Thread(target=lambda: ev.wait(2.0), daemon=True)
        mgr._worker_thread = None
        mgr._dl_threads = [dl_t]
        dl_t.start()
        self.assertFalse(mgr.wait_idle(timeout=0.05))
        ev.set()
        self.assertTrue(mgr.wait_idle(timeout=None))
        self.assertFalse(dl_t.is_alive())


class _TtyStringIO:
    """StringIO wrapper that pretends to be an interactive TTY for TUI E2E tests."""
    def __init__(self):
        import io
        self._buf = io.StringIO()

    def write(self, s):
        return self._buf.write(s)

    def flush(self):
        return self._buf.flush()

    def isatty(self):
        return True

    def getvalue(self):
        return self._buf.getvalue()


class TuiSimulatorE2ETests(unittest.TestCase):
    def setUp(self):
        engine.STATE.logs.clear()
        engine.STATE.status = "idle"
        engine.STATE.last_error_details = None
        engine.STATE.error_raw = ""
        engine.STATE.device_serial = None
        engine.STATE.device_state = "disconnected"
        engine.STATE.last_test = None
        engine.STATE.stop_worker = False
        engine.STATE._critical_depth = 0
        engine.STATE.critical_section = False
        import threading as _th
        engine.STATE.cancel_event = _th.Event()

    def test_all_simulator_profiles_status_menu_and_inspector_tty(self):
        import tempfile
        for idx, prof in enumerate(simulator.BUILTIN_PROFILES):
            sim = simulator.EmulatorRig(prof)
            with patch.object(engine, "run_adb", side_effect=sim.run_adb), \
                 patch.object(tui, "play_sound", return_value=None), \
                 patch.object(tui, "get_terminal_width", return_value=110):
                engine.STATE.last_test = None
                engine.STATE.device_serial = sim.s["serial"] if sim.s.get("adb_open") else None
                engine.STATE.device_state = "connected" if sim.s.get("adb_open") else "disconnected"
                if sim.s.get("adb_open"):
                    res_diag = engine.test_adb_connection()
                    self.assertTrue(res_diag.get("ok"), f"Profile {idx} diag failed: {res_diag}")
                    self.assertEqual(engine.STATE.status, "success")

                fake_tty = _TtyStringIO()
                with patch.object(sys, "stdout", fake_tty):
                    tui.render_diagnostic_card(engine.STATE)
                    tui.render_menu(engine.STATE)
                    tui.render_diagnostic_menu(engine.STATE)
                out_panel = fake_tty.getvalue()
                self.assertIn("ВЕРДИКТ:", out_panel)
                if sim.s.get("adb_open"):
                    self.assertIn("Память super:", out_panel)
                    self.assertIn("ADB-Toggle:", out_panel)

                    insp = engine.inspect_layers_readonly()
                    self.assertTrue(insp.get("ok"), f"Inspector failed on profile {idx}: {insp}")
                    fake_insp = _TtyStringIO()
                    with patch.object(sys, "stdout", fake_insp):
                        tui.render_layers_inspector_view(insp)
                    out_insp = fake_insp.getvalue()
                    self.assertIn("Активная версия:", out_insp)
                    self.assertIn("Чек-лист перед поездкой к дилеру", out_insp)
                    self.assertIn("Разметка super", out_insp)

        # Also verify anonymous diag ZIP generation on an active profile
        active_prof = next(p for p in simulator.BUILTIN_PROFILES if p.get("adb_open"))
        sim = simulator.EmulatorRig(active_prof)
        with tempfile.TemporaryDirectory() as tmpd, \
             patch.object(engine, "run_adb", side_effect=sim.run_adb), \
             patch.object(engine, "BASE_DIR", tmpd), \
             patch.object(engine.subprocess, "Popen", return_value=None):
            zip_path = engine.collect_readonly_diag_zip()
            self.assertTrue(zip_path)

    def test_live_tui_tty_redraws_and_keeps_running_on_ctrl_c(self):
        import threading
        import time

        done = threading.Event()
        real_sleep = tui.time.sleep
        sleep_calls = {"n": 0}

        def slow_crit_task():
            with engine.STATE.critical_guard():
                engine.STATE.set_status("working", "Тест записи...")
                real_sleep(0.35)
                engine.STATE.log("done", "info")
                engine.STATE.set_status("success", "OK")
                done.set()

        fake_tty = _TtyStringIO()

        def interrupting_sleep(dt):
            if threading.current_thread() is threading.main_thread():
                sleep_calls["n"] += 1
                if sleep_calls["n"] == 2:
                    raise KeyboardInterrupt()
            real_sleep(dt)

        with patch.object(sys, "stdout", fake_tty), \
             patch.object(tui, "play_sound", return_value=None), \
             patch.object(tui, "flush_input_buffer", return_value=None), \
             patch.object(tui, "_wait_or_enter", return_value=None), \
             patch.object(tui, "get_terminal_width", return_value=110), \
             patch.object(tui.time, "sleep", side_effect=interrupting_sleep):
            tui.run_interactive_task(engine.STATE, slow_crit_task, "TTY CTRL-C TEST")

        out = fake_tty.getvalue()
        self.assertTrue(done.is_set())
        self.assertEqual(engine.STATE.status, "success")
        self.assertIn("Идёт запись в память ГУ", out)
        self.assertIn("ОПЕРАЦИЯ УСПЕШНО ЗАВЕРШЕНА", out)

    def test_virgin_2142_parrot_locked_blocks_gt_and_labels_branch(self):
        lpdump_virgin = simulator.make_lpdump(21.0, 8.95, 0.0, 0.0)

        def fake_run(args, timeout=30):
            cmd = " ".join(args)
            if args == ["devices"]:
                return 0, "List of devices attached\nTEST0000\tdevice\n", ""
            if args == ["get-state"]:
                return 0, "device", ""
            if "ro.build.version.incremental" in cmd:
                return 0, "262654", ""
            if "ro.build.version.release" in cmd:
                return 0, "11", ""
            if "ro.product.device" in cmd:
                return 0, "antora1000_p145_eu", ""
            if "ro.product.model" in cmd:
                return 0, "Geely EX5", ""
            if "ro.vendor.ecarx.app_verify" in cmd:
                return 0, "true", ""
            if "/system/etc/security/parrot" in cmd:
                return 0, "1", ""
            if "getenforce" in cmd:
                return 0, "selinux=Permissive\nbtype=userdebug\ndbg=1", ""
            if "pm list packages" in cmd:
                return 0, "", ""
            if "lpdump" in cmd:
                return 0, lpdump_virgin, ""
            if "df -h" in cmd:
                return 0, "", ""
            if "id -u" in cmd:
                return 0, "0", ""
            if "/dev/block/mapper/scratch" in cmd:
                return 1, "", ""
            return 0, "", ""

        engine.STATE.device_serial = "TEST0000"
        engine.STATE.device_state = "connected"
        with patch.object(engine, "run_adb", side_effect=fake_run), \
             patch.object(engine, "ensure_root", return_value=True):
            res = engine.test_adb_connection()

        self.assertTrue(res["ok"], f"Unexpected diag failure: {res}")
        self.assertIn("2.1.4.2", res["os_info"])
        self.assertNotIn("2.1.4.5+", res["os_info"])
        self.assertEqual(res["parrot_status_desc"], "locked")
        self.assertEqual(res["super_status"], "risk_virgin")
        self.assertFalse(res["toggle_installed"])

        fake_tty = _TtyStringIO()
        with patch.object(sys, "stdout", fake_tty):
            tui.render_diagnostic_card(engine.STATE)
            tui.render_menu(engine.STATE)
        out = fake_tty.getvalue()
        self.assertIn("Parrot блокирует", out)
        self.assertIn("ADB-Toggle не стоит", out)
        self.assertNotIn("Открыть GeelyTune", out)
        self.assertNotIn("Открыть магазин EX5 Apps", out)

    def test_fw_261323_mapping(self):
        self.assertEqual(engine.get_fw_ver_hint("261323"), "2.1.3.3")
        self.assertEqual(engine.format_fw_human("261323"), "261323 (2.1.3.3)")
        self.assertEqual(engine.get_fw_ver_hint("260100"), "~2.1.3.x")

    def test_store_proxy_user_agent(self):
        import store_proxy

        self.assertEqual(store_proxy.STORE_USER_AGENT, "LeonKilInstaller")
        with open(store_proxy.__file__, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('"Mozilla/5.0"', src)
        self.assertGreaterEqual(src.count('"User-Agent": STORE_USER_AGENT'), 3)
        self.assertIn("def _open_url_with_retry(", src)

    def test_fetch_app_meta_retries_on_ssl_eof(self):
        import io
        import ssl
        import urllib.error
        from unittest import mock
        import store_proxy

        calls = []

        class _FakeResp(io.BytesIO):
            pass

        def _fake_urlopen(req, timeout=15):
            calls.append(req.get_header("User-agent"))
            if len(calls) < 3:
                raise urllib.error.URLError(ssl.SSLEOFError(8, "EOF occurred in violation of protocol"))
            html = '<script id="store-app-data">{"package":"ru.test.app","apk_url":"/apps/6/base.apk","size":123}</script>'
            return _FakeResp(html.encode("utf-8"))

        mgr = store_proxy._QueueManager()
        with mock.patch.object(store_proxy.urllib.request, "urlopen", side_effect=_fake_urlopen), \
                mock.patch.object(store_proxy.time, "sleep"):
            meta = mgr._fetch_app_meta("6")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(ua == "LeonKilInstaller" for ua in calls))
        self.assertEqual(meta["package"], "ru.test.app")

    def test_post_unlock_prompt_holds_browser_session_for_gt_and_store(self):
        from unittest import mock
        import main as app_main

        for choice, expected_url, expected_gt in (
            ("1", "https://install.geelytune.ru/", True),
            ("2", "https://ex5app.wingie.ru/", False),
        ):
            with mock.patch.object(app_main, "clear_screen"), \
                    mock.patch.object(app_main, "print_banner"), \
                    mock.patch.object(app_main, "safe_input", return_value=choice), \
                    mock.patch.object(app_main, "handle_browser_session") as mock_bs, \
                    mock.patch.object(app_main, "stop_adb_server") as mock_stop, \
                    mock.patch.object(app_main.webbrowser, "open") as mock_open:
                app_main.STATE.last_test = {"parrot_status_desc": "off"}
                app_main.post_unlock_prompt()
            mock_stop.assert_not_called()
            mock_open.assert_not_called()
            mock_bs.assert_called_once()
            args, kwargs = mock_bs.call_args
            self.assertEqual(args[0], expected_url)
            self.assertEqual(kwargs.get("is_geelytune"), expected_gt)
            self.assertTrue(kwargs.get("auto_open"))
            self.assertTrue(kwargs.get("skip_unlock_check"))

    def test_stop_adb_server_returns_false_when_adb_still_running(self):
        from unittest import mock
        with mock.patch.object(engine.subprocess, "run"), \
                mock.patch.object(engine, "_is_adb_process_running", return_value=True), \
                mock.patch.object(engine.time, "sleep"):
            self.assertFalse(engine.stop_adb_server())
        with mock.patch.object(engine.subprocess, "run"), \
                mock.patch.object(engine, "_is_adb_process_running", return_value=False), \
                mock.patch.object(engine.time, "sleep"):
            self.assertTrue(engine.stop_adb_server())

    def test_store_proxy_feature_cards_relative_and_scoped_selector(self):
        import store_proxy

        ov = store_proxy._build_overlay()
        self.assertIn(".store-tile, .feature { position: relative !important;", ov)
        self.assertIn('a.store-tile[href^="/apps/"], a.feature[href^="/apps/"]', ov)
        self.assertNotIn("querySelectorAll('a[href^=\"/apps/\"]')", ov)


if __name__ == "__main__":
    unittest.main()
