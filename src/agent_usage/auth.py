"""Local account discovery. No network requests, subprocesses or credential refreshes."""

import json
import os
import tomllib
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, NamedTuple, TypeGuard
from urllib.parse import urlsplit

CREDENTIAL_FILES = {"codex": "auth.json", "claude": ".credentials.json"}


class AuthMode(NamedTuple):
    auth_mode: str
    source: str

    @property
    def subscription(self) -> bool:
        return self.auth_mode in ("chatgpt", "claude.ai", "google")


@dataclass(frozen=True)
class LocalAuth:
    """Inspect one account per request, keeping credential contents out of cached state."""

    provider: str
    home: Path

    @cached_property
    def override(self) -> AuthMode | None:
        """Check settings that bypass a file-backed snapshot without opening credentials."""
        if self.provider == "codex":
            return _codex_override(self.home)
        if self.provider == "claude":
            return _claude_override(self.home)
        return None

    def inspect(self) -> AuthMode | None:
        if self.provider == "codex":
            return self.override or _codex_credentials(self.home)
        if self.provider == "claude":
            mode, _ = self.claude_credentials()
            return mode
        if self.provider == "antigravity":
            return _antigravity_auth(self.home)
        return None

    def claude_credentials(self) -> tuple[AuthMode | None, dict]:
        if self.override:
            return self.override, {}
        creds = _json_dict(self.home / CREDENTIAL_FILES["claude"])
        oauth = creds.get("claudeAiOauth")
        if isinstance(oauth, dict) and has_value(oauth.get("accessToken")):
            return AuthMode("claude.ai", "claude-credentials"), oauth
        if any(has_value(creds.get(k)) for k in ("apiKey", "claudeAiApiKey", "primaryApiKey")):
            return AuthMode("api_key", "claude-credentials"), {}
        return None, {}


def has_value(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _is_truthy(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in ("1", "true", "yes")


def _json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _env_value(name: str, settings_env: dict, provider: str) -> tuple[str, str]:
    value = os.environ.get(name)
    if has_value(value):
        return value, f"{provider}-env"
    value = settings_env.get(name)
    if has_value(value):
        return value, f"{provider}-settings"
    return "", ""


def _custom_host(url: str, default: str) -> bool:
    host = urlsplit(url.strip()).hostname
    return bool(host and host.lower() != default)


def _codex_override(home: Path) -> AuthMode | None:
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return None
    model_provider = config.get("model_provider")
    if has_value(model_provider):
        selected = model_provider.strip()
        if selected != "openai":
            providers = config.get("model_providers")
            entry = providers.get(selected) if isinstance(providers, dict) else None
            if selected == "gcp":
                return AuthMode("gcp", "codex-config")
            if selected in ("bedrock", "amazonBedrock") or (
                isinstance(entry, dict) and isinstance(entry.get("aws"), dict)
            ):
                return AuthMode("amazonBedrock", "codex-config")
            return AuthMode("customGateway", "codex-config")
    if config.get("forced_login_method") == "api":
        return AuthMode("apiKey", "codex-config")
    return None


def _codex_credentials(home: Path) -> AuthMode | None:
    auth = _json_dict(home / CREDENTIAL_FILES["codex"])
    tokens = auth.get("tokens")
    api_mode = auth.get("auth_mode") in ("apikey", "api_key", "apiKey")
    if not api_mode and isinstance(tokens, dict) and has_value(tokens.get("access_token")):
        return AuthMode("chatgpt", "codex-auth-file")
    if api_mode or has_value(auth.get("OPENAI_API_KEY")):
        return AuthMode("apiKey", "codex-auth-file")
    if any(has_value(os.environ.get(key)) for key in ("CODEX_API_KEY", "OPENAI_API_KEY")):
        return AuthMode("apiKey", "codex-env")
    return None


def _claude_override(home: Path) -> AuthMode | None:
    settings = _json_dict(home / "settings.json")
    raw_env = settings.get("env")
    settings_env = raw_env if isinstance(raw_env, dict) else {}
    for flag, mode in (
        ("CLAUDE_CODE_USE_BEDROCK", "bedrock"),
        ("CLAUDE_CODE_USE_VERTEX", "vertex"),
        ("CLAUDE_CODE_USE_FOUNDRY", "foundry"),
    ):
        value, source = _env_value(flag, settings_env, "claude")
        if _is_truthy(value):
            return AuthMode(mode, source)
    key_source = ""
    for key_var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY"):
        _, source = _env_value(key_var, settings_env, "claude")
        if source:
            key_source = source
            break
    if not key_source and has_value(settings.get("apiKeyHelper")):
        key_source = "claude-settings"
    if key_source:
        base_url, _ = _env_value("ANTHROPIC_BASE_URL", settings_env, "claude")
        if _custom_host(base_url, "api.anthropic.com"):
            return AuthMode("customGateway", key_source)
        return AuthMode("api_key", key_source)
    return None


def _antigravity_auth(home: Path) -> AuthMode | None:
    flags = ("AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI")
    if any(_is_truthy(os.environ.get(flag)) for flag in flags):
        return AuthMode("gcp", "antigravity-env")
    settings = _json_dict(home / "settings.json")
    raw_env = settings.get("env")
    settings_env = raw_env if isinstance(raw_env, dict) else {}
    if any(_is_truthy(settings_env.get(flag)) for flag in flags):
        return AuthMode("gcp", "antigravity-settings")
    raw_auth = settings.get("auth")
    auth_cfg = raw_auth if isinstance(raw_auth, dict) else {}
    if auth_cfg.get("type") == "agent-platform":
        return AuthMode("gcp", "antigravity-settings")
    gcp_cfg = settings.get("gcp")
    if isinstance(gcp_cfg, dict) and (
        has_value(gcp_cfg.get("project")) or has_value(gcp_cfg.get("projectId"))
    ):
        return AuthMode("gcp", "antigravity-settings")
    if settings.get("modelProvider") == "gemini" or auth_cfg.get("type") == "gemini-api-key":
        base_url, source = _env_value("GOOGLE_GEMINI_BASE_URL", settings_env, "antigravity")
        if _custom_host(base_url, "generativelanguage.googleapis.com"):
            return AuthMode("customGateway", source)
        return AuthMode("apiKey", "antigravity-settings")
    config_candidates = [home / "config.json"]
    if home.name.startswith("antigravity"):
        config_candidates.append(home.parent / "config" / "config.json")
    for cfg_path in config_candidates:
        user_settings = _json_dict(cfg_path).get("userSettings")
        if isinstance(user_settings, dict) and user_settings.get("enableAdc") is True:
            return AuthMode("gcp", "antigravity-config")
    if auth_cfg.get("type") == "oauth-personal":
        return AuthMode("google", "antigravity-settings")
    return None
