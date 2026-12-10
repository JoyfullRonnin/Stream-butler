"""Загрузка настроек из config.toml с разумными значениями по умолчанию."""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    "obs": {
        "host": "localhost",
        "port": 4455,
        "password": "",
        "start_replay_buffer": True,
        # сколько секунд подождать после момента, прежде чем сохранить буфер,
        # чтобы в клип попала и реакция
        "replay_seconds_after": 5,
        "rename_replays": True,
        "record_chapters": True,
        # куда ставить источники озвучки и алертов: scenes — в каждую сцену,
        # scene — в одну сцену own_scene (её можно вложить во все сцены)
        "sources_place": "scenes",
        "own_scene": "Stream Butler",
        "own_scene_everywhere": True,
    },
    "twitch": {
        # публичное приложение Twitch (Device Code Flow, без секрета):
        # пользователю не нужно регистрировать своё
        "client_id": "9vy2ah10oc9ckunppwdkhs2gyghbfs",
        "channel": "",
        "create_markers": True,
        # куда идут клипы по команде (голос, !clip): twitch / obs / both
        "clip_target": "twitch",
        # куда идут авто-клипы. На Twitch каждый клип публичный, поэтому
        # по умолчанию авто-клипы сохраняются только локально
        "auto_clip_target": "obs",
        "clip_duration": 60,          # длина клипа на Twitch, 5..60 с
        "clip_title": "",             # пусто = заголовок Twitch; можно "{source}: {reason}"
        "clip_fallback_to_obs": True, # Twitch не принял клип (не в эфире и т.п.) -> OBS
        "post_clip_to_chat": True,    # писать ссылку на готовый клип в чат канала
        "chat_message": "Клип: {url}",  # {url} ссылка; ещё есть {source} и {reason}
        "token_file": "twitch_tokens.json",
    },
    "voice": {
        "enabled": True,
        "model_path": "models/vosk-model-small-ru-0.22",
        "language": "ru",  # язык модели (для слов команд по умолчанию)
        "device": "",
        "gain_db": 0,  # программное усиление микрофона (только для скрипта, не для OBS)
        # шумовой гейт перед распознаванием: глушит паузы между фразами
        "noise_gate": True,
        "noise_gate_db": 8,  # насколько громче фона должен быть звук, чтобы гейт открылся
        "wake_word": "",
        "clip_words": ["клип"],
        "marker_words": ["маркер", "метк"],
        # Vosk распознаёт только эти слова (плюс wake_word), остальная речь
        # превращается в [unk]. Пустой список = распознавать свободную речь.
        "grammar": ["клип", "клипа", "маркер", "метка", "метку", "поставь"],
        # без wake_word команда считается, только если фраза не длиннее N слов
        "max_command_words": 3,
        # с активатором: вся фраза между паузами — только «джарвис клип»
        "standalone_command": True,
        # второй распознаватель свободной речи перепроверяет каждую команду
        "verify": True,
        "verify_similarity": 0.6,  # насколько похожими должны быть слова (0..1)
        # команда принимается, только если Vosk уверен в слове не меньше этого
        # (0..1). Подбирается по --test-mic: уверенность пишется рядом с фразой
        "min_confidence": 0.5,
        "debounce_seconds": 3,
    },
    # голосовая смена сцен: слово после wake_word -> имя сцены в OBS
    # (например {"игра": "Игра"} даёт команду «джарвис игра»)
    "scenes": {},
    "triggers": {
        # клип/маркер в пределах N секунд после предыдущего считается дублем
        "merge_seconds": 15,
    },
    "feedback": {
        "sound": True,           # короткий звук, когда команда принята
        "sound_file": "",        # свой .wav; пусто = системный сигнал Windows
        "obs_source": "",        # имя скрытого источника в OBS, который мигнёт
        "obs_source_seconds": 3,
    },
    "chat": {
        "enabled": True,
        "commands_clip": ["!clip", "!клип"],
        "commands_marker": ["!marker", "!маркер"],
        "commands_mods_only": True,
    },
    "auto": {
        "enabled": True,
        "threshold": 1.0,
        "cooldown_seconds": 45,
        "chat_window_seconds": 10,
        "chat_baseline_seconds": 300,
        "chat_spike_ratio": 3.0,
        "chat_min_messages": 5,
        "chat_min_baseline_rate": 0.2,
        "emote_min_hits": 4,
        "emote_min_baseline_rate": 0.05,
        "hype_emotes": [
            "KEKW", "LUL", "LULW", "OMEGALUL", "PogChamp", "Pog", "POGGERS",
            "PogU", "monkaS", "WutFace", "Kreygasm", "EZ", "+++",
            "ахах", "хаха", "ору", "жесть", "кек", "лол", "имба", "вау",
        ],
        "loud_db_over_baseline": 10,
        "loud_min_db": -30,
        "loud_min_seconds": 0.6,
        "loud_recent_seconds": 6,
        "weights": {"chat": 0.6, "emotes": 0.5, "loud": 0.5},
    },
    "output": {
        "log_file": "markers.csv",
    },
    # «джарвис повтор»: сохранить буфер повтора и показать последние N секунд
    # медиа-источником на отдельной сцене, потом вернуться назад
    "replay": {"enabled": True, "word": "повтор", "scene": "", "source": "", "seconds": 15,
               # браузерный источник с анимированной надписью (clipper/overlays/replay.html)
               "overlay_source": ""},
    # «джарвис тишина»: выключить/включить звук источника микрофона в OBS
    "mute": {"enabled": True, "word": "тишина", "source": ""},
    # «джарвис скрыть»: показать/спрятать заглушку в текущей сцене
    "hide": {"enabled": True, "word": "скрыть", "source": ""},
    # «джарвис смерть»: счётчик смертей в текстовом источнике и команда в чате
    "deaths": {
        "enabled": True, "word": "смерть", "source": "", "template": "Смертей: {n}",
        "chat_command": "!смерти", "chat_reply": "Смертей на стриме: {n}",
        "file": "deaths.json",
    },
    # сцена перерыва: сообщение в чат и обратный отсчёт в текстовом источнике
    "brb": {
        "scene": "", "minutes": 5,
        "chat_message": "Перерыв {minutes} мин, скоро вернусь!",
        "timer_source": "", "timer_template": "Вернусь через {mm}:{ss}",
        "timer_done": "Уже возвращаюсь!",
    },
    # награды за баллы канала: [{title, action, target, seconds, cost, cooldown}]
    # action: cam_<эффект> / shake / scene / filter / source / sound / clip / marker
    "rewards": [],
    # эффекты камеры: какие источники считать камерой (первый найденный
    # в сцене эфира), и верхний предел длительности эффекта
    # raise_on_move: на время эффекта движения поднимать камеру над захватом экрана
    "camera": {"sources": ["Камера"], "max_seconds": 15, "raise_on_move": True},
    # звук, когда зритель купил награду (слышно стримеру); пусто — встроенная «монетка»
    "reward_alert": {"enabled": True, "sound_file": ""},
    "raid": {
        "enabled": True, "shoutout": True, "sound_file": "",
        "chat_message": "{name}, спасибо за рейд! Всем {viewers} зрителям привет!",
    },
    # lang: язык панели (ru / en, пусто = как в Windows); check_updates: искать
    # новую версию на GitHub при запуске
    "ui": {"host": "127.0.0.1", "port": 8765, "open_browser": False, "window": True,
           "lang": "", "check_updates": True,
           # мастер первой настройки пройден (в старых конфигах ключа нет — значит пройден)
           "setup_done": False},
    # озвучка сообщений (награда с действием tts): голос Windows или ElevenLabs
    # (свой ключ; ключ хранится только здесь и в панель не отдаётся)
    "tts": {"enabled": True, "engine": "windows", "voice": "", "rate": 0, "volume": 100,
            "template": "{user} говорит: {text}", "max_chars": 200, "filter_links": True,
            "banned_words": [], "skip_command": "!skip",
            # куда звук: device — колонки Windows, obs — источник /overlay/tts в OBS
            "output": "device",
            # голос Microsoft Edge по умолчанию (engine = "edge")
            "edge_voice": "ru-RU-SvetlanaNeural",
            # голоса для зрителей: зритель выбирает себе персонажа командой в чате
            "voice_choice": True, "voice_command": "!голос",
            "presets": [
                {"name": "светлана", "engine": "edge", "voice": "ru-RU-SvetlanaNeural", "speed": 0, "pitch": 0},
                {"name": "дмитрий", "engine": "edge", "voice": "ru-RU-DmitryNeural", "speed": 0, "pitch": 0},
                {"name": "андрей", "engine": "edge", "voice": "en-US-AndrewMultilingualNeural", "speed": 0, "pitch": 0},
                {"name": "эмма", "engine": "edge", "voice": "en-US-EmmaMultilingualNeural", "speed": 0, "pitch": 0},
                {"name": "бурундук", "engine": "edge", "voice": "ru-RU-SvetlanaNeural", "speed": 25, "pitch": 50},
                {"name": "великан", "engine": "edge", "voice": "en-US-AndrewMultilingualNeural", "speed": -15, "pitch": -50},
                {"name": "ирина", "engine": "windows", "voice": "Microsoft Irina Desktop", "speed": 0, "pitch": 0},
                {"name": "павел", "engine": "windows", "voice": "onecore:Microsoft Pavel", "speed": 0, "pitch": 0},
            ],
            "elevenlabs_key": "", "elevenlabs_voice": "", "elevenlabs_model": "eleven_flash_v2_5"},
    # ИИ-помощник в панели: provider = anthropic (ключ API пользователя) или
    # ollama (локальная модель). Ключ хранится только здесь и в панель не отдаётся
    # алерты зрителей (вкладка «Алерты», clipper/alerts.py): [[alerts]]
    "alerts": [],
    # чат-бот (вкладка «Бот», clipper/bot.py): команды, таймеры, ответы на события
    "bot": {"enabled": False, "commands": [], "timers": [], "events": {}},
    "assistant": {"provider": "anthropic", "api_key": "", "model": "claude-opus-5-5",
                  "ollama_url": "http://127.0.0.1:11434", "ollama_model": ""},
}
DEFAULTS["chat"].update({
    # клип от зрителей: столько разных людей должны написать !clip за N секунд
    # (0 = выключено; модераторам и так можно)
    "crowd_clip_users": 3,
    "crowd_clip_seconds": 10,
    # мультичат (clipper/multichat.py): пусто — площадка не подключается
    "youtube_channel": "",   # @ник, ссылка на канал или на эфир
    "tiktok_user": "",       # @ник в TikTok
    "tiktok_api_key": "",    # ключ Euler Stream (необязательно)
})
DEFAULTS["voice"]["marker_words"] = ["маркер", "метка", "метку"]


def _bot_defaults() -> None:
    from .bot import DEFAULT_COMMANDS, clean_bot
    DEFAULTS["bot"] = clean_bot({"commands": DEFAULT_COMMANDS})


_bot_defaults()


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: str | Path = "config.toml") -> dict:
    p = Path(path)
    if not p.exists():
        print(f"[config] {p} не найден, использую настройки по умолчанию "
              f"(скопируй config.example.toml в config.toml)")
        return copy.deepcopy(DEFAULTS)
    with p.open("rb") as f:
        user = tomllib.load(f)
    cfg = _merge(DEFAULTS, user)
    from .bot import clean_bot
    cfg["bot"] = clean_bot(cfg["bot"])
    # старый ключ create_clips = true означал «и OBS, и Twitch»
    tw = user.get("twitch", {})
    if tw.get("create_clips") and "clip_target" not in tw:
        cfg["twitch"]["clip_target"] = "both"
    return cfg


# --- сохранение из панели ---------------------------------------------------
def _coerce(value, default):
    """Приводит значение из панели к типу значения по умолчанию."""
    if default is None:
        return value
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "да", "yes", "on")
        return bool(value)
    if isinstance(default, int):
        return int(round(float(value)))
    if isinstance(default, float):
        return float(value)
    if isinstance(default, list):
        if isinstance(value, str):
            value = [v for v in (s.strip() for s in value.split(",")) if v]
        return [str(v) if not isinstance(v, dict) else v for v in value]
    if isinstance(default, str):
        return "" if value is None else str(value)
    return value


def _apply(doc, changes: dict, defaults: dict | None) -> None:
    import tomlkit
    for key, value in changes.items():
        d = defaults.get(key) if isinstance(defaults, dict) else None
        if key == "scenes" and isinstance(value, dict):
            t = tomlkit.table()
            for word, scene in value.items():
                if str(word).strip():
                    t[str(word).strip().lower()] = str(scene)
            doc[key] = t
        elif key == "rewards" and isinstance(value, list):
            aot = tomlkit.aot()
            for r in value:
                t = tomlkit.table()
                for k in ("title", "action", "target"):
                    t[k] = str(r.get(k, ""))
                t["seconds"] = float(r.get("seconds") or 0)
                t["cost"] = int(float(r.get("cost") or 0))         # цена в баллах
                t["cooldown"] = int(float(r.get("cooldown") or 0))  # общий кулдаун, с
                if r.get("prompt"):
                    t["prompt"] = str(r["prompt"])
                aot.append(t)
            doc[key] = aot
        elif isinstance(value, dict) and (isinstance(d, dict) or d is None):
            if key not in doc:
                doc[key] = tomlkit.table()
            _apply(doc[key], value, d)
        else:
            doc[key] = _coerce(value, d)


def _example_config() -> Path:
    from .paths import resource_root
    return resource_root() / "config.example.toml"


def save_config(path: str | Path, changes: dict) -> None:
    """Записывает изменения из панели в config.toml, сохраняя комментарии
    и порядок строк. Новые ключи дописываются в конец своего раздела."""
    import tomlkit
    p = Path(path)
    if p.exists():
        text = p.read_text("utf-8")
    elif (_example := _example_config()).exists():
        text = _example.read_text("utf-8")
    else:
        text = ""
    doc = tomlkit.parse(text)
    if not p.exists():  # новый конфиг: мастер ещё не пройден, пока он сам не скажет
        changes = {**changes, "ui": {"setup_done": False, **changes.get("ui", {})}}
    _apply(doc, changes, DEFAULTS)
    tomllib.loads(tomlkit.dumps(doc))  # проверка: файл останется читаемым
    p.write_text(tomlkit.dumps(doc), "utf-8")


# --- перенос настроек на другой ПК ------------------------------------------
# пароли и ключи: не уходят в файл переноса и в панель (раздел, ключ)
SECRETS = (("obs", "password"), ("assistant", "api_key"), ("tts", "elevenlabs_key"),
           ("chat", "tiktok_api_key"))


def export_config(path: str | Path) -> str:
    """Текст config.toml без паролей и ключей (SECRETS); токен Twitch лежит
    отдельно и сюда не попадает."""
    import tomlkit
    p = Path(path)
    doc = tomlkit.parse(p.read_text("utf-8") if p.exists() else "")
    obs = doc.get("obs")
    if obs is not None and "password" in obs:
        del obs["password"]
    for section, key in SECRETS:
        part = doc.get(section)
        if part is not None and key in part:
            del part[key]
    return tomlkit.dumps(doc)


def import_config(path: str | Path, text: str) -> None:
    """Заменяет config.toml присланным текстом. Старый файл сохраняется как
    config.toml.bak, пароли и ключи (SECRETS) остаются прежними, если в файле
    их нет."""
    import tomlkit
    data = tomllib.loads(text)  # бросит ошибку, если файл битый
    if not isinstance(data, dict) or not any(k in DEFAULTS for k in data):
        raise ValueError("это не файл настроек Stream Butler")
    p = Path(path)
    doc = tomlkit.parse(text)
    if p.exists():
        old = tomllib.loads(p.read_text("utf-8"))
        for section, key in SECRETS:
            value = old.get(section, {}).get(key, "")
            if value and not data.get(section, {}).get(key):
                if section not in doc:
                    doc[section] = tomlkit.table()
                doc[section][key] = value
        p.with_name(p.name + ".bak").write_text(p.read_text("utf-8"), "utf-8")
    p.write_text(tomlkit.dumps(doc), "utf-8")


def setup_needed(path: str | Path) -> bool:
    """Показывать ли мастер: нового config.toml ещё нет или в нём явно
    setup_done = false. Старые конфиги без этого ключа считаем настроенными."""
    p = Path(path)
    if not p.exists():
        return True
    try:
        raw = tomllib.loads(p.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return raw.get("ui", {}).get("setup_done") is False
