"""
Geely Unlock Master - Native CLI / TUI Application Entry Point
Standalone executable launcher without browser or local web server requirements.
"""

import sys
import os
import platform
import subprocess
import time
import webbrowser

# Add current directory to path
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from engine import (
    STATE,
    locate_or_download_adb,
    kill_adb_processes,
    stop_adb_server,
    reclaim_adb_connection,
    check_devices,
    test_adb_connection,
    get_fw2142_config,
    verify_fw2142_file,
    run_adb,
    worker_catch_factory_reset,
    worker_reboot_and_verify,
    worker_unlock_and_install,
    worker_install_via_parrot_trust,
    inspect_layers_readonly,
    collect_readonly_diag_zip,
)

from tui import (
    init_terminal,
    clear_screen,
    get_terminal_width,
    print_banner,
    print_banner_decrypt,
    print_error_card,
    render_diagnostic_card,
    render_menu,
    render_recent_logs,
    run_interactive_task,
    render_help_screen,
    render_firmware_version_table,
    render_author_disclaimer,
    prompt_first_run_help_choice,
    is_startup_help_enabled,
    toggle_startup_help,
    render_exit_screen,
    render_browser_session_screen,
    render_diagnostic_menu,
    render_layers_inspector_view,
    C_RESET,
    C_BOLD,
    C_CYAN,
    C_GREEN,
    C_YELLOW,
    C_RED,
    C_WHITE,
    C_GRAY
)

import engine as engine_mod
import tui as tui_mod
from simulator import (
    choose_launch_mode,
    choose_simulator_profile,
    activate_simulator,
)
from sound import toggle_sound, play_sound
from store_proxy import start_store_proxy, QUEUE_MGR


def safe_input(prompt, default=""):
    try:
        return input(prompt)
    except EOFError:
        if platform.system() == "Windows":
            try:
                sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
                return input(prompt)
            except Exception:
                pass
        return default
    except KeyboardInterrupt:
        return default


def run_full_wizard():
    """Runs the wizard for initial ADB unlock with factory reset."""
    # Guard against accidentally wiping existing ADB via Factory Reset
    code_chk, out_chk, _ = run_adb(["get-state"], timeout=2)
    if STATE.device_state == "connected" or (code_chk == 0 and out_chk.strip() == "device"):
        clear_screen()
        print_banner()
        print(f"\n{C_GREEN}{C_BOLD}[OK] ВНИМАНИЕ: ПОРТ ADB НА АВТОМОБИЛЕ УЖЕ ОТКРЫТ И ОТВЕЧАЕТ!{C_RESET}\n")
        print(f"{C_RED}{C_BOLD}[!] НЕ ДЕЛАЙТЕ СБРОС ДО ЗАВОДСКИХ НАСТРОЕК БЕЗ ОСТРОЙ НУЖДЫ!{C_RESET}")
        print(f"{C_WHITE}Особенно опасно делать сброс, если был включён режим «Накопитель» (флешка) — ADB закроется навсегда.{C_RESET}")
        print(f"{C_YELLOW}Перед любыми сбросами или обновлением должен быть включён режим «Отладка» в ГТ или «USB: ADB» в тогл.{C_RESET}\n")
        print(f"Вам НЕ нужен Пункт [1] (перемычка и сброс). Достаточно сразу выполнить {C_GREEN}Пункт [2]{C_RESET}:")
        print("он снимет защиту установки, отключит верификатор и установит тумблер ADB-Toggle.\n")
        print(f" {C_GREEN}{C_BOLD}[1]{C_RESET} Перейти к снятию защиты и установке тумблера (Пункт 2 — безопасно, без сброса)")
        print(f" {C_YELLOW}[2]{C_RESET} Всё равно продолжить открытие с нуля (только если знаете, что делаете)")
        print(f" {C_GRAY}[0]{C_RESET} Назад в главное меню\n")
        g_ans = safe_input(f"{C_CYAN}Выберите действие [1, 2, 0] > {C_RESET}", default="1").strip()
        if g_ans == "1":
            run_quick_unlock()
            return
        elif g_ans != "2":
            return

    clear_screen()
    print_banner()
    print(f"\n{C_CYAN}{C_BOLD}[*] СЦЕНАРИЙ: ПЕРВОНАЧАЛЬНАЯ РАЗБЛОКИРОВКА ADB С НУЛЯ{C_RESET}")
    print(f"{C_RED}{C_BOLD}[!] ВНИМАНИЕ: на прошивке 2.2.0 (v26.09.20.4843.RC11 в Настройках) перемычка ЗАКРЫТА — салон не разбирайте!{C_RESET}")
    print(f"\n{C_WHITE}ГОТОВНОСТЬ К ПЕРЕХВАТУ:{C_RESET}")
    print(" 1. Кабель USB-A <-> USB-A соединяет ноутбук и штатный порт автомобиля.")
    print(" 2. Отключите от ноутбука лишние телефоны и планшеты во избежание путаницы.")
    print(" 3. Перемычка установлена в разъём, экран ГУ активен.")
    print(" 4. Для Windows 11: используйте прямой USB-порт без переходников и USB-хабов.")
    print(" 5. После подтверждения запустится адаптивный скоростной перехват сервисного окна.")
    print(f" 6. На экране авто перейдите:")
    print(f"    {C_YELLOW}Основное приложение -> Мой автомобиль -> Сброс к заводским настройкам{C_RESET}")
    print("    и согласитесь с предупреждениями (будут сброшены личные профили мультимедиа).\n")
    
    choice = safe_input(f"{C_CYAN}Готовы начать перехват сервисного окна? [Enter - Да, 0 - Отмена] > {C_RESET}", default="0").strip()
    if choice == "0":
        return

    # Step 2: Catch factory reset
    run_interactive_task(STATE, worker_catch_factory_reset, "Шаг 2: Ожидание сброса настроек ГУ и фиксация VHAL", auto_continue=True)
    if STATE.status != "success":
        return

    # Step 3: Reboot HU automatically (Jumper stays in place!)
    run_interactive_task(STATE, worker_reboot_and_verify, "Шаг 3: Перезагрузка ГУ и проверка постоянного ADB", auto_continue=True)
    if STATE.status != "success":
        if "timeout" in str(getattr(STATE, "error_raw", "") or "").lower():
            retry = safe_input(f"\n{C_CYAN}Переткнули USB-кабель в машине? [Enter - Продолжить с Пункта 2 (без перемычки), 0 - В меню] > {C_RESET}", default="1").strip()
            if retry != "0":
                run_quick_unlock()
        return

    # Step 4: Unlock Parrot & Install Toggle
    run_interactive_task(STATE, worker_unlock_and_install, "Шаг 4: Снятие Parrot, отключение верификатора и установка тумблера", auto_continue=True)
    if STATE.status == "success":
        post_unlock_prompt()
    elif "timeout" in str(getattr(STATE, "error_raw", "") or "").lower():
        retry = safe_input(f"\n{C_CYAN}Переткнули USB-кабель в машине? [Enter - Доделать Пункт 2 сейчас (без перемычки), 0 - В меню] > {C_RESET}", default="1").strip()
        if retry != "0":
            run_quick_unlock()


def run_quick_unlock(auto_confirm=False, skip_post_prompt=False):
    """Runs quick unlock for cars with existing ADB after dealer 2.1.4.5+, 2.2.0 or GMC update."""
    if not auto_confirm:
        clear_screen()
        print_banner()
        print(f"\n{C_CYAN}{C_BOLD}[*] ПУНКТ 2: СНЯТИЕ ЗАЩИТЫ ПОСЛЕ ОБНОВЛЕНИЯ У ОД (+ УСТАНОВКА ТУМБЛЕРА){C_RESET}\n")
        print(f"{C_GREEN}{C_BOLD}ℹ️  Официальный скрипт адаптации после обновления у дилера (2.1.4.5+, 2.2.0, GMC)!{C_RESET}")
        print(f"{C_WHITE}После дилерского обновления установленный ранее тумблер ADB-Toggle стирается — программа вернёт его.{C_RESET}\n")
        print(f"{C_RED}{C_BOLD}⚠️  ВНИМАНИЕ: ПУНКТ [2] НЕ ОТКРЫВАЕТ ЗАКРЫТЫЙ С ЗАВОДА ПОРТ ADB!{C_RESET}")
        print(f"{C_YELLOW}Этот пункт предназначен для автомобилей, где ADB УЖЕ НА СВЯЗИ по USB кабелю{C_RESET}")
        print("(например, вы открывали его ранее, либо обновились у дилера с включенным тумблером).\n")
        print(f"{C_GREEN}• Перемычка и сброс настроек НЕ ТРЕБУЮТСЯ!{C_RESET}")
        print("• Скрипт сам безопасно определит, что скрывается под заводской маской T1.0.0:")
        print("  - На ветке 2.1.3: автоматически применит доверенный ключ Parrot Trust для переключателя;")
        print("  - На ветке 2.1.4.5: глобально отключит защиту Parrot certificates в build.prop;")
        print("  - На ветке 2.2.0 / GMC: изолирует оверлеи в scratch (park) и откроет системные разделы;")
        print("  - На всех версиях: отключит AutoInstallVerifier и заново установит тумблер Geely-ADB-Toggle.\n")
        print(f"{C_GRAY}Если на автомобиле ADB ещё закрыт с завода — вернитесь назад и выберите [1] (Открыть ADB с нуля).{C_RESET}\n")

        # Guard: check if vehicle responds over ADB (reclaim automatically if browser held USB)
        if STATE.device_state != "connected":
            code, stdout, _ = run_adb(["get-state"], timeout=2)
            if code != 0 or stdout.strip() != "device":
                reclaim_adb_connection(retries=2, delay=0.8, force_usb_reset=True)
                code, stdout, _ = run_adb(["get-state"], timeout=2)
            if code != 0 or stdout.strip() != "device":
                print(f"{C_YELLOW}[!] Внимание: автомобиль сейчас не отвечает по ADB.{C_RESET}")
                print(f"Если ADB закрыт с завода, Пункт [2] не сработает — выберите в меню {C_BOLD}[1] Открыть ADB с нуля{C_RESET}.")
                print("Если ADB уже был открыт, проверьте плотность подключения кабеля USB-A.\n")
                ans = safe_input(f"{C_CYAN}Попробовать запустить снятие защиты всё равно? [Enter - Да, 0 - Назад] > {C_RESET}", default="0").strip()
                if ans == "0":
                    return

    # Run quick unlock
    run_interactive_task(STATE, worker_unlock_and_install, "Снятие защиты установки (Универсально: для всех версий)", auto_continue=True)
    if STATE.status == "success":
        if not skip_post_prompt:
            post_unlock_prompt()
    elif "timeout" in str(getattr(STATE, "error_raw", "") or "").lower():
        retry = safe_input(f"\n{C_CYAN}Переткнули USB-кабель в машине? [Enter - Повторить Пункт 2 сейчас, 0 - В меню] > {C_RESET}", default="1").strip()
        if retry != "0":
            run_quick_unlock(auto_confirm=True, skip_post_prompt=skip_post_prompt)


def post_unlock_prompt():
    """Prompt after successful unlock to open GeelyTune, ex5app store (2.1.4.5+), or Parrot Trust (2.1.3.x)."""
    clear_screen()
    print_banner()
    lt = getattr(STATE, "last_test", None) or {}
    is_early_parrot = (lt.get("parrot_status_desc") == "hardcoded")

    print(f"\n{C_GREEN}{C_BOLD}[OK] ПОЗДРАВЛЯЕМ! РАЗБЛОКИРОВКА СИСТЕМЫ ПОЛНОСТЬЮ ЗАВЕРШЕНА!{C_RESET}\n")
    print(" • Постоянный ADB: зафиксирован в ядре и VHAL навсегда")
    if is_early_parrot:
        print(" • Защита Parrot: вшита в прошивку 2.1.3.x — свои APK ставьте через пункт [T] Parrot Trust")
    else:
        print(" • Проверка Parrot certificates / верификаторы: отключены (установка APK разрешена)")
    print(" • Проверяющий AutoInstallVerifier: отключен")
    print(" • Приложение Geely-ADB-Toggle: готово к работе на экране авто\n")
    print(f"{C_GRAY}[i] Для прошивки T 1.0.0 (262972): если сайт GeelyTune напишет «нет root» для Нижней панели / GMB —")
    print(f"    сначала поставьте только сам GeelyTune, а остальное доставьте уже изнутри GeelyTune на экране ГУ.{C_RESET}\n")
    print(f"{C_YELLOW}{C_BOLD}[!] ВАЖНОЕ ПРАВИЛО ПО ИЗВЛЕЧЕНИЮ ПЕРЕМЫЧКИ:{C_RESET}")
    print(" • Если вы открывали порт с нуля, перемычка сейчас всё ещё остаётся в разъёме.")
    print(f" • {C_GREEN}ТОЛЬКО ПОСЛЕ УСТАНОВКИ GEELYTUNE, ЕГО КОМПОНЕНТОВ И НУЖНЫХ ПРОГРАММ:{C_RESET}")
    print("   1. Выключите питание автомобиля через меню ГУ («Выключить питание»).")
    print("   2. Подождите ровно 1 минуту (экран должен полностью погаснуть, а блоки обесточиться).")
    print("   3. Аккуратно извлеките сервисную перемычку из разъёма и соберите панель.")
    print("   Порт ADB уже зафиксирован в памяти бортового компьютера (VHAL) навсегда!\n")
    print(f"{C_WHITE}{C_BOLD}Если всё прошло успешно — {C_CYAN}{C_BOLD}черкани в чат пару слов: какая прошивка и как прошло.{C_RESET}")
    print(f"{C_YELLOW}{C_BOLD}Ваши отзывы и благодарность в чате{C_WHITE}{C_BOLD} реально помогают развивать утилиту дальше!{C_RESET}\n")
    print(f"{C_CYAN}КУДА ПЕРЕЙТИ ДАЛЬШЕ?{C_RESET}")
    print(f" {C_GREEN}[1]{C_RESET} Открыть веб-сервис {C_BOLD}GeelyTune{C_RESET} (https://install.geelytune.ru — компоненты ГУ)")
    if is_early_parrot:
        print(f" {C_WHITE}[2]{C_RESET} Установить свои APK через {C_BOLD}[T] Parrot Trust{C_RESET} (магазин EX5 Apps не поддерживается на 2.1.3.x)")
    else:
        print(f" {C_WHITE}[2]{C_RESET} Открыть веб-магазин {C_BOLD}EX5 Apps{C_RESET} (https://ex5app.wingie.ru/ — софт от @wingus через браузер)")
    print(f" {C_GRAY}[0] Вернуться в главное меню{C_RESET}\n")

    ans = safe_input(f"{C_CYAN}Выберите действие [1, 2, 0] > {C_RESET}", default="1").strip()
    if ans == "1":
        handle_browser_session(
            "https://install.geelytune.ru/",
            "GeelyTune (компоненты и помощник ГУ)",
            is_geelytune=True,
            auto_open=True,
            skip_unlock_check=True,
        )
    elif ans == "2":
        if is_early_parrot:
            run_parrot_trust_wizard()
        else:
            handle_browser_session(
                "https://ex5app.wingie.ru/",
                "Каталог приложений EX5 Apps (@wingus)",
                is_geelytune=False,
                auto_open=True,
                skip_unlock_check=True,
            )


def run_parrot_trust_wizard():
    """Wizard for installing an APK on early firmware (pre-2.1.4.5) via Parrot Trust."""
    clear_screen()
    print_banner()
    print(f"\n{C_CYAN}{C_BOLD}[*] УСТАНОВКА APK ЧЕРЕЗ PARROT TRUST (ДЛЯ РАННИХ ПРОШИВОК < 2.1.4.5){C_RESET}\n")
    print(f"{C_YELLOW}ВНИМАНИЕ:{C_RESET}")
    print(" • Этот инструмент нужен ТОЛЬКО для ранних прошивок (до 2.1.4.5),")
    print("   где проверка Parrot вшита намертво и не имеет глобального выключателя.")
    print(f" • {C_GREEN}Если у вас прошивка 2.1.4.5+ или 2.2.0 — вам это НЕ НУЖНО!{C_RESET}")
    print("   (используйте пункт [2] в меню, и любые APK будут ставиться без ограничений).\n")

    # Look for any apk files next to executable, in cwd, workspace root, or core
    found_apks = []
    seen_real = set()
    search_dirs = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        search_dirs.extend([exe_dir, os.path.join(exe_dir, "apk")])
    cwd = os.path.abspath(os.getcwd())
    search_dirs.extend([cwd, os.path.join(cwd, "apk")])
    root_dir = os.path.dirname(CURRENT_DIR)
    search_dirs.extend([root_dir, os.path.join(root_dir, "apk"), CURRENT_DIR])

    for search_dir in search_dirs:
        if os.path.isdir(search_dir):
            for f in sorted(os.listdir(search_dir)):
                if f.lower().endswith(".apk") and not f.startswith("."):
                    full_p = os.path.abspath(os.path.join(search_dir, f))
                    norm_p = os.path.normcase(full_p)
                    if norm_p not in seen_real:
                        seen_real.add(norm_p)
                        found_apks.append(full_p)

    if found_apks:
        print(f"{C_WHITE}Найденные APK файлы в проекте:{C_RESET}")
        for idx, apk in enumerate(found_apks, 1):
            print(f" [{idx}] {os.path.basename(apk)}")
        print()

    apk_input = safe_input(f"{C_CYAN}Введите путь к APK-файлу (или номер из списка выше, 0 - Отмена) > {C_RESET}").strip()
    if apk_input in ["0", "", "q"]:
        return

    selected_apk = None
    if apk_input.isdigit() and 1 <= int(apk_input) <= len(found_apks):
        selected_apk = found_apks[int(apk_input) - 1]
    elif os.path.isfile(apk_input.strip('"').strip("'")):
        selected_apk = os.path.abspath(apk_input.strip('"').strip("'"))
    else:
        print(f"\n{C_RED}[!] Файл не найден: {apk_input}{C_RESET}")
        time.sleep(2)
        return

    run_interactive_task(
        STATE,
        lambda: worker_install_via_parrot_trust(selected_apk),
        f"Установка {os.path.basename(selected_apk)} через Parrot Trust"
    )


def _ensure_unlocked_before_browser():
    """Automatically checks & unlocks Parrot/verifier before opening GeelyTune or EX5 Apps."""
    check_devices()
    if STATE.device_state == "connected" and STATE.last_test is None:
        test_adb_connection()
    lt = getattr(STATE, "last_test", None) or {}
    if STATE.device_state == "connected" and (lt.get("parrot_locked") or lt.get("verifier_active")):
        print(f"\n{C_YELLOW}{C_BOLD}[!] На ГУ ещё активна проверка подписи (Parrot / верификатор) — снимаем автоматически перед запуском...{C_RESET}")
        time.sleep(1.5)
        run_quick_unlock(auto_confirm=True, skip_post_prompt=True)
        return STATE.status == "success"
    return True


def handle_browser_session(url, site_name, is_geelytune=False, auto_open=False, skip_unlock_check=False):
    """
    Handles launching a browser WebUSB tool, pausing ADB to free the USB port,
    and reliably reclaiming the ADB connection when the user returns.
    """
    if not skip_unlock_check and not _ensure_unlocked_before_browser():
        return
    play_sound("step")
    adb_stopped = True
    if not getattr(tui_mod, "SIMULATION_MODE", False):
        adb_stopped = bool(stop_adb_server())
    if adb_stopped:
        STATE.log(f"Служба ADB остановлена. Подготовка к {site_name}: {url}", "success")
    else:
        STATE.log(f"Внимание: не удалось завершить процесс adb перед {site_name}!", "warning")
    render_browser_session_screen(url, site_name, is_geelytune=is_geelytune)

    site_label = "GeelyTune (ГТ)" if is_geelytune else site_name
    adb_warn_msg = ""
    if not adb_stopped:
        adb_warn_msg = (
            f"{C_YELLOW}{C_BOLD}[!] ВНИМАНИЕ: процесс adb всё ещё запущен (возможно, от администратора или из другой программы).{C_RESET}\n"
            f"{C_YELLOW}    Закройте его в Диспетчере задач (adb.exe) / терминале, иначе браузер не увидит ГУ.{C_RESET}\n"
        )
        print(adb_warn_msg)

    browser_opened_msg = ""
    if auto_open:
        webbrowser.open(url)
        STATE.log(f"Открыт сайт {site_name}: {url}", "info")
        browser_opened_msg = (
            f"{C_GREEN}[OK] Браузер открыт:{C_RESET} {url}\n"
            f"{C_GRAY}Когда закончите работу на сайте, закройте вкладку (или нажмите «Отключиться») и выберите [2].{C_RESET}\n"
        )
        print(browser_opened_msg)

    first_draw = True
    while True:
        if not first_draw:
            render_browser_session_screen(url, site_name, is_geelytune=is_geelytune)
            if adb_warn_msg:
                print(adb_warn_msg)
            if browser_opened_msg:
                print(browser_opened_msg)
        first_draw = False
        print(f"  {C_GREEN}{C_BOLD}[1]{C_RESET} Перейти на сайт {site_label} (открыть в браузере)")
        print(f"  {C_CYAN}{C_BOLD}[2]{C_RESET} Вернуться назад в меню и перехватить ADB")
        act = safe_input(f"\n{C_CYAN}Выберите действие [1-2] > {C_RESET}", default="").strip()

        if act == "1":
            webbrowser.open(url)
            STATE.log(f"Открыт сайт {site_name}: {url}", "info")
            browser_opened_msg = (
                f"{C_GREEN}[OK] Браузер открыт:{C_RESET} {url}\n"
                f"{C_GRAY}Когда закончите работу на сайте, закройте вкладку (или нажмите «Отключиться») и выберите [2].{C_RESET}\n"
            )
            continue

        if act not in ("2", "0"):
            continue

        print(f"\n{C_CYAN}[*] Завершаем работу с браузером и перехватываем управление ADB назад...{C_RESET}")

        if reclaim_adb_connection(retries=3, delay=0.7, force_usb_reset=True):
            play_sound("success")
            print(f"\n{C_GREEN}{C_BOLD}✅ [УСПЕХ] Связь с ГУ успешно перехвачена назад! ADB активен.{C_RESET}")
            STATE.log("Связь с ГУ успешно перехвачена назад после браузера.", "success")
            test_adb_connection()
            time.sleep(1.0)
        else:
            STATE.log("Выход из режима браузера (если ГУ не на связи — при запуске ADB-пунктов порт подхватится автоматически).", "info")
            time.sleep(0.8)
        break


def handle_ex5apps_proxy_session():
    """Launches EX5 Apps with local batch queue overlay (no WebUSB drops) or classic direct mode."""
    if not _ensure_unlocked_before_browser():
        return
    if getattr(tui_mod, "SIMULATION_MODE", False):
        clear_screen()
        print_banner()
        print(f"\n{C_YELLOW}{C_BOLD}[!] РЕЖИМ ТРЕНАЖЁРА: МАГАЗИН EX5 APPS НЕДОСТУПЕН{C_RESET}\n")
        print(f"{C_WHITE}Установка программ из магазина EX5 Apps требует подключения к реальному автомобилю.{C_RESET}")
        print(f"{C_GRAY}В симуляции можно безопасно потренироваться в открытии ADB, диагностике и снятии защит.{C_RESET}\n")
        safe_input(f"{C_CYAN}Нажмите Enter для возврата в меню...{C_RESET}", default="")
        return
    play_sound("step")
    clear_screen()
    print_banner()
    print(f"\n{C_GREEN}{C_BOLD}[*] МАГАЗИН EX5 APPS (@wingus) — УДОБНАЯ ПАКЕТНАЯ УСТАНОВКА{C_RESET}\n")
    print(f"{C_WHITE}В обычном браузерном режиме при переходе между приложениями WebUSB сбрасывается.{C_RESET}")
    print(f"{C_GREEN}Умная надстройка решает эту проблему:{C_RESET}")
    print(" • Ходите по любым разделам и отмечайте галочками «+ В очередь» сколько угодно программ.")
    print(" • Перед стартом увидите весь список, расчёт времени и сможете оставить ноутбук в машине.")
    print(" • Программа сама скачает APK с ex5app.wingie.ru, проверит целостность и поставит подряд по ADB.")
    print(" • При обрыве кабеля или засыпании ГУ установка встанет на паузу и продолжится сама.\n")
    print(f"  {C_GREEN}{C_BOLD}[1]{C_RESET} Открыть EX5 Apps с очередью и галочками (рекомендуется)")
    print(f"  {C_WHITE}[2]{C_RESET} Открыть обычный сайт ex5app.wingie.ru напрямую (режим WebUSB)")
    print(f"  {C_GRAY}[0]{C_RESET} Назад в главное меню\n")

    act = safe_input(f"{C_CYAN}Выберите режим [1, 2, 0] > {C_RESET}", default="1").strip()
    if act == "0":
        return
    if act == "2":
        handle_browser_session("https://ex5app.wingie.ru/", "Каталог приложений EX5 Apps (@wingus)", is_geelytune=False)
        return

    try:
        srv, proxy_url = start_store_proxy()
    except Exception as e:
        print(f"\n{C_RED}[!] Не удалось запустить локальный сервер магазина: {e}{C_RESET}")
        time.sleep(2)
        return

    webbrowser.open(proxy_url + "?gt_splash=1")
    STATE.log(f"Запущен умный установщик EX5 Apps: {proxy_url}", "success")

    clear_screen()
    print_banner()
    print(f"\n{C_GREEN}{C_BOLD}[OK] МАГАЗИН EX5 APPS С ОЧЕРЕДЬЮ ОТКРЫТ В БРАУЗЕРЕ!{C_RESET}")
    print(f"{C_CYAN}Адрес:{C_RESET} {proxy_url}\n")
    print(f"{C_WHITE}КАК ПОЛЬЗОВАТЬСЯ:{C_RESET}")
    print(" 1. В браузере отметьте нужные приложения кнопкой «+ В очередь» (в любых разделах).")
    print(" 2. На нижней панели нажмите «Установить выбранные» ➔ проверьте список ➔ «Начать установку».")
    print(" 3. Ожидайте завершения (в браузере показывается живой прогресс по каждому приложению).\n")
    print(f"{C_GRAY}Не закрывайте это окно консоли, пока идёт скачивание и установка.{C_RESET}\n")

    while True:
        cmd = safe_input(f"{C_CYAN}Нажмите Enter или [0], когда закончите установку в магазине > {C_RESET}", default="0").strip()
        snap = QUEUE_MGR.get_snapshot()
        if snap.get("status") == "running":
            print(f"{C_YELLOW}[!] Внимание: сейчас ещё идёт установка очереди ({snap.get('message')}).{C_RESET}")
            conf = safe_input(f"{C_CYAN}Остановить очередь и выйти в меню? [1 - Ждать завершения, 0 - Остановить и выйти] > {C_RESET}", default="1").strip()
            if conf == "0":
                print(f"{C_YELLOW}Ожидаю безопасного завершения текущей операции в магазине...{C_RESET}")
                QUEUE_MGR.request_cancel()
                QUEUE_MGR.wait_idle(timeout=None)
                break
            continue
        break

    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
    test_adb_connection()


def wait_for_cable_and_unlock():
    """Live USB wait + checklist for cars that already had ADB opened earlier (never runs Factory Reset)."""
    clear_screen()
    print_banner()
    print(f"\n{C_YELLOW}{C_BOLD}[*] ПОИСК АВТОМОБИЛЯ ПО USB (ДЛЯ УЖЕ ОТКРЫТОГО ADB){C_RESET}\n")
    print(f"{C_WHITE}Сброс настроек и перемычка здесь НЕ нужны. Проверьте 2 вещи:{C_RESET}")
    print("  1. Вытащите и плотно вставьте USB-кабель именно в разъём автомобиля.")
    print(f"  2. Убедитесь, что в {C_BOLD}ADB-Toggle / GeelyTune{C_RESET} включена {C_GREEN}«Отладка / ADB»{C_RESET}, а НЕ «Накопитель / Флешка».\n")
    print(f"{C_CYAN}Ожидаем появления ГУ (нажмите Ctrl+C для возврата в меню)...{C_RESET}\n")

    try:
        if reclaim_adb_connection(retries=1, delay=0.5, force_usb_reset=True):
            play_sound("success")
            print(f"{C_GREEN}[OK] Автомобиль найден! Запускаем проверку и настройку...{C_RESET}")
            time.sleep(0.8)
            run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
            lt = getattr(STATE, "last_test", None) or {}
            if STATE.status == "success" and STATE.device_state == "connected" and lt.get("needs_unlock"):
                run_quick_unlock(auto_confirm=True)
            return

        for sec in range(60):
            code, out, _ = run_adb(["get-state"], timeout=2)
            if code == 0 and out.strip() == "device":
                play_sound("success")
                print(f"\n{C_GREEN}{C_BOLD}[OK] Автомобиль вышел на связь! Проверяем статус...{C_RESET}")
                time.sleep(0.8)
                run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
                lt = getattr(STATE, "last_test", None) or {}
                if STATE.status == "success" and STATE.device_state == "connected" and lt.get("needs_unlock"):
                    run_quick_unlock(auto_confirm=True)
                return
            sys.stdout.write(f"\r  Ждём подключение USB... ({sec + 1}/60 сек) ")
            sys.stdout.flush()
            time.sleep(1.0)
        print(f"\n\n{C_YELLOW}[!] За 60 сек устройство не появилось. Если ADB на машине ещё не открывался — выберите Пункт [1].{C_RESET}")
        time.sleep(2.5)
    except KeyboardInterrupt:
        STATE.log("Поиск USB прерван пользователем (Ctrl+C).", "warning")
        print(f"\n{C_GRAY}Поиск отменён, возвращаемся в меню.{C_RESET}")
        time.sleep(0.3)


def _copy_to_clipboard(text):
    try:
        if sys.platform == "win32":
            subprocess.run(["clip"], input=text.encode("utf-16-le"), check=False, timeout=3)
            return True
        if sys.platform == "darwin":
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False, timeout=3)
            return True
    except Exception:
        pass
    return False


def run_fw2142_assistant():
    """Hidden pre-update helper shown only for eligible virgin EX5 EM-i (< 2.1.4.2)."""
    import tui as tui_mod
    if getattr(tui_mod, "SIMULATION_MODE", False):
        clear_screen()
        print_banner()
        print(f"\n{C_YELLOW}{C_BOLD}┌─ РЕЖИМ ТРЕНАЖЁРА: ЗАГЛУШКА ────────────────────────────────────────────────────────────┐{C_RESET}")
        print(f"{C_YELLOW}│{C_RESET} В учебном режиме ссылка, пароль и скачивание прошивки отключены.")
        print(f"{C_YELLOW}│{C_RESET} На реальном автомобиле (EX5 EM-i / Belgee X80, < 2.1.4.2, пустой слот B)")
        print(f"{C_YELLOW}│{C_RESET} здесь откроется ссылка на скачивание, проверка SHA256 и пошаговая инструкция.")
        print(f"{C_YELLOW}└────────────────────────────────────────────────────────────────────────────────────────┘{C_RESET}")
        safe_input(f"\n{C_CYAN}Нажмите Enter...{C_RESET}", default="")
        return
    cfg = get_fw2142_config()
    has_link = bool((cfg.get("url") or "").strip())
    has_pwd = bool((cfg.get("password") or "").strip())
    while True:
        clear_screen()
        print_banner()
        print(f"\n{C_CYAN}{C_BOLD}┌─ ПОДГОТОВКА ПРОШИВКИ 2.1.4.2 ДЛЯ ФЛЕШКИ (EX5 EM-i / p145_eu) ──────────────────────────┐{C_RESET}")
        print(f"{C_CYAN}│{C_RESET} {C_YELLOW}Зачем:{C_RESET} у этого ГУ пустой второй слот (B = 0 ГБ) и прошивка старее 2.1.4.2.")
        print(f"{C_CYAN}│{C_RESET} Обновление до 2.1.4.2 заполнит оба слота и защитит от «клуба 93%» на 2.2.0.")
        print(f"{C_CYAN}│{C_RESET} {C_RED}Только для Geely EX5 EM-i / Belgee X80 (antora1000_p145_eu)!{C_RESET} НЕ для электричек (EV / e245_eu)!")
        print(f"{C_CYAN}│{C_RESET}")
        print(f"{C_CYAN}│{C_RESET} Файл:   {C_WHITE}{cfg['filename']}{C_RESET} (~{cfg['size_gb']:.2f} ГБ)")
        if has_pwd:
            print(f"{C_CYAN}│{C_RESET} Пароль: {C_GREEN}{C_BOLD}{cfg['password']}{C_RESET} (7-Zip AES-256, имена зашифрованы)")
        else:
            print(f"{C_CYAN}│{C_RESET} Пароль: {C_GRAY}(не встроен в сборку из исходников — спросите @leonkil318){C_RESET}")
        print(f"{C_CYAN}│{C_RESET} Место:  нужно ~9–10 ГБ на ПК и флешка {C_WHITE}FAT32 / NTFS{C_RESET} (все .vbf < 2 ГБ)")
        print(f"{C_CYAN}│{C_RESET}")
        print(f"{C_CYAN}│{C_RESET} {C_GREEN}{C_BOLD}Инструкция по установке с флешки:{C_RESET}")
        print(f"{C_CYAN}│{C_RESET}  1. Распакуйте .7z (пароль выше), затем внутренний .ZIP.")
        print(f"{C_CYAN}│{C_RESET}  2. В корень флешки (FAT32 / NTFS) скопируйте папку {C_WHITE}update{C_RESET} с 8 файлами:")
        print(f"{C_CYAN}│{C_RESET}     {C_GRAY}6608733182D.vbf .. 6608733189D.vbf{C_RESET} (без лишней папки вокруг!)")
        print(f"{C_CYAN}│{C_RESET}  3. Если ADB включён — переключите USB в режим {C_YELLOW}«Накопитель / Флешка»{C_RESET}.")
        print(f"{C_CYAN}│{C_RESET}  4. Вставьте флешку в USB-порт данных ГУ (при включённом питании).")
        print(f"{C_CYAN}│{C_RESET}  5. Появится окно {C_WHITE}«Your car has a new system to update»{C_RESET}")
        print(f"{C_CYAN}│{C_RESET}     {C_GRAY}(«Доступно обновление системы автомобиля»){C_RESET} -> нажмите {C_GREEN}Confirm{C_RESET} (Подтвердить).")
        print(f"{C_CYAN}│{C_RESET}  6. На экране будут окна {C_WHITE}«USB Updating»{C_RESET} (Обновление с USB):")
        print(f"{C_CYAN}│{C_RESET}     {C_GRAY}«Keep the P gear and do not power off, otherwise the upgrade will fail»{C_RESET}")
        print(f"{C_CYAN}│{C_RESET}     {C_YELLOW}Держите P (Паркинг), не выключайте питание и не вынимайте флешку!{C_RESET}")
        print(f"{C_CYAN}│{C_RESET}     Этапы: {C_WHITE}Copying...{C_RESET} (Копирование) -> {C_WHITE}Installing...{C_RESET} (Установка) -> авто перезагрузится само.")
        print(f"{C_CYAN}│{C_RESET}  7. {C_RED}{C_BOLD}СРАЗУ после начала перезагрузки выньте флешку из USB!{C_RESET} {C_GRAY}(иначе при повторном{C_RESET}")
        print(f"{C_CYAN}│{C_RESET}     {C_GRAY}монтировании окно Confirm выскочит снова!){C_RESET} Затем верните USB в режим {C_CYAN}ADB / Отладка{C_RESET}.")
        print(f"{C_CYAN}│{C_RESET} {C_GRAY}Ссылка не работает (истекли 60 дней)? Напишите @leonkil318{C_RESET}")
        print(f"{C_CYAN}│{C_RESET} {C_GRAY}или возьмите оригинальный .ZIP в чате и проверьте через [2].{C_RESET}")
        print(f"{C_CYAN}└────────────────────────────────────────────────────────────────────────────────────────┘{C_RESET}")
        print()
        if has_link:
            print(f"  {C_GREEN}[1]{C_RESET} Открыть ссылку на скачивание в браузере и скопировать пароль")
            prompt_lbl = "1/2/0"
        else:
            print(f"  {C_GRAY}[1] Ссылка недоступна в этой сборке — спросите @leonkil318 или возьмите .ZIP в чате{C_RESET}")
            prompt_lbl = "2/0"
        print(f"  {C_CYAN}[2]{C_RESET} Проверить SHA256 скачанного файла (.7z или .ZIP)")
        print(f"  {C_GRAY}[0]{C_RESET} Назад в меню")
        ch = safe_input(f"\n{C_CYAN}Ваш выбор [{prompt_lbl}] > {C_RESET}", default="0").strip()
        if ch == "1":
            if not has_link:
                print(f"\n{C_YELLOW}Ссылка не встроена в эту сборку. Напишите @leonkil318 или проверьте .ZIP из чата через [2].{C_RESET}")
                safe_input(f"\n{C_CYAN}Нажмите Enter...{C_RESET}", default="")
                continue
            copied = _copy_to_clipboard(cfg["password"]) if has_pwd else False
            try:
                webbrowser.open(cfg["url"])
                print(f"\n{C_GREEN}[OK] Ссылка открыта в браузере: {cfg['url']}{C_RESET}")
            except Exception:
                print(f"\n{C_YELLOW}Откройте ссылку вручную: {cfg['url']}{C_RESET}")
            if has_pwd:
                if copied:
                    print(f"{C_GREEN}[OK] Пароль скопирован в буфер обмена: {cfg['password']}{C_RESET}")
                else:
                    print(f"{C_YELLOW}Пароль для 7-Zip: {cfg['password']}{C_RESET}")
            print(f"{C_GRAY}После скачивания проверьте файл через пункт [2], распакуйте через 7-Zip{C_RESET}")
            print(f"{C_GRAY}и скопируйте папку update/ (8 файлов .vbf) в корень флешки FAT32 / NTFS.{C_RESET}")
            safe_input(f"\n{C_CYAN}Нажмите Enter...{C_RESET}", default="")
        elif ch == "2":
            raw_path = safe_input(f"\n{C_CYAN}Перетащите файл .7z/.ZIP сюда (или вставьте путь) > {C_RESET}", default="").strip()
            fp = raw_path.strip('"').strip("'")
            if not fp:
                continue
            print(f"\n{C_CYAN}Считаю SHA256 (~10–25 сек для 3.69 ГБ)...{C_RESET}")
            def _prog(done, total):
                pct = int(done * 100 / total)
                sys.stdout.write(f"\r  Прогресс: {pct:3d}% ({done / (1024**3):.2f} / {total / (1024**3):.2f} GiB)")
                sys.stdout.flush()
            ok, kind, digest, msg = verify_fw2142_file(fp, progress_cb=_prog)
            print()
            if ok:
                print(f"\n{C_GREEN}{C_BOLD}[OK] {msg}{C_RESET}")
                print(f"{C_GRAY}SHA256: {digest}{C_RESET}")
                if kind == "7z":
                    if has_pwd:
                        _copy_to_clipboard(cfg["password"])
                        print(f"{C_YELLOW}Распакуйте через 7-Zip (пароль: {cfg['password']}), затем скопируйте папку update/ на флешку FAT32 / NTFS.{C_RESET}")
                    else:
                        print(f"{C_YELLOW}Распакуйте через 7-Zip, затем скопируйте папку update/ на флешку FAT32 / NTFS.{C_RESET}")
                else:
                    print(f"{C_YELLOW}Распакуйте .ZIP и скопируйте папку update/ (8 файлов .vbf) в корень флешки FAT32 / NTFS.{C_RESET}")
            else:
                print(f"\n{C_RED}{C_BOLD}[!] {msg}{C_RESET}")
                if digest:
                    print(f"{C_GRAY}Получен SHA256: {digest}{C_RESET}")
            safe_input(f"\n{C_CYAN}Нажмите Enter...{C_RESET}", default="")
        elif ch in ("0", ""):
            return


def main():
    init_terminal()

    if not getattr(tui_mod, "SIMULATION_MODE", False):
        while True:
            mode = choose_launch_mode()
            if mode == "exit":
                _fb = bool(getattr(STATE, "unlock_succeeded_session", False)) and (not getattr(tui_mod, "SIMULATION_MODE", False)); render_exit_screen(seconds=10 if _fb else 2, force_feedback=_fb)
                sys.exit(0)
            if mode == "real":
                break
            if mode == "sim":
                prof = choose_simulator_profile()
                if prof is None:
                    continue
                activate_simulator(prof, engine_mod, sys.modules[__name__], tui_mod)
                break

    if is_startup_help_enabled():
        if prompt_first_run_help_choice():
            clear_screen()
            render_help_screen()

    clear_screen()
    print_banner_decrypt()
    print(f"\n{C_CYAN}Инициализация модулей и проверка ADB...{C_RESET}")

    locate_or_download_adb()
    check_devices()

    if "--diag" in sys.argv:
        run_diagnostic_mode()
        _fb = bool(getattr(STATE, "unlock_succeeded_session", False)) and (not getattr(tui_mod, "SIMULATION_MODE", False)); render_exit_screen(seconds=10 if _fb else 2, force_feedback=_fb)
        return

    # Automatic quick test on startup if device is visible
    if STATE.device_state == "connected":
        test_adb_connection()

    classic_mode = False
    while True:
        check_devices()
        if STATE.device_state == "connected" and STATE.last_test is None:
            test_adb_connection()

        t_snap = STATE.last_test or {}
        connected = t_snap.get("connected", STATE.device_state == "connected")
        needs_unlock = t_snap.get("needs_unlock", True)

        clear_screen()
        print_banner()
        render_diagnostic_card(STATE)
        render_menu(STATE, classic_mode=classic_mode)
        err_d = getattr(STATE, "last_error_details", None)
        if err_d and err_d.get("raw") == "blocked_club93_risk":
            print_error_card(err_d)
        else:
            render_recent_logs(STATE, count=6)

        lt = getattr(STATE, "last_test", None) or {}
        is_virgin = (lt.get("super_status") == "risk_virgin")
        is_213 = (lt.get("parrot_status_desc") == "hardcoded")
        parrot_blocks = (lt.get("parrot_status_desc") in ("hardcoded", "locked"))
        elig_fw = bool(lt.get("eligible_fw2142"))

        if connected and is_virgin:
            f_opt = "F, " if elig_fw else ""
            if parrot_blocks:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (Проверить статус) или выберите [2, {f_opt}S, ?, 0] > {C_RESET}"
            elif not lt.get("verifier_active"):
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (GeelyTune без панели/GMB) или выберите [2-4, {f_opt}S, ?, 0] > {C_RESET}"
            else:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (GeelyTune без панели/GMB) или выберите [2, 3, {f_opt}S, ?, 0] > {C_RESET}"
        elif connected and needs_unlock:
            if is_213:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (доделать всё автоматически) или выберите [2, 3, T, S, ?, 0] > {C_RESET}"
            else:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (доделать всё автоматически) или выберите [2, 3, S, ?, 0] > {C_RESET}"
        elif connected:
            if is_213:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (GeelyTune) или выберите [2 - Parrot Trust, 3, 4, S, N, D, ?, 0] > {C_RESET}"
            else:
                prompt_str = f"\n{C_GREEN}{C_BOLD}Нажмите Enter (GeelyTune) или выберите [2 - Магазин, 3, 4, S, N, D, ?, 0] > {C_RESET}"
        else:
            prompt_str = f"\n{C_CYAN}{C_BOLD}Выберите вашу ситуацию [1 - Впервые, 2 - Уже открывал, 3, 4, S, ?, 0] > {C_RESET}"

        choice = safe_input(prompt_str, default="").strip()
        clow = choice.lower()

        if STATE.is_busy():
            print(f"\n{C_YELLOW}[!] Предыдущая операция ещё завершается — ожидаю...{C_RESET}")
            w = getattr(STATE, "_active_worker", None)
            while w is not None and w.is_alive():
                try:
                    w.join(timeout=0.2)
                except KeyboardInterrupt:
                    pass
            continue

        if clow in ["t", "е", "trust"] and connected and is_213 and not is_virgin:
            play_sound("step")
            run_parrot_trust_wizard()
            continue
        elif clow in ["d", "в", "diag"] and connected:
            play_sound("step")
            run_diagnostic_mode()
            continue
        elif clow in ["f", "а"] and connected and is_virgin and elig_fw:
            play_sound("step")
            run_fw2142_assistant()
            continue
        elif clow in ["7", "s", "ы"]:
            enabled = toggle_sound()
            status_str = "ВКЛЮЧЕНЫ" if enabled else "ВЫКЛЮЧЕНЫ"
            STATE.log(f"Звуковые эффекты: {status_str}", "info")
            continue
        elif clow in ["n", "т"]:
            enabled = toggle_startup_help()
            status_str = "ВКЛЮЧЕНА" if enabled else "ВЫКЛЮЧЕНА"
            STATE.log(f"Стартовая справка при запуске: {status_str}", "info")
            continue
        elif clow in ["8", "?", "help", "h", "справка", "инфо"]:
            play_sound("step")
            render_help_screen()
            continue
        elif clow in ["0", "q", "exit", "quit"]:
            play_sound("step")
            w = getattr(STATE, "_active_worker", None)
            if w is not None and w.is_alive():
                STATE.stop_worker = True
                if hasattr(STATE, "cancel_event"):
                    STATE.cancel_event.set()
                w.join(timeout=10.0)
            stop_adb_server()
            _fb = bool(getattr(STATE, "unlock_succeeded_session", False)) and (not getattr(tui_mod, "SIMULATION_MODE", False)); render_exit_screen(seconds=10 if _fb else 2, force_feedback=_fb)
            break

        if connected and (lt.get("super_status") == "risk_virgin"):
            parrot_blocks = (lt.get("parrot_status_desc") in ("hardcoded", "locked"))
            if parrot_blocks:
                if choice in ["", "1", "3"]:
                    play_sound("step")
                    run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
                elif choice in ["2", "6"]:
                    play_sound("step")
                    run_interactive_task(STATE, lambda: reclaim_adb_connection(retries=2, delay=0.7, force_usb_reset=True), "Перезапуск службы ADB")
                else:
                    time.sleep(0.2)
            else:
                if choice in ["", "1"]:
                    handle_browser_session("https://install.geelytune.ru/", "GeelyTune (без Нижней панели и GMB)", is_geelytune=True)
                elif not lt.get("verifier_active"):
                    if choice == "2":
                        handle_ex5apps_proxy_session()
                    elif choice == "3":
                        play_sound("step")
                        run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
                    elif choice in ["4", "6"]:
                        play_sound("step")
                        run_interactive_task(STATE, kill_adb_processes, "Перезапуск службы ADB")
                    else:
                        time.sleep(0.2)
                else:
                    if choice == "2":
                        play_sound("step")
                        run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
                    elif choice in ["3", "6"]:
                        play_sound("step")
                        run_interactive_task(STATE, kill_adb_processes, "Перезапуск службы ADB")
                    else:
                        time.sleep(0.2)
        elif connected and needs_unlock:
            if choice in ["", "1"]:
                play_sound("step"); run_quick_unlock(auto_confirm=True)
            elif choice == "2":
                play_sound("step")
                run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
            elif choice in ["3", "6"]:
                play_sound("step")
                run_interactive_task(STATE, lambda: reclaim_adb_connection(retries=2, delay=0.7, force_usb_reset=True), "Перезапуск службы ADB")
            else:
                time.sleep(0.2)
        elif connected:
            is_213 = (lt.get("parrot_status_desc") == "hardcoded")
            if choice in ["", "1"]:
                handle_browser_session("https://install.geelytune.ru/", "GeelyTune (компоненты и помощник ГУ)", is_geelytune=True)
            elif choice == "2":
                if is_213:
                    run_parrot_trust_wizard()
                else:
                    handle_ex5apps_proxy_session()
            elif choice == "3":
                play_sound("step")
                run_interactive_task(STATE, test_adb_connection, "Диагностика связи и проверка статуса ГУ", auto_continue=True)
            elif choice in ["4", "6"]:
                play_sound("step")
                run_interactive_task(STATE, kill_adb_processes, "Перезапуск службы ADB")
            else:
                time.sleep(0.2)
        else:
            if choice == "1":
                play_sound("step"); run_full_wizard()
            elif choice == "2":
                play_sound("step"); wait_for_cable_and_unlock()
            elif choice in ["3", "6"]:
                play_sound("step")
                run_interactive_task(STATE, lambda: reclaim_adb_connection(retries=2, delay=0.7, force_usb_reset=True), "Поиск автомобиля и перезапуск ADB")
                check_devices()
            elif choice in ["4", "5"]:
                handle_ex5apps_proxy_session()
            else:
                time.sleep(0.2)



def run_diagnostic_mode():
    """Interactive read-only diagnostic mode ([D] / --diag)."""
    while True:
        render_diagnostic_menu(STATE)
        ch = safe_input(f"\n{C_GREEN}{C_BOLD}Выберите действие диагностики [1-2, 0/Enter - Назад] > {C_RESET}", default="").strip().lower()
        if ch in ["", "0", "q", "exit"]:
            return
        elif ch == "1":
            play_sound("step")
            run_interactive_task(STATE, collect_readonly_diag_zip, "Сбор обезличенного ZIP-отчёта (Только чтение)")
        elif ch == "2":
            play_sound("step")
            res = inspect_layers_readonly()
            render_layers_inspector_view(res)
            safe_input(f"\n{C_CYAN}Нажмите Enter для возврата в диагностику...{C_RESET}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        print(f"\n\033[91m[!] КРИТИЧЕСКАЯ ОШИБКА ПРИЛОЖЕНИЯ:\033[0m {e}")
        traceback.print_exc()
        print("\nНажмите Enter для выхода...")
        try:
            input()
        except Exception:
            pass
