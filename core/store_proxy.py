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
import tempfile
import threading
import urllib.request
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import engine
from sound import play_sound

UPSTREAM_BASE = "https://ex5app.wingie.ru"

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
    "82": "Удобный файловый менеджер для ГУ (работа с флешками, памятью и APK).",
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

    def refresh_device_state(self):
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
            if not raw_items:
                return False, "Список приложений пуст"
            self.status = "running"
            self.cancel_requested = False
            self.adb_paused = False
            self.started_at = time.time()
            self.finished_at = 0.0
            self.message = "Подготовка к скачиванию и установке..."
            self.items = []
            for it in raw_items:
                self.items.append({
                    "id": str(it.get("id", "")),
                    "title": str(it.get("title", f"App #{it.get('id', '?')}")),
                    "package": str(it.get("package", "")),
                    "size_bytes": int(it.get("sizeBytes") or 0),
                    "state": "pending",  # pending, downloading, downloaded, waiting_adb, installing, done, error, skipped
                    "progress": 0,
                    "detail": "В очереди",
                    "_tmp_path": None,
                })
        t = threading.Thread(target=self._run_worker, daemon=True)
        t.start()
        return True, "OK"

    def request_cancel(self):
        with self.lock:
            if self.status == "running":
                self.cancel_requested = True
                self.message = "Остановка после завершения текущего приложения..."

    def _update_item(self, idx, **kwargs):
        with self.lock:
            if 0 <= idx < len(self.items):
                self.items[idx].update(kwargs)

    def _fetch_app_meta(self, app_id):
        """Fetches /apps/<id> HTML and parses embedded store-app-data JSON."""
        url = f"{UPSTREAM_BASE}/apps/{app_id}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", errors="replace")
        m = re.search(r'<script[^>]*id=["\']store-app-data["\'][^>]*>(.*?)</script>', html, re.S)
        if not m:
            return {"package": "", "apk_url": f"/apps/{app_id}/base.apk", "size": 0}
        data = json.loads(m.group(1))
        return data

    def _download_apk_verified(self, idx, app_id):
        """Downloads APK to temp .part file with Content-Length & ZIP verification and 3 retries."""
        meta = self._fetch_app_meta(app_id)
        apk_rel = meta.get("apk_url") or f"/apps/{app_id}/base.apk"
        apk_url = apk_rel if apk_rel.startswith("http") else (UPSTREAM_BASE + apk_rel)
        pkg_name = meta.get("package") or ""
        if pkg_name:
            self._update_item(idx, package=pkg_name)

        tmp_dir = tempfile.gettempdir()
        part_path = os.path.join(tmp_dir, f"geely_ex5app_{app_id}.apk.part")
        final_path = os.path.join(tmp_dir, f"geely_ex5app_{app_id}.apk")

        for attempt in range(1, 4):
            if self.cancel_requested:
                return None, "Отменено пользователем"
            try:
                self._update_item(idx, state="downloading", progress=0, detail=f"Скачивание (попытка {attempt}/3)...")
                req = urllib.request.Request(apk_url, headers={"User-Agent": "Mozilla/5.0"})
                resp = urllib.request.urlopen(req, timeout=25)
                expected = int(resp.headers.get("Content-Length") or meta.get("size") or 0)
                if expected > 0:
                    self._update_item(idx, size_bytes=expected)

                received = 0
                with open(part_path, "wb") as f:
                    while True:
                        if self.cancel_requested:
                            return None, "Отменено пользователем"
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        received += len(chunk)
                        if expected > 0:
                            pct = min(99, int(received * 100 / expected))
                            self._update_item(idx, progress=pct, detail=f"Скачивание {pct}% ({received // 1048576}/{max(1, expected // 1048576)} МБ)")

                if expected > 0 and received != expected:
                    raise IOError(f"Неполный файл: {received} из {expected} байт")

                # Verify valid APK (ZIP structure) before touching the car
                if not zipfile.is_zipfile(part_path):
                    raise IOError("Скачанный файл повреждён (не является корректным APK)")

                os.replace(part_path, final_path)
                self._update_item(idx, state="downloaded", progress=100, detail="Скачано и проверено, ждёт установки", _tmp_path=final_path)
                return final_path, ""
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

    def _run_worker(self):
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
                if self.cancel_requested:
                    download_results[idx] = (None, "Отменено")
                else:
                    download_results[idx] = self._download_apk_verified(idx, app_id)
                download_events[idx].set()

        dl_threads = []
        for i in range(total):
            t = threading.Thread(target=dl_task, args=(i, self.items[i]["id"]), daemon=True)
            t.start()
            dl_threads.append(t)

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
                self._update_item(i, state="installing", detail="Установка на головное устройство...")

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
  .gt-q-btn {
    display: inline-flex; align-items: center; gap: 6px;
    margin-top: 8px; padding: 6px 12px; border-radius: 8px;
    border: 1px solid #16a34a; background: #052e16; color: #4ade80;
    font-size: 13px; font-weight: 600; cursor: pointer; z-index: 5;
    transition: all 0.15s ease;
  }
  .gt-q-btn.gt-selected { background: #16a34a; color: #fff; border-color: #22c55e; }
  .gt-q-btn:hover { filter: brightness(1.15); }
  .gt-installed-badge {
    display: inline-block; margin-left: 8px; padding: 2px 8px; border-radius: 6px;
    background: #064e3b; color: #34d399; font-size: 11px; font-weight: 700;
  }
  .gt-extra-hint {
    margin-top: 6px; padding: 6px 10px; border-radius: 6px;
    background: rgba(14, 165, 233, 0.12); border-left: 3px solid #38bdf8;
    color: #bae6fd; font-size: 12px; line-height: 1.35;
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

  function loadQ(){ try { return JSON.parse(localStorage.getItem(LS_KEY) || "[]"); } catch(e){ return []; } }
  function saveQ(q){ localStorage.setItem(LS_KEY, JSON.stringify(q)); renderBar(); }
  function inQ(id){ return loadQ().some(x => x.id === String(id)); }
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
    // 1. Index page cards (<a href="/apps/123">)
    document.querySelectorAll('a[href^="/apps/"]').forEach(a => {
      const m = a.getAttribute("href").match(/^\/apps\/(\d+)$/);
      if (!m || a.dataset.gtBound) return;
      a.dataset.gtBound = "1";
      const id = m[1];
      const titleEl = a.querySelector("h2,h3,.title,strong") || a;
      const title = (titleEl.textContent || `App #${id}`).trim().split("\n")[0].slice(0, 60);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "gt-q-btn" + (inQ(id) ? " gt-selected" : "");
      btn.textContent = inQ(id) ? "✓ В очереди" : "+ В очередь";
      btn.addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        toggleQ({ id, title, sizeBytes: 25 * 1048576 });
        btn.className = "gt-q-btn" + (inQ(id) ? " gt-selected" : "");
        btn.textContent = inQ(id) ? "✓ В очереди" : "+ В очередь";
      });
      a.appendChild(btn);

      if (EXTRA_HINTS[id]) {
        const hint = document.createElement("div");
        hint.className = "gt-extra-hint";
        hint.textContent = "💡 " + EXTRA_HINTS[id];
        a.appendChild(hint);
      }
    });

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
      target.insertAdjacentElement("afterend", btn);

      if (EXTRA_HINTS[id]) {
        const hint = document.createElement("div");
        hint.className = "gt-extra-hint";
        hint.textContent = "💡 Подсказка сборки: " + EXTRA_HINTS[id];
        btn.insertAdjacentElement("afterend", hint);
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
    } catch(e){}
  }

  function showConfirmModal(){
    const q = loadQ();
    if (!q.length) return;
    window._gtInProgress = false;
    const totalBytes = q.reduce((s, x) => s + (x.sizeBytes || 25*1048576), 0);
    const totalMb = Math.max(1, Math.round(totalBytes / 1048576));
    const estMin = Math.max(1, Math.ceil((totalBytes / (240 * 1024) + q.length * 10) / 60));

    const rows = q.map((x, i) => `
      <div class="gt-list-row">
        <span><b>${i+1}.</b> ${x.title}</span>
        <button onclick="window._gtRemove('${x.id}')" style="background:none;border:none;color:#f87171;cursor:pointer;">✕</button>
      </div>`).join("");

    const warnConn = latestStatus.connected ? "" :
      `<div style="margin:10px 0;padding:10px;border-radius:8px;background:#450a0a;color:#fca5a5;font-size:13px;">
        ⚠️ Сейчас ГУ не отвечает по ADB! Подключите USB-кабель и нажмите тормоз перед стартом.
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
    const rows = (st.items || []).map((it, i) => `
      <div class="gt-list-row">
        <span>${icons[it.state] || "•"} <b>${i+1}. ${it.title}</b></span>
        <span style="color:#94a3b8;font-size:12px;">${it.detail}</span>
      </div>`).join("");

    const isRun = st.status === "running";
    document.getElementById("gt-modal-content").innerHTML = `
      <h2 style="margin:0 0 8px 0;font-size:18px;">${isRun ? "Идёт установка приложений..." : "Установка завершена"}</h2>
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

  document.getElementById("gt-btn-clear").onclick = () => { saveQ([]); document.querySelectorAll(".gt-q-btn").forEach(b => { b.classList.remove("gt-selected"); b.textContent = "+ В очередь"; }); };
  document.getElementById("gt-btn-review").onclick = showConfirmModal;

  decorateCards();
  renderBar();
  pollStatus();
  setInterval(pollStatus, 1200);
})();
</script>
"""


def _build_overlay():
    return _OVERLAY_HTML.replace("__EXTRA_HINTS_JSON__", json.dumps(EXTRA_DESCRIPTIONS, ensure_ascii=False))


class _StoreProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass  # Keep terminal TUI clean

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/status":
            QUEUE_MGR.refresh_device_state()
            self._send_json(200, QUEUE_MGR.get_snapshot())
            return

        target_url = UPSTREAM_BASE + self.path
        try:
            req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"})
            resp = urllib.request.urlopen(req, timeout=20)
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            raw = resp.read()

            if "text/html" in ctype.lower():
                html = raw.decode("utf-8", errors="replace")
                html = html.replace("https://ex5app.wingie.ru/", "/").replace("https://ex5app.wingie.ru", "")
                overlay = _build_overlay()
                if "</body>" in html:
                    html = html.replace("</body>", overlay + "\n</body>", 1)
                else:
                    html += overlay
                raw = html.encode("utf-8")
                ctype = "text/html; charset=utf-8"

            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except urllib.error.HTTPError as e:
            body = f"Upstream HTTP {e.code}".encode("utf-8")
            self.send_response(e.code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = f"Proxy error: {e}".encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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


def start_store_proxy():
    """Starts the local EX5 Apps proxy server on 127.0.0.1 and returns (server, url)."""
    QUEUE_MGR.refresh_device_state()
    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _StoreProxyHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}/"
