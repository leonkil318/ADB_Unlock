"""
Geely Unlock Master - Core Engine
Handles all device discovery, ADB communication, VHAL interactions,
and unlock workflows across Windows, macOS, and Linux without external dependencies.
"""

import sys
import os
import re
import json
import platform
import subprocess
import threading
import time
from sound import play_sound

# Base directories
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ROOT_DIR = os.path.dirname(BASE_DIR)
BIN_DIR = os.path.join(BASE_DIR, 'bin')

# Optional build-time secrets (generated from GitHub Secrets in CI or kept locally in gitignored _fw_secrets.py)
try:
    import _fw_secrets as _fw_sec
    _FW2142_URL = str(getattr(_fw_sec, "FW2142_URL", "") or "").strip()
    _FW2142_PASSWORD = str(getattr(_fw_sec, "FW2142_PASSWORD", "") or "").strip()
except Exception:
    _FW2142_URL = ""
    _FW2142_PASSWORD = ""

# Hidden recovery/pre-update package metadata (shown strictly for eligible virgin p145_eu < 2.1.4.2)
FW2142_DEFAULT = {
    "url": _FW2142_URL,
    "filename": "P145-J1_S_EX5_EMI_2.1.4.2.7z",
    "password": _FW2142_PASSWORD,
    "sha256_7z": "951E4C3DAC4476F7F0BC6044489699C5FECFE37D82BB3079D8E8FC252A82E18F",
    "sha256_zip": "FA73690ED82F21D462498E1B9805D506DDAA6F1721F28FE868B3D959D06684A2",
    "platform": "antora1000_p145_eu",
    "max_inc": 262654,
    "size_gb": 3.69,
}


def get_fw2142_config():
    """Return FW 2.1.4.2 metadata (supports optional override via FW2142_CONFIG_URL)."""
    cfg = dict(FW2142_DEFAULT)
    cfg_url = (os.environ.get("FW2142_CONFIG_URL") or "").strip()
    if cfg_url.startswith("https://"):
        try:
            import urllib.request
            req = urllib.request.Request(cfg_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                remote = json.loads(resp.read().decode("utf-8"))
                if isinstance(remote, dict):
                    for k in ("url", "filename", "password", "sha256_7z", "sha256_zip"):
                        if remote.get(k):
                            cfg[k] = str(remote[k]).strip()
        except Exception:
            pass
    return cfg


def is_eligible_for_fw2142(product_device, fw_inc, super_status):
    """Return True strictly for virgin EX5 EM-i (p145_eu) older than 2.1.4.2 with empty slot B."""
    if super_status != "risk_virgin":
        return False
    dev = (product_device or "").strip().lower()
    if dev != FW2142_DEFAULT["platform"]:
        return False
    inc_digits = re.sub(r"\D+", "", (fw_inc or "").strip())
    if not inc_digits:
        return False
    try:
        return int(inc_digits) < FW2142_DEFAULT["max_inc"]
    except ValueError:
        return False


KNOWN_FW_MAP = {
    "263924": "2.2.0",
    "262972": "2.1.4.5",
    "262654": "2.1.4.2",
    "262042": "2.1.4.x",
    "261323": "2.1.3.3",
    "260922": "2.1.3.4",
    "260317": "2.1.3.x",
}


def get_fw_ver_hint(inc_str, unknown_early="~2.1.3.x"):
    """Return short firmware branch label by ro.build.version.incremental."""
    s = (inc_str or "").strip()
    if s in KNOWN_FW_MAP:
        return KNOWN_FW_MAP[s]
    digits = re.sub(r"\D+", "", s)
    if digits:
        val = int(digits)
        if val > 263924:
            return "2.2.0+"
        if val > 262654:
            return "~2.1.4.5+"
        if val >= 262042:
            return "~2.1.4.x"
        return unknown_early
    return "~2.1.4.x"


def verify_fw2142_file(file_path, progress_cb=None):
    """Stream-hash downloaded .7z or .zip archive and verify SHA256 against expected values."""
    import hashlib
    cfg = get_fw2142_config()
    if not file_path or not os.path.isfile(file_path):
        return False, "not_found", "", "Файл не найден."
    total = os.path.getsize(file_path)
    done = 0
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if callable(progress_cb) and total > 0:
                progress_cb(done, total)
    digest = h.hexdigest().upper()
    if digest == cfg["sha256_7z"].upper():
        return True, "7z", digest, "Оригинальный архив P145-J1_S_EX5_EMI_2.1.4.2.7z подтверждён."
    if digest == cfg["sha256_zip"].upper():
        return True, "zip", digest, "Оригинальный архив P145-J1_S_EX5_EMI_2.1.4.2.ZIP подтверждён."
    return False, "mismatch", digest, "SHA256 не совпадает — файл повреждён или это не та прошивка!"


def mask_serial(serial):
    """Mask ADB device serial for logs/UI (keeps only last 4 chars)."""
    s = (serial or "").strip()
    if not s:
        return ""
    if s.startswith("****") or s == "REDACTED":
        return s
    if len(s) <= 4:
        return "REDACTED"
    return f"****{s[-4:]}"


def _scrub_serial_text(text, serial):
    s = (serial or "").strip()
    if s and len(s) >= 6 and s in text:
        return text.replace(s, mask_serial(s))
    return text


def get_resource_path(relative_path):
    """Returns absolute path to a bundled or local resource."""
    if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
        bundle_path = os.path.join(sys._MEIPASS, relative_path)
        if os.path.exists(bundle_path):
            return bundle_path
    
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        exe_path = os.path.join(exe_dir, relative_path)
        if os.path.exists(exe_path):
            return exe_path

    base_path = os.path.join(BASE_DIR, relative_path)
    if os.path.exists(base_path):
        return base_path

    return base_path


def humanize_adb_error(raw_err, context=""):
    """
    Translates raw low-level ADB errors, OS socket errors, and Android status messages
    into clear, respectful, and actionable diagnostic explanations in plain Russian
    with step-by-step guidance for non-IT users.
    """
    raw_str = str(raw_err or "").strip()
    raw_lower = raw_str.lower()

    # 1. Connection / Device not found / Power sleep / Feature set failure
    if any(k in raw_lower for k in [
        "no devices/emulators found", "no devices", "device not found",
        "failed to get feature set", "device 'null' not found", "error: closed",
        "device offline"
    ]) or re.search(r"device\s+['\"][^'\"]+['\"]\s+not found", raw_lower):
        title = "Автомобиль (ГУ) не обнаружен через USB"
        reason = "Компьютер не видит мультимедийную систему автомобиля: кабель не подключён, порт USB не переподключился после перезагрузки либо отладка ADB ещё не активирована."
        steps = [
            "Вытащите и плотно вставьте USB-кабель именно в разъём автомобиля (без переходников и USB-хабов).",
            "Если отладка по ADB настраивается впервые: выберите в главном меню Пункт [1] (Открыть ADB с нуля через перемычку)."
        ]
        return title, reason, steps

    # 2. Unauthorized
    if "unauthorized" in raw_lower:
        title = "Требуется подтвердить доступ на экране ГУ"
        reason = "Головное устройство ожидает вашего подтверждения для связи по USB."
        steps = [
            "Посмотрите на центральный экран мультимедиа автомобиля.",
            "Во всплывающем окне «Разрешить отладку по USB?» установите флажок «Всегда разрешать с этого компьютера» и нажмите «ОК»."
        ]
        return title, reason, steps

    # 3. Multiple devices
    if "more than one device" in raw_lower:
        title = "Подключено несколько USB-устройств"
        reason = "К компьютеру подключено несколько устройств в режиме Android (например, ваш смартфон и кабель автомобиля)."
        steps = [
            "Отключите от ноутбука любые посторонние смартфоны, планшеты и внешние гаджеты.",
            "Оставьте подключенным только USB-кабель, идущий к автомобилю."
        ]
        return title, reason, steps

    # 4. Root / Permissions
    if any(k in raw_lower for k in ["must be root", "adbd cannot run as root", "not in root mode", "uid is not 0", "uid != 0"]):
        title = "Отсутствуют права суперпользователя (root)"
        reason = "Система ГУ не предоставила права доступа к системным разделам."
        steps = [
            "Если вы открываете ADB с нуля: убедитесь, что перемычка установлена в разъём, а сброс настроек запущен при работающей программе.",
            "Если у вас прошивка 2.2.0: запустите Пункт [2] меню (он автоматически применит режим root для GeelyTune)."
        ]
        return title, reason, steps

    # 5. Read-only filesystem / Remount failed / Permission denied
    if any(k in raw_lower for k in [
        "read-only file system", "remount failed", "read-only", "cannot copy",
        "permission denied", "operation not permitted"
    ]):
        title = "Системный раздел ГУ защищен от записи"
        reason = "Заводская система защиты автомобиля блокирует сохранение файлов в системную память ГУ."
        steps = [
            "Убедитесь, что экран автомобиля включен (кратковременно нажмите педаль тормоза при необходимости).",
            "В главном меню выберите пункт [6] (Перезапустить службу ADB), а затем повторите операцию."
        ]
        return title, reason, steps

    # 6. Parrot certificate rejection
    if any(k in raw_lower for k in [
        "install_parse_failed_no_certificates", "install_failed_no_certificates",
        "no certificates", "parrot certificates"
    ]):
        title = "Установка заблокирована защитой Parrot"
        reason = "Заводская прошивка Geely отклонила установку APK, так как в нём нет цифровой подписи завода."
        steps = [
            "Если у вас прошивка 2.1.4.5+ или 2.2.0: выберите Пункт [2] меню (он снимет проверку Parrot и позволит ставить любые программы).",
            "Если у вас ранняя прошивка (до 2.1.4.5): воспользуйтесь пунктом [T] для добавления ключа приложения в хранилище Parrot Trust."
        ]
        return title, reason, steps

    # 7. Verification failure (AutoInstallVerifier)
    is_verifier_turned_off = any(neg in raw_lower for neg in [
        "выключен", "отключен", "disabled", "не найден", "отсутствует", "already disabled"
    ])
    if not is_verifier_turned_off and any(k in raw_lower for k in [
        "install_failed_verification_failure", "install_failed_verifier",
        "autoinstallverifier", "xsfinstallverifier"
    ]):
        title = "Установка заблокирована верификатором Geely"
        reason = "Встроенный робот безопасности ГУ (AutoInstallVerifier) блокирует установку сторонних программ."
        steps = [
            "Запустите Пункт [2] главного меню: программа автоматически отключит системного верификатора для всех профилей."
        ]
        return title, reason, steps

    # 8. Insufficient storage
    if any(k in raw_lower for k in ["install_failed_insufficient_storage", "no space left"]):
        title = "Недостаточно свободной памяти на ГУ"
        reason = "В мультимедийной системе автомобиля закончилось свободное дисковое пространство."
        steps = [
            "Откройте на экране автомобиля настройки и удалите неиспользуемые приложения или загруженную музыку.",
            "Повторите установку приложения."
        ]
        return title, reason, steps

    # 9. App already exists with different signature
    if any(k in raw_lower for k in ["install_failed_update_incompatible", "signatures do not match"]):
        title = "Конфликт подписи ранее установленного приложения"
        reason = "На автомобиле уже установлена другая версия этого приложения с отличной цифровой подписью."
        steps = [
            "Удалите старую версию приложения с экрана автомобиля.",
            "Повторите установку заново."
        ]
        return title, reason, steps

    # 10. Connection broken / Timeout / USB glitch
    if any(k in raw_lower for k in [
        "timeoutexpired", "timed out", "таймаут", "protocol fault",
        "broken pipe", "connection reset"
    ]):
        title = "Связь с автомобилем прервалась или превышен таймаут"
        reason = "В процессе работы прервался обмен данными по USB-кабелю (отошел провод или автомобиль выключил питание)."
        steps = [
            "Проверьте USB-кабель — контакт мог отойти от вибрации.",
            "Нажмите кратковременно педаль тормоза для возобновления подачи питания на ГУ.",
            "Повторите операцию из меню."
        ]
        return title, reason, steps

    # 11. ADB Server / Daemon conflict on computer
    if any(k in raw_lower for k in ["cannot connect to daemon", "connection refused", "failed to start daemon", "address already in use"]):
        title = "Сбой фоновой службы ADB на компьютере"
        reason = "Фоновый процесс adb.exe завис или сетевой порт 5037 на ноутбуке занят сторонней программой."
        steps = [
            "В главном меню выберите пункт [6] (Перезапустить службу ADB).",
            "Закройте на компьютере любые программы синхронизации телефонов (Mi PC Suite, Huawei Suite) и эмуляторы Android."
        ]
        return title, reason, steps

    # Fallback with context
    title = context or "Сбой выполнения операции"
    reason = "Система ГУ не смогла выполнить команду из-за отсутствия связи или блокировки доступа."
    steps = [
        "Проверьте подключение USB-кабеля и активность экрана ГУ (кратковременно нажмите педаль тормоза).",
        "В главном меню выберите пункт [3] (Проверить статус ГУ) для диагностики."
    ]
    return title, reason, steps


class AppState:
    def __init__(self):
        self.lock = threading.Lock()
        self.os_name = platform.system().lower()  # 'windows', 'darwin', 'linux'
        self.adb_path = None
        self.adb_ready = False
        self.status = "idle"  # idle, working, success, error
        self.status_message = "Готов к работе"
        self.last_error_details = None
        self.error_raw = ""
        self.device_serial = None
        self.device_state = "disconnected"
        self.last_test = None
        self.unlock_succeeded_session = False
        self.logs = []
        self.stop_worker = False
        self._critical_depth = 0
        self.job_id = 0
        self.cancel_event = threading.Event()
        self._active_worker = None
        self._in_interactive_task = False
        self._confirm_event = None
        self._confirm_payload = None
        self._confirm_result = False
        self.confirm_callback = None

    def log(self, text, level="info"):
        timestamp = time.strftime("%H:%M:%S")
        prefix = {
            "info": "[i]",
            "success": "[OK]",
            "warning": "[!]",
            "error": "[X]",
            "cmd": "[*]"
        }.get(level, "•")
        
        # Strip any legacy leading emojis so terminal fonts never show broken ?? boxes
        clean_text = text.strip()
        for em in ["ℹ️", "✅", "⚠️", "❌", "⚡", "🔍", "🔑", "📂", "💡", "⚙️", "🔄", "📱", "🎉", "🔓", "🔒", "🏆", "🔌", "🚘", "⏳", "🚀", "📦", "📺", "🎬"]:
            if clean_text.startswith(em):
                clean_text = clean_text[len(em):].strip()

        clean_text = _scrub_serial_text(clean_text, self.device_serial)
        entry = f"[{timestamp}] {prefix} {clean_text}"
        
        with self.lock:
            self.logs.append({"time": timestamp, "text": clean_text, "level": level, "formatted": entry})
            if len(self.logs) > 500:
                self.logs.pop(0)

        try:
            log_file = os.path.join(BASE_DIR, "debug.log")
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(entry + "\n")
        except Exception:
            pass

    def request_confirm(self, title, lines, auto_default=False, expected_answer=None):
        """Ask the user for confirmation from a worker thread when running in TUI."""
        env_auto = os.environ.get("GEELY_AUTO_CONFIRM")
        if env_auto is not None:
            return env_auto.strip() in ("1", "true", "yes")
        if callable(self.confirm_callback):
            return bool(self.confirm_callback(title, lines))
        if not self._in_interactive_task:
            return auto_default
        ev = threading.Event()
        self._confirm_result = auto_default
        self._confirm_event = ev
        self._confirm_payload = (title, list(lines), expected_answer)
        while not ev.is_set() and not self.stop_worker:
            ev.wait(timeout=0.2)
        self._confirm_payload = None
        self._confirm_event = None
        return bool(self._confirm_result)

    def set_error(self, title, reason="", steps=None, raw=""):
        check_text = (str(reason or "") + " " + str(raw or "") + " " + str(title or "")).strip()
        check_lower = check_text.lower()

        # Check if text contains technical ADB / OS error signatures
        has_tech = any(k in check_lower for k in [
            "failed to get feature set", "no devices", "device offline",
            "not found", "unauthorized", "must be root", "remount failed",
            "read-only", "cannot connect", "broken pipe", "connection reset",
            "install_failed", "install_parse_failed", "failure [", "permission denied",
            "adb: error", "adbd cannot", "timeoutexpired", "timed out", "error: closed"
        ])

        if has_tech or not reason:
            h_title, h_reason, h_steps = humanize_adb_error(check_text, context=title)
            final_title = h_title if (not title or any(w in title.lower() for w in ["ошибка", "сбой", "adb", "не удалось"])) else title
            final_reason = h_reason
            final_steps = steps if (steps and len(steps) > 1 and not has_tech) else h_steps
            final_raw = raw or (reason if reason != h_reason else "") or title
        else:
            final_title = title
            final_reason = reason
            final_steps = steps or []
            final_raw = raw

        details = {
            "title": final_title,
            "reason": final_reason,
            "steps": final_steps,
            "raw": str(final_raw).strip() if final_raw else ""
        }
        with self.lock:
            self.status = "error"
            self.status_message = final_title
            self.last_error_details = details
            self.error_raw = details["raw"]
        self.log(final_title, level="error")

    @property
    def critical_section(self):
        return self._critical_depth > 0

    @critical_section.setter
    def critical_section(self, val):
        with self.lock:
            self._critical_depth = 1 if val else 0

    def enter_critical(self):
        with self.lock:
            self._critical_depth += 1

    def exit_critical(self):
        with self.lock:
            self._critical_depth = max(0, self._critical_depth - 1)

    def critical_guard(self):
        import contextlib
        @contextlib.contextmanager
        def _cm():
            self.enter_critical()
            try:
                yield
            finally:
                self.exit_critical()
        return _cm()

    def is_busy(self):
        w = getattr(self, "_active_worker", None)
        return bool(w is not None and w.is_alive())

    def begin_job(self):
        with self.lock:
            self.job_id += 1
            self.cancel_event = threading.Event()
            self.stop_worker = False
            self._critical_depth = 0
            return self.job_id, self.cancel_event

    def set_status(self, status, message, step=None):
        with self.lock:
            if self.status == "cancelled" and self.cancel_event.is_set() and status in ("success", "working"):
                return
            self.status = status
            self.status_message = message
            if status != "error":
                self.last_error_details = None
            elif not self.last_error_details:
                title, reason, steps = humanize_adb_error(message)
                self.last_error_details = {
                    "title": title,
                    "reason": reason,
                    "steps": steps,
                    "raw": message
                }
        self.log(message, level="info" if status != "error" else "error")


STATE = AppState()


def locate_or_download_adb():
    """Finds adb in bundle, bin/, system PATH, or downloads it automatically."""
    is_win = STATE.os_name == "windows"
    adb_binary = "adb.exe" if is_win else "adb"

    # 1. Check embedded resource path
    bundled_adb = get_resource_path(os.path.join("bin", adb_binary))
    if os.path.isfile(bundled_adb):
        if not is_win:
            try:
                os.chmod(bundled_adb, 0o755)
            except Exception:
                pass
        STATE.adb_path = bundled_adb
        STATE.adb_ready = True
        return bundled_adb

    # 2. Check core/bin/
    local_adb = os.path.join(BIN_DIR, adb_binary)
    if not os.path.isfile(local_adb):
        if STATE.os_name == "darwin":
            darwin_pkg = get_resource_path(os.path.join("bin", "adb-darwin"))
            if os.path.isfile(darwin_pkg):
                try:
                    import shutil
                    shutil.copy2(darwin_pkg, local_adb)
                except Exception:
                    local_adb = darwin_pkg
        elif STATE.os_name == "linux":
            linux_pkg = get_resource_path(os.path.join("bin", "adb-linux"))
            if os.path.isfile(linux_pkg):
                try:
                    import shutil
                    shutil.copy2(linux_pkg, local_adb)
                except Exception:
                    local_adb = linux_pkg

    if os.path.isfile(local_adb):
        if not is_win:
            try:
                os.chmod(local_adb, 0o755)
            except Exception:
                pass
        STATE.adb_path = local_adb
        STATE.adb_ready = True
        return local_adb

    # 3. Check system PATH
    system_adb = None
    try:
        which_cmd = ["where", "adb"] if is_win else ["which", "adb"]
        res = subprocess.run(which_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0:
            lines = res.stdout.strip().splitlines()
            if lines:
                system_adb = lines[0].strip()
    except Exception:
        pass

    if system_adb and os.path.isfile(system_adb):
        STATE.adb_path = system_adb
        STATE.adb_ready = True
        return system_adb

    # 4. Auto-download from Google
    STATE.log("ADB не найден на компьютере. Загружаем официальный Google Platform-Tools...", "warning")
    os.makedirs(BIN_DIR, exist_ok=True)

    urls = {
        "windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
        "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
        "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip"
    }
    url = urls.get(STATE.os_name, urls["windows"])
    try:
        import urllib.request
        import zipfile
        import io

        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
        z = zipfile.ZipFile(io.BytesIO(data))
        for member in z.namelist():
            filename = os.path.basename(member)
            if not filename:
                continue
            if filename in ["adb", "adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll", "lib64"]:
                target_path = os.path.join(BIN_DIR, filename)
                with open(target_path, "wb") as f:
                    f.write(z.read(member))
                if not is_win:
                    os.chmod(target_path, 0o755)
        if os.path.isfile(local_adb):
            if not is_win:
                os.chmod(local_adb, 0o755)
            STATE.adb_path = local_adb
            STATE.adb_ready = True
            STATE.log("ADB успешно загружен и подготовлен!", "success")
            return local_adb
    except Exception as e:
        STATE.log(f"Не удалось автоматически загрузить ADB: {e}", "error")

    STATE.adb_ready = False
    return None


def _save_emulator_state(state, state_file):
    try:
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, state_file)
    except Exception:
        pass


def run_emulator_adb(args):
    """
    If Head Unit emulator is active (port published in .emulator_port),
    routes ADB commands directly to the emulator in real time via loopback IPC.
    """
    port_file = os.path.join(BASE_DIR, ".emulator_port")
    if not os.path.isfile(port_file):
        return None

    try:
        with open(port_file, "r", encoding="utf-8") as f:
            port = int(f.read().strip())
    except Exception:
        return None

    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.35)
        s.connect(("127.0.0.1", port))
        payload = json.dumps({"action": args[0] if args else "", "args": args})
        s.sendall(payload.encode("utf-8") + b"\n")
        raw = b""
        while b"\n" not in raw:
            chunk = s.recv(1024)
            if not chunk:
                break
            raw += chunk
        s.close()
        if raw:
            data = json.loads(raw.decode("utf-8").strip())
            return data.get("code", 0), data.get("out", ""), data.get("err", "")
    except (ConnectionRefusedError, socket.timeout):
        try:
            if os.path.isfile(port_file):
                os.remove(port_file)
        except Exception:
            pass
    except Exception:
        pass

    return None


def _legacy_emulator_fallback(args):

    state_file = os.path.join(BASE_DIR, ".emulator_state.json")
    if not os.path.isfile(state_file):
        return None

    state = None
    for _ in range(3):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
            break
        except Exception:
            time.sleep(0.03)

    if not state or not state.get("active"):
        return None

    now = time.time()
    if now - state.get("timestamp", 0) > 60.0:
        return None

    action = args[0] if args else ""
    is_rebooting = now < state.get("rebooting_until", 0.0)
    window_end = state.get("window_end", 0.0)
    in_reset_window = (now < window_end) if window_end > 0 else (state.get("in_reset_window", False) and state.get("window_remaining", 0) > 0)
    cable_ok = state.get("cable_connected", True)
    jumper_ok = state.get("jumper_inserted", True)
    vhal_ok = state.get("vhal_unlocked", False)
    toggle_ok = state.get("toggle_active", True) if state.get("toggle_installed", False) else True
    adb_open = cable_ok and not is_rebooting and (vhal_ok or (in_reset_window and jumper_ok)) and toggle_ok

    profile = state.get("profile", "2.1.4.5")

    if not cable_ok:
        if action == "devices":
            return 0, "List of devices attached\n\n", ""
        return 1, "", "error: no devices/emulators found"

    if action == "devices":
        if not adb_open:
            return 0, "List of devices attached\n\n", ""
        return 0, "List of devices attached\nGEELY-EX5-EMULATOR\tdevice\n", ""

    if action == "get-state":
        if is_rebooting:
            return 1, "", "error: device offline"
        if not adb_open:
            return 1, "", "error: no devices/emulators found"
        return 0, "device", ""

    if not adb_open:
        return 1, "", "error: device not found (ADB is closed)"

    if action == "root":
        if profile == "2.2.0" and not state.get("gt_root_forced"):
            return 1, "", "adbd cannot run as root in production builds"
        return 0, "adbd is already running as root", ""

    if action == "wait-for-device":
        return 0, "", ""

    if action == "remount":
        state["remounted_rw"] = True
        _save_emulator_state(state, state_file)
        return 0, "remount succeeded", ""

    if action == "reboot":
        state["rebooting_until"] = now + 4.0
        state["remounted_rw"] = False
        state["gt_root_forced"] = False
        _save_emulator_state(state, state_file)
        return 0, "", ""

    if action == "push":
        dest = args[2] if len(args) > 2 else ""
        return 0, f"1 file pushed: {dest}", ""

    if action == "install":
        state["toggle_installed"] = True
        _save_emulator_state(state, state_file)
        return 0, "Success", ""

    if action == "shell":
        cmd = " ".join(args[1:]) if len(args) > 1 else ""

        if "toggle_disable" in cmd or "persist.adb.enable 0" in cmd:
            state["toggle_active"] = False
            _save_emulator_state(state, state_file)
            return 0, "ADB disabled via Toggle", ""

        if "toggle_enable" in cmd or "persist.adb.enable 1" in cmd:
            state["toggle_active"] = True
            _save_emulator_state(state, state_file)
            return 0, "ADB enabled via Toggle", ""

        if cmd == "id -u":
            if profile == "2.2.0" and not state.get("gt_root_forced"):
                return 0, "2000", ""
            return 0, "0", ""

        if "service.adb.root 1" in cmd:
            state["gt_root_forced"] = True
            _save_emulator_state(state, state_file)
            return 0, "", ""

        if cmd.startswith("getprop ro.product.model"):
            return 0, "Geely EX5 EM-i", ""

        if cmd.startswith("getprop ro.build.display.id"):
            if profile == "early":
                return 0, "FlymeAuto-2.1.0-e245", ""
            elif profile == "2.1.4.5":
                return 0, "FlymeAuto-2.1.4.5-e245_eu", ""
            return 0, "FlymeAuto-2.2.0-GMC-p145", ""

        if cmd.startswith("getprop ro.vendor.ecarx.app_verify"):
            if profile in ["early", "2.2.0"]:
                return 0, "", ""
            return 0, "false" if state.get("parrot_disabled") else "true", ""

        if cmd.startswith("getprop ro.boot.veritymode"):
            return 0, "enforcing" if profile == "2.2.0" else "disabled", ""

        if cmd.startswith("getprop sys.boot_completed"):
            if now < state.get("rebooting_until", 0.0):
                return 0, "0", ""
            return 0, "1", ""

        if "[ -d /system/etc/security/parrot ]" in cmd:
            has_dir = profile in ["early", "2.1.4.5"]
            return 0, "1" if has_dir else "0", ""

        if "557872680" in cmd:
            if profile == "2.2.0" and not state.get("gt_root_forced"):
                return 1, "Must be root to access vehicle HAL", ""
            if not jumper_ok:
                return 1, "VHAL: Jumper not detected, hardware strap missing", ""
            state["vhal_unlocked"] = True
            _save_emulator_state(state, state_file)
            return 0, "Set property: 557872680 to i: 0 a: 0", ""

        if "pm list packages -e" in cmd:
            if state.get("verifier_disabled"):
                return 0, "", ""
            return 0, "package:com.ecarx.xsfinstallverifier", ""

        if "pm list packages" in cmd:
            pkgs = ["package:com.android.settings", "package:com.ecarx.system"]
            if state.get("toggle_installed"):
                pkgs.append("package:com.yahooeu2k.ex5.adbtoggle")
            return 0, "\n".join(pkgs), ""

        if "pm disable-user" in cmd and "com.ecarx.xsfinstallverifier" in cmd:
            state["verifier_disabled"] = True
            _save_emulator_state(state, state_file)
            return 0, "Package com.ecarx.xsfinstallverifier new state: disabled-user", ""

        if "gt-unlock.sh" in cmd:
            if "rescue" in cmd:
                state["scratch_parked"] = True
                _save_emulator_state(state, state_file)
                return 0, "GT:REBOOT", ""

            state["verifier_disabled"] = True
            if profile == "early":
                _save_emulator_state(state, state_file)
                return 0, "Проверка подписи Parrot: на этой прошивке она включена всегда и выключателя не имеет\nGT:PARROT", ""

            if profile == "2.1.4.5":
                if not state.get("remounted_rw"):
                    _save_emulator_state(state, state_file)
                    return 0, "Проверяющий установок (AutoInstallVerifier): выключен\nПроверка подписи Parrot: включена, открываю системные разделы\nGT:REMOUNT", ""
                else:
                    state["parrot_disabled"] = True
                    _save_emulator_state(state, state_file)
                    return 0, "Проверка подписи Parrot: выключена в файле, нужна перезагрузка\nGT:REBOOT", ""

            if profile == "2.2.0":
                state["scratch_parked"] = True
                if not state.get("mark_remount"):
                    state["mark_remount"] = True
                    _save_emulator_state(state, state_file)
                    return 0, "Проверяющий установок (AutoInstallVerifier): нет или уже выключен\nПроверка подписи Parrot: на этой прошивке её нет\nСлой прежней прошивки отодвинут в разделе scratch\nОткрываю системные разделы для нижней панели и медиамоста\nGT:REMOUNT", ""
                else:
                    state["mark_remount"] = False
                    _save_emulator_state(state, state_file)
                    return 0, "Проверка подписи Parrot: на этой прошивке её нет\nGT:OK", ""

        if "/system/etc/security/parrot/" in cmd:
            _save_emulator_state(state, state_file)
            return 0, "", ""

        return 0, "", ""

    return 0, "", ""


def run_adb(args, timeout=30):
    """Executes an adb command safely without opening popup windows and with robust UTF-8 encoding."""
    # 0. Check virtual stand emulator
    emu_res = run_emulator_adb(args)
    if emu_res is not None:
        return emu_res

    if not STATE.adb_path or not os.path.isfile(STATE.adb_path):
        locate_or_download_adb()
        if not STATE.adb_path:
            return -1, "", "ADB недоступен"

    adb_args = list(args)
    if (
        STATE.device_serial
        and adb_args
        and adb_args[0] not in ("devices", "kill-server", "start-server", "version", "-s")
    ):
        adb_args = ["-s", STATE.device_serial] + adb_args
    cmd = [STATE.adb_path] + adb_args
    try:
        creationflags = 0x08000000 if STATE.os_name == "windows" else 0
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "Таймаут команды ADB"
    except Exception as e:
        return -1, "", str(e)


def kill_adb_processes():
    """Kills conflicting adb server processes to free the port and restarts daemon."""
    STATE.log("Очищаем зависшие процессы ADB в системе...", "cmd")
    try:
        if STATE.adb_path and os.path.isfile(STATE.adb_path):
            subprocess.run([STATE.adb_path, "kill-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass
    try:
        if STATE.os_name == "windows":
            subprocess.run(["taskkill", "/F", "/IM", "adb.exe"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run(["killall", "-9", "adb"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    time.sleep(1)
    code, stdout, stderr = run_adb(["start-server"], timeout=10)
    if code == 0:
        STATE.set_status("success", "Служба ADB успешно перезапущена с нуля")
        STATE.log("Служба ADB перезапущена с нуля", "success")
    else:
        title, reason, steps = humanize_adb_error(stderr or stdout, context="Не удалось запустить сервер ADB")
        STATE.set_error(title, reason, steps, raw=stderr or stdout)


def _is_adb_process_running():
    """Returns True if an adb server/client process is still alive (best-effort)."""
    try:
        if STATE.os_name == "windows":
            cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq adb.exe", "/NH"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=cf,
            )
            return "adb.exe" in (res.stdout or "").lower()
        res = subprocess.run(
            ["pgrep", "-x", "adb"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=4,
        )
        return res.returncode == 0 and bool((res.stdout or "").strip())
    except Exception:
        return False


def stop_adb_server():
    """Completely terminates ADB server processes so that the browser (WebUSB) can exclusively access the vehicle."""
    STATE.log("Останавливаем службу ADB для освобождения USB-разъёма...", "cmd")
    cf = getattr(subprocess, "CREATE_NO_WINDOW", 0) if STATE.os_name == "windows" else 0
    try:
        if STATE.adb_path and os.path.isfile(STATE.adb_path):
            subprocess.run([STATE.adb_path, "kill-server"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, creationflags=cf)
    except Exception:
        pass
    try:
        if STATE.os_name == "windows":
            subprocess.run(["taskkill", "/F", "/IM", "adb.exe"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, creationflags=cf)
        else:
            subprocess.run(["killall", "-9", "adb"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            subprocess.run(["pkill", "-9", "-x", "adb"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass
    still_running = False
    for _ in range(4):
        if not _is_adb_process_running():
            still_running = False
            break
        still_running = True
        time.sleep(0.35)
    else:
        time.sleep(0.25)
    if not still_running:
        # Short grace delay so Windows/macOS releases the exclusive WinUSB/IOKit handle
        time.sleep(0.35)
    STATE.device_state = "disconnected"
    STATE.device_serial = None
    if still_running:
        STATE.log("ВНИМАНИЕ: процесс adb ещё запущен (возможно, открыт от администратора или другим софтом). Закройте его вручную, иначе браузер не увидит ГУ.", "warning")
        return False
    STATE.log("Фоновая служба ADB остановлена. USB-порт полностью передан браузеру.", "success")
    return True


def reclaim_adb_connection(retries=4, delay=0.8, force_usb_reset=False):
    """
    Unified ADB/USB recovery: restarts local adb daemon, checks devices, and if still
    missing (or force_usb_reset=True), automatically enables/restarts disabled or
    browser-locked ADB Gadget PnP devices in Windows.
    """
    STATE.log("Перехватываем управление USB-портом: перезапуск службы ADB...", "cmd")
    kill_adb_processes()
    time.sleep(0.4)
    if not force_usb_reset:
        for _ in range(max(1, retries // 2)):
            if check_devices():
                return True
            time.sleep(delay)

    # Auto-heal disabled / errored / WebUSB-held ADB gadget in Windows
    h = heal_windows_adb_usb(auto_enable=True)
    STATE.last_usb_heal = h
    if h.get("healed"):
        STATE.log("🔧 Windows переподключила ADB-адаптер автоматически — проверяем связь...", "success")
        time.sleep(1.5)
    elif h.get("admin_needed"):
        STATE.log("⚠️ Браузер/Windows удерживает ADB gadget, а прав Администратора для автосброса не хватило.", "warning")

    for _ in range(retries):
        if check_devices():
            return True
        time.sleep(delay)
    return False


def check_devices():
    """Checks connected devices."""
    code, stdout, _ = run_adb(["devices"])
    if code != 0:
        STATE.device_state = "error"
        STATE.device_serial = None
        return False

    lines = stdout.splitlines()[1:] if stdout else []
    devices = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])

    if len(devices) == 1:
        STATE.device_serial = devices[0]
        STATE.device_state = "connected"
        return True
    elif len(devices) > 1:
        STATE.device_serial = None
        STATE.device_state = "multiple"
        STATE.last_test = None
        return False
    else:
        STATE.device_serial = None
        STATE.device_state = "disconnected"
        STATE.last_test = None
        return False


def heal_windows_adb_usb(auto_enable=True):
    """
    Checks Windows PnP devices for disabled or errored ADB / Android Gadget devices
    and attempts to automatically enable/restart them via pnputil (no external deps).
    Returns dict: {"disabled": [...], "error": [...], "healed": bool, "admin_needed": bool}.
    """
    res = {"disabled": [], "error": [], "healed": False, "admin_needed": False}
    if platform.system() != "Windows":
        return res
    try:
        cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        p = subprocess.run(
            ["pnputil", "/enum-devices", "/connected"],
            capture_output=True, text=True, timeout=5, creationflags=cf,
            encoding="utf-8", errors="replace"
        )
        if p.returncode != 0 or not p.stdout:
            return res
        blocks = re.split(r"\r?\n\s*\r?\n", p.stdout)
        for blk in blocks:
            low = blk.lower()
            if not any(k in low for k in ["adb", "android", "gadget"]):
                continue
            m_id = re.search(r"(?:Instance ID|Код экземпляра|ИД экземпляра)\s*:\s*(.+)", blk, re.I)
            m_st = re.search(r"(?:Status|Состояние)\s*:\s*(.+)", blk, re.I)
            if not m_id or not m_st:
                continue
            inst_id = m_id.group(1).strip()
            st_txt = m_st.group(1).strip().lower()
            is_dis = any(w in st_txt for w in ["disabled", "отключен", "остановлен"])
            is_err = any(w in st_txt for w in ["problem", "error", "проблем", "ошибк"])
            if is_dis:
                res["disabled"].append(inst_id)
                if auto_enable:
                    p2 = subprocess.run(["pnputil", "/enable-device", inst_id], capture_output=True, timeout=5, creationflags=cf)
                    if p2.returncode == 0:
                        res["healed"] = True
                    else:
                        res["admin_needed"] = True
            elif is_err:
                res["error"].append(inst_id)
                if auto_enable:
                    p2 = subprocess.run(["pnputil", "/restart-device", inst_id], capture_output=True, timeout=6, creationflags=cf)
                    if p2.returncode == 0:
                        res["healed"] = True
                    else:
                        res["admin_needed"] = True
    except Exception:
        pass
    return res


def ensure_root(timeout=60):
    """
    Ensures root access (UID 0), handling cases where adbd restarts after boot
    or drops root privileges on newer 2.2.0 / GMC firmwares.
    Matches gt_root logic from the official GeelyTune unlock scripts.
    """
    # 0. Fast check: maybe we already have root
    code_id, out_id, _ = run_adb(["shell", "id", "-u"], timeout=5)
    if code_id == 0 and out_id.strip() == "0":
        return True

    # 1. Standard adb root attempt (safe for 2.1.4.x and 2.1.3)
    STATE.log("🔑 Запрашиваем права root (ГУ на 2–3 сек переподключит USB — это штатно)...", "info")
    code_r, out_r, err_r = run_adb(["root"], timeout=10)
    combined_r = f"{out_r} {err_r}".lower()
    time.sleep(2.5)
    run_adb(["wait-for-device"], timeout=8)

    code_id, out_id, _ = run_adb(["shell", "id", "-u"], timeout=5)
    if code_id == 0 and out_id.strip() == "0":
        return True

    # 2. Retry loop: avoid spamming ctl.restart adbd while device is offline or settling
    start_time = time.time()
    iteration = 0
    usb_heal_tried = False
    while time.time() - start_time < timeout:
        if STATE.stop_worker:
            return False

        # Ensure device is online before trying root escalation
        c_st, out_st, _ = run_adb(["get-state"], timeout=3)
        if c_st != 0 or out_st.strip() != "device":
            if not usb_heal_tried and (time.time() - start_time) > 4.0:
                usb_heal_tried = True
                reclaim_adb_connection(retries=3, delay=0.8, force_usb_reset=True)
                continue
            time.sleep(1.5)
            iteration += 1
            continue

        code_id, out_id, _ = run_adb(["shell", "id", "-u"], timeout=5)
        if code_id == 0 and out_id.strip() == "0":
            return True

        if "cannot run as root" in combined_r or iteration >= 2:
            # 2.2.0 / stubborn adbd fallback: setprop + restart adbd, then wait for reconnect
            run_adb(["shell", "setprop service.adb.root 1; setprop ctl.restart adbd"], timeout=5)
            time.sleep(3)
            run_adb(["wait-for-device"], timeout=8)
        else:
            code_r, out_r, err_r = run_adb(["root"], timeout=8)
            combined_r = f"{out_r} {err_r}".lower()
            time.sleep(2.5)
            run_adb(["wait-for-device"], timeout=6)

        code_id, out_id, _ = run_adb(["shell", "id", "-u"], timeout=5)
        if code_id == 0 and out_id.strip() == "0":
            return True
        iteration += 1

    return False


def test_adb_connection():
    """Runs a comprehensive test of the ADB connection, head unit state, and security locks."""
    STATE.log("🔍 Запуск проверки связи с автомобилем (Тест ADB)...", "cmd")

    if not STATE.adb_path or not os.path.isfile(STATE.adb_path):
        locate_or_download_adb()
        if not STATE.adb_path:
            res = {
                "ok": False,
                "connected": False,
                "error": "ADB не найден на компьютере",
                "recommendation": "check_adb"
            }
            STATE.last_test = res
            STATE.log("❌ Ошибка: исполняемый файл ADB не найден.", "error")
            return res

    # 1. Devices check
    code, stdout, _ = run_adb(["devices"], timeout=5)
    lines = stdout.splitlines()[1:] if stdout else []
    connected_devs = []
    unauth_devs = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2:
            if parts[1] == "device":
                connected_devs.append(parts[0])
            elif parts[1] == "unauthorized":
                unauth_devs.append(parts[0])

    if unauth_devs and not connected_devs:
        STATE.device_state = "unauthorized"
        STATE.log("⚠️ Найдено устройство, но требуется авторизация отладки на экране авто (unauthorized).", "warning")
        res = {
            "ok": True,
            "connected": False,
            "state": "unauthorized",
            "message": "Требуется подтвердить отладку по USB на экране мультимедиа",
            "recommendation": "authorize"
        }
        STATE.last_test = res
        return res

    if not connected_devs:
        if reclaim_adb_connection(retries=2, delay=0.8, force_usb_reset=True) and STATE.device_serial:
            connected_devs = [STATE.device_serial]

    if not connected_devs:
        STATE.device_state = "disconnected"
        STATE.device_serial = None
        title, reason, steps = humanize_adb_error("no devices/emulators found")
        h = getattr(STATE, "last_usb_heal", None) or {}
        if h.get("admin_needed"):
            reason = "ADB-адаптер в Диспетчере устройств Windows отключён или занят браузером, а программе не хватило прав Администратора его включить."
            steps = [
                "Закройте вкладку GeelyTune в браузере (если открыта) и переткните USB-кабель в машине.",
                "Или откройте Диспетчер устройств Windows → правый клик на «ADB gadget» → «Включить» (либо запустите программу от Администратора)."
            ]
        STATE.log("Автомобиль не обнаружен на шине USB (список adb devices пуст)", "warning")
        STATE.set_error(title, reason, steps, raw="no devices/emulators found")
        res = {
            "ok": False,
            "connected": False,
            "state": "disconnected",
            "message": title,
            "reason": reason,
            "steps": steps,
            "recommendation": "not_connected"
        }
        STATE.last_test = res
        return res

    if len(connected_devs) > 1:
        STATE.device_serial = None
        STATE.device_state = "multiple"
        msg = f"Обнаружено несколько Android-устройств ({len(connected_devs)}). Отключите лишние устройства (телефоны/эмуляторы), оставив только ГУ."
        STATE.log(f"[!] {msg}", "error")
        STATE.set_error("Подключено несколько устройств ADB", msg, ["Отключите от ПК телефоны/планшеты/эмуляторы и оставьте только кабель к ГУ."], raw="multiple devices")
        res = {"ok": False, "connected": False, "state": "multiple", "message": "Подключено несколько устройств ADB", "reason": msg, "recommendation": "multiple"}
        STATE.last_test = res
        return res

    serial = connected_devs[0]
    STATE.device_serial = serial
    STATE.device_state = "connected"
    STATE.log(f"✅ Автомобиль успешно подключен! Серийный номер: {mask_serial(serial)}", "success")

    # 2. Test root access
    STATE.log("🔑 Проверка доступа суперпользователя (adb root)...", "cmd")
    root_ok = ensure_root(timeout=8)
    if root_ok:
        STATE.log("✅ Root-доступ подтверждён (UID: 0).", "success")
    else:
        code_id, out_id, _ = run_adb(["shell", "id", "-u"], timeout=3)
        STATE.log(f"⚠️ Root-доступ ограничен или не предоставлен (UID: {out_id or 'неизвестно'}).", "warning")

    # 3. Read firmware & system properties
    STATE.log("📋 Считывание сведений об устройстве (ADB getprop)...", "cmd")
    _, fw_build, _ = run_adb(["shell", "getprop", "ro.build.display.id"], timeout=5)
    _, fw_inc, _ = run_adb(["shell", "getprop", "ro.build.version.incremental"], timeout=5)
    _, model, _ = run_adb(["shell", "getprop", "ro.product.model"], timeout=5)
    _, product_device, _ = run_adb(["shell", "getprop", "ro.product.device"], timeout=5)
    _, android_rel, _ = run_adb(["shell", "getprop", "ro.build.version.release"], timeout=5)

    build_id = (fw_build.strip() or fw_inc.strip())
    android_ver = android_rel.strip()
    dev_clean = (product_device or "").strip()
    if "p145_eu" in dev_clean:
        dev_tag = " (p145_eu • EM-i/X80)"
    elif "e245_eu" in dev_clean:
        dev_tag = " (e245_eu • EV)"
    elif dev_clean:
        dev_tag = f" ({dev_clean})"
    else:
        dev_tag = ""
    model_info = (model.strip() or "Штатное ГУ Geely") + dev_tag

    if android_ver and build_id:
        os_info = f"Android {android_ver} ({build_id})"
    elif android_ver:
        os_info = f"Android {android_ver}"
    elif build_id:
        os_info = build_id
    else:
        os_info = "ОС Android"

    STATE.log(f"🚘 Модель ГУ: {model_info} | {os_info}", "info")

    # 4. Check Parrot app_verify and firmware generation
    rc_p1, parrot_val, err_p1 = run_adb(["shell", "getprop", "ro.vendor.ecarx.app_verify"], timeout=5)
    parrot_val = (parrot_val or "").strip().lower()
    code_pdir, out_pdir, err_pdir = run_adb(["shell", "[ -d /system/etc/security/parrot ] && echo 1 || echo 0"], timeout=5)
    has_parrot_dir = (code_pdir == 0 and (out_pdir or "").strip() == "1")
    parrot_read_err = (rc_p1 != 0 or code_pdir != 0)

    _ver_hint = get_fw_ver_hint(fw_inc)

    if parrot_read_err:
        parrot_locked = True
        parrot_status_desc = "unknown"
        fw_family = "Ошибка чтения ADB"
        STATE.log("⚠️ Не удалось прочитать статус защиты Parrot (сбой связи ADB).", "warning")
    elif parrot_val == "true":
        parrot_locked = True
        parrot_status_desc = "locked"
        fw_family = f"Ветка {_ver_hint} (Parrot отключаемый)"
        STATE.log(f"🔒 Защита Parrot: ВКЛЮЧЕНА (ветка {_ver_hint}; для отключения нужен remount).", "warning")
    elif parrot_val == "false":
        parrot_locked = False
        parrot_status_desc = "disabled"
        fw_family = f"Ветка {_ver_hint} (Parrot уже выключен)"
        STATE.log(f"🔓 Защита Parrot: ВЫКЛЮЧЕНА (ветка {_ver_hint}, установка любых APK разрешена).", "success")
    elif has_parrot_dir:
        parrot_locked = True
        parrot_status_desc = "hardcoded"
        fw_family = "Ветка ~2.1.3 / ранняя (Parrot вшит намертво)"
        STATE.log("ℹ️ Защита Parrot: РАННЯЯ ВЕТКА ~2.1.3 (под маской T1.0.0; защита вшита намертво без выключателя).", "warning")
        STATE.log("💡 На этой прошивке нет лимита скорости и нет мини-значков обогрева лобового в строке климата.", "info")
    else:
        parrot_locked = False
        parrot_status_desc = "absent"
        fw_family = "Ветка ~2.2.0 (Parrot отсутствует)"
        STATE.log("🔓 Защита Parrot: ОТСУТСТВУЕТ (ветка ~2.2.0 под маской T1.0.0; ориентир: пункт «Лимит скорости» в меню ГУ).", "success")

    inc_ver = fw_inc.strip()
    inc_tag = f" [{inc_ver}]" if inc_ver else ""
    if android_ver:
        os_info = f"Android {android_ver}{inc_tag} • {fw_family}"
    else:
        os_info = f"{inc_ver} • {fw_family}" if inc_ver else fw_family

    # 4b. Check SELinux mode & build type (works even without root)
    rc_sec, sec_out, err_sec = run_adb(
        ["shell", "echo selinux=$(getenforce 2>/dev/null); echo btype=$(getprop ro.build.type); echo dbg=$(getprop ro.debuggable)"],
        timeout=4,
    )
    selinux_mode, build_type, ro_debuggable = "", "", ""
    for sln in (sec_out or "").splitlines():
        if sln.startswith("selinux="):
            selinux_mode = sln.split("=", 1)[1].strip()
        elif sln.startswith("btype="):
            build_type = sln.split("=", 1)[1].strip()
        elif sln.startswith("dbg="):
            ro_debuggable = sln.split("=", 1)[1].strip()
    is_enforcing = ("enforcing" in selinux_mode.lower())
    is_user_build = (build_type.lower() == "user" or ro_debuggable == "0")
    if is_enforcing and is_user_build:
        selinux_badge = "\033[91m[ Enforcing • user (ROOT ЗАКРЫТ) ]\033[0m"
        STATE.log("⛔ ВНИМАНИЕ: сборка user (ro.debuggable=0) + SELinux Enforcing — root, remount и системные панели недоступны!", "error")
    elif is_enforcing:
        selinux_badge = f"\033[93m[ Enforcing • {build_type or 'userdebug'} (твики огранич.) ]\033[0m"
        STATE.log("⚠️ SELinux Enforcing (строгий режим), но сборка userdebug — root есть; системные твики требуют адаптации.", "warning")
    elif selinux_mode:
        selinux_badge = f"\033[92m[ {selinux_mode} • {build_type or 'userdebug'} (полный доступ) ]\033[0m"
    else:
        selinux_badge = ""

    # 5. Check AutoInstallVerifier package
    rc_pm, pm_out, err_pm = run_adb(["shell", "pm", "list", "packages", "-e"], timeout=8)
    verifier_read_err = (rc_pm != 0)
    if verifier_read_err:
        verifier_active = True
        STATE.log("⚠️ Не удалось проверить AutoInstallVerifier (сбой связи ADB).", "warning")
    else:
        verifier_active = "com.ecarx.xsfinstallverifier" in (pm_out or "")
        if verifier_active:
            STATE.log("🔒 Системный верификатор AutoInstallVerifier: АКТИВЕН", "warning")
        else:
            STATE.log("🔓 Системный верификатор AutoInstallVerifier: ОТКЛЮЧЕН или отсутствует", "success")

    # 6. Check toggle app and GMC package markers (check both user 10 driver profile and all users)
    rc_u10, toggle_u10, err_u10 = run_adb(["shell", "pm", "list", "packages", "--user", "10"], timeout=5)
    rc_all, toggle_all, err_all = run_adb(["shell", "pm", "list", "packages", "-u"], timeout=5)
    pkg_read_err = (rc_u10 != 0 and rc_all != 0)
    toggle_out = f"{toggle_u10 or ''}\n{toggle_all or ''}"
    toggle_fb = ""
    if not pkg_read_err and not toggle_out.strip():
        rc_fb, toggle_fb, _ = run_adb(["shell", "pm", "list", "packages"], timeout=5)
        if rc_fb != 0:
            pkg_read_err = True
        toggle_out = toggle_fb
    toggle_installed = (not pkg_read_err) and any(pkg in toggle_out for pkg in ["com.yahooeu2k.ex5.adbtoggle", "com.geely.adbtoggle", "adbtoggle", "geelyadbtoggle"])
    gt_installed = (not pkg_read_err) and ("dev.mertsalov.geelytune" in toggle_out)
    gmb_pkg_installed = (not pkg_read_err) and ("dev.mertsalov.geelymediabridge" in toggle_out)
    gt_version = ""
    gmb_version = ""
    if gt_installed or gmb_pkg_installed:
        pkgs_q = []
        if gt_installed:
            pkgs_q.append("echo GT=$(dumpsys package dev.mertsalov.geelytune 2>/dev/null | grep -m1 versionName=)")
        if gmb_pkg_installed:
            pkgs_q.append("echo GMB=$(dumpsys package dev.mertsalov.geelymediabridge 2>/dev/null | grep -m1 versionName=)")
        rc_pv, pv_out, _ = run_adb(["shell", "; ".join(pkgs_q)], timeout=5)
        if rc_pv == 0 and pv_out:
            m_gt = re.search(r"GT=.*versionName=([^\s]+)", pv_out)
            if m_gt:
                gt_version = m_gt.group(1).strip()
            m_gmb = re.search(r"GMB=.*versionName=([^\s]+)", pv_out)
            if m_gmb:
                gmb_version = m_gmb.group(1).strip()
    if pkg_read_err:
        STATE.log("⚠️ Не удалось прочитать список пакетов (сбой связи ADB).", "warning")
    elif toggle_installed:
        STATE.log("📱 Приложение переключателя ADB-Toggle: уже установлено на ГУ", "info")
    else:
        STATE.log("📱 Приложение переключателя ADB-Toggle: не найдено (будет установлено при необходимости)", "info")

    gmc_status, gmc_packages = detect_gmc_packages(toggle_u10 or toggle_fb, toggle_all)
    if gmc_status == "installed":
        fw_family = f"{fw_family} • GMC"
        os_info = f"Android {android_ver}{inc_tag} • {fw_family}" if android_ver else (f"{inc_ver} • {fw_family}" if inc_ver else fw_family)
        STATE.log("🧩 Обнаружена прошивка GMC (com.logstas.myregion).", "warning")
        STATE.log("💡 Перед обновлением у ОД — обновляйтесь у авторов GMC или просите дилера удалить её, иначе может слететь ADB.", "info")
    elif gmc_status == "traces":
        fw_family = f"{fw_family} • следы GMC"
        os_info = f"Android {android_ver}{inc_tag} • {fw_family}" if android_ver else (f"{inc_ver} • {fw_family}" if inc_ver else fw_family)
        STATE.log(f"ℹ️ Обнаружены следы GMC: {', '.join(gmc_packages[:5])}", "warning")

    # 7. Check super / scratch layout (Club 93% check)
    super_status = "unknown"
    super_badge = ""
    super_info = {}
    if root_ok:
        _, lp_out, _ = run_adb(["shell", "lpdump"], timeout=8)
        super_info = analyze_super_layout(lp_out)
        if super_info.get("super_bytes", 0) > 0:
            if not super_info["has_scratch"]:
                c_scr, _, _ = run_adb(
                    ["shell", "[ -e /dev/block/mapper/scratch ] || mount | grep -q ' on /mnt/scratch '"],
                    timeout=4,
                )
                if c_scr == 0:
                    super_info["has_scratch"] = True
            super_status, super_badge, s_lvl, s_msg = diagnose_super_status(super_info, parrot_status_desc, gmc_status=gmc_status)
            if s_msg:
                STATE.log(s_msg, s_lvl)
        else:
            STATE.log("ℹ️ Память super: не удалось прочитать разметку (lpdump).", "info")
    else:
        STATE.log("ℹ️ Память super: проверка пропущена (нужен adb root для чтения lpdump).", "info")

    # 8. Deep check: /maps, /data, /mnt/scratch via df -h & overlay components
    def _parse_df_partitions(df_text):
        parts = {}
        if not df_text:
            return parts
        tokens_buf = []
        for raw_line in df_text.splitlines():
            line = raw_line.strip()
            if not line or line.lower().startswith("filesystem"):
                continue
            cols = line.split()
            if len(cols) == 1:
                tokens_buf = cols
                continue
            if tokens_buf and len(cols) >= 5:
                cols = tokens_buf + cols
                tokens_buf = []
            else:
                tokens_buf = []
            if len(cols) >= 6:
                mnt = cols[-1]
                if mnt in ("/maps", "/data", "/mnt/scratch"):
                    parts[mnt] = {
                        "size": cols[1],
                        "used": cols[2],
                        "avail": cols[3],
                        "use_pct": cols[4],
                    }
        return parts

    def _size_to_gb(sz):
        try:
            s = sz.strip().upper()
            if s.endswith("G"):
                return float(s[:-1])
            if s.endswith("M"):
                return float(s[:-1]) / 1024.0
            if s.endswith("K"):
                return float(s[:-1]) / (1024.0 * 1024.0)
        except Exception:
            pass
        return -1.0

    _, df_out, _ = run_adb(["shell", "df", "-h"], timeout=5)
    df_parts = _parse_df_partitions(df_out)
    maps_info = df_parts.get("/maps")
    data_info = df_parts.get("/data")
    scratch_df = df_parts.get("/mnt/scratch")

    overlay_panel = False
    overlay_gmb = False
    has_old_overlays = False
    if root_ok:
        _, scr_out, _ = run_adb(
            ["shell", "ls /mnt/scratch/overlay/system/upper/priv-app /mnt/scratch/overlay/system/upper/etc 2>/dev/null; ls -d /mnt/scratch/old-* 2>/dev/null"],
            timeout=5,
        )
        scr_text = scr_out or ""
        overlay_panel = "AutoSystemUIPlugin" in scr_text
        overlay_gmb = "GeelyMediaBridge" in scr_text
        has_old_overlays = "old-" in scr_text

    maps_badge = ""
    if maps_info:
        m_avail_gb = _size_to_gb(maps_info["avail"])
        m_col = "\033[92m" if m_avail_gb >= 5.0 else "\033[93m"
        maps_badge = f"\033[97m{maps_info['used']}/{maps_info['size']}\033[0m (свободно {m_col}{maps_info['avail']}\033[0m)"

    data_badge = ""
    if data_info:
        d_avail_gb = _size_to_gb(data_info["avail"])
        d_col = "\033[92m" if d_avail_gb >= 3.0 else "\033[93m"
        data_badge = f"\033[97m{data_info['used']}/{data_info['size']}\033[0m (свободно {d_col}{data_info['avail']}\033[0m)"

    done_items = ["ADB открыт (root)" if root_ok else "ADB открыт (без root)"]
    if not parrot_locked:
        done_items.append("Parrot отключён")
    elif parrot_status_desc == "hardcoded":
        done_items.append("Parrot вшит (2.1.3)")
    if not verifier_active:
        done_items.append("Верификатор снят")
    if toggle_installed:
        done_items.append("ADB-Toggle")
    if super_info.get("has_scratch") or scratch_df:
        if super_status == "club93":
            done_items.append("scratch ~6G (клуб 93%)")
        else:
            scr_sz = scratch_df["size"] if scratch_df else f"~{super_info.get('scratch_bytes', 0) / (1024**3):.1f}G"
            done_items.append(f"scratch {scr_sz}")
    if gt_installed:
        done_items.append(f"GeelyTune v{gt_version}" if gt_version else "GeelyTune")
    if gmc_status == "installed":
        done_items.append("GMC")
    elif gmc_status == "traces":
        done_items.append("следы GMC")
    if overlay_panel:
        done_items.append("Нижняя панель")
    if overlay_gmb or gmb_pkg_installed:
        done_items.append(f"GMB v{gmb_version}" if gmb_version else "GMB")
    if has_old_overlays:
        done_items.append("old-* от старой прошивки")

    STATE.log(f"На ГУ уже есть: {', '.join(done_items)}", "info")
    part_parts = []
    if maps_info:
        part_parts.append(f"/maps: {maps_info['used']}/{maps_info['size']} (свободно {maps_info['avail']})")
    if data_info:
        part_parts.append(f"/data: свободно {data_info['avail']} из {data_info['size']}")
    if part_parts:
        STATE.log(f"Разделы: {' • '.join(part_parts)}", "info")

    read_error = parrot_read_err or verifier_read_err or pkg_read_err or (rc_sec != 0)
    needs_unlock = read_error or (parrot_locked and parrot_status_desc != "hardcoded") or verifier_active or not toggle_installed
    if read_error:
        recommendation = "retry_diag"
        err_detail = (err_p1 or err_pdir or err_pm or err_u10 or err_all or err_sec or "device offline").strip()
        STATE.log("⚠️ ВЕРДИКТ: Диагностика неполная (сбой связи ADB при чтении) — повторите проверку!", "error")
        STATE.set_error(
            "Диагностика неполная (сбой связи ADB)",
            "Во время опроса ГУ связь с устройством прервалась. Статус защиты определить не удалось.",
            ["Проверьте кабель USB и экран ГУ, затем повторите диагностику (пункт [3])."],
            raw=err_detail,
        )
    elif super_status == "risk_virgin":
        recommendation = "update_first"
        STATE.log("⚠️ ВЕРДИКТ: Постоянный ADB активен, но слот B пуст — remount заблокирован (защита от «клуба 93%»).", "warning")
        if parrot_status_desc == "hardcoded":
            STATE.log("🔒 Защита Parrot вшита: обычные APK, ГТ и ADB-Toggle без remount не встанут.", "warning")
            STATE.log("💡 Сначала обновитесь с флешки (2.1.4.2) или у ОД (2.2.0 / 2.2.0.1), не выключая ADB (проверьте флешкой)!", "info")
        elif parrot_status_desc == "locked":
            STATE.log("🔒 Защита Parrot ВКЛЮЧЕНА: обычные APK, ГТ и ADB-Toggle без remount не встанут.", "warning")
            STATE.log("💡 Сначала обновитесь у ОД до 2.2.0 / 2.2.0.1, не выключая ADB (проверьте флешкой)!", "info")
        else:
            STATE.log("💡 Можно ставить базовый GeelyTune и обычные APK (без Нижней панели и GMB до обновления).", "info")
            if not toggle_installed:
                STATE.log("💡 ADB-Toggle не установлен — перед поездкой к ОД проверьте флешкой, что ADB включён.", "warning")
        STATE.set_status("success", "Диагностика завершена (обнаружен риск «клуба 93%»)")
    elif needs_unlock:
        recommendation = "quick_unlock"
        STATE.log("💡 ВЕРДИКТ: ADB активен! Перемычка НЕ требуется.", "success")
        STATE.log("💡 Достаточно запустить экспресс-снятие ограничений в 1 клик (подходит для 2.1.4.5, 2.2.0 и GMC).", "success")
        STATE.set_status("success", "Диагностика завершена (требуется снятие ограничений)")
    else:
        recommendation = "ready"
        STATE.log("🎉 ВЕРДИКТ: Все блокировки уже сняты! ГУ готово к установке приложений и компонентов GeelyTune.", "success")
        STATE.set_status("success", "Диагностика завершена (ГУ готово)")

    res = {
        "ok": not read_error,
        "read_error": read_error,
        "connected": True,
        "serial": mask_serial(serial),
        "model": model_info,
        "firmware": os_info,
        "os_info": os_info,
        "root_ok": root_ok,
        "parrot_locked": parrot_locked,
        "parrot_status_desc": parrot_status_desc,
        "verifier_active": verifier_active,
        "toggle_installed": toggle_installed,
        "gt_installed": gt_installed,
        "gt_version": gt_version,
        "gmb_version": gmb_version,
        "gmc_status": gmc_status,
        "gmc_packages": gmc_packages,
        "overlay_panel": overlay_panel,
        "overlay_gmb": overlay_gmb or gmb_pkg_installed,
        "done_items": done_items,
        "super_status": super_status,
        "super_badge": super_badge,
        "super_info": super_info,
        "product_device": (product_device or "").strip(),
        "eligible_fw2142": is_eligible_for_fw2142(product_device, fw_inc, super_status),
        "maps_info": maps_info,
        "data_info": data_info,
        "maps_badge": maps_badge,
        "data_badge": data_badge,
        "selinux_mode": selinux_mode,
        "build_type": build_type,
        "ro_debuggable": ro_debuggable,
        "selinux_badge": selinux_badge,
        "needs_unlock": needs_unlock,
        "recommendation": recommendation,
        "message": "ADB активен! Перемычка не требуется." if needs_unlock else "ГУ полностью разблокировано!"
    }
    STATE.last_test = res
    return res


# ==================== STEP 2: FACTORY RESET CATCH ====================
def worker_catch_factory_reset():
    """Continuously waits for device reboot, grants root, and sets VHAL property with adaptive 2.2.0 support."""
    STATE.set_status("working", "Ожидание перезагрузки ГУ после сброса настроек... Не закрывайте окно!", 2)
    STATE.log("ВНИМАНИЕ: На экране авто перейдите: «Основное приложение» -> «Мой автомобиль» -> «Сброс к заводским настройкам» и согласитесь с предупреждениями.", "warning")
    STATE.log("💡 Как это работает: при сбросе система кратковременно открывает 20-секундное сервисное окно. Программа непрерывно сканирует USB и молниеносно фиксирует постоянный ADB.", "info")

    vhal_cmd = "/system/bin/lshal debug android.hardware.automotive.vehicle@2.0::IVehicle/default --set 557872680 i 0 a 0"
    attempt = 0

    while not STATE.stop_worker:
        code, stdout, _ = run_adb(["get-state"], timeout=2)
        if code != 0 or stdout != "device":
            time.sleep(0.2)
            continue

        attempt += 1
        STATE.log(f"⚡ Устройство обнаружено на шине USB! Попытка перехвата сервисного окна #{attempt}...", "cmd")

        # Fast multi-attempt loop inside the open 20-second window
        window_start = time.time()
        last_logged_out = None
        no_jumper_hits = 0
        while time.time() - window_start < 25 and not STATE.stop_worker:
            # 1. Immediate root request
            run_adb(["root"], timeout=3)

            # 2. Immediately send VHAL command directly without wasting time on remount
            code, out, err = run_adb(["shell", vhal_cmd], timeout=4)
            combined_out = f"{out} {err}".strip()

            if "Set property" in combined_out:
                play_sound("catch")
                STATE.log("🎉 УСПЕХ! Автомобиль подтвердил фиксацию порта (Set property)! Постоянный ADB активирован.", "success")
                STATE.set_status("success", "ADB зафиксирован! Перемычку НЕ трогаем. Подтвердите перезагрузку ГУ.", 3)
                return

            if "Must be root" in combined_out or "cannot run as root" in combined_out:
                # Trigger internal adbd root restart (crucial for 2.2.0 firmwares)
                run_adb(["shell", "setprop service.adb.root 1; setprop ctl.restart adbd"], timeout=2)
                time.sleep(0.4)
            elif combined_out:
                if combined_out != last_logged_out:
                    last_logged_out = combined_out
                    STATE.log(f"Ответ системы ГУ: {combined_out}")
                if "jumper not detected" in combined_out.lower():
                    no_jumper_hits += 1
                    if no_jumper_hits >= 5:
                        STATE.set_error(
                            "Перемычка не обнаружена (Jumper not detected)",
                            "ГУ вышло на связь, но сервисная перемычка не зафиксирована.",
                            [
                                "Проверьте, что перемычка установлена плотно и в нужные пины разъёма.",
                                "На прошивке 2.2.0 (263924) перемычка с завода закрыта — первичный ADB через неё не открывается.",
                            ],
                            raw="Jumper not detected",
                        )
                        return
                time.sleep(0.4)
            else:
                time.sleep(0.3)

        STATE.log("⚠️ Сервисное окно (20 сек) завершилось. Если окно закрылось раньше фиксации — снова нажмите «Сброс к заводским настройкам» на экране авто (скрипт продолжает сканирование)...", "warning")
        time.sleep(1)


def _wait_for_hu_reboot(prev_boot_id="", timeout=75, settle=3):
    """Waits for HU reboot completion using boot_id tracking and automatic USB/ADB reclaim."""
    time.sleep(10)
    start_time = time.time()
    reclaim_tried = False
    hint_shown = False
    while not STATE.stop_worker:
        elapsed = time.time() - start_time
        if elapsed > timeout:
            return False
        if not reclaim_tried and elapsed > 30:
            reclaim_tried = True
            reclaim_adb_connection(retries=2, delay=1.0, force_usb_reset=True)
        if not hint_shown and elapsed > 50:
            hint_shown = True
            STATE.log("⏳ ГУ долго не выходит на связь — если экран авто уже включился, переткните USB в машине!", "info")
        code, out, _ = run_adb(["shell", "getprop", "sys.boot_completed"], timeout=5)
        if code == 0 and out.strip() == "1":
            if prev_boot_id:
                _, cur_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
                cur_boot_id = cur_boot_id.strip()
                if cur_boot_id and cur_boot_id == prev_boot_id:
                    time.sleep(3)
                    continue
            time.sleep(settle)
            return True
        time.sleep(3)
    return False


# ==================== STEP 3: REBOOT & VERIFY ====================
def worker_reboot_and_verify():
    """Reboots HU and waits for full boot (jumper safely remains in place)."""
    STATE.set_status("working", "Перезагрузка ГУ (экран погаснет, это норма!). Ожидаем загрузку...", 3)
    STATE.log("⚠️ ВНИМАНИЕ: ЭКРАН АВТОМОБИЛЯ СЕЙЧАС ПОГАСНЕТ И ПЕРЕЗАГРУЗИТСЯ!", "warning")
    STATE.log("💡 Это абсолютно нормальный штатный процесс: ГУ перезагружается для сохранения постоянного ADB.", "info")
    STATE.log("⏳ Пожалуйста, не пугайтесь и ничего не трогайте! Экран мультимедиа включится сам через ~1 минуту.", "info")
    STATE.log("🔌 Провод USB и сервисную перемычку оставляем на месте, питание автомобиля не выключаем.", "info")

    # Read current boot session id before reboot to prevent catching stale status
    _, prev_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
    prev_boot_id = prev_boot_id.strip()

    run_adb(["reboot"], timeout=10)
    if not _wait_for_hu_reboot(prev_boot_id, timeout=75, settle=2):
        if STATE.stop_worker:
            return
        STATE.set_error(
            title="ГУ перезагрузилось, но не удалось поднять USB-связь",
            reason="Экран авто перезагрузился, но кабель или Windows не подняли ADB-порт автоматически. Перемычку и сброс повторять НЕ НУЖНО!",
            steps=[
                "1. Переткните USB-кабель именно в разъём автомобиля.",
                "2. Если открыта вкладка GeelyTune — закройте её (или включите «ADB gadget» в Диспетчере устройств).",
                "3. Продолжите с Пункта [2] меню (без перемычки)."
            ],
            raw="Boot verification timeout (110s)"
        )
        return

    STATE.log("✅ Экран автомобиля включился и полностью загрузился! Проверяем постоянство связи ADB...", "success")
    check_devices()
    if STATE.device_state == "connected":
        STATE.log("🎉 Связь подтверждена! ADB стабильно активен в системе ГУ.", "success")
        STATE.set_status("success", "ГУ перезагружено, ADB активен. Переходим к снятию системных ограничений.", 4)
    else:
        title, reason, steps = humanize_adb_error("no devices/emulators found", context="Потеряна связь с ГУ после перезагрузки")
        STATE.set_error(title, reason, steps, raw="check_devices != connected after reboot")


# ==================== STEP 4: UNLOCK PARROT & INSTALL TOGGLE ====================
def analyze_super_layout(lpdump_text):
    """Parse lpdump output to compute super/slot A/slot B/scratch sizes and remount risk."""
    res = {
        "super_bytes": 0,
        "slot_a_bytes": 0,
        "slot_b_bytes": 0,
        "scratch_bytes": 0,
        "has_scratch": False,
        "free_bytes": 0,
        "inactive_slot_bytes": 0,
        "est_scratch_bytes": 0,
        "after_remount_free_bytes": 0,
        "risk_empty_slot": False,
    }
    if not lpdump_text:
        return res

    m_super = re.search(
        r"Partition name:\s*super\b.*?Size:\s*(\d+)\s*bytes",
        lpdump_text,
        re.DOTALL,
    )
    if m_super:
        res["super_bytes"] = int(m_super.group(1))

    current_part = None
    in_extents = False
    for raw_line in lpdump_text.splitlines():
        line = raw_line.strip()
        if line.startswith("Name:"):
            part = line.split(":", 1)[1].strip()
            if part in ("super", "default") or part.startswith("siengine_"):
                current_part = None
            else:
                current_part = part
            in_extents = False
            continue
        if line.startswith("Extents:"):
            in_extents = True
            continue
        if line.startswith("------------------------") or line.startswith("Block device table:") or line.startswith("Super partition layout:"):
            current_part = None
            in_extents = False
            continue
        if in_extents and current_part:
            m_ext = re.match(r"(\d+)\s+\.\.\s+(\d+)\s+linear\s+super\b", line)
            if m_ext:
                start_s = int(m_ext.group(1))
                end_s = int(m_ext.group(2))
                b = (end_s - start_s + 1) * 512
                if current_part == "scratch":
                    res["scratch_bytes"] += b
                elif current_part.endswith("_a"):
                    res["slot_a_bytes"] += b
                elif current_part.endswith("_b"):
                    res["slot_b_bytes"] += b

    res["has_scratch"] = res["scratch_bytes"] > 0
    if res["super_bytes"] > 0:
        used = res["slot_a_bytes"] + res["slot_b_bytes"] + res["scratch_bytes"]
        res["free_bytes"] = max(0, res["super_bytes"] - used)
        res["inactive_slot_bytes"] = min(res["slot_a_bytes"], res["slot_b_bytes"])
        res["est_scratch_bytes"] = res["free_bytes"] // 2
        res["after_remount_free_bytes"] = res["free_bytes"] - res["est_scratch_bytes"]
        res["risk_empty_slot"] = (
            (not res["has_scratch"])
            and (res["inactive_slot_bytes"] < 512 * 1024 * 1024)
            and (res["after_remount_free_bytes"] < 9_800_000_000)
        )
    return res


def detect_gmc_packages(pkg_text_active="", pkg_text_uninstalled=""):
    """Detect GMC firmware or residual traces from `pm list packages` output."""
    def _extract(text):
        found = []
        for raw_line in (text or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            pkg = line.split(":", 1)[1].strip() if line.startswith("package:") else line
            low = pkg.lower()
            if "logstas" in low or "dayslar" in low or "com.gmc." in low:
                found.append(pkg)
        return found

    active = _extract(pkg_text_active)
    extra = _extract(pkg_text_uninstalled)
    all_pkgs = sorted(set(active + extra))
    if any(p.lower() == "com.logstas.myregion" for p in active):
        return "installed", all_pkgs
    if all_pkgs:
        return "traces", all_pkgs
    return "none", []


def diagnose_super_status(info, parrot_status_desc="", gmc_status="none"):
    """Classify super/scratch state for diagnostics (detects Club 93% or virgin slot B risk)."""
    if not info or info.get("super_bytes", 0) <= 0:
        return "unknown", "", "info", ""

    gb = 1024 ** 3
    free_gb = info.get("free_bytes", 0) / gb
    scratch_gb = info.get("scratch_bytes", 0) / gb
    has_scratch = bool(info.get("has_scratch"))
    empty_inactive = info.get("inactive_slot_bytes", 0) < 512 * 1024 * 1024
    is_220 = (parrot_status_desc == "absent")

    if is_220:
        tag = "2.2.0 + GMC" if gmc_status == "installed" else "2.2.0"
        badge = "OK (2.2.0 + GMC)" if gmc_status == "installed" else "OK (2.2.0)"
        if has_scratch:
            msg = f"Память super: уже на {tag} (scratch ~{scratch_gb:.2f} ГБ, свободно ~{free_gb:.2f} ГБ)."
        else:
            msg = f"Память super: уже на {tag} (свободно ~{free_gb:.2f} ГБ)."
        return "ok_220", badge, "success", msg

    if has_scratch and empty_inactive and info.get("free_bytes", 0) < 9_800_000_000:
        msg = (
            f"КЛУБ 93%: в super уже создан большой scratch (~{scratch_gb:.2f} ГБ), "
            f"свободно ~{free_gb:.2f} ГБ при пустом втором слоте. Обновление у дилера до 2.2.0 "
            f"(нужно ~9.6 ГБ) сейчас упадёт на 93% — ехать к ОД до решения вопроса бесполезно."
        )
        return "club93", "КЛУБ 93% (ОД УПАДЁТ)", "error", msg

    if (not has_scratch) and info.get("risk_empty_slot"):
        msg = (
            f"Память super: второй слот пуст, scratch ещё не создан (свободно ~{free_gb:.2f} ГБ). "
            f"На 2.2.0 к дилеру ехать МОЖНО — remount заблокирован до обновления, чтобы не попасть в «клуб 93%»."
        )
        return "risk_virgin", "РИСК (НЕ ДЕЛАТЬ REMOUNT)", "warning", msg

    if has_scratch:
        msg = f"Память super: для обновлений безопасно (scratch ~{scratch_gb:.2f} ГБ, свободно ~{free_gb:.2f} ГБ)."
    else:
        msg = f"Память super: оба слота заполнены (свободно ~{free_gb:.2f} ГБ, remount безопасен)."
    return "ok_ota", "OK (ДЛЯ ОД ГОТОВО)", "success", msg


def safe_remount(timeout=15):
    """Default-deny remount guard: allow `adb remount` ONLY when super/lpdump proves safety."""
    rc_lp, lp_out, lp_err = run_adb(["shell", "lpdump"], timeout=10)
    info = analyze_super_layout(lp_out) if rc_lp == 0 and (lp_out or "").strip() else {
        "super_bytes": 0, "slot_a_bytes": 0, "slot_b_bytes": 0,
        "scratch_bytes": 0, "free_bytes": 0, "est_scratch_bytes": 0,
        "has_scratch": False, "risk_empty_slot": False,
    }

    if not info["has_scratch"] and rc_lp == 0:
        c_sc, _, _ = run_adb(
            ["shell", "[ -e /dev/block/mapper/scratch ] || mount | grep -q ' on /mnt/scratch '"],
            timeout=5,
        )
        if c_sc == 0:
            info["has_scratch"] = True

    if info["has_scratch"]:
        STATE.log("ℹ️ Раздел scratch уже создан на ГУ — remount не заберёт дополнительное место.", "info")
    elif info["risk_empty_slot"]:
        gb = 1024 ** 3
        free_gb = info["free_bytes"] / gb
        est_gb = info["est_scratch_bytes"] / gb
        STATE.log(f"[!] СТОП! REMOUNT ЗАБЛОКИРОВАН: слот B пуст (свободно {free_gb:.1f} ГБ, scratch откусит ~{est_gb:.1f} ГБ -> клуб 93%).", "error")
        STATE.log("Постоянный ADB открыт! Если Parrot не блокирует — базовый GeelyTune (без Нижней панели и GMB) работает БЕЗ remount.", "success")
        STATE.log("Дальше: обновитесь до 2.2.0 / 2.2.0.1 (проверьте флешкой, что ADB включён).", "warning")
        STATE.set_error(
            "СТОП! REMOUNT ЗАБЛОКИРОВАН (ЗАЩИТА ОТ «КЛУБА 93%»)",
            (
                f"На этом ГУ второй слот памяти пустой (0 ГБ — заводская прошивка не обновлялась). "
                f"Первый же adb remount заберёт половину от {free_gb:.1f} ГБ (~{est_gb:.1f} ГБ) под раздел scratch, "
                f"из-за чего будущее обновление до 2.2.0 (нужно ~9.6 ГБ) гарантированно упадёт на 93%."
            ),
            [
                "Постоянный ADB уже открыт (если вы шли через Пункт [1]) — память super не тронута.",
                "Если Parrot уже выключен/отсутствует (2.1.4.5+ / 2.2.0) — базовый GeelyTune (без Нижней панели и GMB) и обычные APK работают БЕЗ remount. Если Parrot блокирует — APK до обновления не встанут.",
                "Что сделать дальше: съездите к дилеру на 2.2.0 / 2.2.0.1 (или 2.1.4.2, если у вас старее), не выключая ADB — перед визитом проверьте флешкой в USB: если не определяется, значит ADB включён!",
                "После обновления (когда оба слота будут заполнены) запустите Пункт [2] — тогда remount и установка компонентов пройдут безопасно.",
            ],
            raw="blocked_club93_risk",
        )
        return False, -1, "", "blocked_club93_risk"
    elif rc_lp == 0 and info["super_bytes"] > 0 and info["slot_a_bytes"] >= (1024 ** 3) and info["slot_b_bytes"] >= (1024 ** 3):
        gb = 1024 ** 3
        STATE.log(
            f"ℹ️ Проверка super: оба слота заполнены (свободно {info['free_bytes'] / gb:.2f} ГБ), "
            f"scratch займёт ~{info['est_scratch_bytes'] / gb:.2f} ГБ — безопасно для обновлений.",
            "info",
        )
    else:
        err_msg = (lp_err or lp_out or "пустой или неполный ответ lpdump").strip()
        STATE.log(f"[!] СТОП! Не удалось достоверно прочитать разметку super/lpdump ({err_msg}) — remount отменён.", "error")
        STATE.set_error(
            "СТОП! НЕ УДАЛОСЬ ПРОВЕРИТЬ ПАМЯТЬ SUPER",
            "Программа не смогла достоверно прочитать разметку слотов A/B (lpdump вернул ошибку или неполные данные). В целях защиты от «клуба 93%» команда adb remount заблокирована.",
            [
                "Проверьте кабель USB и питание ГУ (нажмите тормоз, если экран уснул).",
                "Перезапустите ADB (пункт [4]) и повторите проверку статуса ГУ.",
            ],
            raw=f"unknown_super_layout: {err_msg}",
        )
        return False, -1, "", "unknown_super_layout"

    with STATE.critical_guard():
        code_rem, out_rem, err_rem = run_adb(["remount"], timeout=timeout)
    return True, code_rem, out_rem, err_rem


def worker_unlock_and_install():
    """Executes unlock-hu.sh and installs Geely-ADB-Toggle apk."""
    with STATE.critical_guard():
        _worker_unlock_and_install_impl()


def _worker_unlock_and_install_impl():
    """Internal implementation of worker_unlock_and_install inside critical_section."""
    STATE.set_status("working", "Снятие ограничений установки и настройка системы...", 4)
    unlock_script = get_resource_path("unlock-hu.sh")
    apk_file = get_resource_path("Geely-ADB-Toggle-1.1.0.apk")

    if not os.path.isfile(unlock_script):
        STATE.set_error(
            title="Отсутствует системный скрипт unlock-hu.sh",
            reason=f"Файл скрипта не найден внутри пакета программы: {unlock_script}",
            steps=["Убедитесь, что целостность файлов программы не была нарушена."],
            raw=""
        )
        return

    # 1. Pre-flight check: is device physically connected?
    STATE.log("🔍 Проверка подключения к головному устройству автомобиля...", "cmd")
    code, stdout, _ = run_adb(["get-state"], timeout=2)
    if code != 0 or stdout.strip() != "device":
        run_adb(["wait-for-device"], timeout=3)
        code2, stdout2, err2 = run_adb(["get-state"], timeout=2)
        if code2 != 0 or stdout2.strip() != "device":
            title, reason, steps = humanize_adb_error(err2 or "no devices/emulators found")
            STATE.set_error(title, reason, steps, raw=err2 or "no devices/emulators found")
            return

    # 2. Check root access
    STATE.log("🔑 Проверка прав суперпользователя (adb root)...", "cmd")
    root_ok = ensure_root(timeout=60)
    if not root_ok:
        title, reason, steps = humanize_adb_error("must be root", context="Отсутствуют права суперпользователя (root) на ГУ")
        STATE.set_error(title, reason, steps, raw="UID != 0 after ensure_root")
        return

    # 3. Push script
    STATE.log("📂 Загрузка системного скрипта разблокировки (unlock-hu.sh) на ГУ...", "cmd")
    STATE.log("💡 Пояснение: универсальный скрипт для 2.1.4.5 и 2.2.0. Он отключает защиту Parrot/AutoInstallVerifier, подготавливает системные разделы и изолирует старые оверлеи в scratch.", "info")
    code, out_p, err_p = run_adb(["push", unlock_script, "/data/local/tmp/gt-unlock.sh"], timeout=15)
    if code != 0:
        title, reason, steps = humanize_adb_error(err_p or out_p, context="Ошибка загрузки скрипта на ГУ")
        STATE.set_error(title, reason, steps, raw=err_p or out_p)
        return

    # Clear stale remount marker from previous boots/slots so unlock-hu.sh never skips remount on first pass
    run_adb(["shell", "rm -f /data/local/tmp/gt-unlock.remount"], timeout=5)

    # Run loop
    unlocked_ok = False
    is_early_parrot = False
    for pass_num in range(1, 9):
        if STATE.stop_worker:
            STATE.log("⚠️ Операция прервана пользователем", "warning")
            return

        play_sound("step")
        STATE.log(f"⚙️ Выполнение процедур снятия защиты (проход {pass_num}/8)...", "cmd")
        code, out, _ = run_adb(["shell", "sh", "/data/local/tmp/gt-unlock.sh"], timeout=60)
        
        for line in out.splitlines():
            line_str = line.strip()
            if line_str and not line_str.startswith("GT:"):
                STATE.log(line_str)

        if "GT:OK" in out:
            run_adb(["shell", "rm", "-f", "/data/local/tmp/gt-unlock.sh"], timeout=5)
            STATE.log("✅ Все системные ограничения успешно сняты!", "success")
            STATE.log("💡 Теперь система автомобиля позволит устанавливать любые стандартные Android APK: каталог софта доступен на https://ex5app.wingie.ru/ (автор — @wingus) или свои APK.", "info")
            unlocked_ok = True
            break
        elif "GT:PARROT" in out:
            run_adb(["shell", "rm", "-f", "/data/local/tmp/gt-unlock.sh"], timeout=5)
            STATE.log("ℹ️ Обнаружена заводская ранняя ветка 2.1.3 (под маской T1.0.0; Parrot вшит в систему).", "info")
            STATE.log("🔑 Защита Parrot в этой версии не имеет глобального выключателя. Автоматически применяем технологию Parrot Trust...", "cmd")
            STATE.log("📦 Внедряем доверенный ключ для переключателя Geely-ADB-Toggle...", "cmd")

            toggle_apk = apk_file
            if not os.path.isfile(toggle_apk):
                toggle_apk = get_resource_path("Geely-ADB-Toggle-1.1.0.apk")
            if not os.path.isfile(toggle_apk):
                toggle_apk = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Geely-ADB-Toggle-1.1.0.apk")
            if not os.path.isfile(toggle_apk):
                toggle_apk = os.path.join(ROOT_DIR, "core", "Geely-ADB-Toggle-1.1.0.apk")

            if os.path.isfile(toggle_apk):
                worker_install_via_parrot_trust(toggle_apk, "Geely-ADB-Toggle-1.1.0")
                if STATE.status != "success":
                    return
            else:
                STATE.set_error("Файл Geely-ADB-Toggle не найден", "Не найден APK-файл переключателя для установки через доверенный сертификат.")
                return

            if STATE.status == "error":
                return

            unlocked_ok = True
            is_early_parrot = True
            break
        elif "GT:REMOUNT" in out:
            STATE.log("🔄 Проверка разметки super перед открытием системного раздела (remount)...", "info")
            proceed, _, _, _ = safe_remount(timeout=15)
            if not proceed:
                run_adb(["shell", "rm -f /data/local/tmp/gt-unlock.remount"], timeout=5)
                return
            time.sleep(2)
        elif "GT:REBOOT" in out:
            STATE.set_status("working", "Перезагрузка ГУ (экран погаснет, это норма!). Ожидаем загрузку...", 4)
            STATE.log("⚠️ ВНИМАНИЕ: ЭКРАН АВТОМОБИЛЯ СЕЙЧАС ПОГАСНЕТ И ПЕРЕЗАГРУЗИТСЯ!", "warning")
            STATE.log("💡 Это абсолютно нормальный штатный процесс: система автомобиля применяет системные разделы.", "info")
            STATE.log("⏳ Пожалуйста, не пугайтесь и ничего не трогайте! Экран мультимедиа включится сам через ~1 минуту.", "info")
            STATE.log("🔌 Кабель USB не трогаем, питание авто не выключаем. Программа автоматически продолжит настройку...", "info")

            # Read current boot session id prior to reboot to prevent premature resume
            _, prev_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
            prev_boot_id = prev_boot_id.strip()

            run_adb(["reboot"], timeout=10)
            reboot_ok = _wait_for_hu_reboot(prev_boot_id, timeout=75, settle=3)
            if not reboot_ok and not STATE.stop_worker:
                c_st, out_st, _ = run_adb(["get-state"], timeout=3)
                if c_st == 0 and out_st.strip() == "device":
                    STATE.log("⚠️ ГУ на связи, но долго грузится — проверяем/отодвигаем конфликтный слой (rescue)...", "warning")
                    ensure_root(timeout=15)
                    code_res, out_res, _ = run_adb(["shell", "sh", "/data/local/tmp/gt-unlock.sh", "rescue"], timeout=60)
                    for rline in out_res.splitlines():
                        if rline.strip() and not rline.strip().startswith("GT:"):
                            STATE.log(rline.strip())
                    if "GT:REBOOT" in out_res:
                        STATE.log("🔄 Конфликтный слой отодвинут, отправляем ГУ в повторную перезагрузку...", "info")
                        _, prev_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
                        prev_boot_id = prev_boot_id.strip()
                        run_adb(["reboot"], timeout=10)
                        reboot_ok = _wait_for_hu_reboot(prev_boot_id, timeout=75, settle=3)

            if not reboot_ok:
                if STATE.stop_worker:
                    return
                STATE.set_error(
                    title="ГУ перезагрузилось, но не удалось поднять USB-связь",
                    reason="После перезагрузки экран авто включился, но Windows/кабель не подняли USB-соединение. Повторно делать Пункт [1] с перемычкой НЕ НУЖНО!",
                    steps=[
                        "1. Переткните USB-кабель именно в разъём автомобиля.",
                        "2. Если открыта вкладка GeelyTune — закройте её (или проверьте «ADB gadget» в Диспетчере устройств).",
                        "3. Нажмите Enter для продолжения с Пункта [2] — программа доделает оставшиеся шаги."
                    ],
                    raw="Reboot timeout exceeded (110s)"
                )
                return

            STATE.log("✅ Экран автомобиля включился и успешно загрузился! Ждём стабилизации USB и продолжаем...", "success")
            if not reboot_ok or STATE.stop_worker:
                return
            if not ensure_root(timeout=60):
                STATE.log("⚠️ Связь или root-права не восстановились сразу после перезагрузки. Перезапускаем службу ADB...", "warning")
                reclaim_adb_connection(retries=3, delay=1.0)
                if not ensure_root(timeout=30):
                    title, reason, steps = humanize_adb_error("no devices/emulators found", context="Потеряна связь с ГУ после перезагрузки")
                    STATE.set_error(title, reason, steps, raw="ensure_root failed after GT:REBOOT")
                    return
            run_adb(["wait-for-device"], timeout=10)
        else:
            # Check if device was in the middle of unexpected reboot or USB drop
            code_st, out_st, _ = run_adb(["get-state"], timeout=2)
            if code_st != 0 or out_st.strip() != "device":
                STATE.set_status("working", "Связь с ГУ прервалась (возможна перезагрузка). Ожидаем...", 4)
                STATE.log("⚠️ Связь с экраном автомобиля временно прервалась. Ожидаем восстановления (до 90 сек)...", "warning")
                reboot_start = time.time()
                recovered = False
                reclaim_tried = False
                while not STATE.stop_worker and (time.time() - reboot_start < 90):
                    if not reclaim_tried and (time.time() - reboot_start > 15):
                        reclaim_tried = True
                        reclaim_adb_connection(retries=2, delay=1.0)
                    c, b_out, _ = run_adb(["shell", "getprop", "sys.boot_completed"], timeout=5)
                    if c == 0 and b_out.strip() == "1":
                        recovered = True
                        STATE.log("✅ Экран авто снова на связи! Продолжаем настройку...", "success")
                        time.sleep(2)
                        ensure_root(timeout=30)
                        break
                    time.sleep(3)
                if recovered:
                    continue

            err_input = out.strip() if out and out.strip() else "no devices/emulators found"
            title, reason, steps = humanize_adb_error(err_input, context="Непредвиденный ответ скрипта разблокировки")
            STATE.set_error(title, reason, steps, raw=out or "empty output / device disconnected")
            return

    if not unlocked_ok:
        title, reason, steps = humanize_adb_error(out, context="Не удалось завершить снятие ограничений за 8 проходов")
        STATE.set_error(title, reason, steps, raw=out)
        return

    # If installed via Parrot Trust, finish with dedicated guidance
    if is_early_parrot:
        final_parrot_locked = True
        final_verifier_active = False
        if STATE.last_test and isinstance(STATE.last_test, dict):
            STATE.last_test["parrot_locked"] = True
            STATE.last_test["parrot_status_desc"] = "hardcoded"
            STATE.last_test["verifier_active"] = False
            STATE.last_test["toggle_installed"] = True
            STATE.last_test["needs_unlock"] = False
            STATE.last_test["recommendation"] = "ready"
            STATE.last_test["message"] = "Переключатель установлен через доверенный сертификат!"
        STATE.unlock_succeeded_session = True
        STATE.set_status("success", "Переключатель Geely-ADB-Toggle успешно установлен через доверенный сертификат!", 5)
        STATE.log("🏆 ВСЕ ЭТАПЫ РАЗБЛОКИРОВКИ ВЫПОЛНЕНЫ! Переключатель Geely-ADB-Toggle установлен в ГУ.", "success")
        STATE.log("💡 На ветке 2.1.3 защита Parrot вшита намертво: для установки других сторонних APK (Яндекс, плееры) используйте пункт [T] в меню — он добавит сертификат и установит приложение в 1 клик.", "info")
        return

    # Install Toggle APK if not already installed
    _, toggle_check, _ = run_adb(["shell", "pm", "list", "packages"], timeout=5)
    already_installed = any(pkg in (toggle_check or "") for pkg in ["com.yahooeu2k.ex5.adbtoggle", "com.geely.adbtoggle", "adbtoggle", "geelyadbtoggle"])
    toggle_ok = already_installed

    if already_installed:
        STATE.log("📱 Переключатель Geely-ADB-Toggle уже установлен на ГУ. Пропускаем повторную установку.", "success")
    elif os.path.isfile(apk_file):
        STATE.log("📱 Установка приложения Geely-ADB-Toggle на экран мультимедиа...", "cmd")
        STATE.log("💡 Для чего оно нужно: этот удобный тумблер в меню авто позволит вам в один клик переключать USB-разъем между обычной флешкой с музыкой и кабелем отладки.", "info")
        run_adb(["shell", "settings", "put", "global", "verifier_verify_adb_installs", "0"], timeout=5)
        code, out, err = run_adb(["install", "-r", "--user", "10", apk_file], timeout=60)
        if code == 0 and "Success" in out:
            toggle_ok = True
            STATE.log("✅ Приложение Geely-ADB-Toggle успешно установлено в профиль пользователя!", "success")
        else:
            STATE.log(f"Установка в профиль 10 вернула: {out} {err}. Пробуем стандартную установку...", "warning")
            code2, out2, err2 = run_adb(["install", "-r", apk_file], timeout=60)
            combined2 = f"{out2} {err2}".strip()
            if "Success" in combined2:
                toggle_ok = True
                STATE.log("✅ Приложение Geely-ADB-Toggle успешно установлено!", "success")
            elif "NO_CERTIFICATES" in combined2.upper():
                STATE.log("⚠️ Система требует доверенный сертификат для переключателя — автоматически применяем Parrot Trust...", "warning")
                worker_install_via_parrot_trust(apk_file, "Geely-ADB-Toggle-1.1.0")
                if STATE.status == "error":
                    return
                toggle_ok = True
            else:
                STATE.log(f"Предупреждение при установке APK: {combined2}", "warning")
    else:
        STATE.log("APK-файл переключателя не найден в папке core, пропускаем установку переключателя", "warning")

    # Post-unlock verification (must prove all protections are off and toggle is installed)
    STATE.log("🔍 Проверка итогового статуса системы авто...", "cmd")
    rc_p, parrot_check, err_p = run_adb(["shell", "getprop", "ro.vendor.ecarx.app_verify"], timeout=5)
    rc_pm, pm_check, err_pm = run_adb(["shell", "pm", "list", "packages", "-e"], timeout=5)
    if rc_p != 0 or rc_pm != 0:
        err_raw = (err_p or err_pm or "device offline").strip()
        STATE.set_error(
            "Не удалось проверить итог разблокировки",
            "Во время финальной проверки связь по ADB прервалась. Нельзя подтвердить, что защита снята.",
            ["Проверьте кабель USB и запустите проверку статуса ГУ (пункт [3])."],
            raw=err_raw,
        )
        return

    p_val = (parrot_check or "").strip().lower()
    final_parrot_locked = (p_val == "true")
    final_verifier_active = "com.ecarx.xsfinstallverifier" in (pm_check or "")

    if not final_parrot_locked:
        STATE.log("🔓 Защита Parrot certificates: ВЫКЛЮЧЕНА / НЕ ТРЕБУЕТСЯ (установка APK разрешена)", "success")
    else:
        STATE.log("🔒 Защита Parrot certificates: ВСЁ ЕЩЁ ВКЛЮЧЕНА!", "error")
    if not final_verifier_active:
        STATE.log("🔓 Системный верификатор AutoInstallVerifier: ОТКЛЮЧЕН", "success")
    else:
        STATE.log("🔒 Системный верификатор AutoInstallVerifier: ВСЁ ЕЩЁ АКТИВЕН!", "error")

    all_verified_ok = (not final_parrot_locked) and (not final_verifier_active) and bool(toggle_ok)

    # Update STATE.last_test so UI reflects actual verified status
    p_desc = "disabled" if p_val == "false" else ("absent" if not p_val else "locked")
    if STATE.last_test and isinstance(STATE.last_test, dict):
        STATE.last_test["parrot_locked"] = final_parrot_locked
        STATE.last_test["parrot_status_desc"] = p_desc
        STATE.last_test["verifier_active"] = final_verifier_active
        STATE.last_test["toggle_installed"] = bool(toggle_ok)
        STATE.last_test["needs_unlock"] = not all_verified_ok
        STATE.last_test["recommendation"] = "ready" if all_verified_ok else "quick_unlock"
        STATE.last_test["message"] = "ГУ полностью разблокировано!" if all_verified_ok else "ADB открыт, но настройка выполнена не полностью"
    else:
        STATE.last_test = {
            "ok": True,
            "connected": True,
            "serial": mask_serial(STATE.device_serial),
            "model": "Geely Head Unit",
            "firmware": "ОС Android",
            "os_info": "ОС Android",
            "root_ok": True,
            "parrot_locked": final_parrot_locked,
            "parrot_status_desc": p_desc,
            "verifier_active": final_verifier_active,
            "toggle_installed": bool(toggle_ok),
            "needs_unlock": not all_verified_ok,
            "recommendation": "ready" if all_verified_ok else "quick_unlock",
            "message": "ГУ полностью разблокировано!" if all_verified_ok else "ADB открыт, но настройка выполнена не полностью"
        }

    if not all_verified_ok:
        missing = []
        if final_parrot_locked:
            missing.append("защита Parrot (app_verify=true) не выключилась")
        if final_verifier_active:
            missing.append("верификатор AutoInstallVerifier всё ещё активен")
        if not toggle_ok:
            missing.append("переключатель Geely-ADB-Toggle не установился")
        STATE.set_error(
            "ADB открыт, но настройка выполнена не полностью",
            f"При проверке обнаружено: {', '.join(missing)}.",
            [
                "Повторите экспресс-настройку из главного меню (Пункт [1]) или проверьте статус (Пункт [2]).",
                "Если не встал только ADB-Toggle — его можно поставить позже или переустановить через меню.",
            ],
            raw="; ".join(missing),
        )
        return

    STATE.unlock_succeeded_session = True
    STATE.set_status("success", "Поздравляем! Разблокировка полностью завершена!", 5)
    STATE.log("🏆 ВСЕ ЭТАПЫ РАЗБЛОКИРОВКИ ВЫПОЛНЕНЫ! Ограничения сняты: ставьте компоненты GeelyTune, свои APK или приложения с https://ex5app.wingie.ru/ (от @wingus).", "success")


# ==================== PARROT TRUST (FOR EARLY FIRMWARES < 2.1.4.5) ====================
def extract_apk_cert_pem(apk_path):
    """
    Extracts signing certificate from APK (APK Signature Scheme v2/v3 or v1 JAR)
    and formats it as X.509 PEM. Zero external dependencies.
    """
    import struct
    import base64
    import zipfile

    if not os.path.isfile(apk_path):
        return None

    try:
        with open(apk_path, "rb") as f:
            data = f.read()

        def lp(buf, off):
            n = struct.unpack_from("<I", buf, off)[0]
            return buf[off + 4:off + 4 + n], off + 4 + n

        # 1. Try APK Signature Scheme v2 / v3
        eocd = data.rfind(b"PK\x05\x06")
        if eocd >= 0:
            cd = struct.unpack_from("<I", data, eocd + 16)[0]
            if cd >= 24 and data[cd - 16:cd] == b"APK Sig Block 42":
                size = struct.unpack_from("<Q", data, cd - 24)[0]
                off, end = cd - size, cd - 24
                pairs = {}
                while off < end:
                    n = struct.unpack_from("<Q", data, off)[0]
                    pid = struct.unpack_from("<I", data, off + 8)[0]
                    pairs[pid] = data[off + 12:off + 8 + n]
                    off += 8 + n
                for pid in (0xF05368C0, 0x7109871A):
                    if pid in pairs:
                        signers, _ = lp(pairs[pid], 0)
                        signer, _ = lp(signers, 0)
                        signed, _ = lp(signer, 0)
                        _, o = lp(signed, 0)
                        certs, _ = lp(signed, o)
                        cert, _ = lp(certs, 0)
                        b64 = base64.b64encode(cert).decode("ascii")
                        lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
                        return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"

        # 2. Fallback to v1 JAR signature (Windows PowerShell SignedCms)
        if STATE.os_name == "windows":
            with zipfile.ZipFile(apk_path) as z:
                sig_name = next((n for n in z.namelist() if n.startswith("META-INF/") and n.rsplit(".", 1)[-1].upper() in ("RSA", "DSA", "EC")), None)
                if sig_name:
                    sig_bytes = z.read(sig_name)
                    b64_sig = base64.b64encode(sig_bytes).decode("ascii")
                    ps_script = (
                        "Add-Type -AssemblyName System.Security; "
                        f"$bytes = [Convert]::FromBase64String('{b64_sig}'); "
                        "$cms = New-Object Security.Cryptography.Pkcs.SignedCms; "
                        "$cms.Decode($bytes); "
                        "[Convert]::ToBase64String($cms.Certificates[0].RawData)"
                    )
                    res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], stdout=subprocess.PIPE, text=True, timeout=10)
                    if res.returncode == 0 and res.stdout.strip():
                        b64 = res.stdout.strip().replace("\r", "").replace("\n", "")
                        lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
                        return "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----\n"
    except Exception as e:
        STATE.log(f"Предупреждение при анализе подписи: {e}", "warning")

    return None


def worker_install_via_parrot_trust(apk_path, app_name=None):
    """
    Installs an APK on early firmware (pre-2.1.4.5) by extracting its certificate,
    pushing it into /system/etc/security/parrot/<name>.x509.pem, rebooting HU,
    and installing the package.
    """
    with STATE.critical_guard():
        _worker_install_via_parrot_trust_impl(apk_path, app_name=app_name)


def _worker_install_via_parrot_trust_impl(apk_path, app_name=None):
    """Internal implementation of worker_install_via_parrot_trust inside critical_section."""
    import re

    if not os.path.isfile(apk_path):
        STATE.set_error("Файл APK не найден", f"Не найден указанный файл: {apk_path}", ["Проверьте путь к файлу."])
        return

    base_apk = os.path.basename(apk_path)
    if not app_name:
        app_name = os.path.splitext(base_apk)[0]
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", app_name)
    target_pem = f"/system/etc/security/parrot/{safe_name}.x509.pem"

    STATE.set_status("working", f"Установка {base_apk} через Parrot Trust...")
    STATE.log(f"📦 Анализ файла приложения: {base_apk}...", "cmd")

    pem = extract_apk_cert_pem(apk_path)
    if not pem:
        STATE.set_error("Сертификат не извлечён", "Не удалось извлечь цифровую подпись из APK-файла.", ["Убедитесь, что APK корректно подписан."])
        return

    # Check for public test key (decode PEM -> DER bytes or compare SHA-256) or matching installed cert
    import base64 as _b64
    import hashlib as _hl
    _der_bytes = b""
    try:
        _b64_body = "".join(ln.strip() for ln in pem.splitlines() if ln.strip() and not ln.strip().startswith("-----"))
        _der_bytes = _b64.b64decode(_b64_body)
    except Exception:
        _der_bytes = b""
    _cert_sha256 = _hl.sha256(_der_bytes).hexdigest().lower() if _der_bytes else ""
    # Known AOSP testkey SHA-256 (strict hash comparison only)
    _AOSP_TESTKEY_SHA256 = {"a40da80a59d170caa950cf15c18c454d47a39b26989d8b640ecd745ba71bf5dc"}
    is_public = bool(_cert_sha256 and _cert_sha256 in _AOSP_TESTKEY_SHA256)
    already_trusted = False
    if not is_public:
        c_cat, cur_pem, _ = run_adb(["shell", f"cat '{target_pem}' 2>/dev/null"], timeout=5)
        if c_cat == 0 and cur_pem and cur_pem.strip() == pem.strip():
            already_trusted = True

    if is_public:
        STATE.log("ℹ️ Приложение подписано общедоступным тестовым ключом Android — добавление сертификата не требуется.", "info")
    elif already_trusted:
        STATE.log(f"✅ Сертификат уже установлен в {target_pem} — перезагрузка ГУ не требуется!", "success")
    else:
        STATE.log("🔑 Цифровая подпись успешно извлечена из APK!", "success")
        STATE.log(f"📂 Запись сертификата в хранилище доверенных ключей ГУ: {target_pem}...", "cmd")

        ensure_root(timeout=15)
        proceed, code_rem, out_rem, err_rem = safe_remount(timeout=15)
        if not proceed:
            return
        if "reboot" in (out_rem + err_rem).lower():
            STATE.set_status("working", "Перезагрузка ГУ для remount (экран погаснет, это норма!)...")
            STATE.log("⚠️ ВНИМАНИЕ: ЭКРАН АВТОМОБИЛЯ СЕЙЧАС ПОГАСНЕТ И ПЕРЕЗАГРУЗИТСЯ!", "warning")
            STATE.log("💡 Это штатный процесс: система автомобиля применяет открытие разделов.", "info")
            STATE.log("⏳ Не пугайтесь и ничего не трогайте! Экран мультимедиа включится сам через ~1 минуту.", "info")
            _, prev_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
            prev_boot_id = prev_boot_id.strip()
            run_adb(["reboot"], timeout=10)
            if not _wait_for_hu_reboot(prev_boot_id, timeout=75, settle=3):
                if not STATE.stop_worker:
                    STATE.set_error("Таймаут перезагрузки ГУ", "ГУ не вышло на связь за 1.5 минуты.", ["Проверьте экран автомобиля и кабель USB (при необходимости нажмите тормоз)."])
                return
            ensure_root(timeout=30)
            reclaim_adb_connection(retries=2, delay=1.0, force_usb_reset=True)
            run_adb(["remount"], timeout=15)

        run_adb(["shell", "mkdir -p /system/etc/security/parrot"], timeout=5)

        import tempfile
        temp_dir = tempfile.gettempdir()
        temp_pem = os.path.join(temp_dir, f"{safe_name}.x509.pem")
        try:
            with open(temp_pem, "w", encoding="utf-8") as f:
                f.write(pem)
            code, out, err = run_adb(["push", temp_pem, target_pem], timeout=15)
        finally:
            if os.path.isfile(temp_pem):
                try:
                    os.remove(temp_pem)
                except Exception:
                    pass

        if code != 0:
            title, reason, steps = humanize_adb_error(err or out, context="Ошибка записи сертификата в систему ГУ")
            STATE.set_error(title, reason, steps, raw=err or out)
            return

        run_adb(["shell", f"chown root:root {target_pem} && chmod 644 {target_pem} && restorecon {target_pem}"])
        STATE.set_status("working", "Перезагрузка ГУ для применения сертификата (экран погаснет, это норма!)...")
        STATE.log("✅ Сертификат добавлен в систему!", "success")
        STATE.log("⚠️ ВНИМАНИЕ: ЭКРАН АВТОМОБИЛЯ СЕЙЧАС ПОГАСНЕТ И ПЕРЕЗАГРУЗИТСЯ!", "warning")
        STATE.log("💡 Это штатная перезагрузка ГУ для применения добавленного доверенного ключа.", "info")
        STATE.log("⏳ Не пугайтесь и ничего не трогайте! Экран мультимедиа включится сам через ~1 минуту.", "info")
        _, prev_boot_id, _ = run_adb(["shell", "cat", "/proc/sys/kernel/random/boot_id"], timeout=5)
        prev_boot_id = prev_boot_id.strip()
        run_adb(["reboot"], timeout=10)
        if not _wait_for_hu_reboot(prev_boot_id, timeout=75, settle=3):
            if not STATE.stop_worker:
                STATE.set_error(
                    "Таймаут перезагрузки ГУ",
                    "ГУ не вышло на связь за 1.5 минуты после добавления сертификата.",
                    [
                        "Проверьте экран автомобиля и кабель USB (при необходимости нажмите тормоз).",
                        "Если на ранней прошивке (2.1.3.x) ADB сбрасывается после перезагрузки — включите ADB в приложении ADB-Toggle на экране ГУ и запустите установку ещё раз (сертификат уже записан, повторный ребут не понадобится).",
                    ],
                )
            return

        ensure_root(timeout=30)
        reclaim_adb_connection(retries=2, delay=1.0, force_usb_reset=True)
        run_adb(["wait-for-device"], timeout=5)

        # Ожидание стабилизации adbd (как в оригинальном trust.bat settle)
        STATE.log("⏳ Проверка стабильности службы adbd перед установкой...", "cmd")
        last_pid = None
        stable_count = 0
        for _ in range(20):
            if STATE.stop_worker:
                return
            _, pid_out, _ = run_adb(["shell", "pidof", "adbd"], timeout=5)
            pid = pid_out.strip()
            if pid and pid == last_pid:
                stable_count += 3
                if stable_count >= 15:
                    break
            else:
                last_pid = pid
                stable_count = 0
            time.sleep(3)

    # Install APK
    STATE.log(f"📱 Установка приложения {base_apk} в систему...", "cmd")
    run_adb(["shell", "settings", "put", "global", "verifier_verify_adb_installs", "0"], timeout=5)

    installed_ok = False
    for attempt in range(1, 5):
        if STATE.stop_worker:
            return
        code_inst, out_inst, err_inst = run_adb(["install", "-r", "--user", "10", apk_path], timeout=90)
        if "Success" in out_inst:
            installed_ok = True
            break
        elif "Failure [" in (out_inst + err_inst):
            c2, o2, _ = run_adb(["install", "-r", apk_path], timeout=90)
            if "Success" in o2:
                installed_ok = True
                break
            STATE.log(f"Попытка {attempt} вернула: {out_inst} {err_inst}. Повторяем...", "warning")
        time.sleep(3)

    if installed_ok:
        play_sound("success")
        STATE.unlock_succeeded_session = True
        STATE.set_status("success", f"Приложение {base_apk} успешно установлено!")
        STATE.log(f"🎉 ГОТОВО: {base_apk} успешно установлено на раннюю прошивку ГУ!", "success")
    else:
        title, reason, steps = humanize_adb_error((out_inst or "") + " " + (err_inst or ""), context=f"Не удалось установить {base_apk}")
        STATE.set_error(title, reason, steps, raw=(out_inst or "") + " " + (err_inst or ""))


# ==============================================================================
# READ-ONLY DIAGNOSTIC MODE (ZERO CHANGES ON HU, WHITELIST PRIVACY)
# ==============================================================================

def _read_vbmeta_flags_ro(slot):
    """Read AVB0 header 4-byte little-endian flags at offset 120 from vbmeta_<slot> (read-only)."""
    import base64
    import struct
    cmd = f"dd if=/dev/block/by-name/vbmeta_{slot} bs=128 count=1 2>/dev/null | base64"
    rc, out, _ = run_adb(["shell", cmd], timeout=5)
    if rc != 0 or not (out or "").strip():
        return {"ok": False, "text": "нет данных"}
    try:
        raw = base64.b64decode("".join(out.split()))
        if len(raw) < 124 or raw[:4] != b"AVB0":
            return {"ok": False, "text": "не AVB0"}
        flags = struct.unpack_from("<I", raw, 120)[0]
        ht = flags & 1
        vd = (flags >> 1) & 1
        return {
            "ok": True,
            "flags": flags,
            "hashtree_disabled": ht,
            "verification_disabled": vd,
            "text": f"0x{flags:02X} (HT_DIS={ht}, VER_DIS={vd})",
        }
    except Exception:
        return {"ok": False, "text": "ошибка разбора"}


def format_fw_human(inc_str):
    """Return human-readable firmware label like '263924 (2.2.0)'."""
    s = (inc_str or "").strip()
    if not s:
        return "неизвестно"
    if s in KNOWN_FW_MAP:
        return f"{s} ({KNOWN_FW_MAP[s]})"
    digits = re.sub(r"\D+", "", s)
    if digits:
        hint = get_fw_ver_hint(s, unknown_early="~2.1.3 / ранняя")
        if hint == "2.2.0+":
            hint = "новее 2.2.0"
        return f"{s} ({hint})"
    return s


def inspect_layers_readonly():
    """Read-only inspection of A/B slots, vbmeta, super/scratch and GeelyTune overlays."""
    check_devices()
    if STATE.device_state != "connected":
        return {"ok": False, "error": "ГУ не подключено по ADB. Подключите кабель или включите ADB в Toggle."}

    root_ok = ensure_root(timeout=6)
    _, props_out, _ = run_adb(
        [
            "shell",
            "echo slot=$(getprop ro.boot.slot_suffix); "
            "echo verity=$(getprop ro.boot.veritymode); "
            "echo inc=$(getprop ro.build.version.incremental); "
            "echo app_verify=$(getprop ro.vendor.ecarx.app_verify); "
            "echo selinux=$(getenforce 2>/dev/null); "
            "echo build_type=$(getprop ro.build.type)",
        ],
        timeout=5,
    )
    pm = {}
    for ln in (props_out or "").splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            pm[k.strip()] = v.strip()

    bctl = {}
    vb_a = {"ok": False, "text": "нет root"}
    vb_b = {"ok": False, "text": "нет root"}
    sup = {"super_bytes": 0}
    scratch_mounted = False
    scr_txt = ""
    other_sfx = "_b" if pm.get("slot") == "_a" else ("_a" if pm.get("slot") == "_b" else "")
    other_inc = ""

    if root_ok:
        _, bctl_out, _ = run_adb(
            [
                "shell",
                "echo cur=$(bootctl get-current-slot 2>/dev/null); "
                "bootctl is-slot-bootable 0 >/dev/null 2>&1; echo b0=$?; "
                "bootctl is-slot-marked-successful 0 >/dev/null 2>&1; echo s0=$?; "
                "bootctl is-slot-bootable 1 >/dev/null 2>&1; echo b1=$?; "
                "bootctl is-slot-marked-successful 1 >/dev/null 2>&1; echo s1=$?; "
                "echo merge=$(bootctl get-snapshot-merge-status 2>/dev/null)",
            ],
            timeout=5,
        )
        for ln in (bctl_out or "").splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                bctl[k.strip()] = v.strip()

        vb_a = _read_vbmeta_flags_ro("a")
        vb_b = _read_vbmeta_flags_ro("b")
        _, lp_out, _ = run_adb(["shell", "lpdump 2>/dev/null"], timeout=8)
        sup = analyze_super_layout(lp_out)

        if other_sfx:
            other_bytes = sup.get("slot_b_bytes", 0) if other_sfx == "_b" else sup.get("slot_a_bytes", 0)
            if other_bytes > 0:
                _, odm_out, _ = run_adb(
                    ["shell", f"dd if=/dev/block/mapper/odm{other_sfx} bs=1M count=16 2>/dev/null | strings | grep -m1 ro.odm.build.id"],
                    timeout=8,
                )
                m_odm = re.search(r"ro\.odm\.build\.id=([^\r\n]+)", odm_out or "")
                if m_odm:
                    other_inc = m_odm.group(1).strip().split(".")[-1]

        rc_mnt, _, _ = run_adb(["shell", "mount | grep -q ' on /mnt/scratch '"], timeout=4)
        scratch_mounted = (rc_mnt == 0)

        _, scr_txt, _ = run_adb(
            [
                "shell",
                "ls -la /mnt/scratch 2>/dev/null; "
                "echo '===OVERLAY==='; "
                "find /mnt/scratch/overlay -maxdepth 5 2>/dev/null; "
                "echo '===OLD==='; "
                "du -sh /mnt/scratch/old-* 2>/dev/null; "
                "echo '===PROP==='; "
                "grep -E 'ro\\.build\\.version\\.incremental|ro\\.vendor\\.ecarx\\.app_verify' /mnt/scratch/overlay/product/upper/build.prop 2>/dev/null; "
                "echo '===PANEL==='; "
                "unzip -p /mnt/scratch/overlay/system/upper/priv-app/AutoSystemUIPlugin/AutoSystemUIPlugin.apk assets/geelytune-build.txt 2>/dev/null",
            ],
            timeout=6,
        )
        scr_txt = scr_txt or ""

    has_panel = "AutoSystemUIPlugin" in scr_txt
    has_gmb = "GeelyMediaBridge" in scr_txt
    old_dirs = [ln.strip() for ln in scr_txt.splitlines() if "old-" in ln and not ln.startswith("===")]

    overlay_inc = ""
    m_oinc = re.search(r"ro\.build\.version\.incremental\s*=\s*([^\r\n]+)", scr_txt)
    if m_oinc:
        overlay_inc = m_oinc.group(1).strip()

    panel_from = ""
    m_pf = re.search(r"(?m)^from\s*=\s*([^\r\n]+)", scr_txt)
    if m_pf:
        panel_from = m_pf.group(1).strip()

    warnings = []
    if not root_ok:
        warnings.append("Нет прав adb root — разделы super/vbmeta/scratch недоступны для чтения.")
    if sup.get("scratch_bytes", 0) > 4 * (1024 ** 3):
        warnings.append("КРУПНЫЙ scratch (>4 ГБ) — Клуб 93%: обнова 2.2.0 у дилера не влезет в super!")
    if root_ok and (not scratch_mounted) and sup.get("has_scratch"):
        warnings.append("scratch есть в super, но сейчас НЕ смонтирован (слот без remount).")
    if pm.get("verity") == "enforcing" and (has_panel or has_gmb):
        warnings.append("dm-verity enforcing при наличии оверлеев в scratch.")
    cur_inc = pm.get("inc", "")
    if overlay_inc and cur_inc and overlay_inc != cur_inc:
        warnings.append(f"КОНФЛИКТ: в scratch/product/build.prop сборка {overlay_inc}, а текущий слот {cur_inc}!")
    if panel_from:
        if cur_inc == "263924" and "RC11" not in panel_from and "4865" not in panel_from:
            warnings.append(f"КОНФЛИКТ ПАНЕЛИ: в scratch панель от другой основы ({panel_from}), а слот 263924!")
        elif cur_inc == "262654" and "RC9" not in panel_from and "4233" not in panel_from:
            warnings.append(f"КОНФЛИКТ ПАНЕЛИ: в scratch панель от другой основы ({panel_from}), а слот 262654!")
    if old_dirs:
        warnings.append(f"В scratch есть архивные слои old-*: {len(old_dirs)} шт.")

    gb = 1024 ** 3
    other_bytes = sup.get("slot_b_bytes", 0) if other_sfx == "_b" else sup.get("slot_a_bytes", 0)
    if not root_ok:
        other_human = "нет root"
    elif sup.get("super_bytes", 0) > 0 and other_bytes <= 0:
        other_human = "пусто (с завода не обновлялась)"
    elif other_inc:
        other_human = format_fw_human(other_inc)
    else:
        other_human = "не определена"

    res = {
        "ok": True,
        "root_ok": root_ok,
        "slot_suffix": pm.get("slot", ""),
        "other_slot": other_sfx,
        "incremental": cur_inc,
        "active_fw_human": format_fw_human(cur_inc),
        "other_inc": other_inc,
        "other_fw_human": other_human,
        "veritymode": pm.get("verity", ""),
        "selinux": pm.get("selinux", ""),
        "build_type": pm.get("build_type", ""),
        "app_verify": pm.get("app_verify", "") or "(нет)",
        "bootctl": bctl,
        "vbmeta_a": vb_a,
        "vbmeta_b": vb_b,
        "super_gb": sup.get("super_bytes", 0) / gb,
        "slot_a_gb": sup.get("slot_a_bytes", 0) / gb,
        "slot_b_gb": sup.get("slot_b_bytes", 0) / gb,
        "scratch_gb": sup.get("scratch_bytes", 0) / gb,
        "free_gb": sup.get("free_bytes", 0) / gb,
        "has_super": bool(sup.get("super_bytes", 0) > 0),
        "has_scratch": bool(sup.get("has_scratch")),
        "scratch_mounted": scratch_mounted,
        "has_panel": has_panel,
        "has_gmb": has_gmb,
        "overlay_inc": overlay_inc,
        "panel_from": panel_from,
        "old_dirs": old_dirs,
        "warnings": warnings,
    }
    STATE.last_layers = res
    return res


def collect_readonly_diag_zip():
    """Collect an anonymized read-only diagnostic ZIP (whitelist, zero PII) into diag_reports/."""
    import zipfile
    import shutil
    from datetime import datetime

    STATE.log("🔍 Проверка подключения ГУ по ADB...", "cmd")
    check_devices()
    if STATE.device_state != "connected":
        STATE.set_error(
            "ГУ не подключено по ADB",
            "Диагностика только читает данные с уже открытого ADB.",
            [
                "Проверьте, что в ADB-Toggle/GeelyTune включён режим «ADB / Отладка», а не «Флешка».",
                "Закройте вкладку GeelyTune / магазина в браузере (она перехватывает USB).",
                "Проверьте кабель USB-A <-> USB-A и подтвердите отладку на экране авто.",
            ],
        )
        return None

    root_ok = ensure_root(timeout=6)
    STATE.log(f"🔐 Режим чтения: {'adb root' if root_ok else 'user (без root — часть разделов недоступна)'}", "info")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = os.path.join(BASE_DIR, "diag_reports")
    os.makedirs(out_root, exist_ok=True)
    workdir = os.path.join(out_root, f"GeelyDiag_Anon_{ts}")
    os.makedirs(workdir, exist_ok=True)
    report_path = os.path.join(workdir, "report.txt")
    zip_path = os.path.join(out_root, f"GeelyDiag_Anon_{ts}.zip")

    sections = [
        ("GEELY EX5 ANONYMIZED READ-ONLY DIAGNOSTIC REPORT (GeelyUnlock built-in)",
         "echo Privacy: ZERO-PII WHITELIST (no serial/XDSN/VIN/users/apps)"),
        ("[1] ADB DEVICE (REDACTED) AND UID",
         "echo device_serial=REDACTED; echo uid=$(id -u)"),
        ("[2] FIRMWARE, SLOT, VERITY AND PARROT PROPS (WHITELIST)",
         "for k in ro.build.display.id ro.build.version.incremental ro.build.version.release ro.build.type "
         "ro.debuggable ro.build.date ro.build.fingerprint ro.product.model ro.product.device ro.product.brand "
         "ro.product.manufacturer ro.hardware ro.boot.hardware ro.boot.slot_suffix ro.boot.veritymode "
         "ro.boot.verifiedbootstate ro.boot.flash.locked ro.boot.dynamic_partitions ro.vendor.ecarx.app_verify "
         "persist.sys.usb.config sys.usb.config service.adb.root; do "
         "v=$(getprop $k 2>/dev/null); [ -n \"$v\" ] && echo \"[$k]: [$v]\"; done; "
         "echo selinux=$(getenforce 2>/dev/null); "
         "grep '^ro\\.vendor\\.ecarx\\.app_verify=' /product/build.prop 2>/dev/null || echo 'no app_verify in /product/build.prop'"),
        ("[3] PARROT, INSTALL VERIFIER, ADB-TOGGLE, GMC AND USER IDS",
         "ls -1 /system/etc/security/parrot 2>/dev/null || echo 'no /system/etc/security/parrot'; "
         "ls -1 /mnt/scratch/overlay/system/upper/etc/security/parrot 2>/dev/null || echo 'no parrot overlay dir'; "
         "echo '[user-ids]'; pm list users 2>/dev/null | sed -n 's/.*UserInfo{\\([0-9]*\\):.*/user:\\1/p'; "
         "echo '[verifier]'; pm list packages -e 2>/dev/null | grep -qx 'package:com.ecarx.xsfinstallverifier' && echo 'verifier_active=yes' || echo 'verifier_active=no'; "
         "pm list packages -d 2>/dev/null | grep -qx 'package:com.ecarx.xsfinstallverifier' && echo 'verifier_disabled_list=yes' || echo 'verifier_disabled_list=no'; "
         "echo '[adb-toggle]'; pm list packages --user 10 2>/dev/null | grep -iE 'adbtoggle|adb\\.toggle|adb_toggle' || echo 'no_toggle_user10'; "
         "echo '[gmc]'; pm list packages --user 10 2>/dev/null | grep -iE 'logstas|dayslar|com\\.gmc\\.'; "
         "echo '[global-settings]'; for s in package_verifier_enable verifier_verify_adb_installs adb_enabled development_settings_enabled; do echo $s=$(settings get global $s 2>/dev/null); done"),
        ("[4] PARTITIONS, MAPPER, BLOCKDEV AND DF",
         "ls -la /dev/block/mapper/ 2>/dev/null; echo ''; cat /proc/partitions 2>/dev/null; echo ''; "
         "echo super_bytes=$(blockdev --getsize64 /dev/block/by-name/super 2>/dev/null); "
         "echo scratch_bytes=$(blockdev --getsize64 /dev/block/mapper/scratch 2>/dev/null); echo ''; df -h"),
        ("[5] OVERLAY, SCRATCH MOUNTS AND TMP MARKERS",
         "grep -E 'overlay|scratch|/product|/vendor|/system|/odm|/maps|/ota_' /proc/mounts 2>/dev/null; echo ''; "
         "ls -1 /data/local/tmp/gt-* 2>/dev/null || echo 'no gt-* markers in /data/local/tmp'"),
        ("[6] /mnt/scratch CONTENTS (READ-ONLY)",
         "ls -la /mnt/scratch 2>/dev/null || echo '/mnt/scratch not mounted'; "
         "du -sh /mnt/scratch/* /mnt/scratch/overlay/* /mnt/scratch/old-* 2>/dev/null; "
         "find /mnt/scratch/overlay -maxdepth 4 2>/dev/null"),
        ("[7] LPDUMP (SUPER AND SLOTS A/B)",
         "lpdump 2>&1"),
        ("[8] DMESG (FILTERED: FS_MGR / OVERLAY / SCRATCH / VERITY / LIBLP)",
         "dmesg 2>/dev/null | grep -iE 'fs_mgr|overlay|scratch|verity|liblp|Not enough free space|kInstallDeviceOpenError' "
         "| grep -viE 'mac|serial|uuid|imei|vin|xdsn' | tail -n 150"),
        ("[9] OTA PREFS AND UPDATE_ENGINE ERROR SUMMARY (NO BOOT-ID)",
         "for k in previous-version delta-update-failures resumed-update-failures total-bytes-downloaded; do "
         "f=/data/misc/update_engine/prefs/$k; test -f $f && echo $k=$(cat $f 2>/dev/null); done 2>/dev/null; "
         "for f in /data/misc/update_engine_log/*; do test -f $f && grep -iE "
         "'ErrorCode|Not enough free space|kInstallDeviceOpenError|kSuccess|vendor_b|system_b|vendor_a|system_a|0 bytes|bytes data|time_to_reboot' "
         "$f 2>/dev/null; done | tail -n 120"),
    ]

    lines = []
    total = len(sections)
    for idx, (title, cmd) in enumerate(sections, 1):
        STATE.log(f"[{idx}/{total}] Сбор секции: {title}...", "cmd")
        _, out, err = run_adb(["shell", cmd], timeout=12)
        if idx == 1:
            lines.append("=" * 60)
            lines.append(title)
            lines.append((out or "").strip())
            lines.append("=" * 60)
            lines.append("")
        else:
            lines.append(f"--- {title} ---")
            body = (out or err or "").strip()
            lines.append(body if body else "(пусто / нет доступа)")
            lines.append("")

    with open(report_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(report_path, arcname="report.txt")

    shutil.rmtree(workdir, ignore_errors=True)
    play_sound("success")
    STATE.log(f"✅ Обезличенный отчёт сохранён: {zip_path}", "success")
    STATE.set_status("success", f"Отчёт готов: {os.path.basename(zip_path)}")

    if sys.platform == "win32":
        try:
            subprocess.Popen(["explorer", "/select,", zip_path])
        except Exception:
            pass
    return zip_path


