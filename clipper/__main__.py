from __future__ import annotations

import argparse
import asyncio
import sys
import time


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(prog="clipper", description="Авто-клипы и маркеры для стрима")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--devices", action="store_true", help="показать микрофоны")
    ap.add_argument("--auth", action="store_true", help="войти в Twitch")
    ap.add_argument("--test-mic", action="store_true",
                    help="проверить микрофон: уровень, громкие моменты, распознанные фразы")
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
    else:
        from .app import App
        try:
            asyncio.run(App(cfg).run())
        except KeyboardInterrupt:
            print("\nВыход.")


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
