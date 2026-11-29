"""ИИ-помощник прямо в панели: чат, который настраивает программу.

Работает с теми же инструментами, что и MCP-сервер (mcp_server.TOOLS), и так же
ходит в локальный API программы, поэтому всё, что он меняет, сразу видно в
панели. Модель на выбор:

- Claude через API Anthropic: ключ пользователя, платит он сам;
- локальная модель через Ollama: бесплатно, но слабее в работе с инструментами.

Цикл «запрос → вызовы инструментов → ответ» крутится здесь, в отдельном потоке
(сервер панели вызывает chat() через asyncio.to_thread).
"""
from __future__ import annotations

import json
import re
import threading

from .mcp_server import INSTRUCTIONS, TOOLS, Panel, ToolError, run_tool

ANTHROPIC_MODELS = [
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
]
# если модель откажется отвечать, API сам повторит запрос на подходящей модели
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_OLLAMA = "http://127.0.0.1:11434"

# инструменты, после которых у панели другие настройки
CHANGES = {"set_voice_commands", "set_scene_words", "setup_camera_rewards", "update_settings", "set_speech_language"}
MAX_STEPS = 25
RESULT_LIMIT = 20000
LOG_LIMIT = 200

SYSTEM = INSTRUCTIONS + (
    "\n\nYou are the assistant built into the Stream Butler dashboard: the streamer types to you "
    "in the app's own chat panel. Reply in the language the streamer writes in (usually Russian). "
    "Keep replies short and practical: what you changed, or what you need from them. Use plain "
    "text and short lists, no tables. If a request is ambiguous (which scene, which microphone), "
    "look it up with the tools first and ask only when the tools cannot settle it."
)

ANTHROPIC_TOOLS = [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]}
                   for t in TOOLS]
OLLAMA_TOOLS = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                  "parameters": t["inputSchema"]}} for t in TOOLS]


class AssistantError(Exception):
    """Понятное пользователю сообщение (ключ не подошёл, Ollama не запущена…)."""


class Busy(Exception):
    pass


def ollama_models(url: str) -> list[str]:
    """Модели, скачанные в Ollama."""
    import httpx
    try:
        r = httpx.get((url or DEFAULT_OLLAMA).rstrip("/") + "/api/tags", timeout=5)
        r.raise_for_status()
    except httpx.HTTPError:
        raise AssistantError(f"Ollama не отвечает по адресу {url or DEFAULT_OLLAMA}. Она установлена и запущена?") from None
    return sorted(m.get("name", "") for m in r.json().get("models", []) if m.get("name"))


class Assistant:
    def __init__(self, port: int, publish=None, panel: Panel | None = None, anthropic_client=None, http=None):
        self.panel = panel or Panel(port)
        self.publish = publish or (lambda **kw: None)
        self._client = anthropic_client  # для тестов: готовый клиент Anthropic
        self._http = http                # для тестов: готовый httpx.Client для Ollama
        self._lock = threading.Lock()
        self.log: list[dict] = []
        self.reset()

    # ------------------------------------------------------------ состояние
    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def reset(self) -> None:
        self.history: list = []
        self.key = None
        self.log = []
        self.publish(reset=True)

    def _entry(self, role: str, text: str, **extra) -> None:
        e = {"role": role, "text": text, **extra}
        self.log.append(e)
        del self.log[:-LOG_LIMIT]
        self.publish(entry=e)

    # ------------------------------------------------------------ чат
    def chat(self, settings: dict, text: str) -> dict:
        """Один ход разговора. Возвращает {"reply", "changed"}; ошибки — AssistantError."""
        text = (text or "").strip()
        if not text:
            raise AssistantError("Пустое сообщение")
        if not self._lock.acquire(blocking=False):
            raise Busy()
        try:
            provider = settings.get("provider") or "anthropic"
            model = settings.get("model") if provider == "anthropic" else settings.get("ollama_model")
            if (provider, model) != self.key:
                # у Claude и Ollama разный формат истории: с новой моделью разговор начинается заново
                if self.history:
                    self._entry("note", "Новый разговор: сменилась модель")
                self.history, self.key = [], (provider, model)
            snap = len(self.history)
            self._entry("user", text)
            self.history.append({"role": "user", "content": text})
            run = self._anthropic if provider == "anthropic" else self._ollama
            try:
                reply, changed = run(settings)
            except Exception as e:
                del self.history[snap:]  # запрос не дошёл: в истории не должно остаться обрывка
                self._entry("error", str(e) if isinstance(e, AssistantError) else f"{type(e).__name__}: {e}")
                raise
            if reply:
                self._entry("assistant", reply)
            return {"reply": reply, "changed": changed}
        finally:
            self._lock.release()

    def _tool(self, name: str, args) -> tuple[str, bool]:
        self.publish(step=name)
        try:
            out, err = json.dumps(run_tool(self.panel, name, dict(args or {})), ensure_ascii=False, indent=1), False
        except ToolError as e:
            out, err = str(e), True
        except Exception as e:  # один сломанный вызов не должен ронять разговор
            out, err = f"{type(e).__name__}: {e}", True
        if len(out) > RESULT_LIMIT:
            out = out[:RESULT_LIMIT] + "\n…(обрезано)"
        self._entry("tool", name, ok=not err)
        return out, err

    # ------------------------------------------------------------ Claude
    def _anthropic(self, s: dict) -> tuple[str, bool]:
        import anthropic
        key = (s.get("api_key") or "").strip()
        if not key and self._client is None:
            raise AssistantError("Вставьте ключ API Anthropic в настройках помощника (console.anthropic.com → API Keys).")
        client = self._client or anthropic.Anthropic(api_key=key, timeout=180, max_retries=2)
        model = s.get("model") or ANTHROPIC_MODELS[0][0]
        extra = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if model in FALLBACK_MODELS else {}
        changed = False
        for _ in range(MAX_STEPS):
            try:
                resp = client.beta.messages.create(
                    model=model, max_tokens=16000, system=SYSTEM, tools=ANTHROPIC_TOOLS,
                    messages=self.history, output_config={"effort": "medium"},
                    cache_control={"type": "ephemeral"}, **extra)
            except anthropic.AuthenticationError:
                raise AssistantError("Ключ API не подошёл. Проверьте его в настройках помощника.") from None
            except anthropic.PermissionDeniedError as e:
                raise AssistantError(f"У ключа нет доступа: {e.message}") from None
            except anthropic.NotFoundError:
                raise AssistantError(f"Модель {model} недоступна для этого ключа. Выберите другую.") from None
            except anthropic.RateLimitError:
                raise AssistantError("Слишком много запросов подряд. Подождите минуту и повторите.") from None
            except anthropic.BadRequestError as e:
                msg = e.message or ""
                if "credit balance" in msg.lower():
                    raise AssistantError("На счёте Anthropic закончились деньги: пополните баланс в console.anthropic.com.") from None
                raise AssistantError(f"Запрос отклонён: {msg}") from None
            except anthropic.APIStatusError as e:
                raise AssistantError(f"Сервер Anthropic ответил ошибкой {e.status_code}. Попробуйте позже.") from None
            except anthropic.APIConnectionError:
                raise AssistantError("Нет связи с api.anthropic.com. Проверьте интернет.") from None

            self.history.append({"role": "assistant", "content": resp.content})
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if resp.stop_reason == "refusal":
                return ((text + "\n\n") if text else "") + "Модель отказалась отвечать на это сообщение.", changed
            if resp.stop_reason == "pause_turn":
                continue
            calls = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not calls:
                if resp.stop_reason == "max_tokens":
                    text += "\n\n(ответ обрезан)"
                return text, changed
            if text:
                self._entry("assistant", text)
            results = []
            for c in calls:
                out, err = self._tool(c.name, c.input)
                changed |= not err and c.name in CHANGES
                results.append({"type": "tool_result", "tool_use_id": c.id, "content": out,
                                **({"is_error": True} if err else {})})
            self.history.append({"role": "user", "content": results})
        return "Слишком много шагов подряд, я остановился. Напишите, что делать дальше.", changed

    # ------------------------------------------------------------ Ollama
    def _ollama(self, s: dict) -> tuple[str, bool]:
        import httpx
        url = (s.get("ollama_url") or DEFAULT_OLLAMA).rstrip("/")
        model = s.get("ollama_model") or ""
        if not model:
            raise AssistantError("Выберите модель Ollama в настройках помощника.")
        http = self._http or httpx.Client(timeout=300)
        changed = False
        try:
            for _ in range(MAX_STEPS):
                body = {"model": model, "stream": False, "tools": OLLAMA_TOOLS,
                        "messages": [{"role": "system", "content": SYSTEM}, *self.history],
                        "options": {"num_ctx": 16384}}  # описания инструментов не влезают в контекст по умолчанию
                try:
                    r = http.post(url + "/api/chat", json=body)
                except httpx.TimeoutException:
                    raise AssistantError("Ollama думает слишком долго. Попробуйте модель поменьше.") from None
                except httpx.HTTPError:
                    raise AssistantError(f"Ollama не отвечает по адресу {url}. Она установлена и запущена?") from None
                if r.status_code >= 400:
                    try:
                        err = r.json().get("error") or r.text
                    except ValueError:
                        err = r.text
                    if "not found" in err:
                        raise AssistantError(f"Модели {model} нет в Ollama. Скачайте её: ollama pull {model}")
                    if "does not support tools" in err:
                        raise AssistantError(f"Модель {model} не умеет вызывать инструменты. Возьмите другую, например qwen3.")
                    raise AssistantError(f"Ollama: {err}")
                msg = r.json().get("message") or {}
                calls = msg.get("tool_calls") or []
                content = msg.get("content") or ""
                self.history.append({"role": "assistant", "content": content, **({"tool_calls": calls} if calls else {})})
                text = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
                if not calls:
                    return text, changed
                if text:
                    self._entry("assistant", text)
                for c in calls:
                    f = c.get("function") or {}
                    name, args = f.get("name", ""), f.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    out, err = self._tool(name, args)
                    changed |= not err and name in CHANGES
                    self.history.append({"role": "tool", "content": out, "tool_name": name})
            return "Слишком много шагов подряд, я остановился. Напишите, что делать дальше.", changed
        finally:
            if self._http is None:
                http.close()
