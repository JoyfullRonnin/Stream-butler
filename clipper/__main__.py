from __future__ import annotations

import argparse
import asyncio
import sys
import time

WINDOWLESS = False  # запущено через pythonw.exe, консоли нет




def _redirect_output_if_windowless() -> bool:
    """Запуск без консоли (pythonw.exe или собранный .exe): stdout и stderr
    там None, поэтому пишем лог в файл в папке пользователя. True — консоли нет."""
    if sys.stdout is not None and sys.stderr is not None:
        return False
    from .paths import LOG_FILE, data_home
    data_home().mkdir(parents=True, exist_ok=True)
    log = open(data_home() / LOG_FILE, "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    return True


def _alert(text: str) -> None:
    """Сообщение об ошибке, когда консоли нет и print никто не увидит."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "Stream Butler", 0x10)
    except Exception:
        pass


def main() -> None:
    global WINDOWLESS
    if len(sys.argv) > 2 and sys.argv[1] == "--vocab-check":
        # служебный режим для проверки словаря (см. audio.missing_words):
        # у собранного .exe нет python -c, поэтому он вызывает сам себя
        from .audio import vocab_check
        vocab_check(sys.argv[2])
        return
    from pathlib import Path as _P
    if "--mcp" in sys.argv or "mcp" in _P(sys.executable).stem.lower():
        # MCP-сервер для ИИ: только stdio, без окна и папки данных
        from .mcp_server import main as mcp_main
        mcp_main(sys.argv[1:])
        return
    WINDOWLESS = _redirect_output_if_windowless()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    from .paths import enter_home
    home, moved = enter_home()
    if moved:
        print(f"[данные] перенёс в {home}: {', '.join(moved)}")

    ap = argparse.ArgumentParser(prog="clipper", description="Авто-клипы и маркеры для стрима")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--devices", action="store_true", help="показать микрофоны")
    ap.add_argument("--auth", action="store_true", help="войти в Twitch")
    ap.add_argument("--test-mic", action="store_true",
                    help="проверить микрофон: уровень, громкие моменты, распознанные фразы")
    ap.add_argument("--no-window", action="store_true",
                    help="без окна приложения: панель только в браузере / доке OBS")
    ap.add_argument("--no-ui", action="store_true",
                    help="без панели, только консоль (как раньше)")
    args = ap.parse_args()

    from .config import load_config
    cfg = load_config(args.config)

    if args.devices:
        from .audio import list_devices
        list_devices()
    elif args.auth:
        asyncio.run(_auth(cfg))
    elif args.test_mic:
        _test_mic(cfg)
    elif args.no_ui:
        from .app import App
        try:
            asyncio.run(App(cfg).run())
        except KeyboardInterrupt:
            print("\nВыход.")
    else:
        _run_with_ui(args.config, cfg, window=cfg["ui"]["window"] and not args.no_window)


def _run_with_ui(config_path: str, cfg: dict, window: bool) -> None:
    """Панель управления: окно приложения (pywebview) или браузер.
    Программа живёт в фоновом потоке со своим asyncio-циклом, а окну нужен
    главный поток."""
    import threading
    import webbrowser
    from .controller import Controller

    ui = cfg["ui"]
    url = f"http://{ui['host']}:{ui['port']}"
    state: dict = {}

    def exit_app():
        """Закрыть программу целиком (перед установкой обновления):
        окно — его закрытием, фоновый режим — остановкой задачи."""
        try:
            import webview
            if webview.windows:
                webview.windows[0].destroy()
                return
        except Exception:
            pass
        task = state.get("task")
        if task:
            task.cancel()

    def worker():
        async def go():
            state["loop"] = asyncio.get_running_loop()
            state["task"] = asyncio.current_task()
            ctl = Controller(config_path)
            ctl.request_exit = exit_app
            try:
                await ctl.run()
            except asyncio.CancelledError:
                pass
            except Exception as e:  # например, порт занят
                state["error"] = e
                print(f"[ошибка] {e}")
        asyncio.run(go())

    if not window:
        if ui["open_browser"]:
            threading.Timer(1.5, lambda: webbrowser.open(url)).start()
        print(f"Панель: {url} (добавь её в OBS: Вид -> Доки -> Пользовательские док-панели браузера)")
        try:
            worker()
        except KeyboardInterrupt:
            print("\nВыход.")
        return

    th = threading.Thread(target=worker, name="clipper", daemon=True)
    th.start()
    if not _wait_http(url, 20, state):
        msg = f"Панель не запустилась: {state.get('error', 'нет ответа')}"
        print(f"[ошибка] {msg}")
        if WINDOWLESS:
            _alert(msg)
        return
    try:
        import webview
        w, h = _window_size(webview)
        webview.create_window("Stream Butler", url, width=w, height=h,
                              min_size=(380, 520), background_color="#18171C")
        webview.start()
    except Exception as e:
        print(f"[ui] окно не открылось ({e}), открываю в браузере")
        webbrowser.open(url)
        try:
            th.join()
        except KeyboardInterrupt:
            pass
    # окно закрыто: аккуратно останавливаем программу (микрофон, CSV, сокеты)
    loop, task = state.get("loop"), state.get("task")
    if loop and task:
        loop.call_soon_threadsafe(task.cancel)
        th.join(timeout=5)
    print("Выход.")


def _window_size(webview) -> tuple[int, int]:
    """Окно на большую часть экрана: на Full HD панель сразу открывается
    с боковым меню, на маленьком ноутбуке — не вылезает за край."""
    try:
        sc = webview.screens[0]
        sw, sh = int(sc.width), int(sc.height)
    except Exception:
        return 1040, 860
    w = max(900, min(int(sw * 0.72), 1800))
    h = max(640, min(int(sh * 0.82), 1200))
    return min(w, sw), min(h, sh - 40)


def _wait_http(url: str, seconds: float, state: dict) -> bool:
    import urllib.request
    end = time.time() + seconds
    while time.time() < end:
        if "error" in state:
            return False
        try:
            urllib.request.urlopen(url, timeout=1).close()
            return True
        except Exception:
            time.sleep(0.2)
    return False


async def _auth(cfg: dict) -> None:
    from .twitch import TwitchAPI
    if not cfg["twitch"]["client_id"]:
        print("Сначала укажи twitch.client_id в config.toml (см. README)")
        return
    api = TwitchAPI(cfg["twitch"]["client_id"], cfg["twitch"]["token_file"])
    try:
        await api.start()
    finally:
        await api.close()


def _test_mic(cfg: dict) -> None:
    from .audio import MicListener
    state = {"db": -90.0}
    mic = MicListener(
        cfg["voice"], cfg["auto"],
        on_command=lambda k, t: print(f"\n  >>> КОМАНДА: {k} («{t}»)"),
        on_loud=lambda: print("\n  >>> ГРОМКИЙ МОМЕНТ"),
        on_text=lambda t: print(f"\n  распознано: {t}"),
        on_level=lambda db: state.__setitem__("db", db),
        scenes=cfg["scenes"],
    )
    mic.start()
    print("Говори в микрофон. Ctrl+C — выход.\n")
    try:
        while True:
            db = state["db"]
            base = mic.loud.baseline()
            bar = "#" * max(0, int((db + 60) / 1.5))
            base_s = f"{base:6.1f}" if base is not None else "   ..."
            gate = ""
            if mic.gate:
                gate = "гейт: открыт " if mic.gate.is_open else "гейт: закрыт "
            print(f"\r{db:6.1f} dB (норма {base_s}) {gate}{bar:<40}", end="", flush=True)
            time.sleep(0.1)
    except KeyboardInterrupt:
        mic.stop()
        print()


if __name__ == "__main__":
    main()
