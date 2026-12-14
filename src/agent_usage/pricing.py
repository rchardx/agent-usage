"""Current standard API-equivalent cost, calculated per request before aggregation."""

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import USER_AGENT
from .antigravity import strip_effort_suffix
from .cache import write_json
from .models import utc_now

SOURCE = "https://models.dev/api.json?type=all"
CACHE_SECONDS = 86400
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
PROVIDERS = {"codex": "openai", "claude": "anthropic"}
# Explicit harness upstream identifiers that map to a different models.dev key.
UPSTREAM_ALIASES = {
    "amazonBedrock": "amazon-bedrock",
    "bedrock": "amazon-bedrock",
    "fireworks": "fireworks-ai",
    "gcp": "google-vertex",
    "mistralai": "mistral",
    "openai-codex": "openai",
    "qwen": "alibaba",
    "together": "togetherai",
    "vercel-ai-gateway": "vercel",
    "vertex": "google-vertex",
}
# First-party and cloud channels, in preference order. Gateway events whose
# upstream is not in the catalog (for example "radius/gemini-2.5-pro") fall back
# to an exact model-id match in these providers at the model's own channel rates.
FIRST_PARTY = (
    "anthropic",
    "openai",
    "google",
    "google-vertex",
    "google-vertex-anthropic",
    "amazon-bedrock",
    "deepseek",
    "moonshotai",
    "zai",
    "xai",
    "minimax",
    "alibaba",
    "qwen",
    "meta",
    "mistral",
    "mistralai",
)
ANTHROPIC_TTL_PROVIDERS = frozenset({"anthropic", "google-vertex-anthropic", "amazon-bedrock"})
KNOWN_UPSTREAMS = frozenset(
    (*FIRST_PARTY, *UPSTREAM_ALIASES, *UPSTREAM_ALIASES.values(), "openrouter", "vercel", "azure")
)
MILLION = Decimal(1_000_000)


def _strip_models_prefix(model: str) -> str:
    if model.startswith("models/") and len(model) > len("models/"):
        return model.removeprefix("models/")
    return model


def _has_catalog_cost(catalog_provider: str | None, model_id: str, models: dict) -> bool:
    if catalog_provider is None:
        return False
    entry = models.get(catalog_provider, {}).get(model_id)
    cost = entry.get("cost") if isinstance(entry, dict) else None
    return isinstance(cost, dict) and bool(cost)


def _catalog_key(prefix: str, models: dict) -> str | None:
    if prefix in models:
        return prefix
    mapped = UPSTREAM_ALIASES.get(prefix)
    if mapped and mapped in models:
        return mapped
    return None


def _first_party_match(model_id: str, models: dict) -> tuple[str, str] | None:
    for candidate in FIRST_PARTY:
        if model_id in models.get(candidate, {}):
            return candidate, model_id
    return None


def _resolve_exact(provider: str, model: str, models: dict) -> tuple[str | None, str]:
    clean = _strip_models_prefix(model)
    prefix, separator, rest = clean.partition("/")
    if separator and rest:
        catalog = _catalog_key(prefix, models)
        if catalog is not None:
            return catalog, _strip_models_prefix(rest)
        if prefix in KNOWN_UPSTREAMS:
            return UPSTREAM_ALIASES.get(prefix, prefix), _strip_models_prefix(rest)
        # Unknown gateway prefix (for example "radius/gemini-2.5-pro" or
        # "my-proxy/google/gemini-2.5-pro"): resolve an explicit catalog
        # sub-prefix or an exact first-party model id; gateway aliases stay unpriced.
        rest_clean = _strip_models_prefix(rest)
        sub_prefix, sub_sep, sub_rest = rest_clean.partition("/")
        if sub_sep and sub_rest:
            sub_catalog = _catalog_key(sub_prefix, models)
            if sub_catalog is not None:
                return sub_catalog, _strip_models_prefix(sub_rest)
            if sub_prefix in KNOWN_UPSTREAMS:
                return UPSTREAM_ALIASES.get(sub_prefix, sub_prefix), _strip_models_prefix(sub_rest)
        found = _first_party_match(rest_clean, models)
        if found is not None:
            return found
        return (PROVIDERS[provider], clean) if provider in PROVIDERS else (None, clean)

    default_catalog = PROVIDERS.get(provider)
    if default_catalog:
        if clean in models.get(default_catalog, {}):
            return default_catalog, clean
        if provider == "claude":
            for cloud in ("google-vertex-anthropic", "amazon-bedrock"):
                if clean in models.get(cloud, {}):
                    return cloud, clean
        if clean.startswith("gemini-"):
            for google_channel in ("google", "google-vertex"):
                if clean in models.get(google_channel, {}):
                    return google_channel, clean
        return default_catalog, clean
    if provider == "antigravity":
        if clean.startswith("gemini-"):
            for google_channel in ("google", "google-vertex"):
                if clean in models.get(google_channel, {}):
                    return google_channel, clean
            return "google", clean
        if clean.startswith("claude-"):
            for anthropic_channel in ("anthropic", "google-vertex-anthropic"):
                if clean in models.get(anthropic_channel, {}):
                    return anthropic_channel, clean
            return "anthropic", clean
        if clean.startswith(("gpt-", "o1", "o3", "o4")):
            return "openai", clean
    return None, clean


def resolve_catalog(provider: str, model: str, models: dict) -> tuple[str | None, str]:
    """Catalog provider and model id; Antigravity effort suffixes fall back to priced base."""
    exact_provider, exact_id = _resolve_exact(provider, model, models)
    if _has_catalog_cost(exact_provider, exact_id, models):
        return exact_provider, exact_id
    if provider == "antigravity":
        if exact_provider is not None and exact_id in models.get(exact_provider, {}):
            base_id = strip_effort_suffix(exact_id)
            if base_id is not None and _has_catalog_cost(exact_provider, base_id, models):
                return exact_provider, base_id
            return exact_provider, exact_id
        stripped = strip_effort_suffix(model)
        if stripped is not None:
            base_provider, base_id = _resolve_exact(provider, stripped, models)
            if _has_catalog_cost(base_provider, base_id, models):
                return base_provider, base_id
    return exact_provider, exact_id


def _has_cache_write_rate(base_cost: dict) -> bool:
    if "cache_write" in base_cost:
        return True
    over_200k = base_cost.get("context_over_200k")
    if isinstance(over_200k, dict) and "cache_write" in over_200k:
        return True
    tiers = base_cost.get("tiers")
    return isinstance(tiers, list) and any(
        isinstance(item, dict) and "cache_write" in item for item in tiers
    )


def money(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000001")), "f")


def rate(cost: dict, field: str) -> Decimal:
    value = cost.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"missing_{field}_price")
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError("invalid_price")
    return result


def catalog_models(data: dict) -> dict:
    result = {}
    # Keep every catalog provider: pi/omp events carry explicit upstream prefixes.
    for provider, entry in data.items():
        if not isinstance(entry, dict):
            continue
        models = entry.get("models", {})
        result[provider] = {
            name: {"cost": model["cost"]}
            for name, model in models.items()
            if isinstance(model, dict) and isinstance(model.get("cost"), dict)
        }
    if not any(result.values()):
        raise ValueError("No supported pricing models")
    return result


def _error_reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, ValueError) else "unsupported_price_structure"


@dataclass(slots=True)
class _CompiledRateTable:
    raw: dict
    rates: dict[str, Decimal | str] = field(default_factory=dict)

    def get(self, name: str) -> Decimal:
        cached = self.rates.get(name)
        if cached is None:
            try:
                cached = rate(self.raw, name)
            except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation) as exc:
                cached = _error_reason(exc)
            self.rates[name] = cached
        if isinstance(cached, str):
            raise ValueError(cached)
        return cached

    def output_cost(self, event: dict) -> Decimal:
        output_rate = self.get("output")
        reasoning_rate = self.get("reasoning") if "reasoning" in self.raw else None
        if reasoning_rate is None or reasoning_rate == output_rate:
            return event["output_tokens"] * output_rate / MILLION
        reasoning = event.get("reasoning_tokens")
        if reasoning is None:
            raise ValueError("unknown_reasoning_usage")
        other = event["output_tokens"] - reasoning
        return (other * output_rate + reasoning * reasoning_rate) / MILLION

    def write_cost(self, event: dict, write: int, pricing_provider: str | None) -> Decimal:
        if write == 0:
            return Decimal(0)
        # Only Claude Code on Anthropic channels carries a 5m/1h TTL split; other
        # agents and non-Anthropic gateways use the catalog cache_write rate.
        if event["provider"] != "claude" or pricing_provider not in ANTHROPIC_TTL_PROVIDERS:
            return write * self.get("cache_write") / MILLION
        short = event.get("cache_write_5m_tokens")
        long = event.get("cache_write_1h_tokens")
        if short is None or long is None:
            raise ValueError("unknown_cache_write_ttl")
        if short + long != write:
            raise ValueError("inconsistent_cache_write_ttl")
        # models.dev cache_write describes 5m writes. Anthropic documents 1h at 2x input.
        short_cost = short * self.get("cache_write") if short else Decimal(0)
        long_cost = long * self.get("input") * 2 if long else Decimal(0)
        return (short_cost + long_cost) / MILLION


def _tier_size(item: dict) -> int:
    size = item["tier"]["size"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise ValueError("invalid_price_tier")
    return size


def _compile_tiers(tiers: list[dict]) -> tuple[tuple[int, _CompiledRateTable], ...]:
    # Validate every threshold before checking tier types, preserving error precedence.
    tables = []
    for tier in sorted(tiers, key=_tier_size):
        selector = tier["tier"]
        if selector.get("type", "context") != "context":
            raise ValueError("unsupported_price_tier")
        tables.append((selector["size"], _CompiledRateTable(tier)))
    # Check the largest threshold first. The last entry wins ties.
    return tuple(reversed(tables))


@dataclass(slots=True)
class _CompiledModel:
    provider: str | None
    model_id: str
    base_table: _CompiledRateTable | None = None
    has_cache_write: bool = False
    tiers: tuple[tuple[int, _CompiledRateTable], ...] = ()
    tier_error: str | None = None
    structure_error: str | None = None

    @classmethod
    def from_catalog(
        cls, provider: str | None, model_id: str, entry: dict | None
    ) -> "_CompiledModel":
        if not isinstance(entry, dict):
            return cls(provider, model_id)
        cost = entry.get("cost")
        if not isinstance(cost, dict):
            return cls(provider, model_id, structure_error="unsupported_price_structure")

        model = cls(
            provider,
            model_id,
            base_table=_CompiledRateTable(cost),
            has_cache_write=_has_cache_write_rate(cost),
        )
        tiers = cost.get("tiers")
        legacy = cost.get("context_over_200k")
        if tiers is None and legacy:
            if not isinstance(legacy, dict):
                return cls(provider, model_id, structure_error="unsupported_price_structure")
            model.tiers = ((200_000, _CompiledRateTable(legacy)),)
        elif tiers:
            try:
                model.tiers = _compile_tiers(tiers)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                model.tier_error = _error_reason(exc)
        return model

    def table_for(self, size: int | None) -> _CompiledRateTable:
        assert self.base_table is not None
        if not self.tiers and self.tier_error is None:
            return self.base_table
        if size is None:
            raise ValueError("unknown_request_size_for_tier")
        if self.tier_error is not None:
            raise ValueError(self.tier_error)
        # Tiers are full price tables. Never inherit missing rates from the base.
        for threshold, table in self.tiers:
            if size > threshold:
                return table
        return self.base_table


@dataclass
class Pricing:
    models: dict
    status: str
    fetched_at: str | None = None
    error: str | None = None
    _compiled: dict[tuple[str, str], _CompiledModel] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def metadata(self, models: set[tuple[str, str]]) -> dict:
        matches = []
        for agent, model in sorted(models):
            compiled = self._model(agent, model)
            entry = self.models.get(compiled.provider, {}).get(compiled.model_id)
            matches.append(
                {
                    "agent": agent,
                    "provider": compiled.provider,
                    "model": model,
                    "cost_per_million_usd": entry.get("cost") if entry else None,
                }
            )
        return {
            "source": SOURCE,
            "models": matches,
            "status": self.status,
            "fetched_at": self.fetched_at,
            "currency": "USD",
            "basis": "current_standard_api_rates",
            "error": self.error,
            "note": (
                "Current standard API-equivalent estimate, not subscription charges. "
                "Excludes priority/fast/batch adjustments, regional modifiers, tool fees, and tax."
            ),
        }

    def _model(self, agent: str, model_name: str) -> _CompiledModel:
        key = (agent, model_name)
        cached = self._compiled.get(key)
        if cached is None:
            provider, model_id = resolve_catalog(agent, model_name, self.models)
            models = self.models.get(provider, {})
            entry = models.get(model_id) if isinstance(models, dict) else None
            cached = _CompiledModel.from_catalog(provider, model_id, entry)
            self._compiled[key] = cached
        return cached

    def estimate(self, event: dict) -> dict:
        agent = event["provider"]
        model = self._model(agent, event["model"])
        if model.base_table is None:
            reason = model.structure_error or "model_not_priced"
            return {"amount": None, "reason": reason, "model": model.model_id}
        try:
            table = model.table_for(event.get("request_input_tokens"))
            read, write = event.get("cache_read_tokens"), event.get("cache_write_tokens")
            if read is None:
                raise ValueError("unknown_cache_usage")
            if write is None:
                if (
                    agent == "claude"
                    or model.provider in ANTHROPIC_TTL_PROVIDERS
                    or model.has_cache_write
                ):
                    raise ValueError("unknown_cache_usage")
                write = 0
            fresh = event["input_tokens"] - read - write
            if fresh < 0:
                raise ValueError("inconsistent_cache_usage")
            fresh_cost = fresh * table.get("input") / MILLION
            read_cost = read * table.get("cache_read") / MILLION if read else Decimal(0)
            write_cost = table.write_cost(event, write, model.provider)
            output_cost = table.output_cost(event)
            return {
                "amount": fresh_cost + read_cost + write_cost + output_cost,
                "components": {
                    "fresh_input": fresh_cost,
                    "cache_read": read_cost,
                    "cache_write": write_cost,
                    "output": output_cost,
                },
                "model": model.model_id,
                "pricing_provider": model.provider,
            }
        except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation) as exc:
            return {"amount": None, "reason": _error_reason(exc), "model": model.model_id}


def load_pricing(cache: Path, *, offline=False, refresh=False, timeout=10) -> Pricing:
    path = cache / "models-dev-pricing.json"
    snapshot = None
    try:
        candidate = json.loads(path.read_text())
        age = (datetime.now(UTC) - datetime.fromisoformat(candidate["fetched_at"])).total_seconds()
        if (
            candidate.get("source") == SOURCE
            and isinstance(candidate.get("models"), dict)
            and age >= 0
        ):
            candidate["models"] = catalog_models(
                {provider: {"models": models} for provider, models in candidate["models"].items()}
            )
            snapshot = candidate
            if offline or (not refresh and age < CACHE_SECONDS):
                return Pricing(
                    candidate["models"],
                    "cached" if age < CACHE_SECONDS else "stale",
                    candidate["fetched_at"],
                )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    if offline:
        return Pricing({}, "unavailable", error="No cached models.dev prices; run online once.")
    request = urllib.request.Request(
        SOURCE, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("Oversized pricing response")
        models = catalog_models(json.loads(raw))
        fetched_at = utc_now()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        error: str | None = (
            f"models.dev request failed (HTTP {exc.code})."
            if isinstance(exc, urllib.error.HTTPError)
            else "models.dev prices are unavailable."
        )
        if snapshot:
            return Pricing(snapshot["models"], "stale", snapshot["fetched_at"], error)
        return Pricing({}, "unavailable", error=error)
    error = None
    try:
        write_json(path, {"source": SOURCE, "fetched_at": fetched_at, "models": models})
    except OSError:
        error = "Could not cache models.dev prices."
    return Pricing(models, "live", fetched_at, error)
