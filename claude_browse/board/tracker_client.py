"""Optional desktop bridge. Keep Tracker authentication and imports in its own venv."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Lock


class TrackerError(RuntimeError):
    """Safe to display without exposing private CLI diagnostics or payloads."""


def _sessions(database, scope):
    """Join verified local captures to accepted operations for this signed-in account.

    The CLI lists captures, but has no batch endpoint for their links or checkpoints.
    Never infer a link from a repository, an unrelated item's update, or a queued write.
    """
    result = {}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        for association, provider, native_id in db.execute(
            "SELECT association_id, provider, native_id FROM pb_sessions WHERE host=?",
            (socket.gethostname(),),
        ):
            result[association] = {
                "provider": provider, "session_id": native_id, "association_id": association,
                "linked": [], "latest": None, "generation": 0,
            }
        # The local bindings are authoritative for removals. Scope them via the outbox
        # because pb_session_bindings itself does not carry an account or workspace ID.
        rows = db.execute("""
            SELECT b.association_id, b.item_id,
                   MAX(CASE WHEN json_extract(o.envelope, '$.action') = 'item.checkpoint'
                            AND o.association_id = b.association_id
                       THEN json_extract(o.result, '$.record.updated_at') END) AS checkpoint,
                   MAX(o.created_at) AS last_operation
            FROM pb_outbox o JOIN pb_session_bindings b
              ON b.association_id = COALESCE(o.association_id,
                     json_extract(o.envelope, '$.payload.association_id'))
             AND b.item_id = json_extract(o.envelope, '$.payload.item_id')
            WHERE o.state = 'accepted' AND o.origin = ? AND o.actor_sub = ?
              AND o.workspace_id = ? AND json_extract(o.envelope, '$.recovery_generation') = ?
              AND json_extract(o.envelope, '$.action') IN ('conversation.link', 'item.checkpoint')
              AND json_extract(o.result, '$.operation_id') = o.operation_id
              AND json_extract(o.result, '$.record.id') = b.item_id
            GROUP BY b.association_id, b.item_id
            ORDER BY checkpoint DESC, last_operation DESC, b.item_id
        """, scope)
        for association, item, checkpoint, _ in rows:
            session = result.get(association)
            if session is None:
                continue
            session["linked"].append(item)
            if checkpoint:
                ts = datetime.fromisoformat(checkpoint.replace("Z", "+00:00"))
                generation = round(ts.timestamp() * 1_000_000)
                if generation > session["generation"]:
                    session.update(latest=item, generation=generation)
                elif generation == session["generation"]:
                    session["latest"] = None  # Simultaneous evidence is ambiguous.
    return list(result.values())


def _metadata(board):
    spaces = {s["id"]: {"id": s["id"], "name": s["name"], "folders": []}
              for s in board["spaces"]}
    folders = {}
    for f in board["folders"]:
        folders[f["id"]] = f["name"]
        spaces[f["space_id"]]["folders"].append({"id": f["id"], "name": f["name"]})
    projects = [{
        "id": p["id"], "name": p["name"], "space": spaces[p["space_id"]]["name"],
        "space_id": p["space_id"], "folder_id": p.get("folder_id"),
        "folder": folders.get(p.get("folder_id"), ""), "repositories": p.get("repositories", []),
    } for p in board["contexts"] if not p.get("archived")]
    visible = {p["id"] for p in projects}
    items = [{"id": i["id"], "title": i["title"], "project_id": i["context_id"]}
             for i in board["items"] if i["context_id"] in visible]
    return {"projects": projects, "spaces": list(spaces.values()), "items": items}


def _scope(client, identity):
    return [client.origin, identity["sub"], identity["workspace_id"], identity["recovery_generation"]]


def _read_catalog(client, database, cached):
    identity = client.me()
    scope = _scope(client, identity)
    sessions = _sessions(database, scope)
    result = {"scope": scope, "sessions": sessions, "database": str(database)}
    linked = {item for s in sessions for item in s["linked"]}
    if scope != cached.get("scope") or linked.difference(cached.get("known", [])):
        board = client.snapshot()
        if (board["workspace_id"] != identity["workspace_id"]
                or board["recovery_generation"] != identity["recovery_generation"]
                or board.get("actor", {}).get("email", identity["email"]) != identity["email"]):
            raise TrackerError("Project Tracker sign-in changed. Refresh and try again.")
        result["metadata"] = _metadata(board)
    return result


class TrackerClient:
    def __init__(self):
        self.cli = Path.home() / "repos/project-tracker/.venv/bin/project-tracker"
        self._lock = Lock()
        self._cache = {}
        self._expires = 0
        self._metadata = {}
        self._database = None
        self._stamp = None
        self._links = {}

    @staticmethod
    def _linked(sessions):
        return {s["association_id"]: s for s in sessions if s["linked"]}

    def links_changed(self):
        """Probe local changes without starting the CLI for every session heartbeat."""
        path = self._database
        if not path:
            return False
        try:
            def stamp(file):
                try:
                    stat = file.stat()
                    return stat.st_ino, stat.st_mtime_ns, stat.st_size
                except FileNotFoundError:
                    return None

            stamp_now = stamp(path), stamp(path.with_name(path.name + "-wal"))
            if self._stamp == stamp_now:
                return False
            # Only use this read as a hint. The isolated helper must confirm the
            # signed-in account and the accepted bindings before anything is shown.
            linked = self._linked(_sessions(path, self._cache["scope"]))
            if any(set(row["linked"]).difference(self._links.get(key, {}).get("linked", []))
                   for key, row in linked.items()):
                # An existing item may have moved to a newly created project.
                self.invalidate_metadata()
            self._stamp = stamp_now
            return linked != self._links
        except (OSError, sqlite3.Error, ValueError):
            return False  # Normal background refresh handles unavailable storage.

    def invalidate_metadata(self):
        self._expires = 0

    @staticmethod
    def _run(argv, payload=None):
        env = os.environ.copy()
        for name in ("PYTHONPATH", "PYTHONHOME", "PROJECT_TRACKER_HANDOFF_CAPTURE"):
            env.pop(name, None)
        try:
            proc = subprocess.run(
                argv, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                timeout=60, env=env, check=False,
            )
            if proc.returncode == 0:
                value = json.loads(proc.stdout)
                if isinstance(value, dict):
                    return value
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        raise TrackerError("Project Tracker request failed. Check sign-in and pending changes before retrying.")

    def _helper(self, *args):
        return [self.cli.with_name("python"), "-I", Path(__file__).resolve(), *args]

    def _check_scope(self):
        # A chooser can stay open across a logout or account switch.
        expected = self._cache.get("scope")
        if not expected or self._run(self._helper("--scope")).get("scope") != expected:
            raise TrackerError("Project Tracker sign-in changed. Refresh before saving.")

    def catalog(self):
        with self._lock:
            cached = self._cache if time.monotonic() < self._expires else {}
            result = self._run(self._helper(), cached)
            sessions = result["sessions"]
            if result.get("database"):
                self._database = Path(result["database"])
                self._links = self._linked(sessions)
            if "metadata" in result:
                meta = result["metadata"]
                # Remember invisible or archived items too, to avoid refetching every poll.
                known = {i["id"] for i in meta["items"]}
                known.update(item for s in sessions for item in s["linked"])
                self._cache = {"scope": result["scope"], "known": sorted(known)}
                self._metadata = meta
                self._expires = time.monotonic() + 300
            scope_id = hashlib.sha256(json.dumps(result["scope"]).encode()).hexdigest()
            return {**self._metadata, "sessions": sessions, "scope_id": scope_id}

    def capture(self, provider, session_id, cwd):
        args = [self.cli, "session", "capture", f"--provider={provider}", f"--id={session_id}"]
        if cwd:
            args.append(f"--cwd={cwd}")
        result = self._run(args)
        if (result.get("native_id") != session_id or result.get("provider") != provider
                or not result.get("association_id")):
            raise TrackerError("Could not verify this conversation in Project Tracker.")
        return result["association_id"]

    def link(self, association_id, item_id):
        self._check_scope()
        result = self._run([self.cli, "session", "link", "--", association_id, item_id])
        confirmed_launch = (result.get("state") == "linked"
                            and result.get("item_id") == item_id
                            and result.get("association_id") == association_id)
        if not confirmed_launch and result.get("record", {}).get("id") != item_id:
            raise TrackerError("Could not confirm the conversation link. Refresh before retrying.")

    def _create(self, action, payload):
        with self._lock:
            self._check_scope()
            self._expires = 0
            result = self._run([self.cli, "command", action, "--payload-file", "-"], payload)
            record_id = result.get("record", {}).get("id")
            if not record_id:
                raise TrackerError("Could not confirm creation. Refresh before retrying.")
            return record_id

    def create_project(self, name, space_id, folder_id):
        return self._create("context.create", {
            "name": name, "space_id": space_id, "folder_id": folder_id or None,
        })

    def create_item(self, project_id, title):
        return self._create("item.create", {"context_id": project_id, "title": title})


if __name__ == "__main__":
    # Run only inside the separately installed Tracker interpreter. Never import its
    # storage overlay or OAuth dependencies into the Agent Board HTTP server.
    from product_board.bootstrap import activate

    home = activate().home
    from product_board.cli_auth import ClientConfig
    from product_board.client import BoardClient

    client = BoardClient(ClientConfig.load(home / "client.json"))
    if sys.argv[1:] == ["--scope"]:
        print(json.dumps({"scope": _scope(client, client.me())}))
    else:
        print(json.dumps(_read_catalog(client, home / "state.db", json.load(sys.stdin))))
