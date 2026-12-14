"""Read Antigravity usage metadata from local SQLite conversation snapshots."""

import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .models import UsageEvent, unix_time
from .parsers import clean_model, digest, validate

_MODEL_IDS = {
    246: "gemini-2.5-pro",
    281: "claude-sonnet-4",
    282: "claude-sonnet-4",
    290: "claude-opus-4",
    291: "claude-opus-4",
    312: "gemini-2.5-flash",
    313: "gemini-2.5-flash-thinking",
    329: "gemini-2.5-flash-thinking",
    330: "gemini-2.5-flash-lite",
    333: "claude-sonnet-4-5",
    334: "claude-sonnet-4-5",
    340: "claude-haiku-4-5",
    341: "claude-haiku-4-5",
}
# Ordered longest-first so suffix stripping matches "-extra-low" before "-low".
_EFFORTS = ("extra-low", "xhigh", "thinking", "high", "medium", "low", "max")

_Fields = list[tuple[int, int | bytes]]


def _read_varint(buf: memoryview, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(buf):
            raise ValueError("Truncated protobuf varint")
        byte = buf[pos]
        pos += 1
        payload = byte & 0x7F
        if shift == 63 and payload > 1:
            raise ValueError("Protobuf varint overflow")
        value |= payload << shift
        if not (byte & 0x80):
            return value, pos
    raise ValueError("Protobuf varint overflow")


def _proto_fields(blob: bytes | memoryview) -> _Fields:
    mv = memoryview(blob)
    pos = 0
    fields: _Fields = []
    while pos < len(mv):
        tag, pos = _read_varint(mv, pos)
        number = tag >> 3
        wire = tag & 7
        if number <= 0 or number >= (1 << 29):
            raise ValueError("Invalid protobuf field number")
        if wire == 0:
            val, pos = _read_varint(mv, pos)
            fields.append((number, val))
        elif wire == 1:
            if pos + 8 > len(mv):
                raise ValueError("Truncated protobuf fixed64")
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(mv, pos)
            if pos + length > len(mv):
                raise ValueError("Truncated protobuf bytes")
            fields.append((number, bytes(mv[pos : pos + length])))
            pos += length
        elif wire == 5:
            if pos + 4 > len(mv):
                raise ValueError("Truncated protobuf fixed32")
            pos += 4
        else:
            raise ValueError("Unsupported protobuf wire type")
    return fields


def _field_varint(fields: _Fields, number: int) -> int | None:
    for field_num, value in reversed(fields):
        if field_num == number and isinstance(value, int):
            return value
    return None


def _field_bytes(fields: _Fields, number: int) -> bytes | None:
    for field_num, value in fields:
        if field_num == number and isinstance(value, bytes):
            return value
    return None


def _field_bytes_all(fields: _Fields, number: int) -> list[bytes]:
    return [
        value for field_num, value in fields if field_num == number and isinstance(value, bytes)
    ]


def _field_text(fields: _Fields, number: int) -> str | None:
    for field_num, value in reversed(fields):
        if field_num == number and isinstance(value, bytes):
            try:
                text = value.decode("utf-8").strip()
            except UnicodeDecodeError:
                return None
            return text or None
    return None


def _parse_proto_timestamp(blob: bytes) -> str | None:
    fields = _proto_fields(blob)
    seconds = _field_varint(fields, 1)
    if seconds is None or seconds <= 0:
        return None
    nanos = min(_field_varint(fields, 2) or 0, 999_999_999)
    return unix_time(seconds).replace(microsecond=nanos // 1_000).isoformat()


@dataclass(slots=True)
class _Usage:
    model_id: int | None
    fresh_input: int
    total_output: int
    cache_write: int
    cache_read: int
    reasoning: int
    visible_output: int
    message_id: str | None
    response_id: str | None
    provider_message_id: str | None

    def counts(self) -> tuple[int, ...]:
        return (
            self.fresh_input,
            self.total_output,
            self.cache_write,
            self.cache_read,
            self.reasoning,
            self.visible_output,
        )

    def ids(self) -> set[str]:
        return {v for v in (self.response_id, self.provider_message_id, self.message_id) if v}

    def identity(self, fallback: str) -> str:
        if self.response_id:
            return f"response:{self.response_id}"
        if self.provider_message_id:
            return f"provider:{self.provider_message_id}"
        if self.message_id:
            return f"message:{self.message_id}"
        return fallback

    def is_mirror_of(self, primary: "_Usage") -> bool:
        return (
            self.model_id == primary.model_id
            and self.counts() == primary.counts()
            and self.ids() <= primary.ids()
        )


def _parse_usage(blob: bytes) -> _Usage:
    fields = _proto_fields(blob)
    return _Usage(
        model_id=_field_varint(fields, 1) or None,
        fresh_input=_field_varint(fields, 2) or 0,
        total_output=_field_varint(fields, 3) or 0,
        cache_write=_field_varint(fields, 4) or 0,
        cache_read=_field_varint(fields, 5) or 0,
        reasoning=_field_varint(fields, 9) or 0,
        visible_output=_field_varint(fields, 10) or 0,
        message_id=_field_text(fields, 7),
        response_id=_field_text(fields, 11),
        provider_message_id=_field_text(fields, 12),
    )


def _parse_step_indices(fields: _Fields) -> list[int]:
    indices: list[int] = []
    for field_num, value in fields:
        if field_num != 2:
            continue
        if isinstance(value, int):
            indices.append(value)
        elif isinstance(value, bytes):
            mv = memoryview(value)
            pos = 0
            while pos < len(mv):
                item, pos = _read_varint(mv, pos)
                indices.append(item)
    return indices


def _display_effort_suffix(text: str | None) -> str | None:
    if not text or " (" not in text or not text.endswith(")"):
        return None
    effort = "-".join(text.rsplit(" (", 1)[1][:-1].strip().lower().split())
    return effort if effort in _EFFORTS else None


def _normalize_model(
    slug: str | None, display: str | None = None, model_id: int | None = None
) -> str:
    effort = _display_effort_suffix(display) or _display_effort_suffix(slug)
    raw = slug or display
    if raw and raw.strip():
        cleaned = clean_model(raw)
        if " " in cleaned:
            family = cleaned.lower().split("(", 1)[0].strip()
            if family and (effort or family.startswith(("gemini ", "claude ", "gpt "))):
                base = "-".join(family.split())
                return f"{base}-{effort}" if effort and not base.endswith(f"-{effort}") else base
        if effort and not cleaned.lower().endswith(f"-{effort}"):
            return f"{cleaned}-{effort}"
        return cleaned
    return _MODEL_IDS.get(model_id, "unknown") if model_id is not None else "unknown"


def strip_effort_suffix(model: str) -> str | None:
    for effort in _EFFORTS:
        suffix = f"-{effort}"
        if model.endswith(suffix) and len(model) > len(suffix):
            return model.removesuffix(suffix)
    return None


@dataclass(slots=True)
class _Generation:
    slug: str | None
    display: str | None
    primary_id: int | None
    primary: _Usage | None
    retries: list[_Usage]
    timestamp: str | None
    step_indices: list[int]

    def model_for(self, usage: _Usage) -> str:
        if usage.model_id is not None and usage.model_id != self.primary_id:
            if self.primary_id is not None:
                return _MODEL_IDS.get(usage.model_id, "unknown")
            # With only a name for the primary, keep its effort if the retry matches.
            retry_model = _MODEL_IDS.get(usage.model_id)
            if retry_model and retry_model != self._base_model():
                return retry_model
        return _normalize_model(self.slug, self.display, usage.model_id or self.primary_id)

    def _base_model(self) -> str:
        display = self.display
        if display and _display_effort_suffix(display):
            display = display.rsplit(" (", 1)[0]
        base = _normalize_model(self.slug, display)
        # "-thinking" can be part of a distinct model's name.
        return base if base.endswith("-thinking") else strip_effort_suffix(base) or base

    def attempts(self, idx: int) -> Iterator[tuple[str, _Usage]]:
        if self.primary is not None:
            yield f"gen:{idx}", self.primary
        for i, retry in enumerate(self.retries):
            yield f"gen-retry:{idx}:{i}", retry


def _parse_gen_row(blob: bytes) -> _Generation:
    root = _proto_fields(blob)
    chat_blob = _field_bytes(root, 1)
    if chat_blob is None:
        raise ValueError("Missing chat model in gen_metadata")
    chat = _proto_fields(chat_blob)
    usage_blob = _field_bytes(chat, 4)
    usage = _parse_usage(usage_blob) if usage_blob is not None else None
    retries: list[_Usage] = []
    for retry_blob in _field_bytes_all(chat, 17):
        inner = _field_bytes(_proto_fields(retry_blob), 2)
        if inner is not None:
            retries.append(_parse_usage(inner))
    if usage is not None:
        for index, retry in enumerate(retries):
            if retry.is_mirror_of(usage):
                retries.pop(index)
                break
    gen_info = _field_bytes(chat, 9)
    ts_blob = _field_bytes(_proto_fields(gen_info), 4) if gen_info is not None else None
    timestamp = _parse_proto_timestamp(ts_blob) if ts_blob is not None else None
    return _Generation(
        slug=_field_text(chat, 19),
        display=_field_text(chat, 21),
        primary_id=_field_varint(chat, 3) or (usage.model_id if usage else None),
        primary=usage,
        retries=retries,
        timestamp=timestamp,
        step_indices=_parse_step_indices(root),
    )


def _blobs(rows: sqlite3.Cursor, issues: Counter[str]) -> Iterator[tuple[int, bytes]]:
    for idx, blob in rows:
        if isinstance(idx, int) and isinstance(blob, (bytes, memoryview)):
            yield idx, bytes(blob)
        else:
            issues["invalid_record"] += 1


def _step_times(
    conn: sqlite3.Connection, issues: Counter[str]
) -> tuple[dict[int, str], dict[str, str]]:
    by_step: dict[int, str] = {}
    by_response: dict[str, str] = {}
    rows = conn.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx")
    for idx, blob in _blobs(rows, issues):
        try:
            fields = _proto_fields(blob)
            stamp = _field_bytes(fields, 8) or _field_bytes(fields, 1)
            ts = _parse_proto_timestamp(stamp) if stamp is not None else None
            if ts is None:
                continue
            by_step[idx] = ts
            usage = _field_bytes(fields, 9)
            if usage is not None:
                rid = _field_text(_proto_fields(usage), 11)
                if rid:
                    by_response[rid] = min(ts, by_response.get(rid, ts))
        except ValueError:
            issues["invalid_record"] += 1
    return by_step, by_response


def _read_events(
    conn: sqlite3.Connection,
    session: str,
    by_step: dict[int, str],
    by_response: dict[str, str],
    issues: Counter[str],
) -> list[UsageEvent]:
    events: list[UsageEvent] = []
    missing = 0
    rows = conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx")
    for idx, blob in _blobs(rows, issues):
        try:
            gen = _parse_gen_row(blob)
        except ValueError:
            issues["invalid_record"] += 1
            continue
        step_time = None
        if gen.timestamp is None:
            step_time = next((by_step[s] for s in gen.step_indices if s in by_step), None)
        for fallback, usage in gen.attempts(idx):
            if not any(usage.counts()):
                continue
            response_time = by_response.get(usage.response_id) if usage.response_id else None
            timestamp = gen.timestamp or response_time or step_time
            if timestamp is None:
                missing += 1
                continue
            total_input = usage.fresh_input + usage.cache_read + usage.cache_write
            event = UsageEvent(
                provider="antigravity",
                event_id=digest(["antigravity", session, usage.identity(fallback)]),
                session=session,
                timestamp=timestamp,
                model=gen.model_for(usage),
                project="unknown",
                input_tokens=total_input,
                output_tokens=max(usage.total_output, usage.visible_output + usage.reasoning),
                cache_read_tokens=usage.cache_read,
                cache_write_tokens=usage.cache_write,
                reasoning_tokens=usage.reasoning,
                request_input_tokens=total_input,
            )
            validate(event)
            events.append(event)
    # Only report missing timestamps after the entire result set was read.
    if missing:
        issues["missing_timestamp"] += missing
    return events


_IO_SQLITE_CODES = (
    sqlite3.SQLITE_CANTOPEN,
    sqlite3.SQLITE_PERM,
    sqlite3.SQLITE_READONLY,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
)


def _sidecar_exists(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _db_file_signature(path: Path) -> tuple[int, int, int, int, bytes]:
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
        header = handle.read(100)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, header)


def parse_antigravity_db(path: Path) -> tuple[list[UsageEvent], Counter[str]]:
    """Read `gen_metadata` usage rows from a consistent read-only SQLite snapshot."""
    issues: Counter[str] = Counter()
    before_sig = _db_file_signature(path)
    if before_sig[2] == 0:
        return [], issues

    wal_path = Path(f"{path}-wal")
    shm_path = Path(f"{path}-shm")
    journal_path = Path(f"{path}-journal")
    if _sidecar_exists(journal_path):
        raise OSError("Unrecovered SQLite rollback journal")

    has_wal = _sidecar_exists(wal_path)
    if has_wal:
        if not _sidecar_exists(shm_path):
            raise OSError("Active SQLite WAL lacks shared-memory index")
        with wal_path.open("rb"):
            pass
        uri = f"{path.as_uri()}?mode=ro"
    else:
        uri = f"{path.as_uri()}?mode=ro&immutable=1"

    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            conn.execute("BEGIN DEFERRED")
            page_count = conn.execute("PRAGMA page_count").fetchone()
            if not page_count or page_count[0] == 0:
                return [], issues
            tables = {
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "gen_metadata" not in tables:
                if "steps" in tables:
                    issues["antigravity_unsupported_db_schema"] += 1
                return [], issues

            by_step, by_response = _step_times(conn, issues) if "steps" in tables else ({}, {})
            events = _read_events(conn, path.stem or "unknown", by_step, by_response, issues)
    except sqlite3.Error as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in _IO_SQLITE_CODES:
            raise OSError("Unreadable Antigravity database") from exc
        issues["invalid_record"] += 1
        return [], issues

    if not has_wal and (
        _sidecar_exists(wal_path)
        or _sidecar_exists(journal_path)
        or _db_file_signature(path) != before_sig
    ):
        raise OSError("Antigravity database changed during immutable read")

    return events, issues
