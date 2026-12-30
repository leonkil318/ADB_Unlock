"""
Local Reverse Proxy & Batch Queue Installer for EX5 Apps (https://ex5app.wingie.ru/)
Zero-dependency implementation using Python standard library (http.server, urllib, threading, zipfile).
Allows browsing all categories on ex5app.wingie.ru, checking multiple apps into a persistent queue,
and downloading + installing them sequentially via native ADB without WebUSB drops.
"""

import os
import re
import json
import time
import http.client
import tempfile
import threading
import urllib.request
import urllib.error
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import engine
from sound import play_sound

UPSTREAM_BASE = "https://ex5app.wingie.ru"
STORE_USER_AGENT = "LeonKilInstaller"


def _open_url_with_retry(url, method="GET", timeout=15, attempts=4, backoff=0.35, cancel_cb=None):
    """Open upstream URL with STORE_USER_AGENT and retries for transient TLS/network EOFs."""
    last_err = None
    for attempt in range(1, attempts + 1):
        if cancel_cb and cancel_cb():
            raise InterruptedError("Отменено пользователем")
        try:
            req = urllib.request.Request(
                url,
                method=method,
                headers={"User-Agent": STORE_USER_AGENT, "Accept-Encoding": "identity"},
            )
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt >= attempts:
                raise
            last_err = e
        except Exception as e:
            last_err = e
            if attempt >= attempts:
                raise
        delay = backoff * attempt
        if cancel_cb:
            end = time.time() + delay
            while time.time() < end:
                if cancel_cb():
                    raise InterruptedError("Отменено пользователем")
                time.sleep(0.05)
        else:
            time.sleep(delay)
    raise last_err

# Helpful Russian hints for apps with missing or vague descriptions on ex5app.wingie.ru
EXTRA_DESCRIPTIONS = {
    "6": "Утилита от GSW для быстрого включения и удержания отладки по ADB прямо на ГУ.",
    "14": "Тест приёма спутников GPS/ГЛОНАСС, точности координат и работы антенны.",
    "19": "Трансляция скорости, камер и ограничений на приборку и проекцию HUD.",
    "25": "Популярный музыкальный стриминг-сервис (для работы в РФ нужен VPN).",
    "29": "Онлайн-кинотеатр с фильмами и сериалами для экрана автомобиля.",
    "30": "Приёмник GPS с телефона на ГУ (если штатный GPS авто плохо ловит).",
    "31": "Ставится на ТЕЛЕФОН: раздаёт точный GPS с телефона на экран автомобиля.",
    "34": "Клиент YouTube без рекламы с поддержкой 4K и фонового воспроизведения.",
    "41": "Яндекс Браузер (адаптированная версия с 4PDA для экрана ГУ).",
    "43": "Скрытое инженерное приложение настроек автомобиля (доступ с главного экрана).",
    "51": "VPN-клиент (AmneziaWG / OpenVPN) прямо на ГУ для работы YouTube, Spotify и др.",
    "52": "Универсальный видео/аудио плеер с флешки (читает любые форматы, HDPI-масштаб).",
    "59": "Антирадар и предупреждения о камерах, адаптированный под GeelyTune.",
    "61": "Музыкальный плеер с поддержкой Яндекс.Музыки, VK, Deezer и скачиванием треков.",
    "66": "Утилита для работы с аппаратным GPS-модулем и точности геопозиции на ГУ.",
    "69": "Настройки звука, эквалайзера и аудиопрофиля для штатной акустики Geely.",
    "70": "Улучшение точности навигации (Fusion GPS) при плохом приёме спутников.",
    "71": "Мониторинг параметров электромобиля/гибрида (батарея, расход, телеметрия).",
    "73": "Быстрые скриншоты экрана мультимедиа автомобиля в одно касание.",
    "74": "Удобный виджет и календарь событий для рабочего стола ГУ.",
    "75": "Интеграция и уведомления Telegram на экране автомобиля.",
    "76": "Расширенный рабочий стол с настраиваемыми виджетами и сеткой иконок.",
    "77": "Виджет реального запаса хода и остатка заряда на главный экран.",
    "78": "Помощник и автоматические сценарии комфорта для автомобиля.",
    "79": "Конструктор авто-сценариев при запуске/поездке (от @dzero75).",
    "80": "Помощник стабильного автоподключения Wi-Fi и точки доступа на ГУ.",
    "82": "Удобный файловый менеджер для ГУ (работа с флешками, памятью и APK).",
    "83": "Ставится на ТЕЛЕФОН: пульт управления мультимедиа ГУ (пара к №84).",
    "84": "Приёмник дистанционного управления на ГУ со смартфона (пара к №83).",
    "85": "Облегчённая быстрая версия Яндекс Музыки для экрана автомобиля.",
    "86": "Отображение иконок навигации и уведомлений на проекции HUD и приборке.",
    "89": "Музыкальный плеер и виджет воспроизведения от проекта CarLyx.",
}


class _QueueManager:
    """Manages persistent queue execution, parallel APK downloads, and ADB disconnect recovery."""

    def __init__(self):
        self.lock = threading.Lock()
        self.status = "idle"  # idle, running, done, cancelled
        self.message = ""
        self.adb_paused = False
        self.cancel_requested = False
        self.items = []
        self.installed_packages = set()
        self.connected = False
        self.started_at = 0.0
        self.finished_at = 0.0
        self.size_cache = {}  # app_id -> int bytes
        self._last_adb_poll = 0.0

    def get_app_size(self, app_id):
        app_id = str(app_id)
        with self.lock:
            if app_id in self.size_cache:
                return self.size_cache[app_id]
        try:
            resp = _open_url_with_retry(f"{UPSTREAM_BASE}/apps/{app_id}/base.apk", method="HEAD", timeout=8, attempts=4, backoff=0.35)
            sz = int(resp.headers.get("Content-Length") or 0)
            if sz > 0:
                with self.lock:
                    self.size_cache[app_id] = sz
            return sz
        except Exception:
            return 0

    def get_app_sizes(self, app_ids):
        ids = [str(i) for i in app_ids if str(i).isdigit()]
        if not ids:
            return {}
        results = {}
        missing = []
        with self.lock:
            for i in ids:
                if i in self.size_cache:
                    results[i] = self.size_cache[i]
                else:
                    missing.append(i)
        if missing:
            conn = None
            try:
                conn = http.client.HTTPSConnection("ex5app.wingie.ru", timeout=6)
                for i in missing:
                    sz = 0
                    for attempt in range(4):
                        try:
                            conn.request("HEAD", f"/apps/{i}/base.apk", headers={"User-Agent": STORE_USER_AGENT, "Connection": "keep-alive"})
                            resp = conn.getresponse()
                            resp.read()
                            sz = int(resp.getheader("Content-Length") or 0)
                            break
                        except Exception:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            if attempt < 3:
                                time.sleep(0.25 * (attempt + 1))
                            conn = http.client.HTTPSConnection("ex5app.wingie.ru", timeout=6)
                    if sz > 0:
                        with self.lock:
                            self.size_cache[i] = sz
                    results[i] = sz
            except Exception:
                pass
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return results

    def refresh_device_state(self, force=False):
        now = time.time()
        with self.lock:
            if not force and (now - self._last_adb_poll) < 4.0:
                return
            self._last_adb_poll = now
        code, out, _ = engine.run_adb(["get-state"], timeout=3)
        connected = (code == 0 and out.strip() == "device")
        pkgs = set()
        if connected:
            c2, p_out, _ = engine.run_adb(["shell", "pm", "list", "packages"], timeout=6)
            if c2 == 0 and p_out:
                for line in p_out.splitlines():
                    line = line.strip()
                    if line.startswith("package:"):
                        pkgs.add(line[8:].strip())
        with self.lock:
            self.connected = connected
            if pkgs:
                self.installed_packages = pkgs
        return connected, pkgs

    def get_snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "message": self.message,
                "adb_paused": self.adb_paused,
                "cancel_requested": self.cancel_requested,
                "connected": self.connected,
                "installed_packages": sorted(self.installed_packages),
                "items": [dict(it) for it in self.items],
                "elapsed_sec": int((self.finished_at or time.time()) - self.started_at) if self.started_at else 0,
            }

    def start_queue(self, raw_items):
        with self.lock:
            if self.status == "running":
                return False, "Очередь уже выполняется"
            if not isinstance(raw_items, list) or not raw_items:
                return False, "Список приложений пуст"
            if len(raw_items) > 100:
                return False, "Слишком много приложений в очереди (макс. 100)"
            validated = []
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                app_id = str(it.get("id", "")).strip()
                if not re.fullmatch(r"\d{1,12}", app_id):
                    return False, f"Некорректный ID приложения: {app_id!r}"
                pkg = str(it.get("package", "")).strip()[:120]
                if pkg and not re.fullmatch(r"[a-zA-Z0-9_.]+", pkg):
                    pkg = ""
                title = str(it.get("title", f"App #{app_id}")).strip()[:120] or f"App #{app_id}"
                try:
                    sz = max(0, int(it.get("sizeBytes") or 0))
                except (TypeError, ValueError):
                    sz = 0
                validated.append({
                    "id": app_id,
                    "title": title,
                    "package": pkg,
                    "size_bytes": sz,
                    "state": "pending",  # pending, downloading, downloaded, waiting_adb, installing, done, error, skipped
                    "progress": 0,
                    "detail": "В очереди",
                    "_tmp_path": None,
                })
            if not validated:
                return False, "Нет корректных приложений в списке"
            self.status = "running"
            self.cancel_requested = False
            self._cancel_ev = threading.Event()
            self._dl_threads = []
            self.adb_paused = False
            self.started_at = time.time()
            self.finished_at = 0.0
            self.message = "Подготовка к скачиванию и установке..."
            self.items = validated
            cancel_ev = self._cancel_ev
        t = threading.Thread(target=self._run_worker, args=(cancel_ev,), daemon=True)
        self._worker_thread = t
        t.start()
        return True, "OK"

    def request_cancel(self):
        with self.lock:
            if self.status == "running":
                self.cancel_requested = True
                if getattr(self, "_cancel_ev", None) is not None:
                    self._cancel_ev.set()
                self.message = "Остановка после завершения текущего приложения..."

    def wait_idle(self, timeout=None):
        threads = []
        wt = getattr(self, "_worker_thread", None)
        if wt is not None:
            threads.append(wt)
        threads.extend(list(getattr(self, "_dl_threads", []) or []))
        if not threads:
            return True
        if timeout is None:
            for th in threads:
                while th.is_alive():
                    try:
                        th.join(timeout=0.3)
                    except KeyboardInterrupt:
                        pass
            return True
        deadline = time.time() + timeout
        for th in threads:
            rem = max(0.0, deadline - time.time())
            if th.is_alive():
                th.join(timeout=rem)
        return all(not th.is_alive() for th in threads)

    def _update_item(self, idx, **kwargs):
        with self.lock:
            if 0 <= idx < len(self.items):
                self.items[idx].update(kwargs)

    def _fetch_app_meta(self, app_id, cancel_cb=None):
        """Fetches /apps/<id> HTML and parses embedded store-app-data JSON."""
        url = f"{UPSTREAM_BASE}/apps/{app_id}"
        resp = _open_url_with_retry(url, timeout=15, attempts=5, backoff=0.4, cancel_cb=cancel_cb)
        html = resp.read().decode("utf-8", errors="replace")
        m = re.search(r'<script[^>]*id=["\']store-app-data["\'][^>]*>(.*?)</script>', html, re.S)
        if not m:
            return {"package": "", "apk_url": f"/apps/{app_id}/base.apk", "size": 0}
        data = json.loads(m.group(1))
        return data

    def _download_apk_verified(self, idx, app_id, cancel_ev=None):
        """Downloads APK to temp .part file with Content-Length & ZIP verification and 3 retries."""
        def _is_cancelled():
            return self.cancel_requested or (cancel_ev is not None and cancel_ev.is_set())

        try:
            meta = self._fetch_app_meta(app_id, cancel_cb=_is_cancelled)
        except InterruptedError:
            return None, "Отменено пользователем"
        apk_rel = str(meta.get("apk_url") or f"/apps/{app_id}/base.apk")
        if apk_rel.startswith("http"):
            apk_url = apk_rel
        else:
            if not apk_rel.startswith("/"):
                apk_rel = "/" + apk_rel
            apk_url = UPSTREAM_BASE + apk_rel
        if urllib.parse.urlsplit(apk_url).netloc != urllib.parse.urlsplit(UPSTREAM_BASE).netloc:
            return None, "Недопустимый домен загрузки APK"
        pkg_name = meta.get("package") or ""
        if pkg_name:
            self._update_item(idx, package=pkg_name)

        tmp_dir = tempfile.gettempdir()
        part_path = os.path.join(tmp_dir, f"geely_ex5app_{app_id}.apk.part")
        final_path = os.path.join(tmp_dir, f"geely_ex5app_{app_id}.apk")

        for attempt in range(1, 4):
            if _is_cancelled():
                try:
                    if os.path.exists(part_path):
                        os.remove(part_path)
                except Exception:
                    pass
                return None, "Отменено пользователем"
            try:
                self._update_item(idx, state="downloading", progress=0, detail=f"Скачивание (попытка {attempt}/3)...")
                resp = _open_url_with_retry(apk_url, timeout=25, attempts=3, backoff=0.4, cancel_cb=_is_cancelled)
                expected = int(resp.headers.get("Content-Length") or meta.get("size") or 0)
                if expected > 0:
                    self._update_item(idx, size_bytes=expected)

                received = 0
                dl_t0 = time.perf_counter()
                last_ui = dl_t0
                with open(part_path, "wb") as f:
                    while True:
                        if _is_cancelled():
                            break
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        received += len(chunk)
                        now_t = time.perf_counter()
                        if now_t - last_ui >= 0.4 or received == expected:
                            last_ui = now_t
                            dt = max(0.1, now_t - dl_t0)
                            kbs = (received / 1024.0) / dt
                            spd_str = f"{kbs / 1024.0:.1f} МБ/с" if kbs >= 1024 else f"{int(kbs)} КБ/с"
                            rec_mb = received / 1048576.0
                            if expected > 0:
                                exp_mb = expected / 1048576.0
                                pct = min(99, int(received * 100 / expected))
                                self._update_item(idx, progress=pct, detail=f"Скачивание {pct}% • {rec_mb:.1f}/{exp_mb:.1f} МБ • {spd_str}")
                            else:
                                self._update_item(idx, progress=50, detail=f"Скачивание {rec_mb:.1f} МБ • {spd_str}")

                if _is_cancelled():
                    return None, "Отменено пользователем"

                if expected > 0 and received != expected:
                    raise IOError(f"Неполный файл: {received} из {expected} байт")

                # Verify valid APK (ZIP structure) before touching the car
                if not zipfile.is_zipfile(part_path):
                    raise IOError("Скачанный файл повреждён (не является корректным APK)")

                os.replace(part_path, final_path)
                self._update_item(idx, state="downloaded", progress=100, detail="Скачано и проверено, ждёт установки", _tmp_path=final_path)
                return final_path, ""
            except InterruptedError:
                return None, "Отменено пользователем"
            except Exception as e:
                if os.path.isfile(part_path):
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass
                if attempt < 3:
                    self._update_item(idx, detail=f"Сбой сети ({e}), повтор через 3 сек...")
                    time.sleep(3)
                else:
                    return None, f"Ошибка скачивания: {e}"
            finally:
                if os.path.isfile(part_path):
                    try:
                        os.remove(part_path)
                    except Exception:
                        pass
        return None, "Не удалось скачать"

    def _wait_for_adb_online(self, idx):
        """Ensures HU is connected before installing; pauses cleanly if car sleeps or USB drops."""
        c, out, _ = engine.run_adb(["get-state"], timeout=3)
        if c == 0 and out.strip() == "device":
            with self.lock:
                self.adb_paused = False
            return True

        with self.lock:
            self.adb_paused = True
            self.message = "Связь с ГУ прервалась! Нажмите педаль тормоза или поправьте кабель USB..."
        self._update_item(idx, state="waiting_adb", detail="Нет связи с ГУ — нажмите тормоз или поправьте кабель...")
        engine.reclaim_adb_connection(retries=2, delay=0.8)

        while not self.cancel_requested:
            c, out, _ = engine.run_adb(["get-state"], timeout=3)
            if c == 0 and out.strip() == "device":
                with self.lock:
                    self.adb_paused = False
                    self.message = "Связь с ГУ восстановлена! Продолжаем установку..."
                return True
            time.sleep(2.5)
        return False

    def _run_worker(self, cancel_ev=None):
        if cancel_ev is None:
            cancel_ev = threading.Event()
        total = len(self.items)
        # Prepare HU verifiers once before queue
        if self._wait_for_adb_online(0):
            engine.run_adb(["shell", "settings put global verifier_verify_adb_installs 0"], timeout=5)
            engine.run_adb(["shell", "settings put global package_verifier_enable 0"], timeout=5)
            engine.run_adb(["shell", "setprop persist.flyme.appstore.verify false"], timeout=5)

        # Bounded 2-thread download pipeline ahead of sequential ADB install
        download_events = [threading.Event() for _ in range(total)]
        download_results = {}
        sem = threading.Semaphore(2)

        def dl_task(idx, app_id):
            with sem:
                if cancel_ev.is_set() or self.cancel_requested:
                    download_results[idx] = (None, "Отменено")
                else:
                    download_results[idx] = self._download_apk_verified(idx, app_id, cancel_ev=cancel_ev)
                download_events[idx].set()

        dl_threads = []
        for i in range(total):
            t = threading.Thread(target=dl_task, args=(i, self.items[i]["id"]), daemon=True)
            dl_threads.append(t)
        self._dl_threads = dl_threads
        for t in dl_threads:
            t.start()

        for i in range(total):
            if self.cancel_requested:
                self._update_item(i, state="skipped", detail="Пропущено (остановлено пользователем)")
                continue

            with self.lock:
                self.message = f"[{i + 1}/{total}] Ожидание скачивания: {self.items[i]['title']}..."
            download_events[i].wait()
            apk_path, err_msg = download_results.get(i, (None, "Неизвестная ошибка"))

            if not apk_path:
                state_val = "skipped" if self.cancel_requested else "error"
                self._update_item(i, state=state_val, detail=err_msg)
                continue

            try:
                if not self._wait_for_adb_online(i):
                    self._update_item(i, state="skipped", detail="Отменено (нет связи с ГУ)")
                    continue

                with self.lock:
                    self.message = f"[{i + 1}/{total}] Установка на ГУ: {self.items[i]['title']}..."
                self._update_item(i, state="installing", progress=100, detail="Установка на головное устройство (adb install)...")

                c1, o1, e1 = engine.run_adb(["install", "-r", "--user", "10", apk_path], timeout=120)
                comb = f"{o1} {e1}".strip()
                if c1 == 0 and "Success" in comb:
                    self._update_item(i, state="done", detail="Установлено успешно")
                else:
                    c2, o2, e2 = engine.run_adb(["install", "-r", apk_path], timeout=120)
                    comb2 = f"{o2} {e2}".strip()
                    if "Success" in comb2:
                        self._update_item(i, state="done", detail="Установлено успешно")
                    elif "NO_CERTIFICATES" in (comb + comb2).upper():
                        self._update_item(i, detail="Раннее ГУ: установка через Parrot Trust...")
                        engine.worker_install_via_parrot_trust(apk_path, self.items[i]["title"])
                        if engine.STATE.status == "error":
                            self._update_item(i, state="error", detail=engine.STATE.status_message)
                        else:
                            self._update_item(i, state="done", detail="Установлено (Parrot Trust)")
                    else:
                        short_err = (comb2 or comb or "Ошибка ADB").splitlines()[0][:120]
                        self._update_item(i, state="error", detail=short_err)
            finally:
                if apk_path and os.path.isfile(apk_path):
                    try:
                        os.remove(apk_path)
                    except Exception:
                        pass

        self.refresh_device_state()
        with self.lock:
            self.finished_at = time.time()
            done_cnt = sum(1 for it in self.items if it["state"] == "done")
            err_cnt = sum(1 for it in self.items if it["state"] == "error")
            if self.cancel_requested:
                self.status = "cancelled"
                self.message = f"Остановлено. Установлено: {done_cnt}, ошибок: {err_cnt}"
            else:
                self.status = "done"
                self.message = f"Готово! Установлено: {done_cnt} из {total}" + (f", ошибок: {err_cnt}" if err_cnt else "")
        play_sound("success")


QUEUE_MGR = _QueueManager()


_OVERLAY_HTML = r"""
<style>
  .store-tile, .feature { position: relative !important; transition: box-shadow 0.15s ease, border-color 0.15s ease; }
  .store-tile.gt-tile-selected, .feature.gt-tile-selected { box-shadow: 0 0 0 2px #22c55e !important; border-color: #22c55e !important; }
  .store-tile .tile-title, .feature .feature-title { padding-right: 34px !important; }
  .gt-q-check {
    position: absolute; top: 10px; right: 10px; z-index: 6;
    width: 26px; height: 26px; padding: 0; border-radius: 7px;
    border: 2px solid #64748b; background: rgba(15, 23, 42, 0.85); color: #cbd5e1;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 15px; font-weight: 800; line-height: 1; cursor: pointer;
    transition: all 0.15s ease;
  }
  .gt-q-check:hover { border-color: #22c55e; color: #4ade80; transform: scale(1.06); }
  .gt-q-check.gt-selected { background: #16a34a; border-color: #22c55e; color: #ffffff; }
  .gt-q-btn {
    display: inline-flex; align-items: center; gap: 6px;
    margin-top: 10px; padding: 8px 16px; border-radius: 10px;
    border: 1px solid #16a34a; background: #052e16; color: #4ade80;
    font-size: 14px; font-weight: 700; cursor: pointer;
    transition: all 0.15s ease;
  }
  .gt-q-btn.gt-selected { background: #16a34a; color: #fff; border-color: #22c55e; }
  .gt-q-btn:hover { filter: brightness(1.15); }
  .gt-extra-hint {
    display: block; margin-top: 6px; padding: 5px 8px; border-radius: 6px;
    background: rgba(14, 165, 233, 0.12); border-left: 3px solid #38bdf8;
    color: #0284c7; font-size: 11.5px; line-height: 1.35;
  }
  @media (prefers-color-scheme: dark) {
    .gt-extra-hint { color: #bae6fd; }
  }
  #gt-floating-bar {
    position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
    z-index: 99990; display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    padding: 12px 18px; border-radius: 14px;
    background: #0f172a; color: #f8fafc; border: 1px solid #334155;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45); font-family: system-ui, sans-serif; font-size: 14px;
  }
  .gt-bar-btn {
    padding: 8px 14px; border-radius: 8px; border: none; font-weight: 700; cursor: pointer; font-size: 13px;
  }
  .gt-btn-go { background: #16a34a; color: #fff; }
  .gt-btn-go:disabled { background: #334155; color: #94a3b8; cursor: not-allowed; }
  .gt-btn-clr { background: #1e293b; color: #cbd5e1; border: 1px solid #475569; }
  .gt-modal-bg {
    position: fixed; inset: 0; background: rgba(2,6,23,0.78); z-index: 99999;
    display: none; align-items: center; justify-content: center; padding: 16px;
    font-family: system-ui, sans-serif;
  }
  .gt-modal {
    width: 100%; max-width: 620px; max-height: 85vh; overflow-y: auto;
    background: #0f172a; color: #f1f5f9; border: 1px solid #334155;
    border-radius: 16px; padding: 22px; box-shadow: 0 20px 50px rgba(0,0,0,0.6);
  }
  .gt-list-row {
    display: flex; justify-content: space-between; align-items: center; gap: 10px;
    padding: 8px 10px; border-bottom: 1px solid #1e293b; font-size: 13px;
  }
</style>

<div id="gt-floating-bar">
  <a href="/" id="gt-back-store" class="gt-bar-btn gt-btn-clr" style="display:none;text-decoration:none;">← В магазин</a>
  <span id="gt-adb-dot">🔌 Проверка ГУ...</span>
  <span id="gt-q-summary">Выбрано: <b>0</b></span>
  <button class="gt-bar-btn gt-btn-clr" id="gt-btn-clear">Очистить</button>
  <button class="gt-bar-btn gt-btn-go" id="gt-btn-review" disabled>Установить выбранные</button>
  <a href="https://ex5app.wingie.ru/" target="_blank" style="color:#94a3b8;font-size:12px;text-decoration:underline;">Оригинал ↗</a>
</div>

<div class="gt-modal-bg" id="gt-modal-bg">
  <div class="gt-modal" id="gt-modal-content"></div>
</div>

<script>
(function(){
  const LS_KEY = "geely_ex5_queue_v1";
  const EXTRA_HINTS = __EXTRA_HINTS_JSON__;

  const SIZE_KEY = "gt_ex5_sizes_v1";
  function loadQ(){ try { return JSON.parse(localStorage.getItem(LS_KEY) || "[]"); } catch(e){ return []; } }
  function saveQ(q){ localStorage.setItem(LS_KEY, JSON.stringify(q)); renderBar(); }
  function loadSizes(){ try { return JSON.parse(localStorage.getItem(SIZE_KEY) || "{}"); } catch(e){ return {}; } }
  function saveSizes(m){ try { localStorage.setItem(SIZE_KEY, JSON.stringify(m)); } catch(e){} }
  function inQ(id){ return loadQ().some(x => x.id === String(id)); }
  function applySizeBadge(a, sz){
    if (!sz || sz <= 0) return;
    const existing = a.querySelector(".gt-size-tag");
    const txt = (sz / 1048576).toFixed(1) + " МБ";
    if (existing) { existing.textContent = txt; return; }
    const metaBox = a.querySelector(".tile-meta") || a.querySelector(".store-tile-text");
    if (metaBox) {
      const tag = document.createElement("span");
      tag.className = "gt-size-tag";
      tag.style.cssText = "margin-left:6px;color:#38bdf8;font-weight:700;white-space:nowrap;";
      tag.textContent = txt;
      metaBox.appendChild(tag);
    }
  }
  function toggleQ(item){
    let q = loadQ();
    if (q.some(x => x.id === item.id)) q = q.filter(x => x.id !== item.id);
    else q.push(item);
    saveQ(q);
  }

  function parseSizeBytes(txt){
    const m = (txt || "").match(/([\d.,]+)\s*(МБ|MB|КБ|KB)/i);
    if (!m) return 25 * 1048576;
    const val = parseFloat(m[1].replace(",", "."));
    return /КБ|KB/i.test(m[2]) ? Math.round(val * 1024) : Math.round(val * 1048576);
  }

  function renderBar(){
    const q = loadQ();
    const sumEl = document.getElementById("gt-q-summary");
    const btnGo = document.getElementById("gt-btn-review");
    let mb = Math.round(q.reduce((s, x) => s + (x.sizeBytes || 25*1048576), 0) / 1048576);
    sumEl.innerHTML = `Выбрано: <b>${q.length} шт.</b> (~${mb} МБ)`;
    btnGo.disabled = q.length === 0;
  }

  function decorateCards(){
    const sizes = loadSizes();
    const missingIds = [];
    const cardMap = {};
    // 1. Index page cards (<a class="store-tile" href="/apps/123">)
    document.querySelectorAll('a.store-tile[href^="/apps/"], a.feature[href^="/apps/"]').forEach(a => {
      const m = a.getAttribute("href").match(/^\/apps\/(\d+)/);
      if (!m || a.dataset.gtBound) return;
      a.dataset.gtBound = "1";
      const id = m[1];
      if (!cardMap[id]) cardMap[id] = [];
      cardMap[id].push(a);
      const titleEl = a.querySelector(".tile-title, h2, h3, strong") || a;
      const title = (titleEl.textContent || `App #${id}`).trim().split("\n")[0].slice(0, 60);

      if (sizes[id] > 0) {
        applySizeBadge(a, sizes[id]);
      } else if (!missingIds.includes(id)) {
        missingIds.push(id);
      }

      const sel = inQ(id);
      if (sel) a.classList.add("gt-tile-selected");

      const chk = document.createElement("button");
      chk.type = "button";
      chk.title = "Добавить в очередь установки";
      chk.className = "gt-q-check" + (sel ? " gt-selected" : "");
      chk.textContent = sel ? "✓" : "";
      chk.addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        const curSizes = loadSizes();
        toggleQ({ id, title, sizeBytes: curSizes[id] || 0 });
        const nowSel = inQ(id);
        chk.className = "gt-q-check" + (nowSel ? " gt-selected" : "");
        chk.textContent = nowSel ? "✓" : "";
        a.classList.toggle("gt-tile-selected", nowSel);
        if (nowSel && !(curSizes[id] > 0)) {
          fetch(`/api/app_size?id=${id}`).then(r => r.json()).then(d => {
            if (d.sizeBytes > 0) {
              const s = loadSizes(); s[id] = d.sizeBytes; saveSizes(s);
              let q = loadQ();
              const it = q.find(x => x.id === id);
              if (it) { it.sizeBytes = d.sizeBytes; saveQ(q); }
              applySizeBadge(a, d.sizeBytes);
            }
          }).catch(() => {});
        }
      });
      a.appendChild(chk);

      if (EXTRA_HINTS[id]) {
        const textBox = a.querySelector(".store-tile-text");
        if (textBox) {
          const hint = document.createElement("span");
          hint.className = "gt-extra-hint";
          hint.textContent = "💡 " + EXTRA_HINTS[id];
          textBox.appendChild(hint);
        }
      }
    });

    if (missingIds.length > 0) {
      const chunkSize = 12;
      if (window._gtSizeAbort) { try { window._gtSizeAbort.abort(); } catch(e){} }
      const ac = new AbortController();
      window._gtSizeAbort = ac;
      window.addEventListener("beforeunload", () => { try { ac.abort(); } catch(e){} }, { once: true });
      setTimeout(async () => {
        for (let i = 0; i < missingIds.length; i += chunkSize) {
          if (ac.signal.aborted) break;
          const chunk = missingIds.slice(i, i + chunkSize);
          try {
            const r = await fetch(`/api/app_sizes?ids=${chunk.join(",")}`, { signal: ac.signal });
            const d = await r.json();
            if (d && d.sizes) {
              const s = loadSizes();
              let q = loadQ();
              let qChanged = false;
              for (const [id, sz] of Object.entries(d.sizes)) {
                if (sz > 0) {
                  s[id] = sz;
                  (cardMap[id] || []).forEach(el => applySizeBadge(el, sz));
                  const it = q.find(x => x.id === id);
                  if (it && !it.sizeBytes) { it.sizeBytes = sz; qChanged = true; }
                }
              }
              saveSizes(s);
              if (qChanged) saveQ(q);
            }
          } catch(e) {
            if (ac.signal.aborted) break;
          }
        }
      }, 350);
    }

    // 2. Detail page (/apps/123)
    const dm = location.pathname.match(/^\/apps\/(\d+)$/);
    if (dm && !document.getElementById("gt-detail-q-btn")) {
      const id = dm[1];
      const dataEl = document.getElementById("store-app-data");
      let meta = {};
      try { if (dataEl) meta = JSON.parse(dataEl.textContent); } catch(e){}
      const title = meta.title || document.title.split("·")[0].trim();
      const sizeBytes = meta.size || parseSizeBytes(document.body.innerText);

      const target = document.querySelector("h1") || document.body;
      const actRow = document.createElement("div");
      actRow.id = "gt-detail-actions";
      actRow.style.cssText = "display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:10px 0;";

      const btn = document.createElement("button");
      btn.id = "gt-detail-q-btn";
      btn.type = "button";
      btn.className = "gt-q-btn" + (inQ(id) ? " gt-selected" : "");
      btn.textContent = inQ(id) ? "✓ В очереди установки" : "+ Добавить в очередь установки";
      btn.addEventListener("click", () => {
        toggleQ({ id, title, package: meta.package || "", sizeBytes });
        btn.className = "gt-q-btn" + (inQ(id) ? " gt-selected" : "");
        btn.textContent = inQ(id) ? "✓ В очереди установки" : "+ Добавить в очередь установки";
      });
      actRow.appendChild(btn);

      const dlBtn = document.createElement("a");
      dlBtn.id = "gt-detail-dl-btn";
      dlBtn.href = `/api/download_apk?id=${id}&name=${encodeURIComponent(title)}`;
      dlBtn.setAttribute("download", "");
      dlBtn.textContent = "⬇ Скачать APK на ПК";
      dlBtn.style.cssText = "display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border-radius:10px;background:#1e293b;color:#38bdf8;border:1px solid #38bdf8;font-weight:700;font-size:13px;text-decoration:none;cursor:pointer;";
      actRow.appendChild(dlBtn);

      target.insertAdjacentElement("afterend", actRow);

      if (EXTRA_HINTS[id]) {
        const hint = document.createElement("div");
        hint.className = "gt-extra-hint";
        hint.textContent = "💡 Подсказка сборки: " + EXTRA_HINTS[id];
        actRow.insertAdjacentElement("afterend", hint);
      }
    }
  }

  let latestStatus = { connected: false, installed_packages: [], status: "idle" };
  async function pollStatus(){
    try {
      const r = await fetch("/api/status");
      latestStatus = await r.json();
      const dot = document.getElementById("gt-adb-dot");
      dot.innerHTML = latestStatus.connected
        ? '<span style="color:#4ade80;font-weight:700;">● ГУ на связи (ADB)</span>'
        : '<span style="color:#f87171;font-weight:700;">● ГУ не подключено</span>';

      if (latestStatus.status === "running" || (document.getElementById("gt-modal-bg").style.display === "flex" && window._gtInProgress)) {
        renderProgressModal(latestStatus);
      }
      syncCardsFromQueue();
    } catch(e){}
  }

  function showConfirmModal(){
    const q = loadQ();
    if (!q.length) return;
    window._gtInProgress = false;
    const totalBytes = q.reduce((s, x) => s + (x.sizeBytes || 25*1048576), 0);
    const totalMb = Math.max(1, Math.round(totalBytes / 1048576));
    const estMin = Math.max(1, Math.ceil((totalBytes / (240 * 1024) + q.length * 10) / 60));

    const rows = q.map((x, i) => {
      const szTxt = x.sizeBytes > 0 ? `${(x.sizeBytes / 1048576).toFixed(1)} МБ` : "~25 МБ";
      return `
      <div class="gt-list-row">
        <span><b>${i+1}.</b> ${x.title} <span style="color:#38bdf8;font-size:12px;">(${szTxt})</span></span>
        <button onclick="window._gtRemove('${x.id}')" style="background:none;border:none;color:#f87171;cursor:pointer;">✕</button>
      </div>`;
    }).join("");

    const warnConn = latestStatus.connected ? "" :
      `<div style="margin:10px 0;padding:10px;border-radius:8px;background:#450a0a;color:#fca5a5;font-size:13px;">
        ⚠️ Сейчас ГУ не отвечает по ADB! Проверьте подключение USB-кабеля перед стартом.
      </div>`;

    document.getElementById("gt-modal-content").innerHTML = `
      <h2 style="margin:0 0 8px 0;font-size:18px;">Подтверждение пакетной установки (${q.length} шт.)</h2>
      <div style="color:#94a3b8;font-size:13px;margin-bottom:10px;">
        Примерный объём: <b>~${totalMb} МБ</b> • Ориентировочное время: <b>~${estMin} мин</b>
      </div>
      ${warnConn}
      <div style="max-height:260px;overflow-y:auto;border:1px solid #1e293b;border-radius:8px;margin-bottom:14px;">${rows}</div>
      <div style="padding:10px;border-radius:8px;background:#052e16;color:#86efac;font-size:13px;margin-bottom:14px;">
        💡 Вы можете спокойно нажать «Начать установку» и идти заниматься своими делами — программа сама скачает APK с ex5app.wingie.ru, проверит целостность и установит всё подряд по одному ADB. При обрыве USB установка встанет на паузу и продолжится после возврата связи.
      </div>
      <div style="display:flex;gap:10px;justify-content:flex-end;">
        <button class="gt-bar-btn gt-btn-clr" id="gt-m-cancel">Назад к выбору</button>
        <button class="gt-bar-btn gt-btn-go" id="gt-m-start">Начать установку</button>
      </div>`;
    document.getElementById("gt-modal-bg").style.display = "flex";
    document.getElementById("gt-m-cancel").onclick = () => { document.getElementById("gt-modal-bg").style.display = "none"; };
    document.getElementById("gt-m-start").onclick = startInstall;
  }

  window._gtRemove = function(id){
    saveQ(loadQ().filter(x => x.id !== id));
    decorateCards();
    if (loadQ().length === 0) document.getElementById("gt-modal-bg").style.display = "none";
    else showConfirmModal();
  };

  async function startInstall(){
    const q = loadQ();
    window._gtInProgress = true;
    const r = await fetch("/api/queue/start", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ items: q })
    });
    const res = await r.json();
    if (!res.ok) { alert(res.error || "Ошибка запуска"); return; }
    saveQ([]);
    pollStatus();
  }

  function renderProgressModal(st){
    const icons = { pending:"⏳", downloading:"⬇️", downloaded:"📦", waiting_adb:"⚠️", installing:"⚙️", done:"✅", error:"❌", skipped:"⏭️" };
    const items = st.items || [];
    const doneCnt = items.filter(x => x.state === "done" || x.state === "error" || x.state === "skipped").length;
    const overallPct = items.length ? Math.round((doneCnt * 100) / items.length) : 0;

    const rows = items.map((it, i) => {
      const pct = it.state === "done" ? 100 : (it.progress || 0);
      const barCol = it.state === "done" ? "#16a34a" : (it.state === "error" ? "#dc2626" : (it.state === "installing" ? "#0ea5e9" : "#22c55e"));
      return `
      <div style="padding:8px 10px;border-bottom:1px solid #1e293b;font-size:13px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
          <span>${icons[it.state] || "•"} <b>${i+1}. ${it.title}</b></span>
          <span style="color:#cbd5e1;font-size:12px;">${it.detail}</span>
        </div>
        <div style="margin-top:5px;height:5px;border-radius:3px;background:#1e293b;overflow:hidden;">
          <div style="width:${pct}%;height:100%;background:${barCol};transition:width 0.3s;"></div>
        </div>
      </div>`;
    }).join("");

    const isRun = st.status === "running";
    document.getElementById("gt-modal-content").innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <h2 style="margin:0;font-size:18px;">${isRun ? "Идёт установка приложений..." : "Установка завершена"}</h2>
        <span style="color:#4ade80;font-weight:700;font-size:13px;">${doneCnt} / ${items.length}</span>
      </div>
      <div style="height:8px;border-radius:4px;background:#1e293b;overflow:hidden;margin-bottom:10px;">
        <div style="width:${overallPct}%;height:100%;background:#16a34a;transition:width 0.3s;"></div>
      </div>
      <div style="margin-bottom:10px;padding:10px;border-radius:8px;background:${st.adb_paused ? '#451a03' : '#1e293b'};color:${st.adb_paused ? '#fde68a' : '#e2e8f0'};font-size:13px;">
        ${st.message || ""}
      </div>
      <div style="max-height:300px;overflow-y:auto;border:1px solid #1e293b;border-radius:8px;margin-bottom:14px;">${rows}</div>
      <div style="display:flex;gap:10px;justify-content:flex-end;">
        ${isRun
          ? '<button class="gt-bar-btn gt-btn-clr" id="gt-m-stop">Остановить после текущего</button>'
          : '<button class="gt-bar-btn gt-btn-go" id="gt-m-close">Закрыть</button>'}
      </div>`;
    document.getElementById("gt-modal-bg").style.display = "flex";
    const stopBtn = document.getElementById("gt-m-stop");
    if (stopBtn) stopBtn.onclick = () => fetch("/api/queue/cancel", { method: "POST" });
    const clsBtn = document.getElementById("gt-m-close");
    if (clsBtn) clsBtn.onclick = () => { window._gtInProgress = false; document.getElementById("gt-modal-bg").style.display = "none"; };
  }

  document.getElementById("gt-btn-clear").onclick = () => {
    saveQ([]);
    document.querySelectorAll(".gt-q-check").forEach(b => { b.classList.remove("gt-selected"); b.textContent = ""; });
    document.querySelectorAll(".gt-tile-selected").forEach(t => t.classList.remove("gt-tile-selected"));
    document.querySelectorAll(".gt-q-btn").forEach(b => { b.classList.remove("gt-selected"); b.textContent = "+ Добавить в очередь установки"; });
  };
  document.getElementById("gt-btn-review").onclick = showConfirmModal;

  // Show "← В магазин" button on /console, /filemanager, and app detail pages
  if (location.pathname !== "/") {
    const backBar = document.getElementById("gt-back-store");
    if (backBar) backBar.style.display = "inline-block";
    const navFileMgr = document.querySelector('a[href="/filemanager"]');
    if (navFileMgr && navFileMgr.parentElement && !document.getElementById("gt-nav-back")) {
      const topBack = document.createElement("a");
      topBack.id = "gt-nav-back";
      topBack.href = "/";
      topBack.textContent = "← Магазин";
      topBack.className = navFileMgr.className;
      topBack.style.cssText = "margin-right:6px;background:#16a34a;color:#fff;border-color:#22c55e;font-weight:700;text-decoration:none;";
      navFileMgr.parentElement.insertBefore(topBack, navFileMgr);
    }
  }

  function syncCardsFromQueue(){
    document.querySelectorAll('a.store-tile[href^="/apps/"], a.feature[href^="/apps/"]').forEach(a => {
      const m = a.getAttribute("href").match(/^\/apps\/(\d+)/);
      if (!m) return;
      const sel = inQ(m[1]);
      a.classList.toggle("gt-tile-selected", sel);
      const chk = a.querySelector(".gt-q-check");
      if (chk) {
        chk.className = "gt-q-check" + (sel ? " gt-selected" : "");
        chk.textContent = sel ? "✓" : "";
      }
    });
    const dm = location.pathname.match(/^\/apps\/(\d+)/);
    if (dm) {
      const btn = document.getElementById("gt-detail-q-btn");
      if (btn) {
        const sel = inQ(dm[1]);
        btn.className = "gt-q-btn" + (sel ? " gt-selected" : "");
        btn.textContent = sel ? "✓ В очереди установки" : "+ Добавить в очередь установки";
      }
    }
    renderBar();
  }

  function _onPageResume(){
    syncCardsFromQueue();
    setTimeout(syncCardsFromQueue, 60);
    setTimeout(syncCardsFromQueue, 250);
  }
  window.addEventListener("pageshow", _onPageResume);
  window.addEventListener("popstate", _onPageResume);
  window.addEventListener("focus", _onPageResume);
  window.addEventListener("storage", _onPageResume);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) _onPageResume(); });

  decorateCards();
  renderBar();
  pollStatus();
  setInterval(pollStatus, 1200);
})();
</script>
"""


_UPSTREAM_SEM = threading.Semaphore(6)
_STATIC_CACHE = {}
_STATIC_LOCK = threading.Lock()
_HTML_CACHE = {}  # path -> (ts, ctype, raw_bytes)
_HTML_TTL = 600.0


def _build_overlay():
    return _OVERLAY_HTML.replace("__EXTRA_HINTS_JSON__", json.dumps(EXTRA_DESCRIPTIONS, ensure_ascii=False))


def _transform_html(raw_bytes):
    html = raw_bytes.decode("utf-8", errors="replace")
    html = html.replace("https://ex5app.wingie.ru/", "/").replace("https://ex5app.wingie.ru", "")
    html = re.sub(r'(<img\b[^>]*?\bsrc=")(/[^"]+")', r'\1https://ex5app.wingie.ru\2', html)
    overlay = _build_overlay()
    if "</body>" in html:
        html = html.replace("</body>", overlay + "\n</body>", 1)
    else:
        html += overlay
    return html.encode("utf-8")


_PREWARM_STATE = {"started": False, "done": False, "pct": 0, "msg": "Заводим Geely EX5..."}
_PREWARM_LOCK = threading.Lock()

_SPLASH_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>EX5 Apps — Прогрев витрины</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0;}
  body{min-height:100vh;display:flex;align-items:center;justify-content:center;background:radial-gradient(circle at 50% 25%,#1e293b,#090d16 75%);color:#f8fafc;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;overflow:hidden;}
  .card{width:min(540px,92vw);background:rgba(15,23,42,.88);border:1px solid #334155;border-radius:20px;padding:28px 30px;box-shadow:0 24px 60px rgba(0,0,0,.65);text-align:center;}
  .title{font-size:21px;font-weight:800;letter-spacing:.3px;margin-bottom:6px;background:linear-gradient(90deg,#38bdf8,#4ade80);-webkit-background-clip:text;-webkit-text-fill-color:transparent;}
  .sub{font-size:13px;color:#94a3b8;margin-bottom:22px;}
  .road-wrap{position:relative;height:96px;border-radius:14px;background:linear-gradient(180deg,#0b1120 0%,#111827 65%,#1e293b 66%,#0f172a 100%);overflow:hidden;border:1px solid #1e293b;margin-bottom:20px;}
  .stars{position:absolute;inset:0;height:60px;background-image:radial-gradient(1.5px 1.5px at 40px 18px,#e2e8f0,transparent),radial-gradient(1px 1px at 140px 32px,#93c5fd,transparent),radial-gradient(1.5px 1.5px at 260px 14px,#f8fafc,transparent),radial-gradient(1px 1px at 390px 26px,#38bdf8,transparent),radial-gradient(1.5px 1.5px at 470px 16px,#e2e8f0,transparent);}
  .stripes{position:absolute;bottom:14px;left:0;width:200%;height:4px;background:repeating-linear-gradient(90deg,#facc15 0 28px,transparent 28px 58px);opacity:.7;animation:road 0.55s linear infinite;}
  @keyframes road{from{transform:translateX(0)}to{transform:translateX(-58px)}}
  .car{position:absolute;bottom:20px;left:50%;transform:translateX(-50%);width:186px;height:66px;animation:bounce 0.45s ease-in-out infinite alternate;}
  @keyframes bounce{from{transform:translateX(-50%) translateY(0)}to{transform:translateX(-50%) translateY(-2.5px)}}
  .beam{position:absolute;right:-74px;top:27px;width:82px;height:24px;background:linear-gradient(90deg,rgba(224,242,254,.55),rgba(56,189,248,0));clip-path:polygon(0 38%,100% 0,100% 100%,0 62%);}
  .wheel{transform-box:fill-box;transform-origin:center;animation:spin .35s linear infinite;}
  @keyframes spin{to{transform:rotate(360deg)}}
  .puff{position:absolute;bottom:26px;left:calc(50% - 88px);width:12px;height:12px;border-radius:50%;background:rgba(148,163,184,.45);animation:puff .7s ease-out infinite;}
  @keyframes puff{0%{transform:translate(0,0) scale(.6);opacity:.7}100%{transform:translate(-38px,-12px) scale(1.8);opacity:0}}
  .bar-bg{height:12px;border-radius:999px;background:#1e293b;overflow:hidden;border:1px solid #334155;margin-bottom:12px;}
  .bar-fill{height:100%;width:6%;background:linear-gradient(90deg,#2563eb,#38bdf8,#22c55e);border-radius:999px;transition:width .25s ease;}
  .meta{display:flex;justify-content:space-between;align-items:center;font-size:13px;color:#cbd5e1;}
  .pct{font-weight:800;color:#38bdf8;font-variant-numeric:tabular-nums;}
</style>
</head>
<body>
<div class="card">
  <div class="title">Geely EX5 Apps — Турбо-прогрев витрины</div>
  <div class="sub">Предзагружаем все разделы и размеры APK, чтобы переходы в магазине летали</div>
  <div class="road-wrap">
    <div class="stars"></div>
    <div class="stripes"></div>
    <div class="puff"></div>
    <div class="car">
      <div class="beam"></div>
      <svg viewBox="0 0 186 66" width="186" height="66">
        <defs>
          <linearGradient id="ex5body" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0%" stop-color="#38bdf8"/>
            <stop offset="55%" stop-color="#0284c7"/>
            <stop offset="100%" stop-color="#0369a1"/>
          </linearGradient>
        </defs>
        <!-- Geely EX5 sleek crossover SUV silhouette + rear roof spoiler -->
        <path d="M12 44 L14 31 L20 26 L13 23 L26 21 Q38 12 62 11 L104 11 Q124 12 142 23 L168 27 Q177 29 178 37 L176 46 L160 46 A14 14 0 0 0 132 46 L56 46 A14 14 0 0 0 28 46 L12 46 Z" fill="url(#ex5body)" stroke="#bae6fd" stroke-width="1.4"/>
        <!-- Lower SUV cladding & wheel arches -->
        <path d="M12 43 L28 43 M56 43 L132 43 M160 43 L176 43" stroke="#0f172a" stroke-width="3" stroke-linecap="round"/>
        <!-- Panoramic glasshouse & C-pillar kink -->
        <path d="M38 23 Q48 14 66 14 L103 14 Q118 14 134 24 L42 25 Z" fill="#0f172a" opacity=".9"/>
        <line x1="82" y1="14" x2="80" y2="24" stroke="#1e293b" stroke-width="2"/>
        <!-- Flush door handles & sculpted side crease -->
        <line x1="60" y1="30" x2="68" y2="30" stroke="#e0f2fe" stroke-width="1.5" stroke-linecap="round"/>
        <line x1="94" y1="30" x2="102" y2="30" stroke="#e0f2fe" stroke-width="1.5" stroke-linecap="round"/>
        <path d="M36 35 Q92 33 158 31" fill="none" stroke="#7dd3fc" stroke-width="1" opacity=".6"/>
        <!-- Signature sharp EX5 LED DRL headlight & full-width taillight bar -->
        <path d="M161 28 L175 30 L172 33 L159 31 Z" fill="#e0f2fe"/>
        <rect x="13" y="27" width="12" height="3.5" rx="1.5" fill="#ef4444"/>
        <!-- Sporty two-tone alloy wheels -->
        <g class="wheel"><circle cx="42" cy="47" r="11.5" fill="#0f172a" stroke="#94a3b8" stroke-width="2.5"/><circle cx="42" cy="47" r="6" fill="#1e293b" stroke="#cbd5e1" stroke-width="1.2"/><circle cx="42" cy="47" r="2.2" fill="#e2e8f0"/><line x1="42" y1="38" x2="42" y2="56" stroke="#94a3b8" stroke-width="1.5"/><line x1="33" y1="47" x2="51" y2="47" stroke="#94a3b8" stroke-width="1.5"/></g>
        <g class="wheel"><circle cx="146" cy="47" r="11.5" fill="#0f172a" stroke="#94a3b8" stroke-width="2.5"/><circle cx="146" cy="47" r="6" fill="#1e293b" stroke="#cbd5e1" stroke-width="1.2"/><circle cx="146" cy="47" r="2.2" fill="#e2e8f0"/><line x1="146" y1="38" x2="146" y2="56" stroke="#94a3b8" stroke-width="1.5"/><line x1="137" y1="47" x2="155" y2="47" stroke="#94a3b8" stroke-width="1.5"/></g>
      </svg>
    </div>
  </div>
  <div class="bar-bg"><div class="bar-fill" id="bar"></div></div>
  <div class="meta"><span id="msg">Заводим Geely EX5...</span><span class="pct" id="pct">0%</span></div>
</div>
<script>
(async function poll(){
  try{
    const r = await fetch("/api/prewarm/status");
    const d = await r.json();
    document.getElementById("bar").style.width = Math.max(5, d.pct || 0) + "%";
    document.getElementById("pct").textContent = (d.pct || 0) + "%";
    if (d.msg) document.getElementById("msg").textContent = d.msg;
    if (d.done) {
      setTimeout(() => location.replace("/"), 320);
      return;
    }
  }catch(e){}
  setTimeout(poll, 220);
})();
</script>
</body>
</html>"""


def start_prewarm_async():
    with _PREWARM_LOCK:
        if _PREWARM_STATE["started"]:
            return
        _PREWARM_STATE["started"] = True
        _PREWARM_STATE["done"] = False
        _PREWARM_STATE["pct"] = 2
        _PREWARM_STATE["msg"] = "Подключаемся к витрине EX5 Apps..."

    def _run():
        def _cb(cur, tot, msg):
            pct = int((cur / tot) * 100) if tot > 0 else 0
            with _PREWARM_LOCK:
                _PREWARM_STATE["pct"] = max(2, min(100, pct))
                _PREWARM_STATE["msg"] = msg
        try:
            prewarm_store(_cb)
        finally:
            with _PREWARM_LOCK:
                _PREWARM_STATE["pct"] = 100
                _PREWARM_STATE["msg"] = "Готово! Открываем витрину..."
                _PREWARM_STATE["done"] = True

    threading.Thread(target=_run, daemon=True).start()


def prewarm_store(progress_cb=None):
    """Pre-fetches root, CSS, all category pages, and all APK sizes over one keep-alive connection."""
    def _notify(cur, tot, msg):
        if progress_cb:
            try:
                progress_cb(cur, tot, msg)
            except Exception:
                pass

    _notify(0, 100, "Подключаемся к витрине EX5 Apps...")
    conn = None
    try:
        conn = http.client.HTTPSConnection("ex5app.wingie.ru", timeout=10)

        def _req(method, path):
            nonlocal conn
            for attempt in range(4):
                try:
                    conn.request(method, path, headers={"User-Agent": STORE_USER_AGENT, "Accept-Encoding": "identity", "Connection": "keep-alive"})
                    resp = conn.getresponse()
                    data = resp.read()
                    return resp.status, resp.getheader("Content-Type", "application/octet-stream"), resp.getheader("Content-Length"), data
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if attempt < 3:
                        time.sleep(0.25 * (attempt + 1))
                    conn = http.client.HTTPSConnection("ex5app.wingie.ru", timeout=10)
            return 0, "", None, b""

        status, _, _, root_raw = _req("GET", "/")
        if status != 200 or not root_raw:
            return
        root_html = root_raw.decode("utf-8", errors="replace")
        with _STATIC_LOCK:
            _HTML_CACHE["/"] = (time.time(), "text/html; charset=utf-8", _transform_html(root_raw))

        css_links = re.findall(r'href="(/static/[^"]+\.css[^"]*)"', root_html)
        cats = []
        for c in re.findall(r'href="(/(?:\?group=[^"]+))"', root_html):
            if c not in cats:
                cats.append(c)
        app_ids = []
        for aid in re.findall(r'href="/apps/(\d+)"', root_html):
            if aid not in app_ids:
                app_ids.append(aid)

        total_steps = len(css_links) + len(cats) + len(app_ids) + 1
        step = 1

        for css_path in css_links:
            _notify(step, total_steps, "Загружаем стили витрины...")
            st, ct, _, cdata = _req("GET", css_path)
            if st == 200 and cdata:
                with _STATIC_LOCK:
                    _STATIC_CACHE[css_path] = (ct, cdata)
            step += 1

        for cat_path in cats:
            gname = cat_path.split("group=")[-1]
            _notify(step, total_steps, f"Прогреваем раздел {gname}...")
            st, _, _, cdata = _req("GET", cat_path)
            if st == 200 and cdata:
                with _STATIC_LOCK:
                    _HTML_CACHE[cat_path] = (time.time(), "text/html; charset=utf-8", _transform_html(cdata))
            step += 1

        for idx, aid in enumerate(app_ids, 1):
            if idx == 1 or idx % 5 == 0 or idx == len(app_ids):
                _notify(step, total_steps, f"Взвешиваем приложения ({idx}/{len(app_ids)})...")
            with QUEUE_MGR.lock:
                already = aid in QUEUE_MGR.size_cache
            if not already:
                st, _, clen, _ = _req("HEAD", f"/apps/{aid}/base.apk")
                sz = int(clen or 0) if st in (200, 302) else 0
                if sz > 0:
                    with QUEUE_MGR.lock:
                        QUEUE_MGR.size_cache[aid] = sz
            step += 1

        _notify(total_steps, total_steps, "Витрина прогрета на 100%! Открываем браузер...")
    except Exception:
        pass
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


class _StoreProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass  # Keep terminal TUI clean

    def _safe_send(self, code, ctype, raw, cache_ctrl="no-store"):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", cache_ctrl)
            self.end_headers()
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except OSError as e:
            if getattr(e, "winerror", None) not in (10053, 10054):
                raise

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._safe_send(code, "application/json; charset=utf-8", body, "no-store")

    def _fetch_upstream(self, target_url):
        last_err = None
        for attempt in range(4):
            try:
                with _UPSTREAM_SEM:
                    req = urllib.request.Request(
                        target_url,
                        headers={"User-Agent": STORE_USER_AGENT, "Accept-Encoding": "identity"},
                    )
                    resp = urllib.request.urlopen(req, timeout=20)
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    raw = resp.read()
                    return resp.status, ctype, raw
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt >= 3:
                    raise
                last_err = e
            except Exception as e:
                last_err = e
                if attempt >= 3:
                    raise
            time.sleep(0.3 * (attempt + 1))
        raise last_err

    def do_GET(self):
        if self.path.startswith("/?gt_splash=1"):
            start_prewarm_async()
            self._safe_send(200, "text/html; charset=utf-8", _SPLASH_HTML.encode("utf-8"), "no-store")
            return

        if self.path == "/api/prewarm/status":
            start_prewarm_async()
            with _PREWARM_LOCK:
                snap = dict(_PREWARM_STATE)
            self._send_json(200, snap)
            return

        if self.path == "/api/status":
            QUEUE_MGR.refresh_device_state()
            self._send_json(200, QUEUE_MGR.get_snapshot())
            return

        if self.path.startswith("/api/download_apk?"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            app_id = (qs.get("id") or [""])[0]
            raw_name = (qs.get("name") or [f"app_{app_id}"])[0]
            if not app_id.isdigit():
                self._send_json(400, {"error": "Invalid app id"})
                return
            safe_ascii = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("_") or f"app_{app_id}"
            fname_ascii = f"{safe_ascii}_{app_id}.apk"
            fname_utf8 = urllib.parse.quote(f"{raw_name}_{app_id}.apk".replace("/", "_").replace("\\", "_"))
            apk_url = f"{UPSTREAM_BASE}/apps/{app_id}/base.apk"
            try:
                resp = _open_url_with_retry(apk_url, timeout=30, attempts=4, backoff=0.4)
                clen = resp.headers.get("Content-Length")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", f"attachment; filename=\"{fname_ascii}\"; filename*=UTF-8''{fname_utf8}")
                if clen:
                    self.send_header("Content-Length", clen)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass
            except Exception as e:
                self._safe_send(502, "text/plain; charset=utf-8", f"Download error: {e}".encode("utf-8"))
            return

        if self.path.startswith("/api/app_size?"):
            m = re.search(r"id=(\d+)", self.path)
            if m:
                sz = QUEUE_MGR.get_app_size(m.group(1))
                self._send_json(200, {"id": m.group(1), "sizeBytes": sz})
            else:
                self._send_json(400, {"sizeBytes": 0})
            return

        if self.path.startswith("/api/app_sizes?"):
            m = re.search(r"ids=([0-9,]+)", self.path)
            if m:
                ids = m.group(1).split(",")[:30]
                sizes = QUEUE_MGR.get_app_sizes(ids)
                self._send_json(200, {"sizes": sizes})
            else:
                self._send_json(400, {"sizes": {}})
            return

        is_static = self.path.startswith(("/static/", "/icons/", "/favicon")) or "/icon" in self.path
        if is_static:
            with _STATIC_LOCK:
                cached = _STATIC_CACHE.get(self.path)
            if cached is not None:
                ctype, raw = cached
                self._safe_send(200, ctype, raw, "public, max-age=3600")
                return

        is_cacheable_page = (self.path == "/" or self.path.startswith("/?") or self.path.startswith("/apps/")) and not self.path.endswith(".apk")
        if is_cacheable_page:
            with _STATIC_LOCK:
                h_cached = _HTML_CACHE.get(self.path)
            if h_cached is not None and (time.time() - h_cached[0]) < _HTML_TTL:
                _, ctype, raw = h_cached
                self._safe_send(200, ctype, raw, "no-store")
                return

        if not self.path.startswith("/") or self.path.startswith("//") or "@" in self.path.split("?", 1)[0]:
            self.send_error(400, "Invalid path")
            return
        target_url = UPSTREAM_BASE + self.path
        if urllib.parse.urlsplit(target_url).netloc != urllib.parse.urlsplit(UPSTREAM_BASE).netloc:
            self.send_error(400, "Invalid host")
            return
        try:
            status, ctype, raw = self._fetch_upstream(target_url)

            if "text/html" in ctype.lower():
                raw = _transform_html(raw)
                ctype = "text/html; charset=utf-8"
                if is_cacheable_page and status == 200:
                    with _STATIC_LOCK:
                        _HTML_CACHE[self.path] = (time.time(), ctype, raw)
            elif is_static and status == 200 and raw:
                with _STATIC_LOCK:
                    _STATIC_CACHE[self.path] = (ctype, raw)

            self._safe_send(status, ctype, raw, "public, max-age=3600" if is_static else "no-store")
        except urllib.error.HTTPError as e:
            self._safe_send(e.code, "text/plain; charset=utf-8", f"Upstream HTTP {e.code}".encode("utf-8"))
        except Exception as e:
            self._safe_send(502, "text/plain; charset=utf-8", f"Proxy error: {e}".encode("utf-8"))

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            data = {}

        if self.path == "/api/queue/start":
            ok, msg = QUEUE_MGR.start_queue(data.get("items") or [])
            self._send_json(200 if ok else 400, {"ok": ok, "error": "" if ok else msg})
        elif self.path == "/api/queue/cancel":
            QUEUE_MGR.request_cancel()
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"ok": False, "error": "Not found"})


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
            return
        super().handle_error(request, client_address)


def start_store_proxy():
    """Starts the local EX5 Apps proxy server on 127.0.0.1 and returns (server, url)."""
    QUEUE_MGR.refresh_device_state()
    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _StoreProxyHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/"

