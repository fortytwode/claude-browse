"""Read-only proof that a board session still owns a local terminal.

Runtime heartbeats are deliberately not input to this module.  A session is
open only when its provider's native process artefacts identify the same live,
terminal-backed conversation on this host.
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from claude_browse.providers import codex as codex_provider

Presence = Literal["open", "closed", "unknown"]

CACHE_TTL_S = 5.0
COMMAND_TIMEOUT_S = 1.0
TOTAL_SCAN_TIMEOUT_S = 3.0
METADATA_SCAN_BYTES = 64 * 1024


@dataclass(frozen=True)
class _Scan:
    """Result of a provider-root scan, including verified partial evidence.

    ``uncertain`` is intentionally separate from ``open``: a descriptor that
    almost matches is evidence that guessing closed would be unsafe.
    """

    complete: bool
    open_ids: frozenset[str] = frozenset()
    uncertain_ids: frozenset[str] = frozenset()
    live: tuple[_LiveSession, ...] = ()
    verified_ttys: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _LiveSession:
    """A provider-native, terminal-backed conversation safe to enroll."""

    session_id: str
    provider: str
    cwd: str
    path: str | None = None


_cache: dict[tuple[str, str], tuple[float, _Scan]] = {}
_terminal_cache: tuple[tuple[str, str], float, list[dict]] | None = None


def _hostname() -> str:
    return socket.gethostname()


def _claude_sessions_root() -> Path:
    return Path.home() / ".claude" / "sessions"


def _codex_sessions_root() -> Path:
    # Read at call time so provider configuration/test fixtures remain the
    # source of truth rather than duplicating a stale home-directory constant.
    return Path(codex_provider.CODEX_SESSIONS_DIR)


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed native inspection commands
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _clear_cache() -> None:
    """Test-only cache reset; production refreshes through the TTL."""
    global _terminal_cache
    _cache.clear()
    _terminal_cache = None


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("presence scan deadline elapsed")
    return min(COMMAND_TIMEOUT_S, remaining)


def _command(args: list[str], deadline: float) -> str:
    result = _run(args, _remaining(deadline))
    if result.returncode != 0:
        raise RuntimeError(f"native inspection failed: {args[0]}")
    return result.stdout


def _claude_pid_command(pid: int, deadline: float) -> str | None:
    """Inspect one Claude PID, distinguishing macOS's absent-PID response."""
    result = _run(
        ["ps", "-p", str(pid), "-o", "pid=", "-o", "tty=", "-o", "comm=", "-o", "lstart="],
        _remaining(deadline),
    )
    # `ps -p` on macOS reports an otherwise normal, absent selected PID as
    # exit 1 with no output.  Do not generalize this exception to other
    # commands or non-empty error output: those leave the scan incomplete.
    if result.returncode == 1 and not result.stdout and not result.stderr:
        return None
    if result.returncode != 0:
        raise RuntimeError("native inspection failed: ps")
    return result.stdout


def _terminal_tty(value: str) -> bool:
    return bool(value and value not in {"?", "??", "-"})


def _command_is(command: str, expected: str) -> bool:
    return Path(command).name == expected


def _parse_ps_line(line: str, fields: int) -> tuple[str, ...] | None:
    values = line.strip().split(maxsplit=fields - 1)
    if len(values) != fields:
        return None
    return tuple(values)


def _same_start(recorded: object, observed: str) -> bool:
    if not recorded:
        return True
    recorded_value = " ".join(str(recorded).split())
    observed_value = " ".join(observed.split())
    if recorded_value == observed_value:
        return True
    # Claude's pid artefact currently stores this clock in UTC, while macOS
    # ``ps lstart`` renders local time.  Accept only that host offset, never
    # an arbitrary close-enough timestamp, so PID reuse still fails proof.
    try:
        recorded_dt = datetime.strptime(recorded_value, "%a %b %d %H:%M:%S %Y")
        observed_dt = datetime.strptime(observed_value, "%a %b %d %H:%M:%S %Y")
        offset = datetime.now().astimezone().utcoffset()
    except ValueError:
        return False
    return offset is not None and observed_dt - recorded_dt == offset


def _scan_claude(root: Path, deadline: float) -> _Scan:
    complete = True
    open_ids: set[str] = set()
    uncertain: set[str] = set()
    live: dict[str, _LiveSession] = {}
    ttys: dict[str, set[str]] = {}
    try:
        try:
            entries = list(root.iterdir())
        except FileNotFoundError:
            return _Scan(True)
        except OSError:
            return _Scan(False)

        for path in entries:
            if time.monotonic() >= deadline:
                complete = False
                break
            if path.suffix != ".json" or not path.stem.isdecimal():
                continue
            try:
                with path.open("rb") as handle:
                    payload = json.loads(handle.read(METADATA_SCAN_BYTES))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                # The filename carries no session identity, so this makes the
                # scan incomplete rather than declaring unrelated rows closed.
                complete = False
                continue
            if not isinstance(payload, dict):
                complete = False
                continue
            sid = payload.get("sessionId")
            pid = payload.get("pid")
            if not isinstance(sid, str) or not sid or not isinstance(pid, int):
                complete = False
                if isinstance(sid, str) and sid:
                    uncertain.add(sid)
                continue
            if pid != int(path.stem):
                uncertain.add(sid)
                continue
            try:
                output = _claude_pid_command(pid, deadline)
            except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                complete = False
                uncertain.add(sid)
                continue
            if output is None:
                continue
            process = next((
                parsed for line in output.splitlines()
                if (parsed := _parse_ps_line(line, 4)) is not None
            ), None)
            if process is None:
                # Missing PID is a completed, unmatched check; a stale
                # metadata file cannot make its former session unknown.
                continue
            actual_pid, tty, command, started = process
            if (
                actual_pid != str(pid)
                or not _terminal_tty(tty)
                or not _command_is(command, "claude")
                or not _same_start(payload.get("procStart"), started)
            ):
                uncertain.add(sid)
                continue
            open_ids.add(sid)
            ttys.setdefault(sid, set()).add(tty)
            cwd = payload.get("cwd")
            live[sid] = _LiveSession(
                sid, "claude", cwd if isinstance(cwd, str) else ""
            )
    except (OSError, TimeoutError):
        complete = False
    open_ids.difference_update(uncertain)
    return _Scan(
        complete,
        frozenset(open_ids),
        frozenset(uncertain),
        tuple(candidate for sid, candidate in live.items() if sid in open_ids),
        frozenset(tty for sid in open_ids for tty in ttys[sid]),
    )


def _parse_processes(output: str) -> list[tuple[str, str, str]]:
    processes: list[tuple[str, str, str]] = []
    for line in output.splitlines():
        parsed = _parse_ps_line(line, 3)
        if parsed is not None:
            processes.append((parsed[0], parsed[1], parsed[2]))
    return processes


def _lsof_descriptors(output: str) -> list[tuple[str, str]]:
    """Return ``(access, path)`` pairs from machine-readable lsof output."""
    descriptors: list[tuple[str, str]] = []
    access = ""
    for line in output.splitlines():
        if not line:
            continue
        field, value = line[0], line[1:]
        if field == "f":
            access = ""
        elif field == "a":
            access = value
        elif field == "n" and access:
            descriptors.append((access, value))
    return descriptors


def _within_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _codex_descriptor_identity(
    path: Path, deadline: float
) -> tuple[str, bool, _LiveSession | None] | None:
    """Read the first bounded session_meta identity, never transcript text."""
    filename_sid = codex_provider._session_id_from_path(str(path))
    if time.monotonic() >= deadline:
        raise TimeoutError("presence scan deadline elapsed")
    try:
        with path.open("rb") as handle:
            chunk = handle.read(METADATA_SCAN_BYTES)
    except OSError:
        return filename_sid, False, None
    if not path.name.startswith("rollout-"):
        return filename_sid, False, None
    for raw in chunk.splitlines():
        try:
            record = json.loads(raw)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            continue
        payload = record.get("payload") or {}
        if not isinstance(payload, dict):
            return filename_sid, False, None
        sid = payload.get("id")
        if not isinstance(sid, str) or sid != filename_sid:
            return filename_sid, False, None
        thread_source = payload.get("thread_source")
        if not isinstance(thread_source, str) or thread_source.lower() == "subagent":
            return sid, False, None
        source = str(payload.get("source") or "").strip().lower()
        originator = str(payload.get("originator") or "").strip().lower()
        user_root = (
            thread_source.strip().lower() == "user"
            and source == "cli"
            and originator == "codex-tui"
        )
        cwd = payload.get("cwd")
        enrollment = (
            _LiveSession(sid, "codex", cwd if isinstance(cwd, str) else "", str(path))
            if user_root else None
        )
        return sid, True, enrollment
    return filename_sid, False, None


def _codex_process_candidates(pid: str, root: Path, deadline: float, binding=None):
    """A hook identifies an interaction, never disambiguates cached writers.

    A silent /resume to an already loaded thread may emit no selection hook.
    Even the latest binding cannot safely choose among multiple writers.
    """
    lsof = _command(["lsof", "-n", "-P", "-Ffan", "-p", pid], deadline)
    candidates = []
    for access, raw_path in _lsof_descriptors(lsof):
        path = Path(raw_path)
        if path.suffix != ".jsonl" or not _within_root(path, root):
            continue
        identity = _codex_descriptor_identity(path, deadline)
        if identity is not None:
            candidates.append((access, path, identity))
    writers = [item for item in candidates if item[0] in {"w", "u"} and item[2][1]]
    for access, path, (sid, valid, enrollment) in candidates:
        selected = (
            binding is not None and sid == binding.session_id
            and path.resolve() == Path(binding.path).resolve()
        )
        proven = valid and access in {"w", "u"} and len(writers) == 1
        if binding is not None and not selected:
            proven = False
        if proven and selected:
            enrollment = _LiveSession(sid, "codex", binding.cwd, str(path))
        yield sid, proven, enrollment


def _scan_codex(root: Path, deadline: float) -> _Scan:
    from claude_browse.board import terminal_bindings

    open_counts: dict[str, int] = {}
    uncertain: set[str] = set()
    live: dict[str, _LiveSession] = {}
    ttys: dict[str, str] = {}

    def result(complete: bool) -> _Scan:
        uncertain.update(sid for sid, count in open_counts.items() if count != 1)
        open_ids = {sid for sid in open_counts if sid not in uncertain}
        return _Scan(
            complete,
            frozenset(open_ids),
            frozenset(uncertain),
            tuple(candidate for sid, candidate in live.items() if sid in open_ids),
            frozenset(ttys[sid] for sid in open_ids),
        )

    try:
        output = _command(["ps", "-axo", "pid=,tty=,comm="], deadline)
        processes = _parse_processes(output)
        bindings = terminal_bindings.read_verified("codex", deadline)
    except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
        return _Scan(False)

    for pid, tty, command in processes:
        if time.monotonic() >= deadline:
            return result(False)
        if not _terminal_tty(tty) or not _command_is(command, "codex"):
            continue
        try:
            candidates = list(_codex_process_candidates(pid, root, deadline, bindings.get(int(pid))))
        except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
            return result(False)
        for sid, proven, enrollment in candidates:
            if not proven:
                uncertain.add(sid)
                continue
            open_counts[sid] = open_counts.get(sid, 0) + 1
            ttys[sid] = tty
            if open_counts[sid] > 1:
                uncertain.add(sid)
            if enrollment is not None:
                live[sid] = enrollment
    return result(True)


def _scan_cached(provider: str, root: Path, deadline: float) -> _Scan:
    key = (provider, str(root.resolve()))
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < CACHE_TTL_S:
        return cached[1]
    # A scan that never starts because another provider used the request's
    # aggregate budget is only unknown for this request, never a cache entry.
    if now >= deadline:
        return _Scan(False)
    scan = _scan_claude(root, deadline) if provider == "claude" else _scan_codex(root, deadline)
    _cache[key] = (now, scan)
    return scan


def snapshot(rows: list[dict]) -> dict[str, Presence]:
    """Return verified local terminal presence for the supplied runtime rows.

    A provider scan happens once per provider/root cache key.  Rows are
    filtered *after* the scan so a cached result never sticks to a prior task
    candidate set.  This function has no store, hook, or provider-state writes.
    """
    result: dict[str, Presence] = {}
    local: dict[str, list[str]] = {"claude": [], "codex": []}
    host = _hostname()
    for row in rows:
        sid = row.get("session_id")
        if not isinstance(sid, str) or not sid:
            continue
        result[sid] = "unknown"
        provider = row.get("provider") or "claude"
        if (
            isinstance(provider, str)
            and provider in local
            and isinstance(row.get("host"), str)
            and row["host"] == host
        ):
            local[provider].append(sid)

    deadline = time.monotonic() + TOTAL_SCAN_TIMEOUT_S
    for provider, ids in local.items():
        if not ids:
            continue
        root = _claude_sessions_root() if provider == "claude" else _codex_sessions_root()
        scan = _scan_cached(provider, root, deadline)
        for sid in ids:
            if sid in scan.uncertain_ids:
                result[sid] = "unknown"
            elif sid in scan.open_ids:
                result[sid] = "open"
            elif not scan.complete:
                result[sid] = "unknown"
            else:
                result[sid] = "closed"
    return result


def live_sessions() -> list[dict[str, str]]:
    """Return verified local user conversations from cached native evidence.

    FTS and board runtime rows are deliberately not consulted: they may enrich
    a later task, but cannot establish that a terminal is alive.  Verified
    candidates survive partial scans; unverified or conflicting identities
    are withheld by the scanner even when other records cannot be checked.
    """
    records: list[dict[str, str]] = []
    deadline = time.monotonic() + TOTAL_SCAN_TIMEOUT_S
    for provider, root in (
        ("claude", _claude_sessions_root()),
        ("codex", _codex_sessions_root()),
    ):
        scan = _scan_cached(provider, root, deadline)
        for session in scan.live:
            record = {
                "session_id": session.session_id,
                "provider": session.provider,
                "cwd": session.cwd,
            }
            if session.path:
                record["path"] = session.path
            records.append(record)
    return sorted(records, key=lambda record: (record["provider"], record["session_id"]))


def unidentified_terminals() -> list[dict]:
    """List local provider terminals whose current conversation is unproven.

    A live process is enough to show a window, never enough to enroll a
    conversation. In particular, fork/resume argv and daemon-loaded threads
    do not identify the thread currently selected by a terminal client.
    """
    global _terminal_cache
    roots = (_claude_sessions_root(), _codex_sessions_root())
    key = tuple(str(root.resolve()) for root in roots)
    now = time.monotonic()
    if _terminal_cache and _terminal_cache[0] == key and now - _terminal_cache[1] < CACHE_TTL_S:
        return [dict(window) for window in _terminal_cache[2]]

    deadline = now + TOTAL_SCAN_TIMEOUT_S
    try:
        output = _command(["ps", "-axo", "pid=,tty=,comm=,lstart="], deadline)
    except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
        # Do not cache a failed inventory as a verified absence of windows.
        return []

    verified_ttys = set().union(*(
        _scan_cached(provider, root, deadline).verified_ttys
        for provider, root in zip(("claude", "codex"), roots)
    ))
    seen: set[tuple[str, str]] = set()
    windows: list[dict] = []
    for line in output.splitlines():
        process = _parse_ps_line(line, 4)
        if process is None:
            continue
        pid, tty, command, started = process
        provider = Path(command).name
        if (
            provider not in {"claude", "codex"} or not pid.isdecimal() or int(pid) <= 0
            or not _terminal_tty(tty) or tty in verified_ttys or (provider, tty) in seen
        ):
            continue
        seen.add((provider, tty))
        cwd = ""
        try:
            lsof = _command(["lsof", "-n", "-P", "-Ffan", "-p", pid], deadline)
            descriptor = ""
            for field in lsof.splitlines():
                if field.startswith("f"):
                    descriptor = field[1:]
                elif descriptor == "cwd" and field.startswith("n/"):
                    cwd = field[1:]
                    break
        except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
            # CWD enrichment failing must not hide an observed live terminal.
            pass
        windows.append({
            "pid": int(pid), "tty": tty, "provider": provider,
            "cwd": cwd, "started": started,
        })
    windows.sort(key=lambda window: (window["tty"], window["provider"], window["pid"]))
    _terminal_cache = (key, now, windows)
    return [dict(window) for window in windows]


def verified_process_tty(pid: int, provider: str, started: str) -> tuple[str | None, str]:
    """Fresh process proof for focusing a window with no conversation identity.

    The start clock must be the exact local ``ps lstart`` value returned by
    ``unidentified_terminals``. Never accept a missing clock or a reused PID.
    This deliberately proves no session identity and cannot authorize transfer.
    """
    if (
        type(pid) is not int or pid <= 0 or not isinstance(provider, str)
        or provider not in {"claude", "codex"}
        or not isinstance(started, str) or not started.strip()
    ):
        return None, "The terminal has no valid process identity."
    try:
        datetime.strptime(started, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None, "The terminal has no valid process start time."
    try:
        output = _claude_pid_command(pid, time.monotonic() + TOTAL_SCAN_TIMEOUT_S)
        processes = [
            parsed for line in (output or "").splitlines()
            if (parsed := _parse_ps_line(line, 4)) is not None
        ]
        if len(processes) == 1:
            actual_pid, tty, command, observed = processes[0]
            if (
                actual_pid == str(pid) and _command_is(command, provider)
                and _terminal_tty(tty) and " ".join(observed.split()) == " ".join(started.split())
            ):
                return tty, ""
        return None, "The terminal exited or its process identity changed."
    except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
        return None, "Terminal verification was unavailable; no window was focused."


def verified_terminal_tty(session_id: str, provider: str) -> tuple[str | None, str]:
    """Return one native Terminal TTY only when session identity is proven.

    Presence answers the cheaper question "is this thread open?".  Bringing a
    window forward needs stronger evidence: one exact provider process and one
    terminal TTY.  This deliberately performs a fresh, bounded scan rather
    than relying on the presence cache, since a PID or tab can disappear
    between a board refresh and a click.
    """
    if not isinstance(session_id, str) or not session_id:
        return None, "The task has no valid session identity."
    if provider not in {"claude", "codex"}:
        return None, "This provider cannot be focused locally."

    deadline = time.monotonic() + TOTAL_SCAN_TIMEOUT_S
    try:
        if provider == "claude":
            claude_matches: set[tuple[int, str]] = set()
            root = _claude_sessions_root()
            try:
                entries = list(root.iterdir())
            except FileNotFoundError:
                return None, "Claude session metadata is not available on this Mac."
            for path in entries:
                if path.suffix != ".json" or not path.stem.isdecimal():
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError
                try:
                    with path.open("rb") as handle:
                        payload = json.loads(handle.read(METADATA_SCAN_BYTES))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(payload, dict) or payload.get("sessionId") != session_id:
                    continue
                pid = payload.get("pid")
                if not isinstance(pid, int) or pid != int(path.stem):
                    return None, "Claude process identity could not be verified."
                output = _claude_pid_command(pid, deadline)
                if output is None:
                    # A resumed session can leave an exited PID file behind.
                    # Only a definitively absent process can be ignored.
                    continue
                process = next((
                    parsed for line in output.splitlines()
                    if (parsed := _parse_ps_line(line, 4)) is not None
                ), None)
                if process is None:
                    return None, "Claude process identity could not be verified."
                actual_pid, tty, command, started = process
                if (
                    actual_pid != str(pid)
                    or not _terminal_tty(tty)
                    or not _command_is(command, "claude")
                    or not _same_start(payload.get("procStart"), started)
                ):
                    return None, "Claude process identity could not be verified."
                claude_matches.add((pid, tty))
            if len(claude_matches) != 1:
                return None, "No uniquely verified Claude terminal is open for this task."
            return claude_matches.pop()[1], ""

        from claude_browse.board import terminal_bindings

        output = _command(["ps", "-axo", "pid=,tty=,comm="], deadline)
        bindings = terminal_bindings.read_verified("codex", deadline)
        matches: set[tuple[str, str]] = set()
        uncertain = False
        root = _codex_sessions_root()
        for pid, tty, command in _parse_processes(output):
            if not _terminal_tty(tty) or not _command_is(command, "codex"):
                continue
            for sid, proven, _enrollment in _codex_process_candidates(
                pid, root, deadline, bindings.get(int(pid))
            ):
                if sid != session_id:
                    continue
                if not proven:
                    uncertain = True
                else:
                    matches.add((pid, tty))
        if uncertain or len(matches) != 1:
            return None, "No uniquely verified Codex terminal is open for this task."
        return next(iter(matches))[1], ""
    except (OSError, RuntimeError, TimeoutError, subprocess.TimeoutExpired):
        return None, "Terminal verification was unavailable; no window was focused."
