"""Parse usage metadata only. Conversation contents are never persisted."""

import hashlib
import json
from typing import Any

from .models import UsageEvent, iso_time

METRICS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
)
PARSER_VERSION = 8


def clean_model(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    name = value.strip()
    if name.startswith("models/") and len(name) > len("models/"):
        name = name.removeprefix("models/")
    return name or "unknown"


def namespace_model(model: Any, upstream: Any, *, default_upstream: str | None = None) -> str:
    cleaned = clean_model(model)
    if cleaned == "unknown":
        return "unknown"
    if isinstance(upstream, str) and upstream.strip():
        prefix = upstream.strip()
        if default_upstream and prefix == default_upstream:
            return cleaned
        if cleaned != prefix and not cleaned.startswith(f"{prefix}/"):
            return f"{prefix}/{cleaned}"
    return cleaned


def count(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Invalid token count")
    return value


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _session_metadata(
    session: Any, project: Any, fallback_session: str
) -> tuple[str, str, str | None]:
    """Keep valid usage and session ownership even if optional metadata is malformed."""
    warning = None
    if session is not None and not isinstance(session, str):
        session = None
        warning = "invalid_record"
    if project is not None and not isinstance(project, str):
        project = None
        warning = "invalid_record"
    return session or fallback_session, project or "unknown", warning


def parse_codex(
    row: dict, state: dict, fallback_session: str
) -> tuple[UsageEvent | None, str | None]:
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return None, None
    if row.get("type") == "session_meta":
        # Fork transcripts can embed ancestor session_meta after their own header.
        # Ownership belongs to the first metadata record, including after index resume.
        if state.get("session_meta_seen"):
            return None, None
        session, project, warning = _session_metadata(
            payload.get("id") or payload.get("session_id"), payload.get("cwd"), fallback_session
        )
        state.update(
            session_meta_seen=True,
            session=session,
            project=project,
            model_provider=payload.get("model_provider"),
            forked=bool(payload.get("forked_from_id")),
        )
        # Claim ownership before parsing the optional fork cutoff, which may be invalid.
        state["started_at"] = iso_time(payload.get("timestamp"))
        return None, warning
    if row.get("type") == "turn_context":
        state["model"] = payload.get("model", "unknown")
        if payload.get("model_provider"):
            state["model_provider"] = payload["model_provider"]
        cwd = payload.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            return None, "invalid_record"
        if cwd:
            state["project"] = cwd
        return None, None
    if payload.get("type") != "token_count" or not payload.get("info"):
        return None, None
    info = payload["info"]
    total = info.get("total_token_usage")
    if not isinstance(total, dict):
        return None, "codex_missing_cumulative_usage"
    total = {k: count(v) for k, v in total.items() if k.endswith("tokens")}
    if total.get("input_tokens") is None or total.get("output_tokens") is None:
        return None, "codex_missing_input_or_output"
    previous = state.get("previous")
    if previous == total:
        return None, None
    timestamp = iso_time(row.get("timestamp"))
    if timestamp is None:
        return None, "missing_timestamp"
    # A fork may carry ancestor history. Keep its baseline, never count replayed rows.
    if state.get("forked") and state.get("started_at") and timestamp < state["started_at"]:
        state["previous"] = total
        return None, "fork_history_excluded"
    warning = None
    if previous is not None:
        reset = any(
            total.get(k) is not None and previous.get(k) is not None and total[k] < previous[k]
            for k in ("input_tokens", "output_tokens")
        )
        if reset:
            # Counts after a reset can include inherited context. Count only the last request.
            delta = info.get("last_token_usage")
            warning = "codex_counter_reset_last_request_only"
        else:
            delta = {
                k: v - previous[k]
                if v is not None and previous.get(k) is not None and v >= previous[k]
                else None
                for k, v in total.items()
            }
    elif state.get("forked"):
        delta = info.get("last_token_usage")
        if delta != total:
            warning = "codex_fork_baseline_excluded"
    else:
        delta = total
        if total != info.get("last_token_usage"):
            warning = "codex_initial_cumulative_attribution"
    state["previous"] = total
    if not isinstance(delta, dict):
        return None, "codex_missing_last_request"
    usage = {k: count(v) for k, v in delta.items()}
    input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    if input_tokens is None or output_tokens is None:
        return None, "codex_incomplete_delta"
    if input_tokens + output_tokens == 0:
        return None, warning
    session = state.get("session", fallback_session)
    single_request = all(
        usage.get(key) == (info.get("last_token_usage") or {}).get(key)
        for key in ("input_tokens", "output_tokens")
    )
    event = UsageEvent(
        provider="codex",
        event_id=digest([session, timestamp, total]),
        session=session,
        timestamp=timestamp,
        model=namespace_model(
            state.get("model", "unknown"),
            state.get("model_provider"),
            default_upstream="openai",
        ),
        project=state.get("project", "unknown"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=usage.get("cached_input_tokens"),
        cache_write_tokens=usage.get("cache_write_input_tokens"),
        reasoning_tokens=usage.get("reasoning_output_tokens"),
        request_input_tokens=input_tokens if single_request else None,
        multi_request=not single_request,
    )
    validate(event)
    return event, warning


def parse_claude(
    row: dict, state: dict, fallback_session: str
) -> tuple[UsageEvent | None, str | None]:
    message = row.get("message")
    if row.get("type") != "assistant" or not isinstance(message, dict):
        return None, None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None, None
    if message.get("model") == "<synthetic>":
        return None, None
    fresh = count(usage.get("input_tokens"))
    output = count(usage.get("output_tokens"))
    read = count(usage.get("cache_read_input_tokens"))
    write = count(usage.get("cache_creation_input_tokens"))
    if fresh is None or output is None:
        return None, "claude_incomplete_usage"
    total_input = fresh + (read or 0) + (write or 0)
    timestamp = iso_time(row.get("timestamp"))
    if timestamp is None:
        return None, "missing_timestamp"
    session, project, warning = _session_metadata(
        row.get("sessionId") or row.get("session_id"), row.get("cwd"), fallback_session
    )
    request_id, message_id = row.get("requestId"), message.get("id")
    if not request_id and not message_id:
        return None, "claude_missing_request_identity"
    details = usage.get("output_tokens_details") or {}
    creation = usage.get("cache_creation") or {}
    iterated = bool(usage.get("iterations"))
    event = UsageEvent(
        provider="claude",
        # Same message is often repeated for text, thinking, and tool content blocks.
        event_id=digest([request_id, message_id]),
        session=session,
        timestamp=timestamp,
        model=clean_model(message.get("model")),
        project=project,
        input_tokens=total_input,
        claude_fresh_input_tokens=fresh,
        output_tokens=output,
        cache_read_tokens=read,
        cache_write_tokens=write,
        reasoning_tokens=count(details.get("thinking_tokens")),
        cache_write_5m_tokens=count(creation.get("ephemeral_5m_input_tokens")),
        cache_write_1h_tokens=count(creation.get("ephemeral_1h_input_tokens")),
        request_input_tokens=total_input
        if (read is not None and write is not None and not iterated)
        else None,
        multi_request=iterated,
    )
    validate(event)
    return event, warning


def parse_pi_style(
    row: dict, state: dict, fallback_session: str, provider: str
) -> tuple[UsageEvent | None, str | None]:
    """pi and omp share one session schema: per-request assistant usage, never cumulative."""
    if row.get("type") == "session":
        # Ownership belongs to the first session record, as with codex forks.
        if state.get("session_seen"):
            return None, None
        session, project, warning = _session_metadata(
            row.get("id"), row.get("cwd"), fallback_session
        )
        state.update(session_seen=True, session=session, project=project)
        return None, warning
    if row.get("type") == "model_change":
        # pi reports provider + modelId; omp reports model.
        changed = row.get("model") or row.get("modelId")
        if changed:
            state["model"] = changed
            state["model_provider"] = row.get("provider")
        return None, None
    message = row.get("message")
    if row.get("type") != "message" or not isinstance(message, dict):
        return None, None
    if message.get("role") != "assistant":
        return None, None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None, None
    fresh = count(usage.get("input"))
    output = count(usage.get("output"))
    read = count(usage.get("cacheRead"))
    write = count(usage.get("cacheWrite"))
    reasoning = count(usage.get("reasoning", usage.get("reasoningTokens")))
    if fresh is None or output is None or read is None or write is None:
        return None, f"{provider}_incomplete_usage"
    if fresh + output + read + write == 0:
        return None, None
    timestamp = iso_time(row.get("timestamp"))
    if timestamp is None:
        return None, "missing_timestamp"
    identity = message.get("responseId") or row.get("id") or message.get("id")
    if not identity:
        return None, f"{provider}_missing_request_identity"
    if message.get("responseModel") or message.get("model"):
        raw_model = message.get("responseModel") or message.get("model")
        upstream = message.get("provider")
    else:
        raw_model = state.get("model")
        upstream = message.get("provider") or state.get("model_provider")
    # Preserve the serving upstream even when a gateway model ID itself contains "/".
    model = namespace_model(raw_model, upstream)
    event = UsageEvent(
        provider=provider,
        event_id=digest([provider, state.get("session", fallback_session), identity]),
        session=state.get("session", fallback_session),
        timestamp=timestamp,
        model=model,
        project=state.get("project", "unknown"),
        input_tokens=fresh + read + write,
        output_tokens=output,
        cache_read_tokens=read,
        cache_write_tokens=write,
        reasoning_tokens=reasoning,
        request_input_tokens=fresh + read + write,
    )
    validate(event)
    return event, None


def parse_pi(row: dict, state: dict, fallback_session: str) -> tuple[UsageEvent | None, str | None]:
    return parse_pi_style(row, state, fallback_session, "pi")


def parse_omp(
    row: dict, state: dict, fallback_session: str
) -> tuple[UsageEvent | None, str | None]:
    return parse_pi_style(row, state, fallback_session, "omp")


def validate(event: UsageEvent):
    if event.cache_read_tokens is not None and event.cache_read_tokens > event.input_tokens:
        raise ValueError("Cache reads exceed total input")
    if event.cache_write_tokens is not None and event.cache_write_tokens > event.input_tokens:
        raise ValueError("Cache writes exceed total input")
    if event.cache_read_tokens is not None and event.cache_write_tokens is not None:
        if event.cache_read_tokens + event.cache_write_tokens > event.input_tokens:
            raise ValueError("Cache components exceed total input")
    if event.reasoning_tokens is not None and event.reasoning_tokens > event.output_tokens:
        raise ValueError("Reasoning exceeds output")
