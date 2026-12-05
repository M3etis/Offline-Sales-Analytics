"""Облачные модели: каталог провайдеров, настройки и клиенты с тем же контрактом, что у OllamaClient.

Облако включает администратор в «Настройках ассистента», подтвердив, что вопросы и данные уйдут провайдеру.
Пока облако выключено, всё работает только на локальной модели: автоматического перехода в облако нет.

Ключи хранятся в отдельной таблице cloud_providers, а не в system_settings: общий GET /settings/config
отдаёт system_settings любому пользователю. Наружу ключ не возвращается — только признак и последние 4 символа.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from app.services.llm import SqlGenerationMixin

logger = logging.getLogger(__name__)

CLOUD_ENABLED_KEY = "cloud_enabled"
CLOUD_PROVIDER_KEY = "cloud_provider"
CLOUD_CONSENT_KEY = "cloud_consent_at"
#: Ключи system_settings, которые меняются только через /ai/cloud (с проверкой прав и согласием)
CLOUD_SETTING_KEYS = {CLOUD_ENABLED_KEY, CLOUD_PROVIDER_KEY, CLOUD_CONSENT_KEY}

#: Облачным моделям лимит токенов выше, чем локальной: «рассуждающие» модели тратят часть на размышления
CLOUD_MIN_TOKENS = 4096
HTTP_TIMEOUT_S = 120.0
CLI_TIMEOUT_S = 240.0


class CloudError(ConnectionError):
    """Ошибка облачного провайдера. Текст готов для пользователя (error_answer показывает его как есть)."""


# ── Каталог ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Provider:
    id: str
    title: str
    #: openai — OpenAI-совместимый API, anthropic — Messages API, cli — подписка через локальную программу
    kind: str
    base_url: str = ""
    default_model: str = ""
    key_url: str = ""
    note: str = ""
    #: Для cli: варианты имени программы в PATH
    binaries: tuple[str, ...] = field(default_factory=tuple)
    #: Для cli: подстрока настоящего пути программы. Имя «agent» слишком общее: без проверки
    #: промпт с данными получила бы любая программа с таким именем
    binary_marker: str = ""
    install_hint: str = ""
    #: Модели на выбор в настройках, когда провайдер сам список не отдаёт (у программ по подписке его нет)
    models: tuple[str, ...] = field(default_factory=tuple)


PROVIDERS: tuple[Provider, ...] = (
    # Подписки: программа провайдера уже авторизована на этом компьютере, ключ не нужен
    Provider("claude_code", "Claude (подписка, Claude Code)", "cli", default_model="sonnet",
             binaries=("claude",), install_hint="npm install -g @anthropic-ai/claude-code, затем claude и вход в аккаунт",
             # Псевдонимы Claude Code: всегда ведут на последнюю версию модели
             models=("sonnet", "opus", "haiku"),
             note="Использует вход в Claude Code на этом компьютере."),
    Provider("cursor", "Cursor (подписка, Cursor CLI)", "cli",
             binaries=("cursor-agent", "agent"), binary_marker="cursor",
             install_hint="curl https://cursor.com/install -fsS | bash, затем agent login",
             note="Экспериментально, в этом приложении не проверялось. Использует вход в Cursor CLI; правки файлов "
                  "не применяются, но запрет команд в режиме -p документацией не гарантирован. Модель можно не указывать."),
    Provider("codex", "ChatGPT (подписка, Codex CLI)", "cli",
             binaries=("codex",), install_hint="npm install -g @openai/codex, затем codex login",
             note="Экспериментально, в этом приложении не проверялось. Использует вход в Codex CLI (подписка ChatGPT), "
                  "запускается в песочнице только для чтения. Модель можно не указывать."),
    # По API-ключу
    Provider("anthropic", "Anthropic (Claude API)", "anthropic", base_url="https://api.anthropic.com",
             default_model="claude-opus-5-5", key_url="https://console.anthropic.com/settings/keys",
             note="Ключ из Claude Console — оплата отдельно от подписки claude.ai."),
    Provider("openai", "OpenAI", "openai", base_url="https://api.openai.com/v1",
             key_url="https://platform.openai.com/api-keys"),
    Provider("gemini", "Google Gemini", "openai", base_url="https://generativelanguage.googleapis.com/v1beta/openai",
             key_url="https://aistudio.google.com/apikey"),
    Provider("xiaomi_mimo", "Xiaomi MiMo", "openai", base_url="https://api.xiaomimimo.com/v1",
             key_url="https://platform.xiaomimimo.com",
             note="Для подписки Token Plan укажите Base URL и ключ (tp-…) со страницы Token Plan."),
    Provider("deepseek", "DeepSeek", "openai", base_url="https://api.deepseek.com/v1",
             key_url="https://platform.deepseek.com/api_keys"),
    Provider("xai", "xAI Grok", "openai", base_url="https://api.x.ai/v1", key_url="https://console.x.ai"),
    Provider("mistral", "Mistral", "openai", base_url="https://api.mistral.ai/v1",
             key_url="https://console.mistral.ai/api-keys"),
    Provider("qwen", "Alibaba Qwen (Model Studio)", "openai",
             base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
             key_url="https://modelstudio.console.alibabacloud.com"),
    Provider("moonshot", "Moonshot Kimi", "openai", base_url="https://api.moonshot.ai/v1",
             key_url="https://platform.moonshot.ai/console/api-keys"),
    Provider("zai", "Z.ai GLM", "openai", base_url="https://api.z.ai/api/paas/v4", key_url="https://z.ai/manage-apikey"),
    Provider("groq", "Groq", "openai", base_url="https://api.groq.com/openai/v1", key_url="https://console.groq.com/keys"),
    Provider("openrouter", "OpenRouter (сотни моделей)", "openai", base_url="https://openrouter.ai/api/v1",
             key_url="https://openrouter.ai/keys"),
    Provider("custom", "Свой OpenAI-совместимый сервер", "openai",
             note="Любой сервер с OpenAI-совместимым API: vLLM, LM Studio, YandexGPT, корпоративный шлюз."),
)
_BY_ID = {p.id: p for p in PROVIDERS}


def get_provider(provider_id: str) -> Provider | None:
    return _BY_ID.get(provider_id)


def find_binary(p: Provider) -> str | None:
    for name in p.binaries:
        path = shutil.which(name)
        if path and (not p.binary_marker or p.binary_marker in os.path.realpath(path).lower()):
            return path
    return None


def _anthropic_installed() -> bool:
    import importlib.util

    return importlib.util.find_spec("anthropic") is not None


# ── Настройки ─────────────────────────────────────────────────────────────────


@dataclass
class ProviderConfig:
    provider_id: str
    api_key: str = ""
    base_url: str = ""
    model: str = ""


def _get_setting(db_conn, key: str) -> str | None:
    row = db_conn.execute("SELECT setting_value FROM system_settings WHERE setting_key = ?", [key]).fetchone()
    return row[0] if row and row[0] else None


def _set_setting(db_conn, key: str, value: str | None) -> None:
    if value is None:
        db_conn.execute("DELETE FROM system_settings WHERE setting_key = ?", [key])
        return
    db_conn.execute(
        "INSERT INTO system_settings (setting_key, setting_value) VALUES (?, ?) "
        "ON CONFLICT (setting_key) DO UPDATE SET setting_value = excluded.setting_value",
        [key, value],
    )


def load_config(db_conn, provider_id: str) -> ProviderConfig:
    row = db_conn.execute(
        "SELECT api_key, base_url, model FROM cloud_providers WHERE provider_id = ?", [provider_id]
    ).fetchone()
    p = get_provider(provider_id)
    cfg = ProviderConfig(provider_id)
    if row:
        cfg.api_key, cfg.base_url, cfg.model = row[0] or "", row[1] or "", row[2] or ""
    if p:
        cfg.base_url = cfg.base_url or p.base_url
        cfg.model = cfg.model or p.default_model
    return cfg


def save_config(db_conn, provider_id: str, *, api_key: str | None = None, base_url: str | None = None,
                model: str | None = None) -> ProviderConfig:
    """None — оставить как есть; пустая строка — очистить (для base_url и model — вернуть значение по умолчанию)."""
    row = db_conn.execute(
        "SELECT api_key, base_url, model FROM cloud_providers WHERE provider_id = ?", [provider_id]
    ).fetchone()
    cur_key, cur_url, cur_model = (row or ("", "", ""))
    new = (
        cur_key if api_key is None else api_key.strip(),
        cur_url if base_url is None else base_url.strip().rstrip("/"),
        cur_model if model is None else model.strip(),
    )
    db_conn.execute(
        "INSERT INTO cloud_providers (provider_id, api_key, base_url, model, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (provider_id) DO UPDATE SET api_key = excluded.api_key, base_url = excluded.base_url, "
        "model = excluded.model, updated_at = excluded.updated_at",
        [provider_id, *new, datetime.now().isoformat()],
    )
    cfg = load_config(db_conn, provider_id)
    # Ключ активного провайдера удалили — облако выключаем, а не оставляем «включённым без ключа»
    if is_enabled(db_conn) and active_provider_id(db_conn) == provider_id and not is_configured(cfg):
        set_enabled(db_conn, False)
    _clients.clear()
    return cfg


def is_enabled(db_conn) -> bool:
    return _get_setting(db_conn, CLOUD_ENABLED_KEY) == "1"


def active_provider_id(db_conn) -> str | None:
    return _get_setting(db_conn, CLOUD_PROVIDER_KEY)


def set_enabled(db_conn, enabled: bool, provider_id: str | None = None) -> None:
    if enabled:
        _set_setting(db_conn, CLOUD_PROVIDER_KEY, provider_id)
        _set_setting(db_conn, CLOUD_CONSENT_KEY, datetime.now().isoformat())
    _set_setting(db_conn, CLOUD_ENABLED_KEY, "1" if enabled else "0")
    _clients.clear()


def config_problem(cfg: ProviderConfig) -> str | None:
    """Почему провайдер ещё нельзя включить. None — можно."""
    p = get_provider(cfg.provider_id)
    if not p:
        return "Неизвестный провайдер"
    if p.kind == "cli":
        return None if find_binary(p) else f"Программа не установлена. {p.install_hint}"
    if p.kind == "anthropic" and not _anthropic_installed():
        return "Не установлен пакет anthropic: ./venv/bin/python -m pip install anthropic"
    if not cfg.api_key:
        return "Укажите API-ключ"
    if not cfg.base_url:
        return "Укажите адрес сервера (Base URL)"
    if not cfg.model:
        return "Выберите модель"
    return None


def is_configured(cfg: ProviderConfig) -> bool:
    return config_problem(cfg) is None


def key_hint(api_key: str) -> str | None:
    return f"…{api_key[-4:]}" if len(api_key) >= 8 else ("задан" if api_key else None)


# ── Клиенты ───────────────────────────────────────────────────────────────────


class CloudClient(SqlGenerationMixin):
    is_cloud = True

    def __init__(self, provider: Provider, cfg: ProviderConfig):
        self.provider = provider
        self.cfg = cfg
        self.model = cfg.model or provider.default_model

    @property
    def identity(self) -> str:
        """Для подписи кеша ответов: ответ другой модели из кеша не выдаётся."""
        return f"{self.provider.id}:{self.model or 'default'}"

    @property
    def label(self) -> str:
        return f"{self.provider.title} · {self.model}" if self.model else self.provider.title

    def _err(self, text: str) -> CloudError:
        return CloudError(f"{self.provider.title}: {text}")

    async def generate_stream(self, prompt: str, system: str = "", num_predict: int = 250) -> AsyncIterator[str]:
        # Провайдеры без потоковой выдачи отдают ответ целиком
        yield await self.generate(prompt, system=system, num_predict=num_predict)

    async def list_models(self) -> list[str]:
        return list(self.provider.models)

    async def close(self) -> None:
        return None


def _http_error_text(status: int, body: str) -> str:
    if status in (401, 403):
        return "ключ не принят (проверьте API-ключ и доступ к модели)"
    if status == 404:
        return "модель или адрес не найдены (проверьте модель и Base URL)"
    if status == 429:
        return "превышен лимит запросов или закончился баланс — попробуйте позже"
    if status >= 500:
        return f"сервер провайдера недоступен ({status}) — попробуйте позже"
    detail = body.strip().replace("\n", " ")[:200]
    return f"ошибка {status}: {detail}" if detail else f"ошибка {status}"


class OpenAICompatClient(CloudClient):
    """OpenAI Chat Completions: OpenAI, Gemini, DeepSeek, MiMo, OpenRouter и другие совместимые серверы."""

    def __init__(self, provider: Provider, cfg: ProviderConfig):
        super().__init__(provider, cfg)
        self._client: httpx.AsyncClient | None = None
        #: Модели семейства o*/gpt-5 не принимают temperature и max_tokens — запоминаем после первого отказа
        self._reasoning_params = False

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.cfg.api_key}", "Content-Type": "application/json"}

    def _body(self, prompt: str, system: str, num_predict: int, stream: bool) -> dict:
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body: dict = {"model": self.model, "messages": messages, "stream": stream}
        limit = max(num_predict, CLOUD_MIN_TOKENS)
        if self._reasoning_params:
            body["max_completion_tokens"] = limit
        else:
            body["max_tokens"] = limit
            body["temperature"] = 0.0
        return body

    def _needs_reasoning_params(self, status: int, text: str) -> bool:
        low = text.lower()
        return status == 400 and not self._reasoning_params and ("max_completion_tokens" in low or "temperature" in low)

    async def generate(self, prompt: str, system: str = "", num_predict: int = 200) -> str:
        url = f"{self.cfg.base_url}/chat/completions"
        for _ in range(2):
            try:
                r = await self._http().post(url, headers=self._headers(), json=self._body(prompt, system, num_predict, False))
            except httpx.TimeoutException:
                raise TimeoutError(f"{self.provider.title}: модель не ответила вовремя.")
            except httpx.HTTPError:
                raise self._err("нет связи с сервером провайдера — проверьте интернет и Base URL")
            if self._needs_reasoning_params(r.status_code, r.text):
                self._reasoning_params = True
                continue
            if r.status_code >= 400:
                raise self._err(_http_error_text(r.status_code, r.text))
            try:
                data = r.json()
                return (data["choices"][0]["message"].get("content") or "").strip()
            except (ValueError, KeyError, IndexError, TypeError):
                raise self._err("непонятный ответ сервера")
        raise self._err("сервер отклонил параметры запроса")

    async def generate_stream(self, prompt: str, system: str = "", num_predict: int = 250) -> AsyncIterator[str]:
        url = f"{self.cfg.base_url}/chat/completions"
        for _ in range(2):
            try:
                async with self._http().stream("POST", url, headers=self._headers(),
                                               json=self._body(prompt, system, num_predict, True)) as r:
                    if r.status_code >= 400:
                        text = (await r.aread()).decode("utf-8", "replace")
                        if self._needs_reasoning_params(r.status_code, text):
                            self._reasoning_params = True
                            continue
                        raise self._err(_http_error_text(r.status_code, text))
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            return
                        try:
                            delta = json.loads(payload)["choices"][0].get("delta") or {}
                        except (ValueError, KeyError, IndexError, TypeError):
                            continue
                        if delta.get("content"):
                            yield delta["content"]
                    return
            except httpx.TimeoutException:
                raise TimeoutError(f"{self.provider.title}: модель не ответила вовремя.")
            except httpx.HTTPError:
                raise self._err("нет связи с сервером провайдера — проверьте интернет и Base URL")
        raise self._err("сервер отклонил параметры запроса")

    async def list_models(self) -> list[str]:
        try:
            r = await self._http().get(f"{self.cfg.base_url}/models", headers=self._headers(), timeout=20.0)
        except httpx.HTTPError:
            raise self._err("нет связи с сервером провайдера — проверьте интернет и Base URL")
        if r.status_code >= 400:
            raise self._err(_http_error_text(r.status_code, r.text))
        try:
            items = r.json().get("data") or []
        except ValueError:
            raise self._err("непонятный ответ сервера")
        # Gemini отдаёт «models/gemini-…», а в запросах ждёт то же имя — оставляем как есть
        return sorted({m.get("id") for m in items if isinstance(m, dict) and m.get("id")})


#: Модели, для которых включаем серверный запасной вариант на случай отказа классификатора безопасности
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class AnthropicClient(CloudClient):
    """Claude Messages API через официальный SDK (пакет anthropic)."""

    def __init__(self, provider: Provider, cfg: ProviderConfig):
        super().__init__(provider, cfg)
        self._client = None
        #: Старые версии SDK не знают параметра fallbacks — тогда отправляем запрос без него
        self._fallbacks_ok = True

    def _sdk(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError:
                raise self._err("не установлен пакет anthropic: ./venv/bin/pip install anthropic")
            kwargs = {"api_key": self.cfg.api_key, "timeout": HTTP_TIMEOUT_S}
            if self.cfg.base_url and self.cfg.base_url.rstrip("/") != self.provider.base_url:
                kwargs["base_url"] = self.cfg.base_url
            self._client = anthropic.AsyncAnthropic(**kwargs)
        return self._client

    def _params(self, prompt: str, system: str) -> dict:
        params: dict = {
            "model": self.model,
            "max_tokens": 16000,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            params["system"] = system
        if self.model in _FALLBACK_MODELS and self._fallbacks_ok:
            params["betas"] = ["server-side-fallback-2026-07-01"]
            params["fallbacks"] = "default"
        return params

    def _map_error(self, e: Exception) -> Exception:
        import anthropic

        if isinstance(e, anthropic.APITimeoutError):
            return TimeoutError(f"{self.provider.title}: модель не ответила вовремя.")
        if isinstance(e, anthropic.AuthenticationError):
            return self._err("ключ не принят (проверьте API-ключ)")
        if isinstance(e, anthropic.PermissionDeniedError):
            return self._err("у ключа нет доступа к этой модели")
        if isinstance(e, anthropic.NotFoundError):
            return self._err("модель не найдена — выберите другую")
        if isinstance(e, anthropic.RateLimitError):
            return self._err("превышен лимит запросов — попробуйте позже")
        if isinstance(e, anthropic.APIStatusError):
            return self._err(_http_error_text(e.status_code, getattr(e, "message", "") or ""))
        if isinstance(e, anthropic.APIConnectionError):
            return self._err("нет связи с сервером — проверьте интернет")
        return e

    def _messages(self, params: dict):
        client = self._sdk()
        return client.beta.messages if "betas" in params else client.messages

    @staticmethod
    def _text(message) -> str:
        return "".join(b.text for b in message.content if getattr(b, "type", "") == "text").strip()

    def _drop_fallbacks(self, e: TypeError, params: dict) -> bool:
        if "betas" in params and "fallbacks" in str(e):
            self._fallbacks_ok = False
            return True
        return False

    async def generate(self, prompt: str, system: str = "", num_predict: int = 200) -> str:
        params = self._params(prompt, system)
        try:
            try:
                message = await self._messages(params).create(**params)
            except TypeError as e:
                if not self._drop_fallbacks(e, params):
                    raise
                params = self._params(prompt, system)
                message = await self._messages(params).create(**params)
        except CloudError:
            raise
        except Exception as e:
            raise self._map_error(e) from e
        if message.stop_reason == "refusal":
            raise self._err("модель отказалась отвечать на этот запрос")
        return self._text(message)

    async def generate_stream(self, prompt: str, system: str = "", num_predict: int = 250) -> AsyncIterator[str]:
        params = self._params(prompt, system)
        try:
            try:
                manager = self._messages(params).stream(**params)
            except TypeError as e:
                if not self._drop_fallbacks(e, params):
                    raise
                params = self._params(prompt, system)
                manager = self._messages(params).stream(**params)
            async with manager as stream:
                async for text in stream.text_stream:
                    yield text
                final = await stream.get_final_message()
        except CloudError:
            raise
        except Exception as e:
            raise self._map_error(e) from e
        if final.stop_reason == "refusal":
            raise self._err("модель отказалась отвечать на этот запрос")

    async def list_models(self) -> list[str]:
        try:
            return [m.id async for m in self._sdk().models.list()]
        except CloudError:
            raise
        except Exception as e:
            raise self._map_error(e) from e

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()


class CliClient(CloudClient):
    """Подписка через программу провайдера (Claude Code, Cursor, Codex), уже авторизованную на этом компьютере.

    В промпт попадают строки из загруженных файлов, поэтому агенту не даём ничего, кроме текста:
    без инструментов, MCP и пользовательских настроек, в пустой временной папке.
    """

    @property
    def label(self) -> str:
        return f"{self.provider.title} · {self.model}" if self.model else self.provider.title

    def _command(self, binary: str, system: str, prompt: str, out_file: str) -> tuple[list[str], str | None]:
        """(аргументы, текст для stdin)."""
        pid = self.provider.id
        if pid == "claude_code":
            args = [binary, "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config",
                    "--setting-sources", "", "--no-session-persistence", "--disable-slash-commands"]
            if self.model:
                args += ["--model", self.model]
            if system:
                args += ["--system-prompt", system]
            return args, prompt
        combined = f"{system}\n\n{prompt}" if system else prompt
        if pid == "cursor":
            # Без --force: Cursor в режиме -p не применяет правки файлов
            args = [binary, "-p", "--output-format", "text"]
            if self.model:
                args += ["--model", self.model]
            return args + [combined], None
        if pid == "codex":
            args = [binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--color", "never",
                    "--output-last-message", out_file]
            if self.model:
                args += ["-m", self.model]
            return args + ["-"], combined
        raise self._err("неизвестная программа")

    async def generate(self, prompt: str, system: str = "", num_predict: int = 200) -> str:
        binary = find_binary(self.provider)
        if not binary:
            raise self._err(f"программа не установлена. {self.provider.install_hint}")
        with tempfile.TemporaryDirectory(prefix="osa-cloud-") as workdir:
            out_file = os.path.join(workdir, "answer.txt")
            args, stdin_text = self._command(binary, system, prompt, out_file)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=workdir,
                    stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
            except OSError as e:
                raise self._err(f"не удалось запустить программу: {e}")
            try:
                out, err = await asyncio.wait_for(
                    proc.communicate(stdin_text.encode("utf-8") if stdin_text is not None else None),
                    timeout=CLI_TIMEOUT_S,
                )
            except TimeoutError:
                proc.kill()
                raise TimeoutError(f"{self.provider.title}: модель не ответила вовремя.")
            stdout = out.decode("utf-8", "replace").strip()
            stderr = err.decode("utf-8", "replace").strip()
            if self.provider.id == "codex" and os.path.exists(out_file):
                with open(out_file, encoding="utf-8") as f:
                    stdout = f.read().strip() or stdout
        return self._parse(proc.returncode, stdout, stderr)

    def _parse(self, code: int | None, stdout: str, stderr: str) -> str:
        if self.provider.id == "claude_code":
            try:
                data = json.loads(stdout)
            except ValueError:
                data = None
            if isinstance(data, dict):
                if data.get("is_error") or data.get("subtype", "success") != "success":
                    raise self._err(self._short(str(data.get("result") or stderr or "ошибка программы")))
                return str(data.get("result") or "").strip()
        if code != 0:
            hint = stderr or stdout
            if "login" in hint.lower() or "auth" in hint.lower():
                raise self._err("нужно войти в аккаунт в программе провайдера")
            raise self._err(self._short(hint or f"программа завершилась с кодом {code}"))
        return stdout

    @staticmethod
    def _short(text: str) -> str:
        return text.strip().splitlines()[-1][:200] if text.strip() else "ошибка программы"


def make_client(cfg: ProviderConfig) -> CloudClient:
    p = get_provider(cfg.provider_id)
    if not p:
        raise CloudError("Неизвестный облачный провайдер")
    if p.kind == "anthropic":
        return AnthropicClient(p, cfg)
    if p.kind == "cli":
        return CliClient(p, cfg)
    return OpenAICompatClient(p, cfg)


#: Клиенты по настройкам: один httpx-клиент на провайдера, а не новый на каждый вопрос
_clients: dict[tuple, CloudClient] = {}


def active_client(db_conn) -> CloudClient | None:
    """Клиент включённого облачного провайдера или None — тогда работает локальная модель."""
    try:
        if not is_enabled(db_conn):
            return None
        provider_id = active_provider_id(db_conn)
        if not provider_id:
            return None
        cfg = load_config(db_conn, provider_id)
    except Exception as e:
        # Таблицы ещё нет (старая база) или ошибка чтения — облако считаем выключенным
        logger.warning(f"Cloud settings unavailable: {e}")
        return None
    if not is_configured(cfg):
        return None
    key = (cfg.provider_id, cfg.api_key, cfg.base_url, cfg.model)
    client = _clients.get(key)
    if client is None:
        client = _clients[key] = make_client(cfg)
    return client
