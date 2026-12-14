"""Synthetic requests and price catalogs shared by report and ingestion tests."""

from dataclasses import asdict

from agent_usage.models import UsageEvent
from agent_usage.pricing import Pricing


def event(**changes):
    row = UsageEvent(
        provider="codex",
        event_id="e",
        session="s",
        timestamp="2026-10-01T00:00:00+00:00",
        model="test-model",
        project="test",
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_tokens=600_000,
        cache_write_tokens=100_000,
        reasoning_tokens=40_000,
        request_input_tokens=1_000_000,
    )
    return asdict(row) | changes


def catalog(cost=None, provider="openai"):
    if cost is None:
        cost = {"input": 2, "output": 10, "cache_read": 0.2, "cache_write": 2.5}
    return Pricing({provider: {"test-model": {"cost": cost}}}, "live", "2026-10-05T00:00:00+00:00")


def price(input_rate, output_rate, cache_read, **extra):
    return {"cost": {"input": input_rate, "output": output_rate, "cache_read": cache_read, **extra}}


def gemini_catalog():
    tier = {
        "input": 2.5,
        "output": 15,
        "cache_read": 0.25,
        "tier": {"type": "context", "size": 200_000},
    }
    pro = price(1.25, 10, 0.125, tiers=[tier])
    return Pricing(
        {
            "google": {"gemini-2.5-pro": pro, "gemini-2.5-flash": price(0.3, 2.5, 0.03)},
            "google-vertex": {"gemini-2.5-pro": pro},
            "openrouter": {
                "google/gemini-2.5-pro": price(1.5, 12, 0.15),
                "google/gemini-2.5-flash": price(0.35, 2.6, 0.035),
            },
            "vercel": {"google/gemini-2.5-flash": price(0.4, 3, 0.04)},
            "deepseek": {"deepseek-chat": price(0.27, 1.1, 0.07, cache_write=0.27)},
            "mistral": {"codestral-latest": price(0.3, 0.9, 0.03)},
            "alibaba": {"qwen3-coder-plus": price(1, 5, 0.1)},
            "google-vertex-anthropic": {
                "claude-sonnet-4-5@20250929": price(3, 15, 0.3, cache_write=3.75)
            },
            "amazon-bedrock": {
                "us.anthropic.claude-opus-4-1-20250805-v1:0": price(15, 75, 1.5, cache_write=18.75)
            },
        },
        "live",
        "2026-10-05T00:00:00+00:00",
    )
