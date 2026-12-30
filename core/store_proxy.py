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
  .card{width:min(560px,92vw);background:rgba(15,23,42,.9);border:1px solid #334155;border-radius:20px;padding:28px 30px;box-shadow:0 24px 60px rgba(0,0,0,.65);text-align:center;}
  .title{font-size:21px;font-weight:800;letter-spacing:.3px;margin-bottom:6px;background:linear-gradient(90deg,#38bdf8,#4ade80);-webkit-background-clip:text;-webkit-text-fill-color:transparent;}
  .sub{font-size:13px;color:#94a3b8;margin-bottom:20px;}
  .road-wrap{position:relative;height:132px;border-radius:14px;background:linear-gradient(180deg,#070d19 0%,#0f172a 66%,#1e293b 67%,#0f172a 100%);overflow:hidden;border:1px solid #1e293b;margin-bottom:20px;}
  .stars{position:absolute;inset:0;height:82px;background-image:radial-gradient(1.5px 1.5px at 40px 18px,#e2e8f0,transparent),radial-gradient(1px 1px at 140px 32px,#93c5fd,transparent),radial-gradient(1.5px 1.5px at 260px 14px,#f8fafc,transparent),radial-gradient(1px 1px at 390px 26px,#38bdf8,transparent),radial-gradient(1.5px 1.5px at 490px 18px,#e2e8f0,transparent),radial-gradient(1px 1px at 315px 46px,#cbd5e1,transparent);}
  .stripes{position:absolute;bottom:14px;left:0;width:200%;height:4px;background:repeating-linear-gradient(90deg,#facc15 0 30px,transparent 30px 64px);opacity:.72;animation:road 0.52s linear infinite;}
  @keyframes road{from{transform:translateX(0)}to{transform:translateX(-64px)}}
  .car-shadow{position:absolute;bottom:23px;left:50%;transform:translateX(-50%);width:228px;height:12px;border-radius:50%;background:radial-gradient(ellipse at center,rgba(0,0,0,.72) 0%,rgba(0,0,0,0) 75%);}
  .car{position:absolute;bottom:24px;left:50%;transform:translateX(-50%);width:244px;height:95.87px;}
  .car-body-wrap{position:absolute;inset:0;animation:bounce 0.42s ease-in-out infinite alternate;}
  @keyframes bounce{from{transform:translateY(0)}to{transform:translateY(-2.2px)}}
  .car-body{display:block;width:100%;height:100%;object-fit:contain;filter:drop-shadow(0 2px 6px rgba(14,165,233,.16));}
  .beam{position:absolute;left:95%;top:29%;width:128px;height:44px;background:linear-gradient(90deg,rgba(224,242,254,.55) 0%,rgba(56,189,248,.18) 45%,rgba(56,189,248,0) 100%);clip-path:polygon(0 30%,100% 0,100% 100%,0 54%);pointer-events:none;}
  .taillight{position:absolute;left:-10px;top:35%;width:24px;height:12px;border-radius:50%;background:radial-gradient(circle,rgba(239,68,68,.75) 0%,rgba(239,68,68,0) 75%);pointer-events:none;}
  .wheel-img{position:absolute;top:60.674%;width:13.466%;height:34.270%;border-radius:50%;animation:spin 0.36s linear infinite;pointer-events:none;}
  .wheel-rear{left:12.804%;}
  .wheel-front{left:73.510%;}
  @keyframes spin{to{transform:rotate(360deg)}}
  .puff{position:absolute;bottom:34px;left:calc(50% - 122px);width:12px;height:12px;border-radius:50%;background:rgba(148,163,184,.36);animation:puff .65s ease-out infinite;}
  .puff2{animation-delay:.32s;}
  @keyframes puff{0%{transform:translate(0,0) scale(.55);opacity:.65}100%{transform:translate(-44px,-10px) scale(1.9);opacity:0}}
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
    <div class="car-shadow"></div>
    <div class="puff"></div>
    <div class="puff puff2"></div>
    <div class="car">
      <div class="car-body-wrap">
        <div class="beam"></div>
        <div class="taillight"></div>
        <img class="car-body" alt="Geely EX5 EM-i" src="data:image/webp;base64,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">
      </div>
      <img class="wheel-img wheel-rear" alt="" src="data:image/webp;base64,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">
      <img class="wheel-img wheel-front" alt="" src="data:image/webp;base64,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">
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

