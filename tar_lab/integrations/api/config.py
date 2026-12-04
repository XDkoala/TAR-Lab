"""Models served over an OpenAI-compatible Chat Completions API (DeepSeek, Qwen, MaaS, ...).

Each profile becomes an executor named ``api:<profile>``; ``default`` also registers it as
plain ``api``. Configuration: ``$TARLAB_MODELS_CONFIG``, else
``$XDG_CONFIG_HOME/tar-lab/models.toml``. Keys never go into this file: a profile names the
environment variable (``key_env``) or a ``0600`` file (``key_file``) that holds its key::

    default = "strong"

    [exchange_rates]          # US dollars per unit of each currency used below
    CNY = 0.14

    [profiles.strong]
    base_url = "https://api.deepseek.com/v1"
    model = "deepseek-reasoner"
    key_env = "DEEPSEEK_API_KEY"   # or key_file = "~/keys/deepseek" (the key, or a dotenv file)
    price = { input = 4.0, cached_input = 1.0, output = 16.0, currency = "CNY" }  # per 1M tokens
    json_mode = "json_object"   # "json_schema" | "json_object" | "none"
    wire = "chat"               # "chat" (Chat Completions) | "responses" (OpenAI Responses)

    [profiles.cheap]
    base_url = "https://api.deepseek.com/v1"
    model = "deepseek-chat"
    key_env = "DEEPSEEK_API_KEY"
    price = { input = 2.0, cached_input = 0.5, output = 8.0, currency = "CNY" }

    [profiles.maas]           # Huawei Cloud MaaS (Guiyang); prices from its billing page
    base_url = "https://api.modelarts-maas.com/openai/v1"
    model = "deepseek-v4.1-flash-1017"
    key_env = "MAAS_API_KEY"
    price = { input = 2.0, cached_input = 0.2, output = 8.0, currency = "CNY" }  # peak hours
    json_mode = "json_schema"
    json_strict = false         # MaaS fixes "strict" to false
    # extra_body = { chat_template_kwargs = { thinking = false } }   # thinking off

    [policy]                  # commands the API executor may run (see .policy)
    allow = ["make"]          # added to the defaults
    deny = ["^git push"]      # regexes on the command line, added to the defaults

A profile without a price is unusable: the budget gate must never count its calls as $0.
Prices are converted to dollars here; the ledger only holds dollars. Services with peak and
off-peak prices (MaaS) take the peak price, so spend is never underestimated.

``json_mode`` is where to start: if the service rejects that ``response_format`` (HTTP 400),
the client steps down (``json_schema`` -> ``json_object`` -> ``none``) and remembers it for
the process; answers are validated against the schema either way. ``replay_reasoning`` sends
the ``reasoning_content`` a model returned back with its tool calls, for services that require
it in thinking mode. ``tarlab api smoke`` checks a profile against the real service.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

JSON_MODES = ("json_schema", "json_object", "none")
WIRES = ("chat", "responses")


class ApiConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""

    input: float
    cached_input: float
    output: float


@dataclass(frozen=True)
class Profile:
    name: str
    base_url: str
    model: str
    key_env: str = ""
    key_file: str = ""
    price: Price | None = None
    json_mode: str = "json_object"
    json_strict: bool = True  # "strict" in json_schema requests
    replay_reasoning: bool = False  # send reasoning_content back with tool calls (chat wire)
    wire: str = "chat"  # "chat" (Chat Completions) or "responses" (OpenAI Responses API)
    max_output_tokens: int | None = None
    request_timeout: float = 600.0
    max_steps: int = 300
    # Fields merged into every request body (e.g. {"temperature": 0.2}).
    extra_body: dict[str, Any] = field(default_factory=dict)
    # Why the profile cannot be used as configured (None when it can).
    error: str | None = None

    @property
    def executor(self) -> str:
        return f"api:{self.name}"

    def api_key(self) -> str:
        """``$key_env`` if set, else ``key_file``: either just the key, or a dotenv file
        (``KEY=VALUE`` lines) holding ``key_env``."""
        if self.key_env and (key := os.environ.get(self.key_env, "").strip()):
            return key
        if not self.key_file:
            if self.key_env:
                raise ApiConfigError(f"profile {self.name}: ${self.key_env} is not set")
            raise ApiConfigError(f"profile {self.name}: set key_env or key_file")
        path = Path(self.key_file).expanduser()
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ApiConfigError(f"profile {self.name}: cannot read key_file {path}: "
                                 f"{exc.strerror}") from exc
        entries = _dotenv(text)
        if entries:
            key = entries.get(self.key_env, "") if self.key_env else ""
            if not key:
                raise ApiConfigError(f"profile {self.name}: {path} has no "
                                     f"{self.key_env or 'key_env'} entry")
            return key
        if not text:
            raise ApiConfigError(f"profile {self.name}: key_file {path} is empty")
        return text

    def problem(self) -> str | None:
        """Why this profile cannot run now (configuration or a missing key), else None."""
        if self.error:
            return self.error
        try:
            self.api_key()
        except ApiConfigError as exc:
            return str(exc)
        return None

    def key_warning(self) -> str | None:
        if not self.key_file:
            return None
        path = Path(self.key_file).expanduser()
        try:
            mode = path.stat().st_mode
        except OSError:
            return None
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            return f"{path} is readable by other users; run `chmod 600 {path}`"
        return None

    def cost(self, input_tokens: int, cached_input_tokens: int, output_tokens: int) -> float:
        if self.price is None:
            raise ApiConfigError(f"profile {self.name} has no price")
        fresh = max(0, input_tokens - cached_input_tokens)
        p = self.price
        return (fresh * p.input + cached_input_tokens * p.cached_input
                + output_tokens * p.output) / 1e6


@dataclass(frozen=True)
class ApiConfig:
    profiles: dict[str, Profile] = field(default_factory=dict)
    default: str | None = None
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    path: Path | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> ApiConfig:
        path = path or config_path()
        if not path.is_file():
            return cls(path=path)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ApiConfigError(f"{path}: {exc}") from exc
        return cls.parse(data, path)

    @classmethod
    def parse(cls, data: dict[str, Any], path: Path | None = None) -> ApiConfig:
        rates = {str(k).upper(): float(v) for k, v in (data.get("exchange_rates") or {}).items()}
        rates["USD"] = 1.0
        profiles = {name: _profile(name, raw, rates)
                    for name, raw in (data.get("profiles") or {}).items()}
        default = data.get("default") or (next(iter(profiles)) if len(profiles) == 1 else None)
        if default is not None and default not in profiles:
            raise ApiConfigError(f"{path}: default profile {default!r} is not defined")
        policy = data.get("policy") or {}
        return cls(profiles, default, tuple(map(str, policy.get("allow", ()))),
                   tuple(map(str, policy.get("deny", ()))), path)

    def price_for(self, model: str) -> Price | None:
        for p in self.profiles.values():
            if p.model == model and p.price is not None and p.error is None:
                return p.price
        return None


def _profile(name: str, raw: dict[str, Any], rates: dict[str, float]) -> Profile:
    errors = [f"missing {k}" for k in ("base_url", "model") if not raw.get(k)]
    price, price_raw = None, raw.get("price")
    if not isinstance(price_raw, dict):
        errors.append("no price (unpriced models would be counted as $0)")
    else:
        currency = str(price_raw.get("currency", "USD")).upper()
        rate = rates.get(currency)
        try:
            values = [float(price_raw[k]) for k in ("input", "cached_input", "output")]
        except (KeyError, TypeError, ValueError):
            errors.append("price needs numeric input, cached_input and output")
        else:
            if rate is None:
                errors.append(f"no exchange rate for {currency} in [exchange_rates]")
            else:
                price = Price(*(v * rate for v in values))
    mode = str(raw.get("json_mode", "json_object"))
    if mode not in JSON_MODES:
        errors.append(f"json_mode must be one of {', '.join(JSON_MODES)}")
    wire = str(raw.get("wire", "chat"))
    if wire not in WIRES:
        errors.append(f"wire must be one of {', '.join(WIRES)}")
    if not raw.get("key_env") and not raw.get("key_file"):
        errors.append("set key_env or key_file")
    if "api_key" in raw or "key" in raw:
        errors.append("keys do not belong in models.toml; use key_env or key_file")
    return Profile(
        name=name, base_url=str(raw.get("base_url", "")).rstrip("/"),
        model=str(raw.get("model", "")), key_env=str(raw.get("key_env", "")),
        key_file=str(raw.get("key_file", "")), price=price, json_mode=mode, wire=wire,
        json_strict=bool(raw.get("json_strict", True)),
        replay_reasoning=bool(raw.get("replay_reasoning", False)),
        max_output_tokens=raw.get("max_output_tokens"),
        request_timeout=float(raw.get("request_timeout", 600.0)),
        max_steps=int(raw.get("max_steps", 300)),
        extra_body=dict(raw.get("extra_body") or {}),
        error=f"profile {name}: {'; '.join(errors)}" if errors else None)


def _dotenv(text: str) -> dict[str, str]:
    """``KEY=VALUE`` lines (``#`` comments, optional ``export`` and quotes); empty when the
    text is not in that format."""
    entries = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.removeprefix("export ").partition("=")
        if not sep or not name.strip().isidentifier():
            return {}
        entries[name.strip()] = value.strip().strip("\"'")
    return entries


def config_path() -> Path:
    if explicit := os.environ.get("TARLAB_MODELS_CONFIG"):
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tar-lab" / "models.toml"


_cache: dict[tuple[str, float], ApiConfig] = {}


def cached() -> ApiConfig:
    """The current configuration, re-read when the file changes; empty if it is invalid."""
    path = config_path()
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return ApiConfig(path=path)
    if key not in _cache:
        try:
            _cache[key] = ApiConfig.load(path)
        except ApiConfigError:
            return ApiConfig(path=path)
    return _cache[key]
