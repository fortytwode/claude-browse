"""SQLite FTS5 index over Claude Code session text.

Replaces fzf's character-level fuzzy matching with proper full-text search:
single bare words match tokens exactly (no fuzzy false-positive flood),
multiple bare words match as one phrase (relaxed to AND only when nothing
contains the phrase), double-quoted strings force a phrase inside a sentence.

The index lives at ~/.claude/cache/claude-browse-index.db. It's pure cache —
deletable any time; the next claude-browse run rebuilds from JSONL.
"""

from __future__ import annotations

import errno
import glob as _glob
import hashlib
import json
import math
import os
import platform
import re
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]
from dataclasses import replace
from datetime import datetime, timezone

from .core import list_index_records
from .providers import claude as claude_provider
from .providers import codex as codex_provider
from .providers import get_provider
from .query import (
    QueryPlan,
    build_query_plan,
    significant_query_terms,
    term_spans,
)


def _default_db_path() -> str:
    """Per-host index path.

    The index is a machine-local derived cache. If ~/.claude/cache is ever
    synced between machines (Dropbox/iCloud/Syncthing), a shared SQLite
    file gets its db/-wal pages interleaved by two hosts and corrupts;
    flock-based writer election cannot reach across machines. A hostname
    suffix makes each host's index a distinct file. Cost: one rebuild per
    host, once.
    """
    host = platform.node().split(".")[0] or "local"
    safe_host = re.sub(r"[^A-Za-z0-9_-]", "-", host)
    return os.path.expanduser(
        f"~/.claude/cache/claude-browse-index.{safe_host}.db"
    )


DB_PATH = _default_db_path()
# Pre-per-host filenames, removed on first open to reclaim gigabytes of
# dead cache. Exact names only -- never glob the user's cache dir broadly.
_LEGACY_DB_PATH = os.path.expanduser("~/.claude/cache/claude-browse-index.db")
SQLITE_BUSY_TIMEOUT_MS = 30_000
QUARANTINE_KEEP = 1
QUARANTINE_MAX_AGE_S = 7 * 86400
REINDEX_LOCK_SUFFIX = ".reindex.lock"
REINDEX_WAIT_TIMEOUT_S = 15 * 60
# v2: added last_timestamp column so the list view can sort by most recent
#     activity instead of session start time.
# v3: split sessions_fts from a single 'corpus' column into six fielded
#     columns (cwd, title, first_msg, user_text, asst_text, boilerplate)
#     so search_ranked() can weight them via bm25(). User-visible effect:
#     first launch after upgrade walks every session JSONL on disk to
#     repopulate the new columns (~10s for ~4000 sessions). Subsequent
#     launches resume the per-file mtime fast-path. See _init_schema for
#     the drop+recreate dance.
# v4: sessions table now stores provider ("claude" | "codex"), and reindex()
#     consumes a provider-agnostic record stream so the browser can show both
#     Claude Code and CodeX threads in one list.
# v5: segment-level transcript indexing powers descriptive "find the thread
#     where..." recall, last-matching-mention ranking, and query-anchored
#     snippets instead of pure thread-end recency.
# v6: local semantic-window sparse vectors plus exact identifier retrieval.
#     This gives natural-language recall a corpus-derived ranking channel
#     without sending transcript text to a network service.
# v7: optional dense embedding side cache over semantic_windows, stored and
#     queried locally. Disabled by default so the normal tool remains offline.
# v8: provider parsers move AGENTS/CLAUDE instruction dumps into the
#     low-weight boilerplate column instead of title/first_msg/user_text.
# v9: semantic_postings intern terms as integer ids into semantic_terms
#     and become a WITHOUT ROWID table clustered on (term_id, window_id).
#     v8 stored every term string twice (table + PK autoindex), which was
#     ~85% of a 1.1 GB index file.
SCHEMA_VERSION = 11
_CLOSEOUT_CUE_WEIGHTS = {
    "closeout": 3.0,
    "close out": 3.0,
    "final session": 3.0,
    "handoff": 2.5,
    "hand off": 2.5,
    "wrapup": 2.0,
    "wrap up": 2.0,
    "debrief": 2.0,
    "recap": 2.0,
    "summary": 1.0,
    "final discussion": 2.0,
    "finalize": 1.0,
    "finalise": 1.0,
    "final": 0.75,
}
_CRITIQUE_QUERY_TERMS = frozenset(
    {
        "critique",
        "critical",
        "evidence",
        "forced",
        "opportunities",
        "opportunity",
        "question",
        "questioned",
        "questioning",
        "skeptic",
        "skeptical",
    }
)
_CRITIQUE_CUE_WEIGHTS = {
    "forced": 3.0,
    "better evidence": 3.0,
    "evidence": 2.0,
    "wrong": 1.5,
    "backward": 2.0,
    "weak": 1.5,
    "convincing": 2.0,
    "should not": 2.0,
    "contradict": 2.0,
    "need better": 1.5,
    "undercut": 1.5,
    "framing": 1.0,
}
_FEEDBACK_QUERY_TERMS = frozenset(
    {
        "comment",
        "comments",
        "feedback",
        "note",
        "notes",
        "review",
        "reviews",
    }
)
_FEEDBACK_CUE_WEIGHTS = {
    "feedback": 3.0,
    "review": 2.0,
    "comments": 1.5,
    "notes": 1.0,
    "next steps": 1.0,
}
_PERFORMANCE_QUERY_TERMS = frozenset({"performance"})
_PERFORMANCE_REVIEW_CUE_WEIGHTS = {
    "feedback": 2.0,
    "review": 2.0,
    "1:1": 1.5,
    "support": 1.0,
    "notes": 1.0,
    "performance": 1.0,
}
_PERFORMANCE_MARKETING_MISMATCH_CUES = (
    "campaign performance",
    "creative performance",
    "performance marketing",
)
_SELF_REFERENTIAL_CUES = (
    "claude-browse",
    "claude browse",
    "codex-browse",
    "codex browse",
    "find the thread",
    "session not found",
    "typesense",
)
_IMPORTED_SESSION_CUES = (
    "continue the imported claude session context",
    "treat it as prior conversation state",
    "claude_browse_import_",
    "/var/folders/",
)
_AUTOMATION_CUES = (
    "automated fix agent",
    "cloud_run_job",
    "cloud run job",
    "auto-retry",
    "data freshness",
    "data_freshness",
)
_PLANNING_CUES = (
    "daily standup",
    "weekly review",
    "reflections for tomorrow",
    "working on today",
    "what got done yesterday",
    "morning briefing",
)
_HANDOVER_ARTIFACT_CUES = (
    "session handover",
    "session_handover",
    "use git rigorously; commit per logical change",
    "run the qa scripts",
)
_SEARCH_SYSTEM_QUERY_CUES = (
    "claude-browse",
    "codex-browse",
    "browse",
    "search",
    "ranker",
    "sqlite",
    "typesense",
)
_CODE_REFERENCE_WINDOW_CUES = (
    "build",
    "deck",
    "decks",
    "prompt",
    "prompts",
    "script",
    "scripts",
    "marp",
)
_EXACT_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_EXACT_ID_RE = re.compile(r"\b[a-z0-9][a-z0-9_-]{15,}\b", re.IGNORECASE)
_CLICKUP_TASK_URL_RE = re.compile(
    r"https?://(?:app\.)?clickup\.com/t/(?:\d+/)?([a-z0-9_-]{6,})",
    re.IGNORECASE,
)
_SEMANTIC_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9']+")
_SEMANTIC_WINDOW_RADIUS = 2
_SEMANTIC_MAX_FEATURES = 160
_SEMANTIC_QUERY_MAX_FEATURES = 96
_SEMANTIC_MIN_SCORE = 0.11
_PHRASE_CONTINUATION_CONNECTORS = frozenset(
    {
        "about",
        "and",
        "as",
        "by",
        "for",
        "from",
        "in",
        "into",
        "of",
        "on",
        "or",
        "to",
        "with",
    }
)
_DENSE_EMBEDDING_ENDPOINT = "https://api.openai.com/v1/embeddings"
_DENSE_QUERY_CACHE_LIMIT = 500
_WORK_DENSE_MATCH_CACHE_LIMIT = 100
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}
_DENSE_QUERY_MEMORY_CACHE: OrderedDict[
    str, tuple[tuple[float, ...], float]
] = OrderedDict()
_WORK_DENSE_MATCH_CACHE: OrderedDict[
    str, dict[str, dict[str, object]]
] = OrderedDict()
_DENSE_MEMORY_CACHE_LOCK = threading.Lock()


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _dense_embeddings_enabled() -> bool:
    return _env_flag("CLAUDE_BROWSE_DENSE_EMBEDDINGS")


def _dense_embedding_model() -> str:
    return os.environ.get("CLAUDE_BROWSE_EMBEDDING_MODEL", "text-embedding-3-small").strip() or "text-embedding-3-small"


def _dense_embedding_dimensions() -> int:
    raw = os.environ.get("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "256").strip()
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 256


def _dense_embedding_batch_size() -> int:
    raw = os.environ.get("CLAUDE_BROWSE_EMBEDDING_BATCH_SIZE", "64").strip()
    try:
        return max(1, min(256, int(raw)))
    except (TypeError, ValueError):
        return 64


def _dense_embedding_window_cap() -> int:
    """Bound embedding work done while one reindex lock is held."""
    raw = os.environ.get("CLAUDE_BROWSE_EMBEDDING_WINDOWS_PER_RUN", "256").strip()
    try:
        return max(1, min(4096, int(raw)))
    except (TypeError, ValueError):
        return 256


def _dense_embedding_retry_count() -> int:
    raw = os.environ.get("CLAUDE_BROWSE_EMBEDDING_RETRIES", "3").strip()
    try:
        return max(0, min(5, int(raw)))
    except (TypeError, ValueError):
        return 3


def _dense_embedding_max_chars() -> int:
    raw = os.environ.get("CLAUDE_BROWSE_EMBEDDING_MAX_CHARS", "24000").strip()
    try:
        return max(1000, int(raw))
    except (TypeError, ValueError):
        return 24000


def _dense_min_score() -> float:
    raw = os.environ.get("CLAUDE_BROWSE_DENSE_MIN_SCORE", "0.25").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.25


def _normalized_path_segments(path: str | None) -> list[str]:
    if not path:
        return []
    segments: list[str] = []
    for part in str(path).split("/"):
        cleaned = re.sub(r"[^a-z0-9]+", "", part.lower())
        if cleaned:
            segments.append(cleaned)
    return segments


def _query_wants_critique(plan: QueryPlan) -> bool:
    return any(term in _CRITIQUE_QUERY_TERMS for term in plan.normalized_terms)


def _query_wants_feedback(plan: QueryPlan) -> bool:
    return any(term in _FEEDBACK_QUERY_TERMS for term in plan.normalized_terms)


def _query_wants_performance_review(plan: QueryPlan) -> bool:
    return (
        any(term in _PERFORMANCE_QUERY_TERMS for term in plan.normalized_terms)
        and any(term not in _PERFORMANCE_QUERY_TERMS for term in plan.anchor_terms)
    )


def _semantic_anchor_terms(plan: QueryPlan) -> tuple[str, ...]:
    soft_terms = (
        _CRITIQUE_QUERY_TERMS
        | _FEEDBACK_QUERY_TERMS
        | _PERFORMANCE_QUERY_TERMS
    )
    anchors = tuple(
        term for term in plan.anchor_terms if term not in soft_terms
    )
    return anchors or plan.anchor_terms


def _semantic_intent_score(text: str, plan: QueryPlan) -> float:
    lowered = text.lower()
    score = 0.0
    if _query_wants_critique(plan):
        score += sum(
            weight
            for cue, weight in _CRITIQUE_CUE_WEIGHTS.items()
            if cue in lowered
        )
    if _query_wants_feedback(plan):
        score += sum(
            weight
            for cue, weight in _FEEDBACK_CUE_WEIGHTS.items()
            if cue in lowered
        )
    if _query_wants_performance_review(plan):
        score += sum(
            weight
            for cue, weight in _PERFORMANCE_REVIEW_CUE_WEIGHTS.items()
            if cue in lowered
        )
    return score


def _semantic_mismatch_penalty(text: str, plan: QueryPlan) -> float:
    lowered = text.lower()
    penalty = 0.0
    if _query_wants_performance_review(plan):
        if any(cue in lowered for cue in _PERFORMANCE_MARKETING_MISMATCH_CUES):
            penalty += 2.5
    return penalty


def _connect_sqlite(path: str, *, read_only: bool = False) -> sqlite3.Connection:
    timeout_s = SQLITE_BUSY_TIMEOUT_MS / 1000
    if read_only:
        uri_path = urllib.request.pathname2url(os.path.abspath(path))
        conn = sqlite3.connect(f"file:{uri_path}?mode=ro", timeout=timeout_s, uri=True)
    else:
        conn = sqlite3.connect(path, timeout=timeout_s)
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    return conn


def open_db(path: str = DB_PATH, *, read_only: bool = False) -> sqlite3.Connection:
    """Open or create the FTS index database."""
    if read_only:
        conn = _connect_sqlite(path, read_only=True)
        conn.execute("PRAGMA query_only = ON")
        return conn

    os.makedirs(os.path.dirname(path), exist_ok=True)
    if path == DB_PATH:
        _cleanup_legacy_cache()
    conn = _connect_sqlite(path)
    conn.execute("PRAGMA journal_mode=WAL")
    # WAL + NORMAL is structurally crash-safe (a kill can lose the last
    # transaction but cannot corrupt the file); FULL's per-commit fsync is
    # pointless for a derived cache. OFF is excluded — it permits real
    # corruption, which is the recurring symptom being fixed.
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA wal_autocheckpoint=1000")
    _init_schema(conn)
    return conn


def acquire_reindex_lock(
    db_path: str,
    *,
    block: bool = False,
    poll_interval: float = 1.0,
    timeout_s: float = REINDEX_WAIT_TIMEOUT_S,
    on_wait: Callable[[], None] | None = None,
) -> int | None:
    """Elect the single reindex writer for db_path.

    Returns an fd to hold for the duration of the reindex, or None when
    another process holds the lock (and, with block=True, the wait timed
    out). flock releases automatically on process death -- including
    SIGKILL -- so a crashed winner never leaves a stale lock behind.

    When the lockfile cannot be created or flock is unsupported on the
    filesystem, returns an fd (or -1) and the caller proceeds unguarded --
    exactly the pre-election behavior, never worse.
    """
    lock_path = db_path + REINDEX_LOCK_SUFFIX
    try:
        parent = os.path.dirname(lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return -1
    if fcntl is None:
        return fd
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                # flock unsupported here (some network filesystems):
                # proceed unguarded rather than refusing to index.
                return fd
            if not block or time.monotonic() >= deadline:
                os.close(fd)
                return None
            if on_wait is not None:
                on_wait()
            time.sleep(poll_interval)


def release_reindex_lock(fd: int | None) -> None:
    if fd is None or fd < 0:
        return
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
    try:
        os.close(fd)
    except OSError:
        pass


def _conn_db_path(conn: sqlite3.Connection) -> str:
    """File backing the connection's main database ('' for in-memory)."""
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list"):
            if name == "main":
                return file or ""
    except sqlite3.Error:
        pass
    return ""


_CORRUPTION_MESSAGE_MARKERS = (
    "malformed",  # SQLITE_CORRUPT: "database disk image is malformed"
    "not a database",  # SQLITE_NOTADB
    "disk image",
)


def is_corruption_error(exc: sqlite3.Error) -> bool:
    """True when the exception itself proves file-level corruption.

    Exception type alone cannot discriminate: live corruption has
    surfaced as IntegrityError ('UNIQUE constraint failed' from B-tree
    pages with out-of-order rowids), and an indexing bug can raise the
    same type on a healthy file. Result codes are authoritative where
    available (Python 3.11+); the message match is the 3.9/3.10
    fallback. A False here is not a clean bill of health -- callers
    still confirm with integrity_ok() before trusting the file.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and code & 0xFF in (11, 26):
        # SQLITE_CORRUPT / SQLITE_NOTADB primary result codes.
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _CORRUPTION_MESSAGE_MARKERS)


def integrity_ok(db_path: str = DB_PATH) -> bool:
    """Whether the index file passes SQLite's full integrity check.

    quick_check is not enough: it skips index-vs-table consistency,
    which is exactly where live corruption showed up (the
    semantic_postings autoindex). A missing or unopenable file counts
    as failed -- the caller's answer is 'rebuild' either way.
    """
    try:
        conn = _connect_sqlite(db_path, read_only=True)
    except sqlite3.Error:
        return False
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        return len(rows) == 1 and str(rows[0][0]).lower() == "ok"
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _cleanup_legacy_cache() -> None:
    """Reclaim the pre-per-host index files (exact known names only).

    The un-suffixed DB grew past 1 GB with a similarly sized WAL and
    quarantine copies; it is dead weight once the per-host path is live.
    """
    candidates = [
        _LEGACY_DB_PATH,
        _LEGACY_DB_PATH + "-wal",
        _LEGACY_DB_PATH + "-shm",
        *_glob.glob(_glob.escape(_LEGACY_DB_PATH) + ".corrupt-*"),
    ]
    for candidate in candidates:
        try:
            os.remove(candidate)
        except OSError:
            pass


def checkpoint_wal(conn: sqlite3.Connection) -> None:
    """Best-effort WAL truncation after a reindex. Never raises.

    Passive auto-checkpoints get pinned by concurrent readers (fzf helpers
    open per-keystroke read connections) and never shrink the file, which
    is how the WAL once grew to ~1 GB. TRUNCATE with a short budget lands
    between keystrokes on most launches; PASSIVE at least recycles frames.
    """
    try:
        conn.execute("PRAGMA busy_timeout = 2000")
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row and row[0] == 1:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass
    finally:
        try:
            conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        except sqlite3.Error:
            pass


def reset_db(path: str = DB_PATH) -> None:
    """Quarantine a corrupt index so the next open_db() starts fresh.

    The DB is a derived cache over session JSONL files, so recovery from
    corruption (observed live: B-tree rowids out of order surfacing as a
    spurious UNIQUE-constraint failure during reindex) is: move the bad
    file aside for forensics and rebuild from source. Never crash the
    tool over a cache.

    The -wal/-shm sidecars are quarantined by rename, not deleted: removing
    a live WAL from under another process's open connection is itself a
    corruption vector, and the renamed trio stays coherent for forensics.
    Callers must hold the reindex lock so two processes cannot both
    quarantine and mass-rebuild the same index.
    """
    quarantine = f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
    if os.path.exists(path):
        try:
            os.replace(path, quarantine)
        except OSError:
            os.remove(path)
    for suffix in ("-wal", "-shm"):
        sidecar = f"{path}{suffix}"
        if os.path.exists(sidecar):
            try:
                os.replace(sidecar, f"{quarantine}{suffix}")
            except OSError:
                try:
                    os.remove(sidecar)
                except OSError:
                    pass
    _prune_quarantines(path)


def _prune_quarantines(path: str) -> None:
    """Cap quarantined corrupt-index copies (each is a full-size DB).

    Keeps the newest QUARANTINE_KEEP generations, and even those only up to
    QUARANTINE_MAX_AGE_S -- forensic value decays fast and the copies cost
    gigabytes. A generation is the db plus its renamed -wal/-shm siblings.
    """
    prefix = f"{path}.corrupt-"
    entries = _glob.glob(_glob.escape(prefix) + "*")
    if not entries:
        return

    def generation(entry: str) -> str:
        stamp = entry[len(prefix):]
        for suffix in ("-wal", "-shm"):
            if stamp.endswith(suffix):
                stamp = stamp[: -len(suffix)]
        return stamp

    keep: set[str] = set()
    now = time.time()
    stamps = sorted({generation(entry) for entry in entries}, reverse=True)
    for idx, stamp in enumerate(stamps):
        if idx >= QUARANTINE_KEEP:
            break
        try:
            born = time.mktime(time.strptime(stamp, "%Y%m%d-%H%M%S"))
        except ValueError:
            continue
        if now - born <= QUARANTINE_MAX_AGE_S:
            keep.add(stamp)
    for entry in entries:
        if generation(entry) not in keep:
            try:
                os.remove(entry)
            except OSError:
                pass


def _init_schema(conn: sqlite3.Connection) -> None:
    """Create tables on first run; migrate (drop+recreate) on schema bump.

    The DB is pure cache, so a stale schema version just blows the tables
    away and the next reindex() rebuilds from JSONL. Cheaper than writing
    real ALTER TABLE migrations for what's effectively a derived index.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY
        );
        """
    )
    cur = conn.execute("SELECT version FROM schema_version LIMIT 1")
    row = cur.fetchone()
    existing_version = row[0] if row else None
    if existing_version is not None and existing_version not in (9, 10, SCHEMA_VERSION):
        conn.executescript(
            """
            DROP TABLE IF EXISTS sessions_fts;
            DROP TABLE IF EXISTS segments_fts;
            DROP TABLE IF EXISTS semantic_postings;
            DROP TABLE IF EXISTS semantic_terms;
            DROP TABLE IF EXISTS semantic_windows;
            DROP TABLE IF EXISTS dense_query_cache;
            DROP TABLE IF EXISTS dense_embeddings;
            DROP TABLE IF EXISTS segments;
            DROP TABLE IF EXISTS sessions;
            DELETE FROM schema_version;
            """
        )
        existing_version = None
        try:
            # Return the dropped pages to the filesystem: without this a
            # version bump leaves a full-size file of free pages behind.
            conn.execute("VACUUM")
        except sqlite3.Error:
            pass  # non-fatal: the space is reused, just not released

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            sid             TEXT PRIMARY KEY,
            path            TEXT NOT NULL UNIQUE,
            provider        TEXT NOT NULL DEFAULT 'claude',
            cwd             TEXT,
            timestamp       TEXT,
            last_timestamp  TEXT,
            title           TEXT,
            first_msg       TEXT,
            last_msg        TEXT,
            msg_count       INTEGER NOT NULL DEFAULT 0,
            mtime           REAL NOT NULL,
            source_mtime    REAL NOT NULL DEFAULT 0,
            content_mtime   REAL NOT NULL DEFAULT 0,
            source_size     INTEGER NOT NULL DEFAULT 0,
            coverage        TEXT NOT NULL DEFAULT 'complete',
            indexed_at      REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_mtime
            ON sessions(mtime DESC);
        CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
            sid UNINDEXED,
            cwd,
            title,
            first_msg,
            user_text,
            asst_text,
            boilerplate,
            tokenize='unicode61'
        );
        CREATE TABLE IF NOT EXISTS segments (
            rowid           INTEGER PRIMARY KEY AUTOINCREMENT,
            sid             TEXT NOT NULL,
            segment_idx     INTEGER NOT NULL,
            role            TEXT NOT NULL,
            timestamp       TEXT,
            text            TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_segments_sid
            ON segments(sid, segment_idx);
        CREATE INDEX IF NOT EXISTS idx_segments_timestamp
            ON segments(timestamp DESC);
        CREATE TABLE IF NOT EXISTS content_cursors (
            sid             TEXT PRIMARY KEY,
            path            TEXT NOT NULL,
            byte_offset     INTEGER NOT NULL,
            source_size     INTEGER NOT NULL,
            source_mtime    REAL NOT NULL,
            skip_record     INTEGER NOT NULL DEFAULT 0,
            lossy           INTEGER NOT NULL DEFAULT 0
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
            sid UNINDEXED,
            role UNINDEXED,
            segment_idx UNINDEXED,
            timestamp UNINDEXED,
            text,
            tokenize='unicode61'
        );
        CREATE TABLE IF NOT EXISTS semantic_windows (
            rowid           INTEGER PRIMARY KEY AUTOINCREMENT,
            sid             TEXT NOT NULL,
            window_idx      INTEGER NOT NULL,
            segment_idx     INTEGER NOT NULL,
            timestamp       TEXT,
            text            TEXT NOT NULL,
            norm            REAL NOT NULL DEFAULT 1.0,
            UNIQUE(sid, window_idx)
        );
        CREATE INDEX IF NOT EXISTS idx_semantic_windows_sid
            ON semantic_windows(sid);
        CREATE INDEX IF NOT EXISTS idx_semantic_windows_timestamp
            ON semantic_windows(timestamp DESC);
        CREATE TABLE IF NOT EXISTS semantic_postings (
            term_id         INTEGER NOT NULL,
            window_id       INTEGER NOT NULL,
            weight          REAL NOT NULL,
            PRIMARY KEY(term_id, window_id)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_semantic_postings_window
            ON semantic_postings(window_id);
        CREATE TABLE IF NOT EXISTS semantic_terms (
            term_id         INTEGER PRIMARY KEY,
            term            TEXT NOT NULL UNIQUE,
            df              INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS dense_embeddings (
            window_id       INTEGER PRIMARY KEY,
            sid             TEXT NOT NULL,
            model           TEXT NOT NULL,
            dimensions      INTEGER NOT NULL,
            content_hash    TEXT NOT NULL,
            vector          BLOB NOT NULL,
            norm            REAL NOT NULL,
            indexed_at      REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_dense_embeddings_sid
            ON dense_embeddings(sid);
        CREATE INDEX IF NOT EXISTS idx_dense_embeddings_config
            ON dense_embeddings(model, dimensions);
        CREATE TABLE IF NOT EXISTS dense_query_cache (
            cache_key       TEXT PRIMARY KEY,
            model           TEXT NOT NULL,
            dimensions      INTEGER NOT NULL,
            query           TEXT NOT NULL,
            vector          BLOB NOT NULL,
            norm            REAL NOT NULL,
            created_at      REAL NOT NULL
        );
        """
    )
    cursor_columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(content_cursors)")
    }
    if "skip_record" not in cursor_columns:
        conn.execute(
            "ALTER TABLE content_cursors ADD COLUMN skip_record INTEGER NOT NULL DEFAULT 0"
        )
    if "lossy" not in cursor_columns:
        conn.execute(
            "ALTER TABLE content_cursors ADD COLUMN lossy INTEGER NOT NULL DEFAULT 0"
        )
    if existing_version == 9:
        # v9 is structurally compatible. Preserve its potentially-gigabyte
        # FTS projection and add the manifest fields in-place; rebuilding it
        # would recreate the very multi-minute startup this migration fixes.
        conn.executescript(
            """
            ALTER TABLE sessions ADD COLUMN content_mtime REAL NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN source_size INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN coverage TEXT NOT NULL DEFAULT 'complete';
            ALTER TABLE sessions ADD COLUMN source_mtime REAL NOT NULL DEFAULT 0;
            UPDATE sessions SET content_mtime = mtime WHERE content_mtime = 0;
            UPDATE sessions SET source_mtime = mtime WHERE source_mtime = 0;
            UPDATE schema_version SET version = 11;
            """
        )
    elif existing_version == 10:
        conn.executescript(
            """
            ALTER TABLE sessions ADD COLUMN source_mtime REAL NOT NULL DEFAULT 0;
            UPDATE sessions SET source_mtime = mtime WHERE source_mtime = 0;
            UPDATE schema_version SET version = 11;
            """
        )
    elif existing_version is None:
        conn.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
    conn.commit()


def reindex(
    conn: sqlite3.Connection,
    *,
    block: bool = False,
    on_wait: Callable[[], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[int, int, int] | None:
    """Sync the index against on-disk session files.

    Exactly one process reindexes at a time: an flock on a sidecar
    lockfile (derived from the connection's database path) elects the
    writer. Losers return None immediately -- callers proceed on the
    existing index -- or, with block=True, wait for the winner and then
    reindex themselves (a fast no-op when the winner finished; a full
    takeover when it was killed, since flock dies with its process).

    Returns (added, updated, removed) counts, or None when the election
    was lost.
    """
    db_path = _conn_db_path(conn)
    lock_fd = -1
    if db_path:
        lock_fd = acquire_reindex_lock(db_path, block=block, on_wait=on_wait)
        if lock_fd is None:
            return None
    try:
        return _reindex_locked(conn, on_progress=on_progress)
    finally:
        release_reindex_lock(lock_fd)


def rebuild_from_scratch(
    db_path: str = DB_PATH,
) -> tuple[sqlite3.Connection, tuple[int, int, int] | None]:
    """Corruption recovery: quarantine + fresh open + reindex, under the lock.

    Holding the reindex lock across reset_db() is what prevents the
    observed feedback loop where two processes both diagnose corruption
    and both mass-rebuild. If another process is already rebuilding, wait
    for it and use whatever index it produced.
    """
    def _file_id(path: str) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    pre_id = _file_id(db_path)
    lock_fd = acquire_reindex_lock(db_path, block=True)
    if lock_fd is None:
        conn = open_db(db_path)
        return conn, None
    try:
        # If the file's identity changed while we waited, another process
        # already quarantined and rebuilt -- do not reset its fresh index.
        if pre_id is not None and _file_id(db_path) == pre_id:
            reset_db(db_path)
        conn = open_db(db_path)
        counts = _reindex_locked(conn)
        return conn, counts
    finally:
        release_reindex_lock(lock_fd)


def _reindex_locked(
    conn: sqlite3.Connection,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[int, int, int]:
    """The reindex body. Callers must hold the reindex lock (or be the
    sole process, e.g. tests on an in-memory/tmp database).

    on_progress(done, total) fires after each changed/new session is
    processed -- total counts only sessions that need real work, so a
    cold build reports against the full corpus and a steady-state
    refresh against the handful that changed.

    Stored (sid, mtime) pairs are fetched first and passed down to the
    providers, which stat-gate their work: an unchanged session file is
    never read or parsed, only stat()ed, and comes back as a stub record
    marked unchanged. Steady-state startup therefore really is a stat per
    file; only changed/new sessions pay the parse and the DB write.
    """
    _refresh_live_activity_locked(conn)
    _enrich_pending_codex_append_only(conn)
    existing: dict[str, tuple[str, float]] = {
        row[0]: (row[1], row[2])
        for row in conn.execute("SELECT path, sid, content_mtime FROM sessions")
    }

    all_records = list_index_records(known_sessions=existing)
    stub_paths = {r["path"] for r in all_records if r.get("unchanged")}
    records = _dedupe_records_by_session_id(
        [r for r in all_records if not r.get("unchanged")]
    )
    record_map: dict[str, dict] = {r["path"]: r for r in records}
    current_sids = {str(r.get("session_id") or "") for r in records}
    # Stubs carry no sid; their identity is whatever the index already has.
    current_sids |= {
        existing[path][0] for path in stub_paths if path in existing
    }
    # A just-committed manifest row is deliberately absent from the full
    # record stream until its body has been parsed; do not mistake that gap
    # for deletion in the same refresh transaction.
    current_sids |= {
        row[0] for row in conn.execute(
            "SELECT sid FROM sessions WHERE coverage IN ('pending', 'partial')"
        )
    }

    added = updated = removed = 0
    now = time.time()
    changes_since_commit = 0
    progress_total = len(record_map)
    progress_done = 0

    # Cold build (empty index): per-window df upserts would be millions of
    # random writes into an ever-growing semantic_terms B-tree -- an order
    # of magnitude slower than one GROUP BY over the finished postings.
    # Skip df tracking and let the _semantic_terms_missing bootstrap below
    # populate the table in a single pass. Steady state keeps exact
    # incremental deltas.
    bootstrap = not existing

    for path, record in record_map.items():
        prev = existing.get(path)
        if prev is None:
            if _index_record(conn, record, now, track_term_df=not bootstrap):
                added += 1
                changes_since_commit += 1
        elif abs(prev[1] - record["mtime"]) > 0.001:
            if _index_record(conn, record, now, track_term_df=not bootstrap):
                updated += 1
                changes_since_commit += 1
        if changes_since_commit >= 10:
            conn.commit()
            changes_since_commit = 0
        progress_done += 1
        if on_progress is not None:
            on_progress(progress_done, progress_total)

    for path, (sid, _) in existing.items():
        if path in stub_paths:
            continue
        if path not in record_map and sid not in current_sids:
            conn.execute("DELETE FROM sessions WHERE sid = ?", (sid,))
            conn.execute("DELETE FROM sessions_fts WHERE sid = ?", (sid,))
            _delete_segments_for_sid(conn, sid)
            removed += 1
            changes_since_commit += 1
        if changes_since_commit >= 10:
            conn.commit()
            changes_since_commit = 0

    if changes_since_commit:
        conn.commit()
    # The file may have grown while a large transcript was being parsed.  A
    # final bounded tail read prevents the full parse's older snapshot from
    # overwriting newer activity that arrived during that work.
    _refresh_live_activity_locked(conn)
    if added or updated or removed:
        # df counts are maintained incrementally alongside the postings;
        # only rows that decremented to zero need sweeping. Guarded by a
        # postings-reference check: bulk-mode placeholder rows carry df=0
        # but live term ids, and deleting those would orphan every
        # posting that references them.
        conn.execute(
            """
            DELETE FROM semantic_terms WHERE df <= 0 AND NOT EXISTS (
                SELECT 1 FROM semantic_postings p
                WHERE p.term_id = semantic_terms.term_id
            )
            """
        )
    if _semantic_terms_missing(conn):
        # Bootstrap / self-heal only: e.g. an index built before the
        # incremental df counters, or terms wiped by a partial recovery.
        _refresh_semantic_index(conn)
    if _dense_embeddings_enabled():
        _sync_dense_embeddings(conn)
    conn.commit()
    checkpoint_wal(conn)
    return (added, updated, removed)


def _refresh_live_activity_locked(conn: sqlite3.Connection) -> int:
    """Refresh recency from changed provider tails before full indexing.

    Full-text indexing an active transcript can take minutes.  Update the
    cheap, user-visible activity fields first so readers see current recency
    while the subsequent full parse is still in progress.  The caller holds
    the reindex writer lock, so this metadata update is atomic with the
    following index pass.
    """
    rows = conn.execute(
        """
        SELECT sid, path, last_timestamp, mtime
        FROM sessions
        WHERE provider = 'claude'
        """
    ).fetchall()
    changed = 0
    for sid, path, _last_timestamp, indexed_mtime in rows:
        try:
            current_mtime = os.path.getmtime(path)
        except OSError:
            continue
        if current_mtime <= float(indexed_mtime or 0):
            continue
        live_timestamp, live_mtime = claude_provider.get_live_activity(path)
        if live_mtime is None or live_mtime <= float(indexed_mtime or 0):
            continue
        if not live_timestamp:
            continue
        conn.execute(
            """
            UPDATE sessions
            SET last_timestamp = ?
            WHERE sid = ?
            """,
            (live_timestamp, sid),
        )
        changed += 1
    if changed:
        conn.commit()
    return changed + _refresh_codex_manifest_locked(conn)


def _refresh_codex_manifest_locked(conn: sqlite3.Connection) -> int:
    """Commit changed/new CodeX rows before any transcript-body parsing.

    ``content_mtime`` deliberately remains at the last complete parse.  The
    next content pass can therefore see that enrichment is required, while
    readers immediately receive a current, explicitly-pending manifest row.
    """
    known = {
        row[0]: (str(row[1]), float(row[2] or 0))
        for row in conn.execute(
            "SELECT path, sid, source_mtime FROM sessions WHERE provider = 'codex'"
        )
    }
    changed = 0
    for record in codex_provider.list_metadata_records(known):
        sid = str(record.get("session_id") or "")
        path = str(record.get("path") or "")
        if not sid or not path:
            continue
        sid_exists = conn.execute(
            "SELECT 1 FROM sessions WHERE sid = ?", (sid,)
        ).fetchone() is not None
        path_owner = conn.execute(
            "SELECT sid FROM sessions WHERE path = ?", (path,)
        ).fetchone()
        if path_owner is not None and str(path_owner[0]) != sid:
            stale_sid = str(path_owner[0])
            conn.execute("DELETE FROM sessions_fts WHERE sid = ?", (stale_sid,))
            _delete_segments_for_sid(conn, stale_sid)
            conn.execute("DELETE FROM content_cursors WHERE sid = ?", (stale_sid,))
            conn.execute("DELETE FROM sessions WHERE sid = ?", (stale_sid,))
        conn.execute(
            """
            INSERT INTO sessions (
                sid, path, provider, cwd, timestamp, last_timestamp, title,
                first_msg, last_msg, msg_count, mtime, source_mtime, content_mtime,
                source_size, coverage, indexed_at
            ) VALUES (?, ?, 'codex', ?, ?, ?, ?, ?, '', 0, ?, ?, 0, ?, 'pending', ?)
            ON CONFLICT(sid) DO UPDATE SET
                path = excluded.path,
                cwd = CASE WHEN excluded.cwd != '' THEN excluded.cwd ELSE sessions.cwd END,
                timestamp = COALESCE(excluded.timestamp, sessions.timestamp),
                last_timestamp = COALESCE(excluded.last_timestamp, sessions.last_timestamp),
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE sessions.title END,
                first_msg = CASE WHEN excluded.first_msg != '' THEN excluded.first_msg ELSE sessions.first_msg END,
                mtime = excluded.mtime,
                source_mtime = excluded.source_mtime,
                source_size = excluded.source_size,
                coverage = 'pending',
                indexed_at = excluded.indexed_at
            """,
            (
                sid, path, record.get("cwd"), record.get("timestamp"),
                record.get("last_timestamp"), record.get("name"),
                record.get("first_msg"), record.get("mtime"), record.get("mtime"),
                record.get("source_size", 0), time.time(),
            ),
        )
        source_size = int(record.get("source_size") or 0)
        if source_size > codex_provider._content_enrich_budget_bytes():
            conn.execute(
                """INSERT INTO content_cursors
                       (sid, path, byte_offset, source_size, source_mtime,
                        skip_record, lossy)
                   VALUES (?, ?, 0, ?, ?, 0, 0)
                   ON CONFLICT(sid) DO UPDATE SET
                       path = excluded.path,
                       byte_offset = CASE
                           WHEN content_cursors.path != excluded.path
                             OR content_cursors.byte_offset > excluded.source_size
                           THEN 0 ELSE content_cursors.byte_offset END,
                       source_size = excluded.source_size,
                       source_mtime = excluded.source_mtime,
                       skip_record = CASE
                           WHEN content_cursors.path != excluded.path
                             OR content_cursors.byte_offset > excluded.source_size
                           THEN 0 ELSE content_cursors.skip_record END,
                       lossy = CASE
                           WHEN content_cursors.path != excluded.path
                             OR content_cursors.byte_offset > excluded.source_size
                           THEN 0 ELSE content_cursors.lossy END""",
                (sid, path, source_size, float(record.get("mtime") or 0.0)),
            )
        # A new manifest row should support its opening-message search before
        # the full FTS body is ready. Existing full FTS rows stay intact.
        if not sid_exists and record.get("first_msg"):
            conn.execute(
                "INSERT INTO sessions_fts (sid, cwd, title, first_msg, user_text, asst_text, boilerplate) VALUES (?, ?, ?, ?, '', '', '')",
                (sid, str(record.get("cwd") or "").lower(), str(record.get("name") or "").lower(), str(record.get("first_msg") or "").lower()),
            )
        changed += 1
    if changed:
        conn.commit()
    return changed


def _enrich_pending_codex_append_only(conn: sqlite3.Connection) -> int:
    """Advance durable CodeX byte cursors without re-reading old content."""
    rows = conn.execute(
        """SELECT s.sid, s.path, s.last_timestamp, c.byte_offset, s.source_size,
                  c.skip_record, c.lossy
           FROM sessions s JOIN content_cursors c ON c.sid = s.sid
           WHERE s.provider = 'codex'
             AND s.coverage IN ('pending', 'partial')
             AND (c.byte_offset < s.source_size OR c.skip_record = 1)
           ORDER BY s.mtime DESC"""
    ).fetchall()
    changed = 0
    remaining_budget = codex_provider._content_enrich_budget_bytes()
    for sid, path, last_timestamp, offset, source_size, skip_record, was_lossy in rows:
        if remaining_budget <= 0:
            break
        (
            turns,
            next_offset,
            reset,
            bytes_read,
            next_skip_record,
            became_lossy,
        ) = codex_provider.load_session_turns_chunk(
            path,
            int(offset),
            max_bytes=remaining_budget,
            skip_record=bool(skip_record),
        )
        if reset:
            # Truncation invalidates the append-only projection. Restart this
            # session only; other fresh manifest rows remain usable.
            _delete_segments_for_sid(conn, sid)
            conn.execute(
                """UPDATE content_cursors
                   SET byte_offset=0, source_size=?, skip_record=0, lossy=0
                   WHERE sid=?""",
                (int(source_size or 0), sid),
            )
            conn.execute(
                "UPDATE sessions SET coverage='pending', content_mtime=0 WHERE sid=?",
                (sid,),
            )
            changed += 1
            continue
        remaining_budget -= bytes_read
        consumed = max(0, int(next_offset) - int(offset))
        if consumed == 0:
            continue
        previous = conn.execute(
            "SELECT role, text FROM segments WHERE sid=? ORDER BY segment_idx DESC LIMIT 1",
            (sid,),
        ).fetchone()
        if previous is not None and turns and tuple(previous) == turns[0]:
            turns = turns[1:]
        start_idx = conn.execute(
            "SELECT COALESCE(MAX(segment_idx), 0) FROM segments WHERE sid = ?", (sid,)
        ).fetchone()[0]
        for idx, (role, text) in enumerate(turns, int(start_idx) + 1):
            cur = conn.execute(
                "INSERT INTO segments (sid, segment_idx, role, timestamp, text) VALUES (?, ?, ?, ?, ?)",
                (sid, idx, role, last_timestamp, text),
            )
            conn.execute(
                "INSERT INTO segments_fts (rowid, sid, role, segment_idx, timestamp, text) VALUES (?, ?, ?, ?, ?, ?)",
                (cur.lastrowid, sid, role, idx, last_timestamp, text),
            )
        try:
            observed_size = os.path.getsize(path)
            observed_mtime = os.path.getmtime(path)
        except OSError:
            observed_size = int(source_size or next_offset)
            observed_mtime = 0.0
        complete = int(next_offset) >= observed_size and not next_skip_record
        is_lossy = bool(was_lossy) or became_lossy
        conn.execute(
            """UPDATE content_cursors
               SET byte_offset=?, source_size=?, source_mtime=?, skip_record=?, lossy=?
               WHERE sid=?""",
            (
                next_offset,
                observed_size,
                observed_mtime,
                int(next_skip_record),
                int(is_lossy),
                sid,
            ),
        )
        conn.execute(
            """UPDATE sessions
               SET coverage=?, content_mtime=CASE WHEN ? THEN mtime ELSE content_mtime END,
                   source_size=MAX(source_size, ?)
               WHERE sid=?""",
            (
                "partial" if is_lossy else ("complete" if complete else "pending"),
                complete,
                observed_size,
                sid,
            ),
        )
        _reindex_semantic_windows_from_segments(conn, sid)
        changed += 1
    if changed:
        conn.commit()
    return changed


def _dedupe_records_by_session_id(records: list[dict]) -> list[dict]:
    deduped: dict[str, dict] = {}
    for record in records:
        sid = str(record.get("session_id") or "")
        if not sid:
            continue
        current = deduped.get(sid)
        if current is None:
            deduped[sid] = record
            continue
        record_key = (
            _timestamp_sort_key(record.get("last_timestamp") or record.get("timestamp")),
            float(record.get("mtime") or 0.0),
        )
        current_key = (
            _timestamp_sort_key(current.get("last_timestamp") or current.get("timestamp")),
            float(current.get("mtime") or 0.0),
        )
        if record_key >= current_key:
            deduped[sid] = record
    return list(deduped.values())


def _index_record(
    conn: sqlite3.Connection, record: dict, now: float, *, track_term_df: bool = True
) -> bool:
    """Upsert one normalized session record into the index.

    Returns False if the record has no usable session data, so reindex() can
    skip counting it.
    """
    if not record or not record.get("session_id") or not record.get("first_msg"):
        return False

    sid = record["session_id"]
    fields = record["fields"]

    conn.execute(
        """
        INSERT INTO sessions (
            sid, path, provider, cwd, timestamp, last_timestamp, title,
            first_msg, last_msg, msg_count, mtime, source_mtime, content_mtime, source_size,
            coverage, indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'complete', ?)
        ON CONFLICT(sid) DO UPDATE SET
            path = excluded.path,
            provider = excluded.provider,
            cwd = excluded.cwd,
            timestamp = excluded.timestamp,
            last_timestamp = excluded.last_timestamp,
            title = excluded.title,
            first_msg = excluded.first_msg,
            last_msg = excluded.last_msg,
            msg_count = excluded.msg_count,
            mtime = excluded.mtime,
            source_mtime = excluded.source_mtime,
            content_mtime = excluded.content_mtime,
            source_size = excluded.source_size,
            coverage = 'complete',
            indexed_at = excluded.indexed_at
        """,
        (
            sid,
            record["path"],
            record.get("provider") or "claude",
            record.get("cwd"),
            record.get("timestamp"),
            record.get("last_timestamp"),
            record.get("name"),
            record.get("first_msg"),
            record.get("last_msg"),
            record.get("msg_count", 0),
            record["mtime"],
            record.get("source_mtime", record["mtime"]),
            record["mtime"],
            int(record.get("source_size") or 0),
            now,
        ),
    )
    conn.execute("DELETE FROM sessions_fts WHERE sid = ?", (sid,))
    conn.execute(
        """INSERT INTO sessions_fts
           (sid, cwd, title, first_msg, user_text, asst_text, boilerplate)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            sid,
            fields["cwd"],
            fields["title"],
            fields["first_msg"],
            fields["user_text"],
            fields["asst_text"],
            fields["boilerplate"],
        ),
    )
    _reindex_segments_for_record(conn, record, track_term_df=track_term_df)
    if record.get("provider") == "codex" and str(record.get("path") or ""):
        conn.execute(
            """INSERT INTO content_cursors
                   (sid, path, byte_offset, source_size, source_mtime,
                    skip_record, lossy)
               VALUES (?, ?, ?, ?, ?, 0, 0)
               ON CONFLICT(sid) DO UPDATE SET path=excluded.path, byte_offset=excluded.byte_offset,
                   source_size=excluded.source_size, source_mtime=excluded.source_mtime,
                   skip_record=0, lossy=0""",
            (sid, record["path"], int(record.get("source_size") or 0),
             int(record.get("source_size") or 0), float(record.get("source_mtime") or 0)),
        )
    return True


def normalize_query(query: str) -> str:
    """Translate a user query into FTS5 syntax.

    Each bare word becomes a quoted FTS5 token (so it's an exact-token match,
    never an operator), and double-quoted spans become FTS5 phrase clauses.
    Several bare words typed together collapse into one phrase clause (see
    QueryPlan.implicit_phrase); the search fallback chain relaxes that phrase
    to AND only when nothing contains it. Implicit AND between clauses is
    FTS5's default. Result for the four user-stated cases:

        runna           -> "runna"                (single token)
        runna sca2      -> "runna sca2"           (phrase: adjacent in order)
        "runna sca2"    -> "runna sca2"           (phrase, forced by quotes)
        runna "sca2 v3" -> "runna" "sca2 v3"      (token AND phrase)

    Bare uppercase AND/OR/NOT also get quoted, so they match literally rather
    than triggering FTS5 boolean operators. Power users who want booleans
    can quote the operands and write them themselves.
    """
    plan = build_query_plan(query)
    if plan.implicit_phrase:
        return _plan_fts_query(plan)
    parts: list[str] = []
    for text in significant_query_terms(query):
        text = text.strip()
        if not text:
            continue
        if (
            text.endswith("*")
            and " " not in text
            and len(text) > 1
            and text.count("*") == 1
        ):
            escaped = text[:-1].replace('"', '""')
            parts.append(f'"{escaped}"*')
        else:
            escaped = text.replace('"', '""')
            parts.append(f'"{escaped}"')
    return " ".join(parts)


def _terms_to_fts_query(
    terms: list[str],
    *,
    joiner: str = " ",
) -> str:
    parts: list[str] = []
    for text in terms:
        text = text.strip()
        if not text:
            continue
        if (
            text.endswith("*")
            and " " not in text
            and len(text) > 1
            and text.count("*") == 1
        ):
            escaped = text[:-1].replace('"', '""')
            parts.append(f'"{escaped}"*')
        else:
            escaped = text.replace('"', '""')
            parts.append(f'"{escaped}"')
    return joiner.join(parts)


def _plan_fts_query(plan: QueryPlan) -> str:
    """Strict FTS5 query for a plan.

    Bare words typed together (QueryPlan.implicit_phrase) are joined into one
    phrase clause so `runna sca2` means "runna sca2", not runna AND sca2.
    Every other plan is the plain AND of its terms.
    """
    terms = list(plan.fts_terms)
    if plan.implicit_phrase:
        phrase = plan.implicit_phrase_text or " ".join(terms)
        if len(phrase.split()) >= 2:
            return _terms_to_fts_query([phrase])
    return _terms_to_fts_query(terms)


def _implicit_phrase_relaxed_plan(plan: QueryPlan) -> QueryPlan | None:
    """Relax a bare-word phrase to AND over the same words after zero hits."""
    # The phrase can carry words that `fts_terms` drops (`click to focus`
    # keeps one anchor), so a single anchor is still a real relaxation.
    if not plan.implicit_phrase or not plan.fts_terms:
        return None
    if len(plan.fts_terms) < 2 and not plan.implicit_phrase_text:
        return None
    return replace(plan, implicit_phrase=False, implicit_phrase_text="")


def _unique_terms(*groups: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for group in groups:
        for term in group:
            if not term or term in seen:
                continue
            seen.add(term)
            ordered.append(term)
    return tuple(ordered)


def _highlight_context(text: str, highlight_terms: list[str] | tuple[str, ...]) -> str:
    clean = " ".join(text.split())
    matches = []
    for term in highlight_terms:
        spans = term_spans(clean, term)
        if spans:
            start, end = spans[0]
            matches.append((term, start, end))
    if not matches:
        return clean[:180]

    phrase_matches = [
        (_term, start, end)
        for _term, start, end in matches
        if " " in _term
    ]
    chosen = phrase_matches or matches
    highlight_set = {term for term, _start, _end in chosen}
    start = max(0, min(pos for _term, pos, _end in chosen) - 32)
    end = min(len(clean), max(pos for _term, _start, pos in chosen) + 80)
    excerpt = clean[start:end]
    if start > 0:
        excerpt = "…" + excerpt
    if end < len(clean):
        excerpt = excerpt + "…"
    for term in sorted(highlight_set, key=len, reverse=True):
        if " " in term:
            excerpt = re.sub(
                re.escape(term),
                lambda match: f"\x01{match.group(0)}\x02",
                excerpt,
                flags=re.IGNORECASE,
            )
        else:
            excerpt = re.sub(
                rf"(?<!\w){re.escape(term)}(?!\w)",
                lambda match: f"\x01{match.group(0)}\x02",
                excerpt,
                flags=re.IGNORECASE,
            )
    return excerpt


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _exact_identifier_terms(query: str) -> tuple[str, ...]:
    terms: list[str] = []
    clickup_task_ids = [
        match.group(1).lower() for match in _CLICKUP_TASK_URL_RE.finditer(query)
    ]
    if clickup_task_ids:
        return _unique_terms(tuple(f"clickup-task:{task_id}" for task_id in clickup_task_ids))
    for match in _EXACT_URL_RE.finditer(query):
        url = match.group(0).rstrip(".,;:)]}")
        terms.append(url.lower())
        base_url = url.split("?", 1)[0].rstrip("/")
        if base_url and base_url != url:
            terms.append(base_url.lower())
    for match in _EXACT_ID_RE.finditer(query.lower()):
        raw = match.group(0).strip("_-")
        compact = raw.replace("-", "").replace("_", "")
        if len(compact) >= 16 and any(ch.isdigit() for ch in compact):
            terms.append(raw)
            if compact != raw:
                terms.append(compact)
    return _unique_terms(tuple(terms))


def _exact_segment_context(
    conn: sqlite3.Connection,
    sid: str,
    terms: tuple[str, ...],
) -> tuple[str, str | None, int | None]:
    for term in terms:
        search_term = term.removeprefix("clickup-task:")
        pattern = f"%{_escape_like(search_term.lower())}%"
        row = conn.execute(
            """
            SELECT text, timestamp, segment_idx
            FROM segments
            WHERE sid = ? AND lower(text) LIKE ? ESCAPE '\\'
            ORDER BY segment_idx
            LIMIT 1
            """,
            (sid, pattern),
        ).fetchone()
        if row:
            context = _highlight_context(str(row[0] or ""), (search_term,))
            return (context, row[1], row[2])
    return ("", None, None)


def _exact_identifier_results(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    *,
    cwd_filter: str | None = None,
) -> list[dict]:
    terms = _exact_identifier_terms(query)
    if not terms:
        return []

    haystack = """
        lower(
            coalesce(s.cwd, '') || ' ' ||
            coalesce(s.title, '') || ' ' ||
            coalesce(s.first_msg, '') || ' ' ||
            coalesce(s.last_msg, '') || ' ' ||
            coalesce(sessions_fts.cwd, '') || ' ' ||
            coalesce(sessions_fts.title, '') || ' ' ||
            coalesce(sessions_fts.first_msg, '') || ' ' ||
            coalesce(sessions_fts.user_text, '') || ' ' ||
            coalesce(sessions_fts.asst_text, '')
        )
    """
    clauses: list[str] = []
    params: list[str] = []
    for term in terms:
        if term.startswith("clickup-task:"):
            path = f"/t/{term.removeprefix('clickup-task:')}"
            after_id = len(path) + 1
            # ClickUp task IDs are often short (for example, 9 characters),
            # so they cannot use the generic long-ID substring matcher. Match
            # a `/t/<task-id>` path segment and check the following character
            # so an ID prefix cannot select another task.
            path_pattern = f"%{_escape_like(path)}%"
            boundary = (
                "substr({source}, instr({source}, ?) + ?, 1) "
                "NOT GLOB '[a-z0-9_-]'"
            )
            session_path_clause = (
                f"({haystack} LIKE ? ESCAPE '\\' AND "
                + boundary.format(source=haystack)
                + ")"
            )
            segment_path_clause = (
                "EXISTS (SELECT 1 FROM segments g WHERE g.sid = s.sid "
                "AND lower(g.text) LIKE ? ESCAPE '\\' AND "
                + boundary.format(source="lower(g.text)")
                + ")"
            )
            clauses.append(f"({session_path_clause} OR {segment_path_clause})")
            params.extend((path_pattern, path, after_id, path_pattern, path, after_id))
        else:
            clauses.append(f"{haystack} LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(term)}%")
    scope, scope_params = _folder_sid_clause("s.sid", cwd_filter)
    where = " OR ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT s.sid, s.path, s.provider, s.cwd, s.timestamp, s.last_timestamp,
               s.title, s.first_msg, s.last_msg, s.msg_count, s.mtime,
               '' AS context
        FROM sessions_fts
        JOIN sessions s ON s.sid = sessions_fts.sid
        WHERE ({where}) {scope}
        ORDER BY s.last_timestamp DESC, s.mtime DESC
        LIMIT ?
        """,
        [*params, *scope_params, limit],
    ).fetchall()

    results: list[dict] = []
    for row in rows:
        item = _row_to_dict(row)
        context, timestamp, segment_idx = _exact_segment_context(
            conn,
            str(item["session_id"]),
            terms,
        )
        if context:
            item["context"] = context
            item["match_context"] = context
        item["match_timestamp"] = timestamp or item.get("last_timestamp")
        if segment_idx is not None:
            item["match_segment_idx"] = segment_idx
        item["exact_identifier_match"] = ", ".join(
            term.removeprefix("clickup-task:") for term in terms
        )
        item["_exact_identifier_score"] = 50.0
        item["_bm25"] = 0.0
        results.append(item)
    return results


def _semantic_tokens(text: str) -> list[str]:
    normalized = text.lower().replace("’", "'").replace("-", "")
    tokens: list[str] = []
    for match in _SEMANTIC_TOKEN_RE.finditer(normalized):
        token = match.group(0).replace("'", "")
        if len(token) >= 3 or any(ch.isdigit() for ch in token):
            tokens.append(token)
    return tokens


def _semantic_features(text: str, *, max_features: int = _SEMANTIC_MAX_FEATURES) -> dict[str, float]:
    tokens = _semantic_tokens(text)
    if not tokens:
        return {}

    counts: Counter[str] = Counter()
    for token in tokens:
        counts[f"tok:{token}"] += 1.0 + min(len(token), 12) / 12.0
        if len(token) >= 6:
            for idx in range(0, len(token) - 3):
                counts[f"chr:{token[idx:idx + 4]}"] += 0.25
    for left, right in zip(tokens, tokens[1:]):
        if left != right:
            counts[f"big:{left} {right}"] += 1.5

    weighted = {
        term: math.log1p(weight)
        for term, weight in counts.items()
        if weight > 0.0
    }
    if len(weighted) <= max_features:
        return weighted
    ranked = sorted(weighted.items(), key=lambda item: (-item[1], item[0]))
    return dict(ranked[:max_features])


def _semantic_idf(total_windows: int, df: int) -> float:
    return math.log((total_windows + 1.0) / (df + 1.0)) + 1.0


def _term_document_frequency(conn: sqlite3.Connection, term: str) -> tuple[int, int]:
    token = term.strip(".*").lower()
    if not token or " " in token:
        return (0, 0)

    total_windows = conn.execute(
        "SELECT COUNT(*) FROM semantic_windows"
    ).fetchone()[0]
    if total_windows:
        row = conn.execute(
            "SELECT df FROM semantic_terms WHERE term = ?",
            (f"tok:{token}",),
        ).fetchone()
        if row:
            return (int(row[0]), int(total_windows))

    total_sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    if not total_sessions:
        return (0, 0)
    fts_query = _terms_to_fts_query([token])
    if not fts_query:
        return (0, int(total_sessions))
    try:
        df = conn.execute(
            "SELECT COUNT(*) FROM sessions_fts WHERE sessions_fts MATCH ?",
            (fts_query,),
        ).fetchone()[0]
    except sqlite3.OperationalError:
        df = 0
    return (int(df), int(total_sessions))


def _discriminative_query_plan(
    conn: sqlite3.Connection,
    plan: QueryPlan,
) -> QueryPlan:
    if not plan.descriptive or len(plan.fts_terms) <= 2:
        return plan

    scored: list[tuple[float, int, str]] = []
    for idx, term in enumerate(plan.fts_terms):
        token = term.strip(".*").lower()
        if not token or " " in token or term.endswith("*"):
            continue
        df, total = _term_document_frequency(conn, token)
        if df <= 0 or total <= 0:
            continue
        length_weight = (max(min(len(token), 16), 1) / 4.0) ** 2
        specificity = _semantic_idf(total, df) * length_weight
        scored.append((specificity, idx, term))

    if len(scored) < 2:
        return plan

    ranked = sorted(scored, key=lambda item: (-item[0], item[1]))
    best = ranked[0][0]
    selected = [item for item in ranked if item[0] >= best * 0.55]
    if len(selected) < 2:
        selected = ranked[:2]
    selected = selected[:3]
    keep_indices = {idx for _score, idx, _term in selected}
    terms = tuple(
        term for idx, term in enumerate(plan.fts_terms) if idx in keep_indices
    )
    if len(terms) >= len(plan.fts_terms):
        return plan

    exact_phrase_terms = list(plan.exact_phrase_terms)
    if len(terms) == 2:
        implicit_phrase = " ".join(
            term for term in terms if " " not in term and not term.endswith("*")
        ).strip()
        if implicit_phrase and len(implicit_phrase.split()) == 2:
            exact_phrase_terms.append(implicit_phrase)

    return replace(
        plan,
        fts_terms=terms,
        anchor_terms=terms,
        exact_phrase_terms=_unique_terms(tuple(exact_phrase_terms)),
        highlight_terms=_unique_terms(
            tuple(exact_phrase_terms),
            terms,
            plan.highlight_terms,
        ),
    )


def _phrase_fallback_plan(plan: QueryPlan) -> QueryPlan | None:
    """Relax a strict quoted phrase into its meaningful words after zero hits."""
    if len(plan.phrase_fallback_terms) < 2:
        return None
    if plan.phrase_fallback_terms == plan.fts_terms:
        return None
    fallback_phrase = " ".join(plan.phrase_fallback_terms)
    return replace(
        plan,
        fts_terms=plan.phrase_fallback_terms,
        anchor_terms=plan.phrase_fallback_terms,
        exact_phrase_terms=(fallback_phrase,),
        highlight_terms=_unique_terms(
            plan.exact_phrase_terms,
            (fallback_phrase,),
            plan.phrase_fallback_terms,
            plan.highlight_terms,
        ),
    )


def _mark_phrase_fallback(rows: list[dict], plan: QueryPlan) -> list[dict]:
    if not rows:
        return rows
    phrase = ", ".join(plan.exact_phrase_terms)
    terms = ", ".join(plan.phrase_fallback_terms)
    for row in rows:
        row["phrase_fallback"] = True
        row["phrase_fallback_from"] = phrase
        row["phrase_fallback_terms"] = terms
    return rows


def _prefix_fallback_plan(plan: QueryPlan) -> QueryPlan | None:
    """Relax the last concrete token to a prefix after strict zero hits."""
    terms = list(plan.fts_terms)
    if not terms:
        return None
    if len(terms) == 1 and " " in terms[0]:
        phrase_terms = list(plan.phrase_fallback_terms)
        if len(phrase_terms) >= 2:
            for idx in range(len(phrase_terms) - 1, -1, -1):
                term = phrase_terms[idx]
                if term.endswith("*") or len(term.strip(".*")) < 3:
                    continue
                prefix_terms = phrase_terms.copy()
                prefix_terms[idx] = f"{term}*"
                return replace(
                    plan,
                    fts_terms=tuple(prefix_terms),
                    anchor_terms=tuple(prefix_terms),
                    exact_phrase_terms=(),
                    highlight_terms=_unique_terms(
                        tuple(prefix_terms),
                        plan.highlight_terms,
                    ),
                )
    for idx in range(len(terms) - 1, -1, -1):
        term = terms[idx]
        if " " in term or term.endswith("*"):
            continue
        if len(term.strip(".*")) < 3:
            continue
        prefix_terms = terms.copy()
        prefix_terms[idx] = f"{term}*"
        return replace(
            plan,
            fts_terms=tuple(prefix_terms),
            anchor_terms=tuple(prefix_terms),
            exact_phrase_terms=(),
            highlight_terms=_unique_terms(tuple(prefix_terms), plan.highlight_terms),
        )
    return None


def _retokenize_fallback_plan(plan: QueryPlan, raw_query: str) -> QueryPlan | None:
    """Split punctuation-glued tokens after strict zero hits.

    Terminal queries like `op(the bounty coin)` tokenize to `op(the`, which
    no transcript matches even though every word exists in the corpus.
    Re-plan the query with punctuation as whitespace.
    """
    if '"' in raw_query:
        return None
    cleaned = " ".join(
        part for part in re.split(r"[^0-9A-Za-z]+", raw_query) if part
    )
    if not cleaned or cleaned.lower() == raw_query.strip().lower():
        return None
    new_plan = build_query_plan(cleaned)
    if not new_plan.fts_terms:
        return None
    if tuple(new_plan.fts_terms) == tuple(plan.fts_terms):
        return None
    return new_plan


def _mark_retokenize_fallback(
    rows: list[dict],
    strict_plan: QueryPlan,
    fallback_plan: QueryPlan,
) -> list[dict]:
    if not rows:
        return rows
    for row in rows:
        row["retokenize_fallback"] = True
        row["retokenize_fallback_from"] = ", ".join(strict_plan.fts_terms)
        row["retokenize_fallback_terms"] = ", ".join(fallback_plan.fts_terms)
    return rows


_SUFFIX_TRIM_MAX_STEPS = 6
_SUFFIX_TRIM_MIN_PREFIX = 3


def _suffix_trim_fallback_plan(
    conn: sqlite3.Connection, plan: QueryPlan
) -> QueryPlan | None:
    """Trim an over-typed last token to its longest productive prefix.

    `tiktoker` matches nothing and neither does `tiktoker*`;
    _prefix_fallback_plan can only append `*`, never shorten. Trim the last
    concrete term one character at a time (bounded) and return the first
    prefix query the index answers with any hit. Zero-result path only, so
    this can never displace a strict match.
    """
    terms = list(plan.fts_terms)
    for idx in range(len(terms) - 1, -1, -1):
        term = terms[idx]
        if " " in term or term.endswith("*"):
            continue
        core = term.strip(".*")
        if len(core) <= _SUFFIX_TRIM_MIN_PREFIX:
            continue
        floor = max(_SUFFIX_TRIM_MIN_PREFIX, len(core) - _SUFFIX_TRIM_MAX_STEPS)
        for cut in range(len(core) - 1, floor - 1, -1):
            probe_terms = terms.copy()
            probe_terms[idx] = f"{core[:cut]}*"
            probe_query = _terms_to_fts_query(probe_terms)
            if not probe_query:
                continue
            try:
                hit = conn.execute(
                    "SELECT 1 FROM sessions_fts WHERE sessions_fts MATCH ? LIMIT 1",
                    (probe_query,),
                ).fetchone()
            except sqlite3.OperationalError:
                continue
            if not hit:
                continue
            return replace(
                plan,
                fts_terms=tuple(probe_terms),
                anchor_terms=tuple(probe_terms),
                exact_phrase_terms=(),
                highlight_terms=_unique_terms(
                    tuple(probe_terms), plan.highlight_terms
                ),
            )
        # Only the last concrete term is a plausible over-type; stop there.
        return None
    return None


def _has_unclosed_quote(query: str) -> bool:
    return query.count('"') % 2 == 1


def _prefix_completion_score(row: dict, plan: QueryPlan) -> float:
    """Prefer real completions for a prefix fallback over exact short tokens."""
    if not any(term.endswith("*") for term in plan.fts_terms):
        return 0.0
    haystack = " ".join(
        str(row.get(key) or "")
        for key in ("context", "first_msg", "last_msg", "name")
    ).replace("\x01", "").replace("\x02", "")
    tokens = [
        match.group(0).replace("'", "").lower()
        for match in _SEMANTIC_TOKEN_RE.finditer(haystack.lower())
    ]
    if not tokens:
        return 0.0

    score = 0.0
    for idx, term in enumerate(plan.fts_terms):
        if not term.endswith("*"):
            continue
        prefix = term[:-1].strip(".*").lower()
        if len(prefix) < 3:
            continue
        anchors = [
            prior.strip(".*").lower()
            for prior in plan.fts_terms[:idx]
            if prior and " " not in prior and not prior.endswith("*")
        ][-3:]
        if not anchors:
            if any(token.startswith(prefix) and len(token) > len(prefix) for token in tokens):
                score += 2.0
            continue

        for start in range(len(tokens)):
            cursor = start
            for anchor in anchors:
                found = None
                for pos in range(cursor, min(len(tokens), cursor + 8)):
                    if tokens[pos] == anchor:
                        found = pos
                        break
                if found is None:
                    break
                cursor = found + 1
            else:
                for pos in range(cursor, min(len(tokens), cursor + 8)):
                    if not tokens[pos].startswith(prefix):
                        continue
                    if len(tokens[pos]) > len(prefix):
                        score += 2.0
                    # Only the local phrase slot counts. A later unrelated
                    # completion should not rescue an exact short-token hit.
                    return score
    return score


def _mark_prefix_fallback(
    rows: list[dict],
    strict_plan: QueryPlan,
    fallback_plan: QueryPlan,
) -> list[dict]:
    if not rows:
        return rows
    for row in rows:
        row["prefix_fallback"] = True
        row["prefix_fallback_from"] = ", ".join(strict_plan.fts_terms)
        row["prefix_fallback_terms"] = ", ".join(fallback_plan.fts_terms)
    return rows


def _parse_iso_timestamp(ts_str: str | None) -> datetime | None:
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except Exception:
        return None


def _timestamp_sort_key(ts_str: str | None) -> float:
    dt = _parse_iso_timestamp(ts_str)
    if dt is None:
        return 0.0
    return dt.timestamp()


def _interpolate_turn_timestamps(
    start_ts: str | None,
    end_ts: str | None,
    count: int,
) -> list[str]:
    if count <= 0:
        return []

    start_dt = _parse_iso_timestamp(start_ts)
    end_dt = _parse_iso_timestamp(end_ts) or start_dt

    if start_dt is None and end_dt is None:
        return [""] * count
    if start_dt is None:
        start_dt = end_dt
    if end_dt is None:
        end_dt = start_dt
    if start_dt is None or end_dt is None:
        return [""] * count

    if count == 1 or end_dt <= start_dt:
        stamp = end_dt.isoformat().replace("+00:00", "Z")
        return [stamp] * count

    span_seconds = (end_dt - start_dt).total_seconds()
    timestamps: list[str] = []
    for idx in range(count):
        frac = idx / (count - 1)
        dt = start_dt + (end_dt - start_dt) * frac
        if span_seconds <= 0:
            dt = end_dt
        timestamps.append(dt.isoformat().replace("+00:00", "Z"))
    return timestamps


def _delete_segments_for_sid(conn: sqlite3.Connection, sid: str) -> None:
    rowids = [
        row[0]
        for row in conn.execute(
            "SELECT rowid FROM segments WHERE sid = ?",
            (sid,),
        ).fetchall()
    ]
    if rowids:
        placeholders = ",".join("?" for _ in rowids)
        conn.execute(
            f"DELETE FROM segments_fts WHERE rowid IN ({placeholders})",
            rowids,
        )
    conn.execute("DELETE FROM segments WHERE sid = ?", (sid,))
    _delete_semantic_windows_for_sid(conn, sid)


def _delete_semantic_windows_for_sid(conn: sqlite3.Connection, sid: str) -> None:
    rowids = [
        row[0]
        for row in conn.execute(
            "SELECT rowid FROM semantic_windows WHERE sid = ?",
            (sid,),
        ).fetchall()
    ]
    if rowids:
        placeholders = ",".join("?" for _ in rowids)
        # Each posting row is exactly one df unit (PK is (term_id,
        # window_id)), so decrementing by the per-term posting count keeps
        # semantic_terms exact without the whole-corpus rebuild. Same
        # transaction as the posting deletes, so a mid-write kill can't
        # split them.
        for term_id, count in conn.execute(
            f"SELECT term_id, COUNT(*) FROM semantic_postings "
            f"WHERE window_id IN ({placeholders}) GROUP BY term_id",
            rowids,
        ).fetchall():
            conn.execute(
                "UPDATE semantic_terms SET df = df - ? WHERE term_id = ?",
                (count, term_id),
            )
        conn.execute(
            f"DELETE FROM semantic_postings WHERE window_id IN ({placeholders})",
            rowids,
        )
        conn.execute(
            f"DELETE FROM dense_embeddings WHERE window_id IN ({placeholders})",
            rowids,
        )
    conn.execute("DELETE FROM semantic_windows WHERE sid = ?", (sid,))


def _reindex_semantic_windows_from_segments(
    conn: sqlite3.Connection,
    sid: str,
    *,
    track_term_df: bool = True,
) -> None:
    _delete_semantic_windows_for_sid(conn, sid)
    rows = conn.execute(
        """
        SELECT segment_idx, timestamp, text
        FROM segments
        WHERE sid = ?
        ORDER BY segment_idx
        """,
        (sid,),
    ).fetchall()
    if not rows:
        return

    for pos, (segment_idx, timestamp, _text) in enumerate(rows):
        start = max(0, pos - _SEMANTIC_WINDOW_RADIUS)
        end = min(len(rows), pos + _SEMANTIC_WINDOW_RADIUS + 1)
        window_text = " ".join(str(row[2] or "") for row in rows[start:end]).strip()
        features = _semantic_features(window_text)
        if not features:
            continue
        cur = conn.execute(
            """
            INSERT INTO semantic_windows (
                sid, window_idx, segment_idx, timestamp, text, norm
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                pos + 1,
                segment_idx,
                timestamp,
                window_text,
                max(
                    math.sqrt(
                        sum(weight * weight for weight in features.values())
                    ),
                    1e-9,
                ),
            ),
        )
        window_id = cur.lastrowid
        terms = list(features)
        if track_term_df:
            conn.executemany(
                """
                INSERT INTO semantic_terms (term, df) VALUES (?, 1)
                ON CONFLICT(term) DO UPDATE SET df = df + 1
                """,
                [(term,) for term in terms],
            )
        else:
            # Bulk build: postings still need term ids, so the rows are
            # created here with df left at 0 for the single-pass
            # bootstrap in _refresh_semantic_index.
            conn.executemany(
                """
                INSERT INTO semantic_terms (term, df) VALUES (?, 0)
                ON CONFLICT(term) DO NOTHING
                """,
                [(term,) for term in terms],
            )
        term_placeholders = ",".join("?" for _ in terms)
        term_ids = dict(
            conn.execute(
                f"SELECT term, term_id FROM semantic_terms "
                f"WHERE term IN ({term_placeholders})",
                terms,
            ).fetchall()
        )
        conn.executemany(
            """
            INSERT INTO semantic_postings (term_id, window_id, weight)
            VALUES (?, ?, ?)
            """,
            [
                (term_ids[term], window_id, weight)
                for term, weight in features.items()
            ],
        )


def _refresh_semantic_index(conn: sqlite3.Connection) -> None:
    # Recompute df in place: term ids are referenced by postings, so the
    # rows must survive (a DELETE + reinsert would renumber them).
    conn.execute(
        """
        UPDATE semantic_terms SET df = (
            SELECT COUNT(*) FROM semantic_postings p
            WHERE p.term_id = semantic_terms.term_id
        )
        """
    )
    # df just came straight from postings, so df <= 0 provably means no
    # postings reference the row.
    conn.execute("DELETE FROM semantic_terms WHERE df <= 0")


def _semantic_terms_missing(conn: sqlite3.Connection) -> bool:
    windows = conn.execute("SELECT COUNT(*) FROM semantic_windows").fetchone()[0]
    if not windows:
        return False
    # Bulk builds insert term rows with df=0 (they only need the ids), so
    # 'missing' means no term has a real count yet -- not just an empty
    # table.
    row = conn.execute(
        "SELECT 1 FROM semantic_terms WHERE df > 0 LIMIT 1"
    ).fetchone()
    return row is None


def _reindex_segments_for_record(
    conn: sqlite3.Connection,
    record: dict,
    *,
    track_term_df: bool = True,
) -> None:
    sid = str(record["session_id"])
    _delete_segments_for_sid(conn, sid)

    provider = str(record.get("provider") or "claude")
    path = str(record.get("path") or "")
    turns = get_provider(provider).transcript_turns(path, sid)
    if not turns:
        return

    timestamps = _interpolate_turn_timestamps(
        record.get("timestamp"),
        record.get("last_timestamp") or record.get("timestamp"),
        len(turns),
    )

    for idx, ((role, text), ts) in enumerate(zip(turns, timestamps), 1):
        cur = conn.execute(
            """
            INSERT INTO segments (sid, segment_idx, role, timestamp, text)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sid, idx, role, ts, text),
        )
        rowid = cur.lastrowid
        conn.execute(
            """
            INSERT INTO segments_fts (rowid, sid, role, segment_idx, timestamp, text)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (rowid, sid, role, idx, ts, text),
        )
    _reindex_semantic_windows_from_segments(conn, sid, track_term_df=track_term_df)


def _semantic_query_features(
    conn: sqlite3.Connection,
    query: str,
) -> tuple[list[tuple[int, float]], float]:
    """Resolve query text to weighted (term_id, weight) features.

    Terms unknown to the corpus are dropped here; the ids join directly
    against semantic_postings.term_id.
    """
    raw_features = _semantic_features(
        query,
        max_features=_SEMANTIC_QUERY_MAX_FEATURES,
    )
    if not raw_features:
        return ([], 0.0)

    total_windows = conn.execute(
        "SELECT COUNT(*) FROM semantic_windows"
    ).fetchone()[0]
    if not total_windows:
        return ([], 0.0)

    scored: list[tuple[str, float]] = []
    norm_sq = 0.0
    for term, raw_weight in raw_features.items():
        row = conn.execute(
            "SELECT term_id, df FROM semantic_terms WHERE term = ?",
            (term,),
        ).fetchone()
        if not row:
            continue
        idf = _semantic_idf(int(total_windows), int(row[1]))
        weight = raw_weight * idf * idf
        scored.append((int(row[0]), weight))
        norm_sq += weight * weight

    if not scored:
        return ([], 0.0)
    scored.sort(key=lambda item: (-item[1], item[0]))
    scored = scored[:_SEMANTIC_QUERY_MAX_FEATURES]
    norm = math.sqrt(sum(weight * weight for _term, weight in scored))
    return (scored, max(norm, 1e-9))


def _semantic_window_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    plan: QueryPlan,
    sids: list[str] | None = None,
    cwd_filter: str | None = None,
    limit: int = 200,
) -> dict[str, dict[str, object]]:
    if not plan.descriptive:
        return {}

    semantic_query = " ".join(plan.fts_terms) if len(plan.fts_terms) >= 2 else query
    query_features, query_norm = _semantic_query_features(conn, semantic_query)
    if not query_features:
        return {}

    values_sql = ", ".join(["(?, ?)"] * len(query_features))
    feature_params: list[object] = []
    for term_id, weight in query_features:
        feature_params.extend([term_id, weight])

    where = ["w.norm > 0"]
    sid_params: list[object] = []
    scope, scope_params = _folder_sid_clause("w.sid", cwd_filter)
    if sids:
        placeholders = ",".join("?" for _ in sids)
        where.append(f"w.sid IN ({placeholders})")
        sid_params.extend(sids)
    sid_params.extend(scope_params)

    score_expr = "dot / (norm * ?)"
    sql = f"""
        WITH q(term_id, qw) AS (
            VALUES {values_sql}
        ),
        scored AS (
            SELECT w.sid,
                   w.segment_idx,
                   w.timestamp,
                   w.text,
                   w.norm,
                   SUM(p.weight * q.qw) AS dot,
                   COUNT(*) AS overlap_count
            FROM q
            JOIN semantic_postings p ON p.term_id = q.term_id
            JOIN semantic_windows w ON w.rowid = p.window_id
            WHERE {' AND '.join(where)} {scope}
            GROUP BY w.rowid
        )
        SELECT sid, segment_idx, timestamp, text, overlap_count,
               {score_expr} AS score
        FROM scored
        WHERE {score_expr} >= ?
        ORDER BY score DESC, overlap_count DESC, segment_idx DESC
        LIMIT ?
    """
    params = [
        *feature_params,
        *sid_params,
        query_norm,
        query_norm,
        _SEMANTIC_MIN_SCORE,
        limit,
    ]
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return {}

    matches: dict[str, dict[str, object]] = {}
    highlight_terms = list(plan.highlight_terms or plan.fts_terms)
    anchors = list(_semantic_anchor_terms(plan))
    for sid, segment_idx, timestamp, text, overlap_count, score in rows:
        sid = str(sid)
        if sid in matches:
            continue
        text_str = str(text or "")
        term_count = sum(1 for term in anchors if term_spans(text_str, term))
        matches[sid] = {
            "match_segment_idx": segment_idx,
            "match_timestamp": timestamp,
            "match_context": _highlight_context(text_str, highlight_terms),
            "match_term_count": term_count,
            "match_phrase_score": 0.0,
            "match_density": float(score or 0.0),
            "match_compactness": float(score or 0.0),
            "match_conversation_score": 1.0,
            "match_lifecycle_score": 0.0,
            "match_intent_score": 0.0,
            "match_mismatch_penalty": 0.0,
            "match_semantic_score": float(score or 0.0),
            "match_semantic_overlap": int(overlap_count or 0),
            "match_source": "semantic",
            "_match_bm25": 0.0,
            "_assistant_bonus": 0,
        }
    return matches


def _dense_embedding_input(text: str) -> str:
    clean = " ".join(str(text or "").split())
    max_chars = _dense_embedding_max_chars()
    if len(clean) > max_chars:
        return clean[:max_chars]
    return clean


def _dense_content_hash(text: str) -> str:
    return hashlib.sha256(_dense_embedding_input(text).encode("utf-8")).hexdigest()


def _vector_norm(vector: list[float]) -> float:
    return math.sqrt(sum(float(value) * float(value) for value in vector))


def _vector_to_blob(vector: list[float]) -> bytes:
    values = [float(value) for value in vector]
    if not values:
        return b""
    return struct.pack(f"<{len(values)}f", *values)


def _vector_from_blob(blob: bytes) -> list[float]:
    if not blob:
        return []
    count = len(blob) // 4
    if count <= 0:
        return []
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


def _cosine_with_blob(
    vector_blob: bytes,
    vector_norm: float,
    query_vector: list[float],
    query_norm: float,
) -> float:
    if not vector_blob or vector_norm <= 0.0 or query_norm <= 0.0:
        return 0.0
    count = min(len(vector_blob) // 4, len(query_vector))
    if count <= 0:
        return 0.0
    values = struct.unpack(f"<{count}f", vector_blob[: count * 4])
    dot = sum(float(values[idx]) * float(query_vector[idx]) for idx in range(count))
    return dot / (vector_norm * query_norm)


def _request_openai_embeddings(
    texts: list[str],
    *,
    model: str,
    dimensions: int,
) -> list[list[float]]:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key or not texts:
        return []

    payload: dict[str, object] = {
        "model": model,
        "input": texts,
    }
    if dimensions > 0:
        payload["dimensions"] = dimensions
    request = urllib.request.Request(
        _DENSE_EMBEDDING_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    retries = _dense_embedding_retry_count()
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt >= retries:
                return []
            try:
                retry_after = float(exc.headers.get("Retry-After", ""))
            except (AttributeError, TypeError, ValueError):
                retry_after = 0.0
            time.sleep(min(60.0, retry_after if retry_after > 0 else 2**attempt))
        except (OSError, TimeoutError, urllib.error.URLError, ValueError):
            return []

    items = body.get("data") if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) != len(texts):
        return []
    # A duplicate or missing index would attach a vector to the wrong transcript.
    vectors = {}
    try:
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
                return []
            index = item.get("index")
            if type(index) is not int or not 0 <= index < len(texts) or index in vectors:
                return []
            vector = [float(value) for value in item["embedding"]]
            if not vector or (dimensions > 0 and len(vector) != dimensions):
                return []
            if not all(math.isfinite(v) and abs(v) <= 3.4028234663852886e38 for v in vector):
                return []
            vectors[index] = vector
    except (TypeError, ValueError, OverflowError):
        return []
    return [vectors[i] for i in range(len(texts))]


def _sync_dense_embeddings(conn: sqlite3.Connection) -> None:
    if not _dense_embeddings_enabled() or not os.environ.get("OPENAI_API_KEY"):
        return

    model = _dense_embedding_model()
    dimensions = _dense_embedding_dimensions()
    conn.execute(
        """
        DELETE FROM dense_embeddings
        WHERE window_id NOT IN (SELECT rowid FROM semantic_windows)
           OR model != ?
           OR dimensions != ?
        """,
        (model, dimensions),
    )
    conn.commit()

    # A cold index can contain tens of thousands of windows. Index a bounded
    # slice per reindex so the writer lock stays short; already committed
    # windows are skipped on the next run, which makes interruption safe.
    window_cap = _dense_embedding_window_cap()
    pending: list[tuple[int, str, str, str]] = []
    last_rowid = 0
    scan_size = max(_dense_embedding_batch_size(), 64)
    while len(pending) < window_cap:
        rows = conn.execute(
            """
            SELECT w.rowid, w.sid, w.text, e.content_hash
            FROM semantic_windows w
            LEFT JOIN dense_embeddings e ON e.window_id = w.rowid
            WHERE w.rowid > ?
            ORDER BY w.rowid
            LIMIT ?
            """,
            (last_rowid, scan_size),
        ).fetchall()
        if not rows:
            break
        for window_id, sid, text, existing_hash in rows:
            last_rowid = int(window_id)
            embedding_text = _dense_embedding_input(str(text or ""))
            if not embedding_text:
                continue
            content_hash = _dense_content_hash(embedding_text)
            if existing_hash != content_hash:
                pending.append((int(window_id), str(sid), embedding_text, content_hash))
                if len(pending) >= window_cap:
                    break
        if len(rows) < scan_size:
            break
    if not pending:
        return

    now = time.time()
    batch_size = _dense_embedding_batch_size()
    for offset in range(0, len(pending), batch_size):
        batch = pending[offset : offset + batch_size]
        try:
            vectors = _request_openai_embeddings(
                [item[2] for item in batch],
                model=model,
                dimensions=dimensions,
            )
        except Exception:
            return
        if len(vectors) != len(batch):
            return
        for (window_id, sid, _text, content_hash), vector in zip(batch, vectors):
            norm = max(_vector_norm(vector), 1e-9)
            conn.execute(
                """
                INSERT INTO dense_embeddings (
                    window_id, sid, model, dimensions, content_hash, vector,
                    norm, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(window_id) DO UPDATE SET
                    sid = excluded.sid,
                    model = excluded.model,
                    dimensions = excluded.dimensions,
                    content_hash = excluded.content_hash,
                    vector = excluded.vector,
                    norm = excluded.norm,
                    indexed_at = excluded.indexed_at
                """,
                (
                    window_id,
                    sid,
                    model,
                    dimensions,
                    content_hash,
                    _vector_to_blob(vector),
                    norm,
                    now,
                ),
            )
        conn.commit()


def _dense_query_cache_key(model: str, dimensions: int, query: str) -> str:
    raw = f"{model}\0{dimensions}\0{query}".encode()
    return hashlib.sha256(raw).hexdigest()


def _memory_cache_get(
    cache: OrderedDict,
    key: str,
):
    with _DENSE_MEMORY_CACHE_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _memory_cache_put(
    cache: OrderedDict,
    key: str,
    value: object,
    *,
    limit: int,
) -> None:
    with _DENSE_MEMORY_CACHE_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _prune_dense_query_cache(conn: sqlite3.Connection) -> None:
    stale = conn.execute(
        """
        SELECT cache_key
        FROM dense_query_cache
        ORDER BY created_at DESC
        LIMIT -1 OFFSET ?
        """,
        (_DENSE_QUERY_CACHE_LIMIT,),
    ).fetchall()
    if not stale:
        return
    conn.executemany(
        "DELETE FROM dense_query_cache WHERE cache_key = ?",
        [(row[0],) for row in stale],
    )


def _dense_query_embedding(
    conn: sqlite3.Connection,
    query: str,
    *,
    model: str,
    dimensions: int,
) -> tuple[list[float], float] | None:
    embedding_text = _dense_embedding_input(query)
    if not embedding_text:
        return None
    cache_key = _dense_query_cache_key(model, dimensions, embedding_text)
    cached = _memory_cache_get(_DENSE_QUERY_MEMORY_CACHE, cache_key)
    if cached is not None:
        vector, norm = cached
        return (list(vector), float(norm))
    try:
        row = conn.execute(
            """
            SELECT vector, norm
            FROM dense_query_cache
            WHERE cache_key = ?
            """,
            (cache_key,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row:
        vector = _vector_from_blob(row[0])
        norm = float(row[1] or 0.0)
        _memory_cache_put(
            _DENSE_QUERY_MEMORY_CACHE,
            cache_key,
            (tuple(vector), norm),
            limit=_DENSE_QUERY_CACHE_LIMIT,
        )
        return (vector, norm)

    try:
        vectors = _request_openai_embeddings(
            [embedding_text],
            model=model,
            dimensions=dimensions,
        )
    except Exception:
        return None
    if len(vectors) != 1 or not vectors[0]:
        return None
    vector = vectors[0]
    norm = max(_vector_norm(vector), 1e-9)
    _memory_cache_put(
        _DENSE_QUERY_MEMORY_CACHE,
        cache_key,
        (tuple(vector), norm),
        limit=_DENSE_QUERY_CACHE_LIMIT,
    )
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO dense_query_cache (
                cache_key, model, dimensions, query, vector, norm, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cache_key,
                model,
                dimensions,
                embedding_text,
                _vector_to_blob(vector),
                norm,
                time.time(),
            ),
        )
        _prune_dense_query_cache(conn)
        conn.commit()
    except sqlite3.Error:
        pass
    return (vector, norm)


def _dense_query_is_eligible(query: str, plan: QueryPlan) -> bool:
    if not _dense_embeddings_enabled() or not os.environ.get("OPENAI_API_KEY"):
        return False
    if _exact_identifier_terms(query):
        return False
    if len(query.strip()) < 12:
        return False
    return len(plan.fts_terms) >= 2


def _dense_window_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    plan: QueryPlan,
    sids: list[str] | None = None,
    cwd_filter: str | None = None,
    limit: int = 200,
) -> dict[str, dict[str, object]]:
    if not _dense_query_is_eligible(query, plan):
        return {}

    model = _dense_embedding_model()
    dimensions = _dense_embedding_dimensions()
    try:
        count = conn.execute(
            """
            SELECT COUNT(*)
            FROM dense_embeddings
            WHERE model = ? AND dimensions = ?
            """,
            (model, dimensions),
        ).fetchone()[0]
    except sqlite3.Error:
        return {}
    if not count:
        return {}

    query_embedding = _dense_query_embedding(
        conn,
        query,
        model=model,
        dimensions=dimensions,
    )
    if not query_embedding:
        return {}
    query_vector, query_norm = query_embedding
    min_score = _dense_min_score()
    where = ["e.model = ?", "e.dimensions = ?", "e.norm > 0"]
    params: list[object] = [model, dimensions]
    scope, scope_params = _folder_sid_clause("w.sid", cwd_filter)
    if sids:
        placeholders = ",".join("?" for _ in sids)
        where.append(f"w.sid IN ({placeholders})")
        params.extend(sids)
    params.extend(scope_params)

    try:
        rows = conn.execute(
            """
            SELECT w.sid, w.segment_idx, w.timestamp, w.text, e.vector, e.norm
            FROM dense_embeddings e
            JOIN semantic_windows w ON w.rowid = e.window_id
            WHERE """
            + " AND ".join(where) + scope,
            params,
        ).fetchall()
    except sqlite3.Error:
        return {}

    best_by_sid: dict[str, tuple[float, int, str | None, str]] = {}
    for sid, segment_idx, timestamp, text, vector_blob, vector_norm in rows:
        score = _cosine_with_blob(
            vector_blob,
            float(vector_norm or 0.0),
            query_vector,
            query_norm,
        )
        if score < min_score:
            continue
        sid = str(sid)
        existing = best_by_sid.get(sid)
        if existing is None or score > existing[0]:
            best_by_sid[sid] = (
                score,
                int(segment_idx or 0),
                timestamp,
                str(text or ""),
            )

    ranked = sorted(
        best_by_sid.items(),
        key=lambda item: (item[1][0], _timestamp_sort_key(item[1][2])),
        reverse=True,
    )[:limit]

    highlight_terms = list(plan.highlight_terms or plan.fts_terms)
    anchors = list(_semantic_anchor_terms(plan))
    matches: dict[str, dict[str, object]] = {}
    for sid, (score, segment_idx, timestamp, text) in ranked:
        term_count = sum(1 for term in anchors if term_spans(text, term))
        matches[sid] = {
            "match_segment_idx": segment_idx,
            "match_timestamp": timestamp,
            "match_context": _highlight_context(text, highlight_terms),
            "match_term_count": term_count,
            "match_phrase_score": 0.0,
            "match_density": float(score),
            "match_compactness": float(score),
            "match_conversation_score": 1.0,
            "match_lifecycle_score": 0.0,
            "match_intent_score": 0.0,
            "match_mismatch_penalty": 0.0,
            "match_semantic_score": float(score),
            "match_dense_score": float(score),
            "match_semantic_overlap": 0,
            "match_source": "dense",
            "_match_bm25": 0.0,
            "_assistant_bonus": 0,
        }
    return matches


def _work_dense_cache_key(
    conn: sqlite3.Connection,
    query: str,
    *,
    model: str,
    dimensions: int,
    candidate_sids: list[str],
) -> str | None:
    """Fingerprint a bounded Work dense lookup and its indexed vectors."""
    try:
        row = conn.execute(
            """
            SELECT COUNT(*), MAX(indexed_at)
            FROM dense_embeddings
            WHERE model = ? AND dimensions = ?
            """,
            (model, dimensions),
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    raw = "\0".join(
        (
            model,
            str(dimensions),
            str(row[0]),
            str(row[1] or ""),
            query,
            *sorted(candidate_sids),
        )
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _work_dense_window_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    plan: QueryPlan,
    candidate_sids: list[str],
) -> dict[str, dict[str, object]]:
    """Cache dense Work membership between board polls while vectors match."""
    if not _dense_query_is_eligible(query, plan):
        return {}
    key = _work_dense_cache_key(
        conn,
        query,
        model=_dense_embedding_model(),
        dimensions=_dense_embedding_dimensions(),
        candidate_sids=candidate_sids,
    )
    if key:
        cached = _memory_cache_get(_WORK_DENSE_MATCH_CACHE, key)
        if cached is not None:
            return dict(cached)
    matches = _dense_window_matches(
        conn,
        query,
        plan=plan,
        sids=candidate_sids,
        limit=len(candidate_sids),
    )
    if key:
        _memory_cache_put(
            _WORK_DENSE_MATCH_CACHE,
            key,
            dict(matches),
            limit=_WORK_DENSE_MATCH_CACHE_LIMIT,
        )
    return matches


def _latest_segment_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    sids: list[str] | None = None,
    cwd_filter: str | None = None,
    plan: QueryPlan | None = None,
) -> dict[str, dict[str, object]]:
    plan = plan or build_query_plan(query)
    terms = list(plan.fts_terms)
    descriptive = plan.descriptive
    if descriptive and len(plan.fts_terms) <= 3:
        anchor_terms = list(plan.fts_terms)
    else:
        anchor_terms = list(_semantic_anchor_terms(plan))
    if not terms:
        return {}
    fts_query = _terms_to_fts_query(terms, joiner=" OR ")
    highlight_terms = list(plan.highlight_terms or plan.fts_terms)

    where = ["segments_fts MATCH ?"]
    params: list[object] = [fts_query]
    scope, scope_params = _folder_sid_clause("cur.sid", cwd_filter)
    if sids:
        placeholders = ",".join("?" for _ in sids)
        where.append(f"cur.sid IN ({placeholders})")
        params.extend(sids)
    params.extend(scope_params)

    sql = f"""
        SELECT cur.sid,
               cur.role,
               cur.segment_idx,
               cur.timestamp,
               cur.text,
               bm25(segments_fts) AS bm,
               prev2.text,
               prev.role,
               prev.text,
               nxt.role,
               nxt.text,
               nxt.timestamp,
               nxt2.text
        FROM segments_fts
        JOIN segments AS cur ON cur.rowid = segments_fts.rowid
        LEFT JOIN segments AS prev2
            ON prev2.sid = cur.sid AND prev2.segment_idx = cur.segment_idx - 2
        LEFT JOIN segments AS prev
            ON prev.sid = cur.sid AND prev.segment_idx = cur.segment_idx - 1
        LEFT JOIN segments AS nxt
            ON nxt.sid = cur.sid AND nxt.segment_idx = cur.segment_idx + 1
        LEFT JOIN segments AS nxt2
            ON nxt2.sid = cur.sid AND nxt2.segment_idx = cur.segment_idx + 2
        WHERE {' AND '.join(where)} {scope}
    """
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return {}

    matches: dict[str, dict[str, object]] = {}
    lowered_terms = [term.lower() for term in anchor_terms]
    required_term_source = anchor_terms or terms
    if len(required_term_source) <= 2:
        required_term_count = len(required_term_source)
    elif descriptive:
        required_term_count = max(2, len(required_term_source) - 1)
    else:
        required_term_count = len(required_term_source)

    def _match_stats(text: str) -> tuple[int, float, float]:
        positions: list[tuple[int, int]] = []
        for term in lowered_terms:
            spans = term_spans(text, term)
            if spans:
                positions.append(spans[0])
        term_count = len(positions)
        if not positions:
            return (0, 0.0, 0.0)
        span = max(end for _start, end in positions) - min(
            start for start, _end in positions
        )
        word_count = max(len(text.split()), 1)
        density = term_count / word_count
        compactness = term_count / max(span, 1)
        return (term_count, density, compactness)

    phrase_score_terms = tuple(
        term
        for term in _unique_terms(plan.exact_phrase_terms, tuple(highlight_terms))
        if " " in term and not term.endswith("*")
    )

    def _phrase_score(text: str) -> float:
        score = 0.0
        for phrase in phrase_score_terms:
            if phrase and term_spans(text, phrase):
                score += 1.0 + min(len(phrase.split()), 6) * 0.25
        return score

    def _phrase_continuation_score(text: str) -> float:
        best = 0.0
        for phrase in phrase_score_terms:
            for _start, end in term_spans(text, phrase):
                after = text[end : end + 40].lstrip(" \t\r\n\"'.,;:)-]")
                if not after or not after[0].isalnum():
                    continue
                first_word = after.split(None, 1)[0].strip(".,;:!?)]}\"'").lower()
                if first_word in _PHRASE_CONTINUATION_CONNECTORS:
                    best = 1.0
        return best

    def _closeout_score(text: str) -> float:
        if not plan.wants_closeout:
            return 0.0
        lowered = text.lower()
        return sum(
            weight for cue, weight in _CLOSEOUT_CUE_WEIGHTS.items() if cue in lowered
        )

    def _conversation_score(text: str) -> float:
        lowered = text.lower()
        structured_markers = (
            lowered.count("http")
            + lowered.count("](")
            + lowered.count("```")
            + lowered.count("##")
            + lowered.count("|")
            + lowered.count("`")
        )
        return 1.0 / (1.0 + structured_markers)

    def _context_from_exchange(text: str) -> str:
        clean = " ".join(text.split())
        matches = []
        for term in highlight_terms:
            spans = term_spans(clean, term)
            if spans:
                start, end = spans[0]
                matches.append((term, start, end))
        if not matches:
            excerpt = clean[:180]
            highlight_set: set[str] = set()
        else:
            phrase_matches = [
                (_term, start, end)
                for _term, start, end in matches
                if " " in _term
            ]
            chosen = phrase_matches or matches
            highlight_set = {term for term, _start, _end in chosen}
            start = max(0, min(pos for _term, pos, _end in chosen) - 32)
            end = min(
                len(clean),
                max(pos for _term, _start, pos in chosen) + 80,
            )
            excerpt = clean[start:end]
            if start > 0:
                excerpt = "…" + excerpt
            if end < len(clean):
                excerpt = excerpt + "…"
        for term in sorted(highlight_set, key=len, reverse=True):
            if " " in term:
                excerpt = re.sub(
                    re.escape(term),
                    lambda match: f"\x01{match.group(0)}\x02",
                    excerpt,
                    flags=re.IGNORECASE,
                )
            else:
                excerpt = re.sub(
                    rf"(?<!\w){re.escape(term)}(?!\w)",
                    lambda match: f"\x01{match.group(0)}\x02",
                    excerpt,
                    flags=re.IGNORECASE,
                )
        return excerpt

    ranked = []
    for (
        sid,
        role,
        segment_idx,
        timestamp,
        text,
        bm,
        prev2_text,
        prev_role,
        prev_text,
        next_role,
        next_text,
        next_timestamp,
        next2_text,
    ) in rows:
        assistant_bonus = 0
        match_timestamp = timestamp
        match_segment_idx = segment_idx
        if role == "assistant" and prev_role == "user":
            assistant_bonus = 1
        elif role == "user" and next_role == "assistant":
            assistant_bonus = 1
            match_timestamp = next_timestamp or timestamp
            match_segment_idx = segment_idx + 1
        else:
            assistant_bonus = 1 if role == "assistant" else 0

        window_parts = [
            str(prev2_text or ""),
            str(prev_text or ""),
            str(text or ""),
            str(next_text or ""),
            str(next2_text or ""),
        ]
        combined = " ".join(part for part in window_parts if part).strip()
        term_count, density, compactness = _match_stats(combined)
        if term_count < required_term_count:
            continue
        phrase_score = _phrase_score(combined)
        phrase_continuation_score = _phrase_continuation_score(combined)
        intent_score = _semantic_intent_score(combined, plan)
        mismatch_penalty = _semantic_mismatch_penalty(combined, plan)
        prefix_completion_score = _prefix_completion_score(
            {"context": combined},
            plan,
        )
        ranked.append(
            (
                sid,
                {
                    "match_segment_idx": match_segment_idx,
                    "match_timestamp": match_timestamp,
                    "match_term_count": term_count,
                    "match_phrase_score": phrase_score,
                    "match_phrase_continuation_score": phrase_continuation_score,
                    "match_prefix_completion_score": prefix_completion_score,
                    "match_density": density,
                    "match_compactness": compactness,
                    "match_conversation_score": _conversation_score(combined),
                    "match_lifecycle_score": _closeout_score(combined),
                    "match_intent_score": intent_score,
                    "match_mismatch_penalty": mismatch_penalty,
                    "_match_bm25": -float(bm or 0.0),
                    "_assistant_bonus": assistant_bonus,
                },
                window_parts,
            )
        )

    if plan.descriptive and plan.wants_closeout:
        ranked.sort(
            key=lambda item: (
                item[1]["match_lifecycle_score"],
                item[1]["match_phrase_score"],
                item[1]["match_phrase_continuation_score"],
                item[1]["match_term_count"],
                _timestamp_sort_key(item[1]["match_timestamp"]),
                item[1]["match_conversation_score"],
                item[1]["match_density"],
                item[1]["match_compactness"],
                item[1]["_match_bm25"],
                item[1]["match_segment_idx"],
            ),
            reverse=True,
        )
    elif len(terms) == 1:
        ranked.sort(
            key=lambda item: (
                item[1]["match_term_count"],
                item[1]["match_intent_score"] - item[1]["match_mismatch_penalty"],
                item[1]["match_phrase_score"],
                item[1]["match_phrase_continuation_score"],
                item[1]["_assistant_bonus"],
                _timestamp_sort_key(item[1]["match_timestamp"]),
                item[1]["match_prefix_completion_score"],
                item[1]["match_density"],
                item[1]["match_compactness"],
                item[1]["_match_bm25"],
                item[1]["match_segment_idx"],
            ),
            reverse=True,
        )
    else:
        ranked.sort(
            key=lambda item: (
                item[1]["match_phrase_score"],
                item[1]["match_phrase_continuation_score"],
                item[1]["match_term_count"],
                item[1]["match_prefix_completion_score"],
                item[1]["match_intent_score"] - item[1]["match_mismatch_penalty"],
                _timestamp_sort_key(item[1]["match_timestamp"]),
                item[1]["match_conversation_score"],
                item[1]["match_density"],
                item[1]["match_compactness"],
                item[1]["_assistant_bonus"],
                item[1]["_match_bm25"],
                item[1]["match_segment_idx"],
            ),
            reverse=True,
        )
    for sid, data, window_parts in ranked:
        if sid in matches:
            continue
        # Only the selected exchange for each session needs a rendered snippet.
        data["match_context"] = _context_from_exchange(" ".join(window_parts))
        matches[sid] = data
    return matches


def _decorate_match_metadata(
    rows: list[dict],
    match_map: dict[str, dict[str, object]],
) -> list[dict]:
    decorated: list[dict] = []
    for row in rows:
        match = match_map.get(str(row["session_id"]))
        if match:
            row = {
                **row,
                **match,
                "context": match.get("match_context") or row.get("context", ""),
            }
        decorated.append(row)
    return decorated


def _contains_any(text: str, cues: tuple[str, ...]) -> bool:
    return any(cue in text for cue in cues)


def _query_mentions_search_system(query: str) -> bool:
    lowered = query.lower()
    return _contains_any(lowered, _SEARCH_SYSTEM_QUERY_CUES)


def _looks_like_search_diagnostic(text: str) -> bool:
    lowered = text.lower()
    return (
        "search_ranked" in lowered
        or ("returns `" in lowered and "rank" in lowered)
        or ("returned `" in lowered and "rank" in lowered)
    )


def _is_plain_entity_query(plan: QueryPlan, query: str) -> bool:
    stripped = query.strip().lower().replace("’", "'")
    if len(plan.anchor_terms) != 1:
        return False
    if stripped != str(plan.anchor_terms[0]).lower():
        return False
    return bool(re.fullmatch(r"[a-z0-9']+", stripped))


def _query_can_trust_imported_continuation(plan: QueryPlan) -> bool:
    anchors = [term.strip(".*") for term in plan.anchor_terms if term.strip(".*")]
    if len(anchors) >= 2:
        return True
    if len(anchors) == 1:
        return len(anchors[0]) > 3
    return False


def _metadata_anchor_score(row: dict, plan: QueryPlan) -> float:
    anchors = [term for term in plan.anchor_terms if term]
    if not anchors:
        return 0.0
    fields = (
        (str(row.get("name") or "").lower(), 3.0),
        (str(row.get("cwd") or "").lower(), 2.0),
        (str(row.get("first_msg") or "").lower(), 2.5),
        (str(row.get("last_msg") or "").lower(), 1.5),
    )
    score = 0.0
    matched_anchors: set[str] = set()

    def _position_bonus(pos: int) -> float:
        if pos < 0:
            return 0.0
        return 1.0 / (1.0 + (pos / 500.0))

    for anchor in anchors:
        parts = [part for part in anchor.lower().split() if part]
        if not parts:
            continue
        for text, weight in fields:
            pos = text.find(anchor.lower())
            if pos >= 0:
                score += weight * _position_bonus(pos)
                matched_anchors.add(anchor)
            elif len(parts) > 1 and all(part in text for part in parts):
                pos = min(text.find(part) for part in parts)
                score += weight * 0.75 * _position_bonus(pos)
                matched_anchors.add(anchor)
    return score + (1.5 * len(matched_anchors))


def _exact_phrase_score(row: dict, plan: QueryPlan) -> float:
    if not plan.exact_phrase_terms:
        return 0.0

    weighted_fields = (
        (str(row.get("name") or ""), 3.0),
        (str(row.get("first_msg") or ""), 2.5),
        (str(row.get("context") or ""), 2.0),
        (str(row.get("last_msg") or ""), 1.5),
        (str(row.get("cwd") or ""), 1.0),
    )
    score = float(row.get("match_phrase_score") or 0.0)
    for phrase in plan.exact_phrase_terms:
        if not phrase:
            continue
        phrase_weight = 1.0 + min(len(phrase.split()), 6) * 0.25
        for text, field_weight in weighted_fields:
            if term_spans(text, phrase):
                score += phrase_weight * field_weight
                break
    return score


def _workspace_anchor_score(row: dict, plan: QueryPlan) -> float:
    anchors = [term.strip(".*").lower() for term in _semantic_anchor_terms(plan) if term]
    if len(anchors) != 1:
        return 0.0
    anchor = anchors[0]
    segments = _normalized_path_segments(str(row.get("cwd") or ""))
    if not segments:
        return 0.0
    if anchor == segments[-1]:
        return 6.0
    if anchor in segments:
        return 3.0
    return 0.0


def _current_cwd_score(row: dict, current_cwd: str | None) -> float:
    """Softly prefer the launch folder, its descendants, then its ancestors."""
    row_cwd = row.get("cwd")
    if not row_cwd or not current_cwd:
        return 0.0
    row_path = os.path.normpath(os.path.expanduser(row_cwd))
    current_path = os.path.normpath(os.path.expanduser(current_cwd))
    if row_path == current_path:
        return 3.0
    if row_path.startswith(current_path.rstrip(os.sep) + os.sep):
        return 2.5
    parent_prefix = row_path.rstrip(os.sep) + os.sep
    if current_path.startswith(parent_prefix):
        distance = current_path[len(parent_prefix):].count(os.sep) + 1
        return 1.5 / distance
    return 0.0


def _single_anchor_evidence_tier(row: dict) -> int:
    """Bucket single-anchor matches before recency sorts within the bucket."""
    if float(row.get("_artifact_penalty") or 0.0) >= 5.0:
        return 0
    if float(row.get("_workspace_match_score") or 0.0) > 0.0:
        return 4
    if float(row.get("_metadata_anchor_score") or 0.0) >= 4.5:
        return 3
    if int(row.get("match_term_count") or 0) > 0:
        return 2
    return 1


def _descriptive_sort_key(row: dict) -> tuple:
    exact_identifier_score = float(row.get("_exact_identifier_score") or 0.0)
    match_ts = _timestamp_sort_key(
        row.get("match_timestamp")
        or row.get("last_timestamp")
        or row.get("timestamp")
    )
    intent_score = float(row.get("match_intent_score") or 0.0) - float(
        row.get("match_mismatch_penalty") or 0.0
    )
    common_tail = (
        float(row.get("match_density") or 0.0),
        float(row.get("match_compactness") or 0.0),
        1 if row.get("_assistant_bonus") else 0,
        float(row.get("_score") or 0.0),
        float(row.get("_match_bm25") or 0.0),
        _timestamp_sort_key(row.get("last_timestamp") or row.get("timestamp")),
        float(row.get("mtime") or 0.0),
    )
    if row.get("_exact_phrase_score"):
        return (
            exact_identifier_score,
            1,
            int(row.get("match_term_count") or 0),
            float(row.get("_current_cwd_score") or 0.0),
            match_ts,
            float(row.get("_exact_phrase_score") or 0.0),
            float(row.get("match_phrase_continuation_score") or 0.0),
            float(row.get("_quality_score") or 0.0),
            intent_score,
            float(row.get("match_conversation_score") or 0.0),
            *common_tail,
        )
    return (
        exact_identifier_score,
        0,
        float(row.get("_current_cwd_score") or 0.0),
        float(row.get("_quality_score") or 0.0),
        int(row.get("match_term_count") or 0),
        intent_score,
        float(row.get("match_conversation_score") or 0.0),
        match_ts,
        *common_tail,
    )


def _artifact_penalty(row: dict, plan: QueryPlan, query: str) -> float:
    context_haystack, metadata_haystack, haystack = _artifact_haystacks(row)
    penalty = 0.0
    if _contains_any(context_haystack, _IMPORTED_SESSION_CUES):
        penalty += 8.0
    elif _contains_any(metadata_haystack, _IMPORTED_SESSION_CUES):
        # Imported-session titles are boilerplate, but the continued thread can
        # later contain real work. Only suppress the handoff/opening itself.
        try:
            match_segment_idx = int(row.get("match_segment_idx") or 0)
        except (TypeError, ValueError):
            match_segment_idx = 0
        if (
            match_segment_idx <= 2
            or not _query_can_trust_imported_continuation(plan)
        ):
            penalty += 8.0
    # Self-referential / automation / handover penalties follow the same
    # evidence-based rule as the imported-session branch above (and the
    # suppression filter): a cue in the MATCH CONTEXT is real evidence the
    # hit is tool-echo; a cue merely in session metadata only counts when
    # the match landed in the boilerplate-prone opening segments. The old
    # whole-haystack check quietly buried any real work session that ever
    # mentioned the tool in its first/last message -- the ranking-layer
    # sibling of the invisibility bug fixed in
    # _is_suppressible_diagnostic_row (a same-day 1,550-message CFO thread
    # ranked 49/62 for 'cfo' purely from this penalty).
    try:
        _match_segment_idx = int(row.get("match_segment_idx") or 0)
    except (TypeError, ValueError):
        _match_segment_idx = 0
    _opening_match = _match_segment_idx <= 2

    if (
        _contains_any(context_haystack, _SELF_REFERENTIAL_CUES)
        or _looks_like_search_diagnostic(context_haystack)
        or (_opening_match and _contains_any(metadata_haystack, _SELF_REFERENTIAL_CUES))
    ) and not _query_mentions_search_system(query):
        penalty += 6.0
    if (
        _contains_any(context_haystack, _AUTOMATION_CUES)
        or (_opening_match and _contains_any(metadata_haystack, _AUTOMATION_CUES))
    ) and "automation" not in query.lower():
        penalty += 4.0
    if (
        _contains_any(context_haystack, _HANDOVER_ARTIFACT_CUES)
        or (_opening_match and _contains_any(metadata_haystack, _HANDOVER_ARTIFACT_CUES))
    ) and "handover" not in query.lower():
        penalty += 6.0
    if _contains_any(haystack, _PLANNING_CUES) and (
        plan.wants_closeout
        or "feedback" in plan.normalized_terms
        or "performance" in plan.normalized_terms
    ):
        penalty += 3.0
    semantic_anchors = _semantic_anchor_terms(plan)
    if len(semantic_anchors) == 1 and (_is_plain_entity_query(plan, query) or plan.descriptive):
        anchor = str(semantic_anchors[0]).lower()
        code_ref_patterns = (
            rf"\b\w*{re.escape(anchor)}\w*\.(py|md|pptx?|json|csv)\b",
            rf"`[^`]*{re.escape(anchor)}[^`]*`",
            rf"(?:{'|'.join(_CODE_REFERENCE_WINDOW_CUES)})[^\\n]{{0,40}}{re.escape(anchor)}",
            rf"{re.escape(anchor)}[^\\n]{{0,40}}(?:{'|'.join(_CODE_REFERENCE_WINDOW_CUES)})",
        )
        if any(re.search(pattern, haystack) for pattern in code_ref_patterns):
            # Title evidence trumps snippet-shape suspicion: if the anchor is
            # in the session's own title, this thread is ABOUT the entity and
            # the code-reference match is incidental. Without this exemption a
            # thread titled "Upload MaxRewards testing tasks to Frame.io" was
            # tier-0'd to rank 33/39 for 'maxrewards' because its matched
            # snippet contained `clients/maxrewards/FRAME_IO_UPLOAD...md`
            # (observed live 2026-07-17). Substring match mirrors
            # _metadata_anchor_score's own .find() semantics.
            if anchor not in str(row.get("name") or "").lower():
                penalty += 5.0 if _is_plain_entity_query(plan, query) else 4.0
    return penalty


def _artifact_haystacks(row: dict) -> tuple[str, str, str]:
    context_haystack = str(row.get("context") or "").lower()
    metadata_haystack = " ".join(
        part
        for part in (
            row.get("name") or "",
            row.get("cwd") or "",
            row.get("first_msg") or "",
            row.get("last_msg") or "",
        )
        if part
    ).lower()
    haystack = " ".join(
        part for part in (metadata_haystack, context_haystack) if part
    )
    return context_haystack, metadata_haystack, haystack


def _is_suppressible_diagnostic_row(row: dict, query: str) -> bool:
    """Suppress on the MATCH EVIDENCE only, never on session identity.

    A cue inside the matched snippet means the hit itself is search-tool
    echo/diagnostic text -- the noise this filter exists for. A cue merely
    somewhere in the session's metadata (title/first/last message) must NOT
    hide the whole session: that branded any real work session that ever
    mentioned the tool as permanently invisible to every query. Found live:
    a 1,550-message CFO/ops work thread whose OPENING message referenced a
    claude-browse plan file was unfindable by 'cfo'/'coo'/'healing' -- along
    with 5 other sessions including the tool's own multi-hour build thread.
    """
    if _query_mentions_search_system(query):
        return False
    context_haystack, _metadata, _haystack = _artifact_haystacks(row)
    return (
        _contains_any(context_haystack, _SELF_REFERENTIAL_CUES)
        or _looks_like_search_diagnostic(context_haystack)
        or _contains_any(context_haystack, _HANDOVER_ARTIFACT_CUES)
    )


def _suppress_diagnostic_rows_when_content_exists(
    rows: list[dict],
    query: str,
) -> list[dict]:
    content_rows = [
        row for row in rows if not _is_suppressible_diagnostic_row(row, query)
    ]
    return content_rows or rows


def _load_sessions_by_ids(
    conn: sqlite3.Connection,
    sids: list[str],
) -> list[dict]:
    if not sids:
        return []
    placeholders = ",".join("?" for _ in sids)
    rows = conn.execute(
        f"""
        SELECT sid, path, provider, cwd, timestamp, last_timestamp, title,
               first_msg, last_msg, msg_count, mtime, '' AS context
        FROM sessions
        WHERE sid IN ({placeholders})
        """,
        sids,
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _pasted_url(query: str) -> str:
    text = query.strip().strip('<>"')
    return text.lower() if _EXACT_URL_RE.fullmatch(text) else ""


def is_url_query(query: str) -> bool:
    """Whether a query asks for a link rather than related conversation."""
    return bool(_pasted_url(query) or _CLICKUP_TASK_URL_RE.search(query))


def _contains_url(text: str, url: str) -> bool:
    for match in _EXACT_URL_RE.finditer(text):
        found = match.group().lower()
        # A link may be followed by sentence punctuation or a Markdown
        # closing delimiter. Keep balanced parentheses inside the URL itself.
        cleaned = found.rstrip(".,;:")
        for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
            while cleaned.endswith(closing) and cleaned.count(closing) > cleaned.count(opening):
                cleaned = cleaned[:-1].rstrip(".,;:")
        if url in (found, cleaned):
            return True
    return False


def _folder_predicate(cwd: str) -> tuple[str, tuple[str, str]]:
    """Match the folder itself or its descendants, respecting case and separators."""
    base = cwd.rstrip("/")
    return "(cwd = ? OR instr(cwd, ?) = 1)", (base or "/", base + "/")


def _folder_sid_clause(column: str, cwd_filter: str | None) -> tuple[str, tuple]:
    if not cwd_filter:
        return "", ()
    predicate, params = _folder_predicate(cwd_filter)
    return f" AND {column} IN (SELECT sid FROM sessions WHERE {predicate})", params


def _literal_phrase(query: str) -> str:
    phrase = " ".join(query.split())
    if phrase.startswith('"') and phrase.endswith('"') and phrase.count('"') == 2:
        return phrase[1:-1]
    return phrase


def _literal_session_matches(
    conn: sqlite3.Connection,
    query: str,
    allowed_sids: set[str] | None = None,
    cwd_filter: str | None = None,
) -> tuple[str, dict[str, dict]]:
    """Find exact URL or adjacent-word hits before using broader recall.

    Both indexes matter: append-only transcripts can have newer turns in
    segments_fts than in sessions_fts. Work can use the complete set of IDs
    without applying Browse's result limit.
    """
    if _CLICKUP_TASK_URL_RE.search(query):
        # Keep the established task-ID matching across ClickUp link forms.
        rows = _exact_identifier_results(conn, query, -1, cwd_filter=cwd_filter)
        return "url", {
            row["session_id"]: {
                field: row[field]
                for field in ("context", "match_context", "match_timestamp",
                              "match_segment_idx", "exact_identifier_match")
                if field in row
            }
            for row in rows
            if allowed_sids is None or row["session_id"] in allowed_sids
        }

    url = _pasted_url(query)
    phrase = _literal_phrase(query)
    if url:
        return "url", _literal_url_matches(conn, url, allowed_sids, cwd_filter)
    if len(phrase.split()) < 2 or '"' in phrase or "*" in phrase:
        return "", {}

    match_query = _terms_to_fts_query([phrase])
    scope, scope_params = _folder_sid_clause("sid", cwd_filter)
    hits = {
        sid: {}
        for (sid,) in conn.execute(
            f"SELECT sid FROM sessions_fts WHERE sessions_fts MATCH ? {scope}",
            (match_query, *scope_params),
        )
        if allowed_sids is None or sid in allowed_sids
    }
    # SQLite returns the bare columns from the row with the maximum index.
    # Keep a single matching turn per session, without rendering every snippet.
    for sid, idx, timestamp, rowid in conn.execute(
        f"""SELECT sid, MAX(segment_idx), timestamp, rowid
           FROM segments_fts WHERE segments_fts MATCH ? {scope} GROUP BY sid""",
        (match_query, *scope_params),
    ):
        if allowed_sids is None or sid in allowed_sids:
            hits[sid] = {
                "match_timestamp": timestamp, "match_segment_idx": idx, "rowid": rowid,
            }
    return ("phrase" if hits else ""), hits


def _literal_url_matches(
    conn: sqlite3.Connection, url: str, allowed_sids: set[str] | None, cwd_filter: str | None = None,
) -> dict[str, dict]:
    # FTS finds candidates quickly. Verify the URL itself because FTS tokens
    # cannot distinguish links that differ only in punctuation.
    match_query = _terms_to_fts_query([url])
    scope, scope_params = _folder_sid_clause("sid", cwd_filter)
    hits = {}
    for sid, *fields in conn.execute(
        f"""SELECT sid, cwd, title, first_msg, user_text, asst_text, boilerplate
           FROM sessions_fts WHERE sessions_fts MATCH ? {scope}""",
        (match_query, *scope_params),
    ):
        if allowed_sids is not None and sid not in allowed_sids:
            continue
        for field in fields:
            if field and _contains_url(field, url):
                hits[sid] = {"match_context": _highlight_context(field, (url,))}
                break
    for sid, idx, timestamp, text in conn.execute(
        f"""SELECT sid, segment_idx, timestamp, text
           FROM segments_fts WHERE segments_fts MATCH ? {scope}""",
        (match_query, *scope_params),
    ):
        if allowed_sids is not None and sid not in allowed_sids:
            continue
        if idx > hits.get(sid, {}).get("match_segment_idx", -1) and _contains_url(text, url):
            hits[sid] = {
                "match_context": _highlight_context(text, (url,)),
                "match_timestamp": timestamp,
                "match_segment_idx": idx,
            }
    return hits


def _literal_search_results(
    conn: sqlite3.Connection, query: str, kind: str, hits: dict[str, dict], limit: int,
    current_cwd: str | None = None,
) -> list[dict]:
    ids = list(hits)
    rows = []
    for start in range(0, len(ids), _WORK_SEMANTIC_SID_BATCH_SIZE):
        batch = ids[start : start + _WORK_SEMANTIC_SID_BATCH_SIZE]
        rows.extend(_load_sessions_by_ids(conn, batch))
    rows.sort(
        key=lambda row: (
            _current_cwd_score(row, current_cwd),
            _timestamp_sort_key(
                hits[row["session_id"]].get("match_timestamp")
                or row.get("last_timestamp")
                or row.get("timestamp")
            ),
            row["mtime"] or 0,
        ),
        reverse=True,
    )
    results = rows[:limit]
    phrase_query = _terms_to_fts_query([_literal_phrase(query)])
    snippet_length = min(64, max(12, len(query.split())))
    for row in results:
        hit = dict(hits[row["session_id"]])
        rowid = hit.pop("rowid", None)
        if kind == "phrase":
            if rowid is not None:
                snippet = conn.execute(
                    """SELECT snippet(segments_fts, 4, '\x01', '\x02', '…', ?)
                       FROM segments_fts WHERE rowid = ? AND segments_fts MATCH ?""",
                    (snippet_length, rowid, phrase_query),
                ).fetchone()
            else:
                snippet = conn.execute(
                    """SELECT snippet(sessions_fts, -1, '\x01', '\x02', '…', ?)
                       FROM sessions_fts WHERE sid = ? AND sessions_fts MATCH ?""",
                    (snippet_length, row["session_id"], phrase_query),
                ).fetchone()
            if snippet:
                hit["match_context"] = snippet[0]
        row.update(hit)
        row["context"] = hit.get("match_context") or row.get("context", "")
        row["search_match_kind"] = kind
    return results


def _lexical_candidates(
    conn: sqlite3.Connection,
    fts_query: str,
    limit: int,
    cwd_filter: str | None,
    *,
    weights: tuple[float, ...] | None = None,
    current_cwd: str | None = None,
) -> list[tuple]:
    """Collect strict lexical hits from the session index and newer turns.

    Append-only CodeX indexing writes fresh text to segments_fts. Excluding
    session-index hits from the second branch keeps one candidate per session.
    """
    scope, scope_params = "", ()
    if cwd_filter:
        predicate, scope_params = _folder_predicate(cwd_filter)
        scope = f"AND {predicate}"

    recency = "COALESCE(s.last_timestamp, s.timestamp, '') DESC, s.mtime DESC"
    order = recency
    bm = "0.0"
    rank_weights = ()
    region_params = ()
    if weights is not None:
        rank_weights = (tuple(weights) + (1.0,) * 7)[:7]
        bm = f"bm25(sessions_fts, {','.join('?' for _ in rank_weights)})"
        region = "0"
        if current_cwd and not cwd_filter:
            predicate, folder_params = _folder_predicate(current_cwd)
            region = f"CASE WHEN cwd = ? THEN 2 WHEN {predicate} THEN 1 ELSE 0 END"
            region_params = (current_cwd.rstrip("/") or "/", *folder_params)
        # Interleave the best hits from each index and folder group. A turn-
        # only hit has no session BM25 score to compare with indexed hits.
        order = f"""ROW_NUMBER() OVER (
            PARTITION BY (h.fts_rowid IS NULL), {region}
            ORDER BY h.bm, {recency}, s.sid
        ), {recency}"""

    # LIMIT -1 keeps SQLite from flattening indexed into both consumers and
    # running the same FTS query twice. Skip scanning turns when every eligible
    # session already has a session-level match.
    sql = f"""
        WITH indexed AS (
            SELECT sid, rowid AS fts_rowid, {bm} AS bm
            FROM sessions_fts WHERE sessions_fts MATCH ? LIMIT -1
        ), missing AS (
            SELECT s.sid FROM sessions s WHERE 1 {scope}
            EXCEPT SELECT sid FROM indexed
        ), turn_only AS (
            SELECT sid FROM segments_fts WHERE segments_fts MATCH ?
            INTERSECT SELECT sid FROM missing
            LIMIT CASE WHEN EXISTS (SELECT 1 FROM missing) THEN -1 ELSE 0 END
        ), hits AS (
            SELECT * FROM indexed
            UNION ALL SELECT sid, NULL, NULL FROM turn_only
        ), shortlist AS (
            SELECT s.sid, h.fts_rowid, h.bm
            FROM hits h JOIN sessions s ON s.sid = h.sid
            WHERE 1 {scope}
            ORDER BY {order}, s.sid LIMIT ?
        )
        SELECT s.sid, s.path, s.provider, s.cwd, s.timestamp, s.last_timestamp,
               s.title, s.first_msg, s.last_msg, s.msg_count, s.mtime,
               COALESCE((
                   SELECT snippet(sessions_fts, -1, '\x01', '\x02', '…', 12)
                   FROM sessions_fts WHERE rowid = shortlist.fts_rowid AND sessions_fts MATCH ?
               ), ''), COALESCE(shortlist.bm, 0.0)
        FROM shortlist JOIN sessions s ON s.sid = shortlist.sid
    """
    params = (
        *rank_weights, fts_query, *scope_params, fts_query,
        *scope_params, *region_params, limit, fts_query,
    )
    return conn.execute(sql, params).fetchall()


def search(
    conn: sqlite3.Connection, query: str, limit: int = 200, *,
    cwd_filter: str | None = None,
) -> list[dict]:
    """Run an FTS5 query against the session index.

    Empty or whitespace-only query returns recent sessions by timestamp, so
    the initial fzf list looks just like before. Non-empty query is normalized
    into FTS5 syntax (see normalize_query); FTS5 filters, and the result set
    is then ordered reverse-chronologically (newest session first).
    """
    if not query.strip():
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)

    kind, hits = _literal_session_matches(conn, query, cwd_filter=cwd_filter)
    if kind:
        return _literal_search_results(conn, query, kind, hits, limit)

    plan = build_query_plan(query)
    if plan.low_confidence:
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)
    strict_plan = plan
    fts_query = normalize_query(query)
    if not fts_query:
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)
    descriptive = plan.descriptive

    # Filter by FTS5 match, but order by recency, not BM25. Users already
    # know what they searched for; what they want is "the newest session
    # that mentions runna," not "the session where runna scored best."
    def candidates(fts_clause: str) -> list[tuple]:
        return _lexical_candidates(conn, fts_clause, limit, cwd_filter)

    fallback_plan = None
    fallback_matched = False
    prefix_fallback_plan = None
    prefix_fallback_matched = False
    rows = []
    if _has_unclosed_quote(query):
        prefix_fallback_plan = _prefix_fallback_plan(plan)
        if prefix_fallback_plan:
            prefix_query = _terms_to_fts_query(list(prefix_fallback_plan.fts_terms))
            if prefix_query:
                try:
                    rows = candidates(prefix_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = prefix_fallback_plan
                    descriptive = plan.descriptive
                    prefix_fallback_matched = True
    if not rows:
        try:
            rows = candidates(fts_query)
        except sqlite3.OperationalError:
            return []
    if not rows:
        relaxed_plan = _implicit_phrase_relaxed_plan(plan)
        if relaxed_plan:
            relaxed_query = _terms_to_fts_query(list(relaxed_plan.fts_terms))
            if relaxed_query:
                try:
                    rows = candidates(relaxed_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = relaxed_plan
                    fallback_matched = True
    if not rows:
        fallback_plan = _phrase_fallback_plan(plan)
        if fallback_plan:
            fallback_query = _terms_to_fts_query(list(fallback_plan.fts_terms))
            if fallback_query:
                try:
                    rows = candidates(fallback_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = fallback_plan
                    descriptive = plan.descriptive
                    fallback_matched = True
    if not rows:
        prefix_fallback_plan = _prefix_fallback_plan(plan)
        if prefix_fallback_plan:
            prefix_query = _terms_to_fts_query(list(prefix_fallback_plan.fts_terms))
            if prefix_query:
                try:
                    rows = candidates(prefix_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = prefix_fallback_plan
                    descriptive = plan.descriptive
                    prefix_fallback_matched = True

    results = [_row_to_dict(r[:12]) for r in rows]
    if fallback_matched and results:
        results = _mark_phrase_fallback(results, strict_plan)
    if prefix_fallback_matched and results:
        results = _mark_prefix_fallback(results, strict_plan, prefix_fallback_plan)
    existing_ids = [str(r["session_id"]) for r in results]
    match_map = _latest_segment_matches(
        conn,
        query,
        sids=existing_ids or None,
        cwd_filter=cwd_filter,
        plan=plan,
    )
    if not results and descriptive:
        match_map = _latest_segment_matches(conn, query, plan=plan, cwd_filter=cwd_filter)
        results = _load_sessions_by_ids(conn, list(match_map)[:limit])
    if not results:
        return []
    decorated = _decorate_match_metadata(results, match_map)
    for row in decorated:
        row["_exact_phrase_score"] = _exact_phrase_score(row, plan)
        row["_prefix_completion_score"] = max(
            _prefix_completion_score(row, plan),
            float(row.get("match_prefix_completion_score") or 0.0),
        )
        row["_artifact_penalty"] = _artifact_penalty(row, plan, query)
    decorated.sort(
        key=lambda row: (
            1 if row.get("_exact_phrase_score") else 0,
            int(row.get("match_term_count") or 0),
            float(row.get("_prefix_completion_score") or 0.0),
            float(row.get("match_phrase_continuation_score") or 0.0),
            -float(row.get("_artifact_penalty") or 0.0),
            1 if row.get("match_timestamp") else 0,
            _timestamp_sort_key(
                row.get("match_timestamp")
                or row.get("last_timestamp")
                or row.get("timestamp")
            ),
            float(row.get("match_conversation_score") or 0.0),
            float(row.get("match_density") or 0.0),
            float(row.get("match_compactness") or 0.0),
            float(row.get("_match_bm25") or 0.0),
            _timestamp_sort_key(row.get("last_timestamp") or row.get("timestamp")),
            float(row.get("mtime") or 0.0),
        ),
        reverse=True,
    )
    decorated = _suppress_diagnostic_rows_when_content_exists(decorated, query)
    trimmed = []
    for row in decorated[:limit]:
        clean = dict(row)
        clean.pop("_match_bm25", None)
        clean.pop("_assistant_bonus", None)
        clean.pop("_exact_phrase_score", None)
        trimmed.append(clean)
    return trimmed


_WORK_SEMANTIC_SID_BATCH_SIZE = 800


def _work_semantic_session_ids(
    conn: sqlite3.Connection,
    query: str,
    *,
    plan: QueryPlan,
    candidate_sids: list[str],
) -> list[str]:
    """Return semantic Work-search IDs, limited to visible Work candidates.

    This deliberately does not use ``search_ranked``. Work needs membership
    across all of its task-linked sessions, while the History ranker fetches
    and decorates a broad transcript pool designed for a result list. The
    caller supplies the board's session IDs, so both sparse and optional dense
    lookup inspect only relevant task threads.
    """
    if not plan.descriptive or not candidate_sids:
        return []

    matched: dict[str, None] = {}
    for start in range(0, len(candidate_sids), _WORK_SEMANTIC_SID_BATCH_SIZE):
        batch = candidate_sids[start : start + _WORK_SEMANTIC_SID_BATCH_SIZE]
        # Windows are denser than sessions. Keep enough matching windows to
        # retain a hit for every scoped task session without querying the full
        # corpus or imposing the History view's result limit.
        sparse = _semantic_window_matches(
            conn,
            query,
            plan=plan,
            sids=batch,
            limit=max(200, len(batch) * 8),
        )
        dense = _work_dense_window_matches(
            conn,
            query,
            plan=plan,
            candidate_sids=batch,
        )
        for sid in (*sparse, *dense):
            matched[sid] = None
    return list(matched)


def matching_session_ids(
    conn: sqlite3.Connection,
    query: str,
    *,
    candidate_sids: Iterable[str] | None = None,
) -> list[str]:
    """Return every indexed session ID matching a non-empty Work query."""
    return work_search_matches(conn, query, candidate_sids=candidate_sids)[0]


def work_search_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    candidate_sids: Iterable[str] | None = None,
) -> tuple[list[str], str]:
    """Return matching Work session IDs and the literal match kind, if any.

    Work search needs set membership, not snippets or ranking. Keeping this
    ID-only path separate avoids capping task visibility at the Thread History
    result limit or materializing full transcript result rows. Supplying
    ``candidate_sids`` scopes all results to task-linked sessions and adds
    sparse semantic matches plus optional dense-vector matches from that same
    bounded set. The two-argument form remains the established lexical FTS
    path for callers that have no Work candidate set.
    """
    if not query.strip():
        return [], ""
    scoped_sids = (
        list(dict.fromkeys(str(sid) for sid in candidate_sids if sid))
        if candidate_sids is not None
        else None
    )
    if scoped_sids == []:
        return [], "url" if is_url_query(query) else ""
    allowed_sids = set(scoped_sids) if scoped_sids is not None else None
    kind, literal_matches = _literal_session_matches(conn, query, allowed_sids)
    if kind:
        return list(literal_matches), kind

    strict_plan = build_query_plan(query)
    exact = _exact_identifier_results(conn, query, 200)
    exact_ids = [
        str(row["session_id"])
        for row in exact
        if allowed_sids is None or str(row["session_id"]) in allowed_sids
    ]
    if strict_plan.low_confidence:
        return exact_ids, ""

    plan = _discriminative_query_plan(conn, strict_plan)
    candidates: list[QueryPlan | None] = []
    if _has_unclosed_quote(query):
        candidates.append(_prefix_fallback_plan(plan))
    candidates.extend(
        [
            plan,
            _implicit_phrase_relaxed_plan(plan),
            _phrase_fallback_plan(plan),
            _prefix_fallback_plan(plan),
            _retokenize_fallback_plan(strict_plan, query),
            _suffix_trim_fallback_plan(conn, plan),
        ]
    )
    seen_queries: set[str] = set()
    for candidate in candidates:
        if candidate is None or candidate.low_confidence:
            continue
        fts_query = _plan_fts_query(candidate)
        if not fts_query or fts_query in seen_queries:
            continue
        seen_queries.add(fts_query)
        try:
            rows = conn.execute(
                """SELECT sid FROM sessions_fts WHERE sessions_fts MATCH ?
                   UNION SELECT sid FROM segments_fts WHERE segments_fts MATCH ?""",
                (fts_query, fts_query),
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        matched = [
            str(row[0])
            for row in rows
            if allowed_sids is None or str(row[0]) in allowed_sids
        ]
        if matched or exact_ids:
            lexical_ids = list(dict.fromkeys([*exact_ids, *matched]))
            break
    else:
        lexical_ids = exact_ids

    if scoped_sids is None:
        return lexical_ids, ""
    semantic_ids = _work_semantic_session_ids(
        conn,
        query,
        plan=plan,
        candidate_sids=scoped_sids,
    )
    return list(dict.fromkeys([*lexical_ids, *semantic_ids])), ""


# --- ranker_v1 -----------------------------------------------------------

# Per-column BM25 weights, in sessions_fts column order (sid, cwd, title,
# first_msg, user_text, asst_text, boilerplate). cwd is the strongest topic
# anchor for personal session corpora; assistant text is the weakest signal
# (verbose, often quoting the user back); boilerplate (Toggl rollups) is
# kept retrievable but de-weighted so a single client mention in a time log
# doesn't outrank work actually about that client. Numbers are v1 priors
# from the eval set in eval/run.py — change them and re-run that eval to see
# the ranking impact before assuming better.
_DEFAULT_BM25_WEIGHTS = (0.0, 10.0, 8.0, 5.0, 1.0, 0.3, 0.05)

# Recency contribution: alpha * exp(-age_days / half_life).
# half_life=30d means a 30-day-old match is weighted half as much as today's,
# 60d is a quarter, 90d is an eighth. alpha=3 sets recency on the same order
# as a strong BM25 hit so they trade off rather than one dominating.
_DEFAULT_RECENCY_ALPHA = 3.0
_DEFAULT_HALF_LIFE_DAYS = 30.0


def search_ranked(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 50,
    weights: tuple[float, ...] = _DEFAULT_BM25_WEIGHTS,
    recency_alpha: float = _DEFAULT_RECENCY_ALPHA,
    half_life_days: float = _DEFAULT_HALF_LIFE_DAYS,
    current_cwd: str | None = None,
    *,
    cwd_filter: str | None = None,
) -> list[dict]:
    """Multi-column BM25 + exponential recency decay reranker.

    Pulls a candidate pool by FTS5 MATCH, scores each row by:
        score = -bm25(weighted) + alpha * exp(-age_days / half_life)
    (bm25 returns negative-is-better; the negation flips it to higher-is-
    better so the additive recency term composes naturally.)

    Empty query falls through to list_recent so the picker's idle state
    behaves identically to today.
    """
    if not query.strip():
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)

    kind, hits = _literal_session_matches(conn, query, cwd_filter=cwd_filter)
    if kind == "url":
        return _literal_search_results(conn, query, kind, hits, limit, current_cwd)

    # Phrase membership is decided before anchor extraction or semantic recall.
    # Run those exact hits through the existing ranker for context and ordering.
    plan = build_query_plan(query)
    if kind == "phrase":
        exact_results = _literal_search_results(
            conn, query, kind, hits, max(limit * 5, 200), current_cwd
        )
    else:
        exact_results = _exact_identifier_results(conn, query, max(limit * 2, 50), cwd_filter=cwd_filter)
    if plan.low_confidence and not exact_results:
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)
    plan = _discriminative_query_plan(conn, plan)
    strict_plan = plan
    fts_query = "" if kind or plan.low_confidence else _plan_fts_query(plan)
    if not fts_query and not exact_results:
        return sessions_for_cwd(conn, cwd_filter, limit) if cwd_filter else list_recent(conn, limit)
    descriptive = plan.descriptive
    terms = list(plan.fts_terms)

    # Pull more candidates than we'll return so reranking has room to
    # surface non-recent strong matches that pure-recency would have buried.
    # 5x is empirical: in the eval set the deepest grade-3 session in a
    # current-ranker pull was at rank ~40, so 5*limit (=250 at default) clears
    # that with margin. Going higher costs SQLite time per keystroke; lower
    # risks dropping a relevant doc before BM25 ever sees it.
    candidate_pool = max(limit * 5, 200)

    def candidates(fts_clause: str) -> list[tuple]:
        return _lexical_candidates(
            conn, fts_clause, candidate_pool, cwd_filter, weights=weights,
            current_cwd=current_cwd,
        )

    fallback_plan = None
    fallback_matched = False
    prefix_fallback_plan = None
    prefix_fallback_matched = False
    rows = []
    if fts_query and _has_unclosed_quote(query):
        prefix_fallback_plan = _prefix_fallback_plan(plan)
        if prefix_fallback_plan:
            prefix_query = _terms_to_fts_query(list(prefix_fallback_plan.fts_terms))
            if prefix_query:
                try:
                    rows = candidates(prefix_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = prefix_fallback_plan
                    descriptive = plan.descriptive
                    terms = list(plan.fts_terms)
                    prefix_fallback_matched = True
    if fts_query and not rows:
        try:
            rows = candidates(fts_query)
        except sqlite3.OperationalError:
            return exact_results[:limit]
    if fts_query and not rows:
        relaxed_plan = _implicit_phrase_relaxed_plan(plan)
        if relaxed_plan:
            relaxed_query = _terms_to_fts_query(list(relaxed_plan.fts_terms))
            if relaxed_query:
                try:
                    rows = candidates(relaxed_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = relaxed_plan
                    terms = list(plan.fts_terms)
                    fallback_matched = True
    if fts_query and not rows:
        fallback_plan = _phrase_fallback_plan(plan)
        if fallback_plan:
            fallback_query = _terms_to_fts_query(list(fallback_plan.fts_terms))
            if fallback_query:
                try:
                    rows = candidates(fallback_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = fallback_plan
                    descriptive = plan.descriptive
                    terms = list(plan.fts_terms)
                    fallback_matched = True
    if fts_query and not rows:
        prefix_fallback_plan = _prefix_fallback_plan(plan)
        if prefix_fallback_plan:
            prefix_query = _terms_to_fts_query(list(prefix_fallback_plan.fts_terms))
            if prefix_query:
                try:
                    rows = candidates(prefix_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = prefix_fallback_plan
                    descriptive = plan.descriptive
                    terms = list(plan.fts_terms)
                    prefix_fallback_matched = True
    retokenize_plan = None
    retokenize_matched = False
    if fts_query and not rows:
        retokenize_plan = _retokenize_fallback_plan(strict_plan, query)
        if retokenize_plan:
            retokenize_query = _terms_to_fts_query(list(retokenize_plan.fts_terms))
            if retokenize_query:
                try:
                    rows = candidates(retokenize_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = retokenize_plan
                    descriptive = plan.descriptive
                    terms = list(plan.fts_terms)
                    retokenize_matched = True
    if fts_query and not rows:
        suffix_plan = _suffix_trim_fallback_plan(conn, plan)
        if suffix_plan:
            suffix_query = _terms_to_fts_query(list(suffix_plan.fts_terms))
            if suffix_query:
                try:
                    rows = candidates(suffix_query)
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    plan = suffix_plan
                    descriptive = plan.descriptive
                    terms = list(plan.fts_terms)
                    # A trimmed token is a prefix match; reuse the prefix-
                    # fallback marking and completion scoring downstream.
                    prefix_fallback_plan = suffix_plan
                    prefix_fallback_matched = True

    fts_results = [
        _row_to_dict(r[:12]) | {"_bm25": -float(r[12] or 0.0)}
        for r in rows
    ]
    if fallback_matched and fts_results:
        fts_results = _mark_phrase_fallback(fts_results, strict_plan)
    if prefix_fallback_matched and fts_results:
        fts_results = _mark_prefix_fallback(
            fts_results,
            strict_plan,
            prefix_fallback_plan,
        )
    if retokenize_matched and fts_results:
        fts_results = _mark_retokenize_fallback(
            fts_results,
            strict_plan,
            retokenize_plan,
        )
    exact_ids = {str(r["session_id"]) for r in exact_results}
    results = [
        *exact_results,
        *[row for row in fts_results if str(row["session_id"]) not in exact_ids],
    ]
    existing_ids = {str(r["session_id"]) for r in results}
    match_map = _latest_segment_matches(
        conn,
        query,
        sids=None if descriptive and not kind else list(existing_ids),
        cwd_filter=cwd_filter,
        plan=plan,
    )
    if descriptive and not kind:
        semantic_map = _semantic_window_matches(
            conn,
            query,
            plan=plan,
            limit=candidate_pool,
            cwd_filter=cwd_filter,
        )
        for sid, semantic_match in semantic_map.items():
            existing_match = match_map.get(sid)
            if not existing_match:
                match_map[sid] = semantic_match
                continue
            existing_match["match_semantic_score"] = semantic_match.get(
                "match_semantic_score",
                0.0,
            )
            existing_match["match_semantic_overlap"] = semantic_match.get(
                "match_semantic_overlap",
                0,
            )
    dense_map = {} if kind else _dense_window_matches(
        conn,
        query,
        plan=plan,
        limit=candidate_pool,
        cwd_filter=cwd_filter,
    )
    for sid, dense_match in dense_map.items():
        existing_match = match_map.get(sid)
        if not existing_match:
            match_map[sid] = dense_match
            continue
        dense_score = float(dense_match.get("match_dense_score") or 0.0)
        existing_semantic = float(existing_match.get("match_semantic_score") or 0.0)
        existing_match["match_dense_score"] = dense_score
        existing_match["match_semantic_score"] = max(existing_semantic, dense_score)
        if dense_score > existing_semantic and existing_match.get("match_source") == "semantic":
            existing_match["match_context"] = dense_match.get(
                "match_context",
                existing_match.get("match_context", ""),
            )
            existing_match["match_timestamp"] = dense_match.get(
                "match_timestamp",
                existing_match.get("match_timestamp"),
            )
            existing_match["match_segment_idx"] = dense_match.get(
                "match_segment_idx",
                existing_match.get("match_segment_idx"),
            )
            existing_match["match_source"] = "dense"
    extra_ids = [
        sid for sid in match_map if sid not in existing_ids
    ] if descriptive or dense_map else []
    if extra_ids:
        results.extend(
            [
                row | {"_bm25": 0.0}
                for row in _load_sessions_by_ids(conn, extra_ids[:candidate_pool])
            ]
        )
    if not results:
        return []
    if kind == "phrase":
        # A nearby exchange can contain a stronger cluster of anchors while
        # omitting words in the pasted sentence. Keep the verified snippet
        # and navigation target if the exchange does not show the phrase.
        phrase = _literal_phrase(query).casefold()
        for row in exact_results:
            match = match_map.get(row["session_id"])
            if match and row.get("match_segment_idx") is not None:
                excerpt = str(match["match_context"]).replace("\x01", "").replace("\x02", "")
                if phrase not in " ".join(excerpt.split()).casefold():
                    for field in ("match_context", "match_segment_idx", "match_timestamp"):
                        match[field] = row.get(field)
    decorated = _decorate_match_metadata(results, match_map)

    now = datetime.now(timezone.utc)
    for row in decorated:
        relevant_ts = (
            row.get("match_timestamp")
            or row.get("last_timestamp")
            or row.get("timestamp")
        )
        age = _age_days(relevant_ts, now)
        recency = math.exp(-age / half_life_days) if age >= 0 else 0.0
        row["_exact_phrase_score"] = _exact_phrase_score(row, plan)
        row["_prefix_completion_score"] = max(
            _prefix_completion_score(row, plan),
            float(row.get("match_prefix_completion_score") or 0.0),
        )
        row["_metadata_anchor_score"] = _metadata_anchor_score(row, plan)
        row["_workspace_match_score"] = _workspace_anchor_score(row, plan)
        row["_current_cwd_score"] = _current_cwd_score(row, current_cwd)
        if row["_current_cwd_score"]:
            row["current_cwd_score"] = row["_current_cwd_score"]
        row["_artifact_penalty"] = _artifact_penalty(row, plan, query)
        row["_semantic_intent_score"] = float(
            row.get("match_intent_score") or 0.0
        ) - float(row.get("match_mismatch_penalty") or 0.0)
        row["_semantic_window_score"] = float(
            row.get("match_semantic_score") or 0.0
        )
        row["_quality_score"] = (
            float(row.get("_exact_identifier_score") or 0.0)
            + float(row.get("_exact_phrase_score") or 0.0)
            + float(row.get("_prefix_completion_score") or 0.0)
            + float(row.get("_workspace_match_score") or 0.0)
            + float(row.get("_current_cwd_score") or 0.0)
            + float(row.get("_metadata_anchor_score") or 0.0)
            + float(row.get("match_phrase_continuation_score") or 0.0)
            + float(row.get("_semantic_intent_score") or 0.0)
            + float(row.get("_semantic_window_score") or 0.0) * 6.0
            - float(row.get("_artifact_penalty") or 0.0)
        )
        row["_score"] = float(row.get("_bm25") or 0.0) + recency_alpha * recency
        lifecycle_source = " ".join(
            part
            for part in (
                row.get("name") or "",
                row.get("first_msg") or "",
                row.get("last_msg") or "",
                row.get("context") or "",
            )
            if part
        )
        row["_closeout_score"] = float(row.get("match_lifecycle_score") or 0.0)
        if plan.wants_closeout:
            row["_closeout_score"] += sum(
                weight
                for cue, weight in _CLOSEOUT_CUE_WEIGHTS.items()
                if cue in lifecycle_source.lower()
            ) * 0.5
        row["_score"] += float(row.get("_quality_score") or 0.0)

    if plan.descriptive and plan.wants_closeout:
        decorated.sort(
            key=lambda row: (
                float(row.get("_exact_identifier_score") or 0.0),
                float(row.get("_quality_score") or 0.0),
                float(row.get("_closeout_score") or 0.0),
                int(row.get("match_term_count") or 0),
                float(row.get("match_phrase_continuation_score") or 0.0),
                _timestamp_sort_key(
                    row.get("match_timestamp")
                    or row.get("last_timestamp")
                    or row.get("timestamp")
                ),
                float(row.get("_current_cwd_score") or 0.0),
                float(row.get("match_conversation_score") or 0.0),
                float(row.get("_score") or 0.0),
                float(row.get("match_density") or 0.0),
                float(row.get("match_compactness") or 0.0),
                float(row.get("_match_bm25") or 0.0),
                float(row.get("mtime") or 0.0),
            ),
            reverse=True,
        )
    elif len(terms) == 1:
        decorated.sort(
            key=lambda row: (
                float(row.get("_exact_identifier_score") or 0.0),
                _single_anchor_evidence_tier(row),
                float(row.get("_current_cwd_score") or 0.0),
                float(row.get("_prefix_completion_score") or 0.0),
                float(row.get("match_phrase_continuation_score") or 0.0),
                -float(row.get("_artifact_penalty") or 0.0),
                _timestamp_sort_key(
                    row.get("match_timestamp")
                    or row.get("last_timestamp")
                    or row.get("timestamp")
                ),
                float(row.get("_quality_score") or 0.0),
                int(row.get("match_term_count") or 0),
                1 if row.get("_assistant_bonus") else 0,
                float(row.get("_score") or 0.0),
                float(row.get("match_conversation_score") or 0.0),
                float(row.get("match_density") or 0.0),
                float(row.get("match_compactness") or 0.0),
                float(row.get("_match_bm25") or 0.0),
                _timestamp_sort_key(row.get("last_timestamp") or row.get("timestamp")),
                float(row.get("mtime") or 0.0),
            ),
            reverse=True,
        )
    elif not plan.descriptive:
        decorated.sort(
            key=lambda row: (
                float(row.get("_exact_identifier_score") or 0.0),
                1 if row.get("_exact_phrase_score") else 0,
                int(row.get("match_term_count") or 0),
                float(row.get("_current_cwd_score") or 0.0),
                float(row.get("_prefix_completion_score") or 0.0),
                float(row.get("match_phrase_continuation_score") or 0.0),
                -float(row.get("_artifact_penalty") or 0.0),
                _timestamp_sort_key(
                    row.get("match_timestamp")
                    or row.get("last_timestamp")
                    or row.get("timestamp")
                ),
                float(row.get("_quality_score") or 0.0),
                float(row.get("_score") or 0.0),
                float(row.get("match_conversation_score") or 0.0),
                float(row.get("match_density") or 0.0),
                float(row.get("match_compactness") or 0.0),
                1 if row.get("_assistant_bonus") else 0,
                float(row.get("_match_bm25") or 0.0),
                _timestamp_sort_key(row.get("last_timestamp") or row.get("timestamp")),
                float(row.get("mtime") or 0.0),
            ),
            reverse=True,
        )
    else:
        decorated.sort(
            key=_descriptive_sort_key,
            reverse=True,
        )
    decorated = _suppress_diagnostic_rows_when_content_exists(decorated, query)
    trimmed = []
    for row in decorated[:limit]:
        clean = dict(row)
        clean.pop("_bm25", None)
        clean.pop("_score", None)
        clean.pop("_match_bm25", None)
        clean.pop("_assistant_bonus", None)
        clean.pop("_closeout_score", None)
        clean.pop("_metadata_anchor_score", None)
        clean.pop("_exact_phrase_score", None)
        clean.pop("_workspace_match_score", None)
        clean.pop("_current_cwd_score", None)
        clean.pop("_artifact_penalty", None)
        clean.pop("_quality_score", None)
        clean.pop("_exact_identifier_score", None)
        clean.pop("_semantic_intent_score", None)
        clean.pop("_semantic_window_score", None)
        trimmed.append(clean)
    return trimmed


def _age_days(ts_str: str | None, now: datetime) -> float:
    """ISO timestamp -> age in days. Missing/malformed -> 365 (very-old fallback)."""
    if not ts_str:
        return 365.0
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return max(0.0, (now - dt).total_seconds() / 86400.0)
    except Exception:
        return 365.0


# Shared by sessions_for_cwd / list_recent / get_by_sid -- these feed
# positionally into _row_to_dict, so the column list must change in exactly
# one place.
_SESSION_COLUMNS = (
    "sid, path, provider, cwd, timestamp, last_timestamp, title, "
    "first_msg, last_msg, msg_count, mtime, coverage, source_size, '' AS context"
)


def sessions_for_cwd(conn: sqlite3.Connection, cwd: str, limit: int = 100) -> list[dict]:
    """Return sessions whose cwd is exactly `cwd` or a subdirectory of it.

    Raw prefix match on the stored cwd string, same semantics as the
    existing `--here` filter -- no path canonicalization, so casing/symlink
    differences aren't resolved here (consistent with prior --here behavior;
    a folder reached via a different alias/symlink spelling than the one
    recorded at index time won't match).
    """
    predicate, params = _folder_predicate(cwd)
    rows = conn.execute(
        f"""
        SELECT {_SESSION_COLUMNS}
        FROM sessions
        WHERE {predicate}
        ORDER BY COALESCE(last_timestamp, timestamp, '') DESC, mtime DESC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_recent(
    conn: sqlite3.Connection, limit: int = 100, cwd: str | None = None
) -> list[dict]:
    """Return recent sessions for the empty-query / initial-display state.

    Ordered by last activity (the JSONL's most recent event timestamp), so
    a session resumed today floats to the top even if it was started weeks
    ago. Falls back to start timestamp when last_timestamp is missing
    (older index rows, malformed sessions); mtime is the final tiebreaker.

    When `cwd` is given, sessions under that folder are both guaranteed to
    be included AND floated to the top -- a plain global top-`limit` query
    can otherwise squeeze a folder out entirely (nothing left for a "float
    to top" step to promote), and a naive prepend-only-if-missing merge
    would guarantee presence without actually floating a folder session
    that's already inside the global slice. At most half of `limit` (or
    however many slots the global slice didn't fill) is reserved for
    folder-only sessions, so a folder with a lot of old history can't
    evict every genuinely-recent cross-project session from the display.
    """
    rows = conn.execute(
        f"""
        SELECT {_SESSION_COLUMNS}
        FROM sessions
        ORDER BY COALESCE(last_timestamp, timestamp, '') DESC, mtime DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    recent = [_row_to_dict(r) for r in rows]
    if not cwd:
        return recent
    folder_cap = max(limit - len(recent), limit // 2, 1)
    folder_sessions = sessions_for_cwd(conn, cwd, limit=folder_cap)
    folder_ids = {s["session_id"] for s in folder_sessions}
    rest = [s for s in recent if s["session_id"] not in folder_ids]
    return (folder_sessions + rest)[:limit]


def get_by_sid(conn: sqlite3.Connection, sid: str) -> dict | None:
    """Look up one session by its ID. Used to resolve fzf's selection."""
    row = conn.execute(
        f"""
        SELECT {_SESSION_COLUMNS}
        FROM sessions
        WHERE sid = ?
        """,
        (sid,),
    ).fetchone()
    return _row_to_dict(row) if row else None


def _row_to_dict(r) -> dict:
    # Search queries intentionally select a narrow historic shape while the
    # picker list selects the manifest fields too. Keep both readers stable.
    has_manifest = len(r) >= 14
    return {
        "session_id": r[0],
        "path": r[1],
        "provider": r[2],
        "cwd": r[3],
        "timestamp": r[4],
        "last_timestamp": r[5],
        "name": r[6],
        "first_msg": r[7],
        "last_msg": r[8],
        "msg_count": r[9] or 0,
        "mtime": r[10],
        "coverage": (r[11] if has_manifest else "complete") or "complete",
        "source_size": (r[12] if has_manifest else 0) or 0,
        "context": r[13] if has_manifest else r[11],
    }
