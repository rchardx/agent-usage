"""Incremental, rebuildable SQLite index with per-file parser checkpoints."""

import hashlib
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterable
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from operator import attrgetter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from .antigravity import parse_antigravity_db
from .cache import REBUILD_HINT, CacheError, index_lock
from .models import UsageEvent
from .parsers import (
    METRICS,
    PARSER_VERSION,
    parse_claude,
    parse_codex,
    parse_omp,
    parse_pi,
)
from .paths import Paths

SCHEMA = (
    """CREATE TABLE files (
        path TEXT PRIMARY KEY, provider TEXT NOT NULL, identity TEXT NOT NULL,
        offset INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, anchor TEXT NOT NULL,
        state TEXT NOT NULL, issues TEXT NOT NULL
    )""",
    """CREATE TABLE events (
        path TEXT NOT NULL, provider TEXT NOT NULL, event_id TEXT NOT NULL,
        session TEXT NOT NULL, timestamp TEXT NOT NULL, model TEXT NOT NULL,
        project TEXT NOT NULL, input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER,
        cache_write_5m_tokens INTEGER, cache_write_1h_tokens INTEGER,
        request_input_tokens INTEGER, claude_fresh_input_tokens INTEGER,
        PRIMARY KEY(path, provider, event_id)
    )""",
    "CREATE INDEX event_time ON events(timestamp)",
    """CREATE INDEX event_identity
        ON events(provider, event_id, path, timestamp)""",
    """CREATE INDEX event_provider_time
        ON events(provider, timestamp, event_id, path)""",
)
EXPECTED_SCHEMA = {" ".join(sql.split()) for sql in SCHEMA}
RECOVERY_ERROR = (
    "SQLite recovery files are present. Close other processes and retry with the "
    "original tool version or choose a new --cache-dir. No index was replaced."
)
INDEX_METRICS = (*METRICS, "claude_fresh_input_tokens")
# Empty Claude updates contribute counts, but only positive usage owns metadata.
HAS_USAGE = "(input_tokens>0 OR output_tokens>0)"
EVENT_TIME = f"MIN(CASE WHEN {HAS_USAGE} THEN timestamp END)"
MAX_LINE_BYTES = 32 * 1024 * 1024
PARSERS = {"codex": parse_codex, "claude": parse_claude, "pi": parse_pi, "omp": parse_omp}
EVENT_METADATA = ("session", "model", "project")
EVENT_FIELDS = ("provider", "event_id", "timestamp", *EVENT_METADATA, *INDEX_METRICS)
EVENT_VALUES = attrgetter(*EVENT_FIELDS)


def _event_upsert() -> str:
    columns = ("path", *EVENT_FIELDS, "request_input_tokens")
    fields = ",".join(columns)
    placeholders = ",".join("?" for _ in columns)
    # Streaming rows may update a message's counts. Keep monotonic maxima per component.
    updates = ",".join(
        f"{key}=CASE WHEN events.{key} IS NULL THEN excluded.{key} "
        f"WHEN excluded.{key} IS NULL THEN events.{key} "
        f"ELSE MAX(events.{key},excluded.{key}) END"
        for key in INDEX_METRICS
    )
    metadata = ",".join(
        f"{key}=CASE WHEN events.input_tokens=0 AND events.output_tokens=0 "
        f"THEN excluded.{key} ELSE events.{key} END"
        for key in EVENT_METADATA
    )
    return (
        f"INSERT INTO events ({fields}) VALUES ({placeholders}) "
        f"ON CONFLICT(path,provider,event_id) DO UPDATE SET {updates}, "
        "request_input_tokens=CASE "
        "WHEN COALESCE(events.request_input_tokens,0)<0 "
        "OR COALESCE(excluded.request_input_tokens,0)<0 THEN -1 "
        "WHEN events.request_input_tokens IS NULL THEN excluded.request_input_tokens "
        "WHEN excluded.request_input_tokens IS NULL THEN events.request_input_tokens "
        "ELSE MAX(events.request_input_tokens,excluded.request_input_tokens) END, "
        f"{metadata}, timestamp=CASE "
        "WHEN events.input_tokens=0 AND events.output_tokens=0 THEN excluded.timestamp "
        "WHEN excluded.input_tokens=0 AND excluded.output_tokens=0 THEN events.timestamp "
        "ELSE MIN(events.timestamp,excluded.timestamp) END"
    )


EVENT_UPSERT = _event_upsert()

# Deduplicate copied/archived transcripts using provider request identities.
MERGED_COLUMNS = ",".join(
    [
        f"{EVENT_TIME} AS timestamp",
        *(f"MIN(CASE WHEN {HAS_USAGE} THEN {key} END) AS {key}" for key in EVENT_METADATA),
        *(f"MAX({key}) AS {key}" for key in INDEX_METRICS),
        "CASE WHEN MIN(request_input_tokens)<0 THEN -1 "
        "ELSE MAX(request_input_tokens) END AS request_input_tokens",
    ]
)


def _utc_iso(value: datetime | None) -> tuple[str | None, int]:
    """Convert an aware datetime to UTC ISO text, or classify year-1/9999 overflow."""
    if value is None:
        return None, 0
    try:
        return value.astimezone(UTC).isoformat(), 0
    except OverflowError:
        offset = value.utcoffset()
        return None, (-1 if offset is not None and offset.total_seconds() > 0 else 1)


def _has_wal_files(path: Path) -> bool:
    return os.path.lexists(f"{path}-wal") or os.path.lexists(f"{path}-shm")


def _read_schema(db: sqlite3.Connection) -> set[str]:
    objects = db.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
    ).fetchall()
    # SQLite preserves the defining statements. Ignore whitespace changes.
    actual = {" ".join(sql.split()) for _, _, sql in objects}
    if actual and actual != EXPECTED_SCHEMA:
        # Require recognizable checkpoint or usage columns in every surviving table.
        signatures = {
            "files": {"path", "provider", "anchor", "state"},
            "events": {"path", "provider", "event_id", "input_tokens", "output_tokens"},
        }
        tables = {name for kind, name, _ in objects if kind == "table"}
        if not tables or any(
            name not in signatures
            or not signatures[name] <= {row[1] for row in db.execute(f"PRAGMA table_info({name})")}
            for name in tables
        ):
            raise CacheError("Unrecognized database in the usage cache. Choose a new --cache-dir.")
    return actual


class _Checkpoint(NamedTuple):
    identity: str
    offset: int
    mtime_ns: int
    anchor: str
    state: dict
    issues: dict[str, int]

    @classmethod
    def load(cls, row: tuple | None) -> "_Checkpoint | None":
        if row is None:
            return None
        _, identity, offset, mtime_ns, anchor, state_json, issues_json = row
        try:
            state, issues = json.loads(state_json), json.loads(issues_json)
            if (
                not isinstance(state, dict)
                or not isinstance(issues, dict)
                or any(type(n) is not int or n < 0 for n in issues.values())
                or type(offset) is not int
                or offset < 0
            ):
                raise ValueError("Invalid checkpoint")
        except (ValueError, TypeError) as exc:
            raise CacheError(f"Usage index checkpoint is damaged. {REBUILD_HINT}") from exc
        if state.get("parser_version") != PARSER_VERSION:
            return None
        return cls(identity, offset, mtime_ns, anchor, state, issues)

    def save(self, db: sqlite3.Connection, filename: str, provider: str) -> None:
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?)",
            (
                filename,
                provider,
                self.identity,
                self.offset,
                self.mtime_ns,
                self.anchor,
                json.dumps(self.state),
                json.dumps(self.issues),
            ),
        )


class Index:
    def __init__(self, cache: Path):
        self._resources = ExitStack()
        try:
            self._resources.enter_context(index_lock(cache))
            self.path = cache / "index.sqlite3"
            if self.path.is_symlink():
                raise CacheError("Usage index is a symbolic link; choose a different --cache-dir.")
            # An immutable probe cannot see committed schema changes in a WAL.
            if _has_wal_files(self.path):
                raise CacheError(RECOVERY_ERROR)
            if os.path.lexists(f"{self.path}-journal"):
                # Opening a writer can consume a journal before the rebuild guard runs.
                # Inspect only the main file here. SQLite handles recovery on a normal open.
                uri = self.path.absolute().as_uri() + "?mode=ro&immutable=1"
                with closing(sqlite3.connect(uri, uri=True)) as probe:
                    if _read_schema(probe) != EXPECTED_SCHEMA:
                        raise CacheError(RECOVERY_ERROR)
            self.db = self._connect()
            schema = _read_schema(self.db)
            self._needs_rebuild = bool(schema) and schema != EXPECTED_SCHEMA
            if not schema:
                with self.db:
                    self.db.execute("BEGIN")
                    for statement in SCHEMA:
                        self.db.execute(statement)
        except BaseException:
            self._resources.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=1)
        self._resources.callback(db.close)
        if os.name != "nt":
            self.path.chmod(0o600)
        return db

    def close(self):
        self._resources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @staticmethod
    def anchor(handle, offset: int) -> str:
        start = max(0, offset - 4096)
        handle.seek(start)
        data = handle.read(offset - start)
        handle.seek(offset)
        return hashlib.sha256(data).hexdigest()

    def add(self, path: str, event: UsageEvent) -> None:
        # Keep iterated rows distinct from NULL, which later updates can complete.
        request_size = -1 if event.multi_request else event.request_input_tokens
        self.db.execute(EVENT_UPSERT, (path, *EVENT_VALUES(event), request_size))

    def sync(self, paths: Paths, providers: list[str]) -> dict:
        coverage, _ = self._sync(paths, providers)
        return coverage

    def _sync(self, paths: Paths, providers: list[str]) -> tuple[dict, list[Path]]:
        if self._needs_rebuild:
            # Keep the cache lock while replacing the closed database, including on Windows.
            self.db.close()
            rebuilt = _rebuild_locked(self.path, paths, providers)
            self.db = self._connect()
            self._needs_rebuild = False
            return rebuilt
        result: dict = {
            "files": 0,
            "files_updated": 0,
            "bytes_read": 0,
            "issues": {},
            "providers": {},
        }
        sources = [(provider, paths.files(provider)) for provider in providers]
        saved_rows = self._checkpoint_rows([str(path) for _, files in sources for path in files])
        active: list[Path] = []
        total_issues: Counter = Counter()
        for provider, files in sources:
            sync_one = self._sync_sqlite_file if provider == "antigravity" else self._sync_file
            summary = {
                "files": len(files),
                "root_exists": paths.root_exists(provider),
                "issues": {},
            }
            issues: Counter = Counter()
            for path in files:
                try:
                    saved = _Checkpoint.load(saved_rows.get(str(path)))
                    updated, read, found = sync_one(path, provider, saved)
                    result["files_updated"] += updated
                    result["bytes_read"] += read
                    issues.update(found)
                except OSError:
                    issues["unreadable_file"] += 1
                    # Retain cached events only for files that still exist.
                    try:
                        if not path.is_file():
                            continue
                    except OSError:
                        continue
                active.append(path)
            summary["issues"] = dict(issues)
            result["providers"][provider] = summary
            result["files"] += len(files)
            total_issues.update(issues)
        result["issues"] = dict(total_issues)
        return result, active

    def _checkpoint_rows(self, filenames: list[str]) -> dict[str, tuple]:
        # Snapshot before the first write, even when provider roots overlap.
        rows = {}
        batch_size = min(1000, self.db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
        for start in range(0, len(filenames), batch_size):
            batch = filenames[start : start + batch_size]
            placeholders = ",".join("?" for _ in batch)
            for row in self.db.execute(
                "SELECT path,identity,offset,mtime_ns,anchor,state,issues "
                f"FROM files WHERE path IN ({placeholders})",
                batch,
            ):
                rows[row[0]] = row
        return rows

    @staticmethod
    def _sqlite_anchor(handle, path: Path, size: int, mtime_ns: int) -> tuple[str, int]:
        handle.seek(0)
        header = handle.read(100)
        try:
            wal_stat = Path(f"{path}-wal").stat()
            wal_size, wal_mtime = wal_stat.st_size, wal_stat.st_mtime_ns
        except OSError:
            wal_size, wal_mtime = 0, 0
        payload = header + f"|{size}:{mtime_ns}:{wal_size}:{wal_mtime}".encode()
        return hashlib.sha256(payload).hexdigest(), wal_size

    def _sync_sqlite_file(
        self, path: Path, provider: str, saved: _Checkpoint | None
    ) -> tuple[int, int, dict]:
        filename = str(path)
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            identity = f"{stat.st_dev}:{stat.st_ino}"
            anchor, wal_size = self._sqlite_anchor(handle, path, stat.st_size, stat.st_mtime_ns)
        if (
            saved is not None
            and saved.identity == identity
            and saved.offset == stat.st_size
            and saved.mtime_ns == stat.st_mtime_ns
            and saved.anchor == anchor
        ):
            return 0, 0, saved.issues
        events, issues = parse_antigravity_db(path)
        with self.db:
            self.db.execute("DELETE FROM events WHERE path=?", (filename,))
            for event in events:
                try:
                    self.add(filename, event)
                except OverflowError:
                    issues["invalid_record"] += 1
            _Checkpoint(
                identity,
                stat.st_size,
                stat.st_mtime_ns,
                anchor,
                {"parser_version": PARSER_VERSION},
                issues,
            ).save(self.db, filename, provider)
        return 1, stat.st_size + wal_size, dict(issues)

    def _sync_file(
        self, path: Path, provider: str, saved: _Checkpoint | None
    ) -> tuple[int, int, dict]:
        filename = str(path)
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            identity = f"{stat.st_dev}:{stat.st_ino}"
            if (
                saved is not None
                and saved.identity == identity
                and stat.st_size >= saved.offset
                and (stat.st_size > saved.offset or stat.st_mtime_ns == saved.mtime_ns)
                and self.anchor(handle, saved.offset) == saved.anchor
            ):
                if stat.st_size == saved.offset:
                    return 0, 0, saved.issues
                offset, state, issues = saved.offset, saved.state, Counter(saved.issues)
            else:
                offset, state, issues = 0, {"parser_version": PARSER_VERSION}, Counter()
                saved = None
            with self.db:
                if saved is None:
                    self.db.execute("DELETE FROM events WHERE path=?", (filename,))
                start = offset
                pending_issues: Counter[str] = Counter()
                handle.seek(offset)
                parse = PARSERS[provider]
                while handle.tell() < stat.st_size:
                    position = handle.tell()
                    line = handle.readline(min(MAX_LINE_BYTES + 1, stat.st_size - position))
                    if len(line) > MAX_LINE_BYTES:
                        pending_issues["oversized_line"] = 1
                        # Leave this row pending instead of holding unbounded transcript text.
                        handle.seek(position)
                        break
                    if not line.endswith(b"\n"):
                        # A concurrent writer may not have finished the final JSON record.
                        handle.seek(position)
                        break
                    offset = handle.tell()
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError("Expected object")
                        event, warning = parse(row, state, path.stem)
                        if warning:
                            issues[warning] += 1
                        if event is not None:
                            self.add(filename, event)
                    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                        issues["invalid_record"] += 1
                anchor = self.anchor(handle, offset)
                _Checkpoint(identity, offset, stat.st_mtime_ns, anchor, state, issues).save(
                    self.db, filename, provider
                )
            pending = stat.st_size - offset
            reported = dict(issues)
            reported.update(pending_issues)
            if pending:
                reported["pending_bytes"] = pending
            return 1, offset - start, reported

    def _load_active_files(self, files: Iterable[Path]) -> None:
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS active_files(path TEXT PRIMARY KEY)")
        self.db.execute("DELETE FROM active_files")
        self.db.executemany(
            "INSERT OR IGNORE INTO active_files VALUES (?)", ((str(path),) for path in files)
        )

    @staticmethod
    def _merged_event(row: sqlite3.Row) -> dict:
        event = dict(row)
        fresh = event.pop("claude_fresh_input_tokens")
        # Reconstruct the parent only after merging both streaming updates and copies.
        # A partial update may supply either cache count, and iterations always win.
        if fresh is not None:
            read, write = event["cache_read_tokens"], event["cache_write_tokens"]
            event["input_tokens"] = fresh + (read or 0) + (write or 0)
            if read is not None and write is not None and event["request_input_tokens"] != -1:
                event["request_input_tokens"] = event["input_tokens"]
        if event["request_input_tokens"] == -1:
            event["request_input_tokens"] = None
        return event

    def _select_events(self, sql: str, params: tuple) -> list[dict]:
        cursor = self.db.execute(sql, params)
        cursor.row_factory = sqlite3.Row
        return [self._merged_event(row) for row in cursor]

    def _fetch_all_active_events(self, providers: list[str]) -> list[dict]:
        if not providers:
            return []
        placeholders = ",".join("?" for _ in providers)
        return self._select_events(
            f"SELECT provider,event_id,{MERGED_COLUMNS} "
            "FROM events JOIN active_files USING(path) "
            f"WHERE provider IN ({placeholders}) "
            f"GROUP BY provider,event_id HAVING {EVENT_TIME} IS NOT NULL",
            tuple(providers),
        )

    def events(self, paths: Paths, providers: list[str]) -> list[dict]:
        """Read indexed events without syncing pending changes."""
        self._load_active_files(path for name in providers for path in paths.files(name))
        return self._fetch_all_active_events(providers)

    def query(
        self,
        paths: Paths,
        providers: list[str],
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> tuple[list[dict], dict]:
        """Sync once and return events in the window with full-history coverage."""
        coverage, active = self._sync(paths, providers)
        self._load_active_files(active)
        start_utc, start_overflow = _utc_iso(start)
        end_utc, end_overflow = _utc_iso(end)
        empty_window = start_overflow > 0 or end_overflow < 0
        if not empty_window and start_utc is None:
            all_rows = self._fetch_all_active_events(providers)
            coverage.update(
                indexed_events=len(all_rows),
                earliest_record=min((e["timestamp"] for e in all_rows), default=None),
                latest_record=max((e["timestamp"] for e in all_rows), default=None),
            )
            if end_utc is not None:
                all_rows = [row for row in all_rows if row["timestamp"] < end_utc]
            return all_rows, coverage
        placeholders = ",".join("?" for _ in providers)
        indexed_count, earliest, latest = self.db.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts) FROM ("
            "SELECT MIN(timestamp) AS ts FROM events JOIN active_files USING(path) "
            f"WHERE provider IN ({placeholders}) "
            f"AND {HAS_USAGE} GROUP BY provider, event_id)",
            providers,
        ).fetchone()
        coverage.update(
            indexed_events=indexed_count, earliest_record=earliest, latest_record=latest
        )
        if not indexed_count or empty_window:
            return [], coverage
        assert start_utc is not None
        # Find candidates using the time index, then merge all copies before applying
        # the same window to the earliest positive usage for each request.
        bounds = (start_utc,) if end_utc is None else (start_utc, end_utc)
        candidate_end = "AND e0.timestamp < ?" if end_utc is not None else ""
        merged_end = f"AND {EVENT_TIME} < ?" if end_utc is not None else ""
        selected = self._select_events(
            "WITH candidates AS ("
            "SELECT DISTINCT e0.provider, e0.event_id "
            "FROM events e0 JOIN active_files USING(path) "
            f"WHERE e0.provider IN ({placeholders}) AND e0.timestamp >= ? {candidate_end}"
            ") "
            f"SELECT e.provider,e.event_id,{MERGED_COLUMNS} "
            "FROM candidates JOIN events e USING(provider,event_id) "
            "JOIN active_files USING(path) "
            "GROUP BY e.provider,e.event_id "
            f"HAVING {EVENT_TIME} >= ? {merged_end}",
            (*providers, *bounds, *bounds),
        )
        return selected, coverage


def rebuild_index(paths: Paths, providers: list[str]) -> dict:
    """Build separately and replace only the derived index after a successful scan."""
    with index_lock(paths.cache):
        coverage, _ = _rebuild_locked(paths.cache / "index.sqlite3", paths, providers)
        return coverage


def _rebuild_locked(target: Path, paths: Paths, providers: list[str]) -> tuple[dict, list[Path]]:
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise CacheError("Usage index is not a regular file; choose a different --cache-dir.")
    # Never remove SQLite recovery files or replace a database with pending WAL data.
    # Older tool versions and external SQLite clients do not honor index.lock.
    if _has_wal_files(target) or os.path.lexists(f"{target}-journal"):
        raise CacheError(RECOVERY_ERROR)
    with TemporaryDirectory(prefix=".index-rebuild-", dir=target.parent) as directory:
        with Index(Path(directory)) as staged:
            coverage, active = staged._sync(paths, providers)
            if coverage["issues"].get("unreadable_file"):
                raise CacheError(
                    "Rebuild encountered unreadable logs. Check source permissions and retry. "
                    "No index was replaced."
                )
            if staged.db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise CacheError("Rebuilt index failed its integrity check. No index was replaced.")
            staged_path = staged.path
        # Flush the completed database before the atomic, same-filesystem replacement.
        with staged_path.open("rb+") as handle:
            os.fsync(handle.fileno())
        os.replace(staged_path, target)
    return coverage, active
