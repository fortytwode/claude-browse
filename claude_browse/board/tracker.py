"""Desktop-only Project Tracker projection. Never infer a link from a repository."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path

from .projects import _normalize_origin


def _key(task):
    return task.get("session_provider"), task.get("session_id")


def _repo(value):
    return _normalize_origin(value).removeprefix("github.com/")


class Catalog:
    def __init__(self, data, choices):
        self.scope = data["scope_id"]
        self.revision = secrets.token_hex(12)
        self.projects = {p["id"]: p for p in data["projects"]}
        self.spaces = data["spaces"]
        self.items = {i["id"]: i for i in data["items"]}
        self.sessions = {}
        self.rows = {}
        self.suggestions = {}
        for project in self.projects.values():
            for repo in project["repositories"]:
                self.suggestions.setdefault(_repo(repo), []).append(project["id"])
        for session in data["sessions"]:
            key = session["provider"], session["session_id"]
            if key in self.sessions:
                # Two captures with the same native identity cannot safely be distinguished.
                self.sessions[key] = None
                self.rows[key] = {"available": False, "reason": "Multiple captures for this thread"}
                continue
            self.sessions[key] = session
            self.rows[key] = self._resolve(session, choices.get(self.scope, {}).get(session["association_id"]))

    def _resolve(self, session, choice):
        linked = list(dict.fromkeys(
            self.items[item]["project_id"] for item in session["linked"]
            if item in self.items and self.items[item]["project_id"] in self.projects
        ))
        current = self.items.get(session["latest"], {}).get("project_id")
        if current not in linked:
            current = None
        if choice and choice[0] in linked and choice[1] >= session["generation"]:
            current = choice[0]
        incomplete = any(self.items.get(i, {}).get("project_id") not in self.projects for i in session["linked"])
        if not current and len(linked) == 1 and not incomplete:
            current = linked[0]
        return {"linked": linked, "current": current, "available": True, "incomplete": incomplete}

    def annotate(self, tasks):
        for task in tasks:
            provider, sid = _key(task)
            if provider not in ("claude", "codex") or not sid:
                continue
            row = self.rows.get((provider, sid), {"available": True})
            key = task.get("project_key", "")
            suggested = self.suggestions.get(_repo(key[5:]), []) if key and key.startswith("repo:") else []
            task["tracker"] = {"linked": [], "current": None, **row, "suggested": suggested}
        return {"scope_id": self.scope, "revision": self.revision,
                "projects": list(self.projects.values()), "spaces": self.spaces}


class Tracker:
    """One background refresh per desktop process. Rendering never waits on the network."""

    def __init__(self, client, path: Path):
        self.client = client
        self.path = path
        self.snapshot = None
        self._next = 0
        self._lock = threading.Lock()
        self._busy = threading.Lock()

    def _choices(self):
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text())
        except ValueError:
            logging.warning("Ignoring malformed Agent Board project preferences")
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            scope: {key: value for key, value in choices.items()
                    if isinstance(value, list) and len(value) == 2
                    and isinstance(value[0], str) and isinstance(value[1], int)}
            for scope, choices in data.items() if isinstance(choices, dict)
        }

    def _load(self):
        previous = self.snapshot
        catalog = Catalog(self.client.catalog(), self._choices())
        if (previous and previous.scope == catalog.scope and previous.rows == catalog.rows
                and previous.projects == catalog.projects and previous.spaces == catalog.spaces):
            catalog.revision = previous.revision
        self.snapshot = catalog
        self._next = time.monotonic() + 45

    def _refresh(self):
        try:
            self._load()
        except Exception as exc:
            logging.warning("Project Tracker unavailable (%s)", type(exc).__name__)
            self.snapshot = None
            self._next = time.monotonic() + 60
        finally:
            self._lock.release()

    def refresh_if_due(self, *, watch_links=False):
        if not self._lock.acquire(False):
            return
        try:
            if time.monotonic() >= self._next or (watch_links and self.snapshot and self.client.links_changed()):
                worker = threading.Thread(target=self._refresh, daemon=True)
                worker.start()
                return worker
        except Exception:
            self._lock.release()
            raise
        self._lock.release()

    def annotate(self, tasks):
        self.refresh_if_due()
        snapshot = self.snapshot
        if snapshot:
            return snapshot.annotate(tasks)
        return {"status": "unavailable" if self._next else "loading"}

    def items(self, project_id, scope):
        snapshot = self.snapshot
        if not snapshot or scope != snapshot.scope:
            raise ValueError("Project Tracker is unavailable")
        return [{"id": i["id"], "title": i["title"]} for i in snapshot.items.values()
                if i["project_id"] == project_id]

    def save(self, task, body):
        if not self._busy.acquire(False):
            raise ValueError("Another project change is in progress")
        try:
            with self._lock:
                return self._save(task, body)
        finally:
            self._busy.release()

    def _validate(self, task, body):
        def field(name, limit=256):
            value = body.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError(f"Invalid {name}")
            return value.strip()

        key = _key(task)
        if key != (field("provider"), field("session_id", 500)) or key[0] not in ("claude", "codex"):
            raise ValueError("Thread changed. Refresh before linking.")
        action = field("action")
        if action not in ("select", "link", "create_item", "create_project"):
            raise ValueError("Invalid project action")
        snapshot = self.snapshot
        if not snapshot or snapshot.scope != body.get("scope_id") or snapshot.sessions.get(key, {}) is None:
            raise ValueError("Cannot verify this thread in Project Tracker")
        project = item = name = space_id = folder_id = title = None
        if action == "create_project":
            name = field("name", 120)
            space_id = field("space_id")
            folder_id = field("folder_id") if body.get("folder_id") else None
            space = next((s for s in snapshot.spaces if s["id"] == space_id), None)
            if not space or (folder_id and not any(f["id"] == folder_id for f in space["folders"])):
                raise ValueError("Choose a valid space and folder")
            if any(p["name"].casefold() == name.casefold() and p["space_id"] == space_id
                   and p["folder_id"] == folder_id for p in snapshot.projects.values()):
                raise ValueError("This project already exists. Choose it from the list.")
        else:
            project = field("project_id")
            if project not in snapshot.projects:
                raise ValueError("Unknown project")
        if action == "select" and project not in snapshot.rows.get(key, {}).get("linked", []):
            raise ValueError("This project is not linked to the thread")
        if action == "link":
            item = field("item_id")
            if snapshot.items.get(item, {}).get("project_id") != project:
                raise ValueError("Choose work in the selected project")
        if action.startswith("create_"):
            title = field("title", 240)
        return action, project, item, name, space_id, folder_id, title

    def _save(self, task, body):
        action, project, item, name, space_id, folder_id, title = self._validate(task, body)
        snapshot = self.snapshot
        key = _key(task)
        session = snapshot.sessions.get(key)
        association = session["association_id"] if session else self.client.capture(*key, task.get("session_cwd"))
        stage = "No shared changes were requested."
        try:
            if action == "create_project":
                stage = "Check Project Tracker for the new project before retrying."
                project = self.client.create_project(name, space_id, folder_id)
            if action.startswith("create_"):
                stage = "Check the project for the new work item before retrying."
                item = self.client.create_item(project, title)
            if action != "select":
                stage = "Check the work item's conversation links before retrying."
                self.client.link(association, item)
            stage = "Check the project's current selection before retrying."
            self._remember(snapshot.scope, association, project)
        except Exception as exc:
            self._next = 0
            raise ValueError("Could not confirm the change. " + stage) from exc
        try:
            self._load()
        except Exception:
            self.snapshot = None
            self._next = 0
            return {"pending": True}
        pending = self.snapshot.rows.get(key, {}).get("current") != project
        if pending:
            # Retry a delayed read once without repeating the write.
            self.client.invalidate_metadata()
            self._next = 0
        return {"pending": pending}

    def _remember(self, scope, association, project):
        choices = self._choices()
        choices.setdefault(scope, {})[association] = [project, time.time_ns() // 1000]
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(choices))
        os.replace(temp, self.path)
