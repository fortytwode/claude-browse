"""Bridge tests use a private fixture and never send a Tracker command."""
import json
import socket
import sqlite3
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from claude_browse.board.tracker_client import TrackerClient, TrackerError, _read_catalog, _sessions

SCOPE = ["https://tracker.test", "owner", "work", "generation"]


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "state.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE pb_sessions (association_id, provider, native_id, host);
        CREATE TABLE pb_session_bindings (association_id, item_id);
        CREATE TABLE pb_outbox (operation_id, origin, actor_sub, workspace_id, envelope,
                               association_id, state, result, created_at);
    """)
    for session, host in (("a", socket.gethostname()), ("b", socket.gethostname()), ("c", "remote")):
        db.execute("INSERT INTO pb_sessions VALUES (?, 'codex', ?, ?)", (session, session, host))

    def add(item, second, *, state="accepted", action="item.checkpoint", actor="owner",
            bound=True, association="a"):
        when = f"2026-01-01T00:00:{second:02d}.000123Z"
        payload = {"item_id": item, "association_id": association}
        envelope = {"action": action, "payload": payload, "recovery_generation": SCOPE[3]}
        result = {"record": {"id": item, "updated_at": when}, "operation_id": second}
        if bound:
            db.execute("INSERT INTO pb_session_bindings VALUES (?, ?)", (association, item))
        db.execute("INSERT INTO pb_outbox VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
            second, SCOPE[0], actor, SCOPE[2], json.dumps(envelope),
            association if action == "item.checkpoint" else None, state, json.dumps(result), when,
        ))
        db.commit()

    db.commit()
    yield path, add
    db.close()


def test_accepted_activity_scoped_to_host_account_session_and_current_bindings(registry):
    path, add = registry
    add("first", 1)
    add("second", 2)
    add("no-checkpoint", 3, action="conversation.link")
    add("unconfirmed", 4, state="pending")
    add("other-user", 5, actor="someone-else")
    add("removed", 6, bound=False)
    add("inactive", 7, action="item.update")
    add("other-host", 8, association="c")
    by_id = {s["session_id"]: s for s in _sessions(path, SCOPE)}
    assert set(by_id) == {"a", "b"}
    assert by_id["a"]["linked"] == ["second", "first", "no-checkpoint"]
    assert by_id["a"]["latest"] == "second"
    assert by_id["a"]["generation"] == 1767225602000123
    assert by_id["b"]["linked"] == []
    assert by_id["b"]["latest"] is None
    assert _sessions(path, [*SCOPE[:3], "after-restore"])[0]["linked"] == []


def test_catalog_cache_requires_same_scope_and_all_linked_ids(registry):
    path, add = registry
    client = Mock(origin=SCOPE[0])
    client.me.return_value = {
        "sub": SCOPE[1], "workspace_id": SCOPE[2], "recovery_generation": SCOPE[3],
        "email": "owner@example.test",
    }
    client.snapshot.return_value = {
        **client.me.return_value,
        "spaces": [{"id": "s", "name": "Space"}],
        "folders": [{"id": "f", "name": "Folder", "space_id": "s"}],
        "contexts": [
            {"id": "p", "name": "Project", "space_id": "s", "folder_id": "f",
             "repositories": ["owner/repo"]},
            {"id": "old", "archived": True},
        ],
        "items": [
            {"id": "one", "title": "First", "context_id": "p", "description": "private"},
            {"id": "two", "title": "Hidden", "context_id": "old"},
        ],
    }
    cache = {"scope": SCOPE, "known": ["one"]}
    add("one", 1)
    assert "metadata" not in _read_catalog(client, path, cache)
    client.snapshot.assert_not_called()
    add("two", 2)
    data = _read_catalog(client, path, cache)["metadata"]
    assert data["items"] == [{"id": "one", "title": "First", "project_id": "p"}]
    assert data["projects"] == [{"id": "p", "name": "Project", "space": "Space",
                                "space_id": "s", "folder_id": "f", "folder": "Folder", "repositories": ["owner/repo"]}]
    assert data["spaces"][0]["folders"] == [{"id": "f", "name": "Folder"}]
    client.me.return_value["sub"] = "other"
    client.snapshot.return_value["actor"] = {"email": "another@example.test"}
    with pytest.raises(TrackerError):
        _read_catalog(client, path, {"scope": SCOPE, "known": ["one", "two"]})


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_external_links_trigger_refresh_only_for_accepted_local_changes(registry, monkeypatch, journal):
    path, add = registry
    client = TrackerClient()
    meta = {"projects": [], "items": [], "spaces": []}
    helper = Mock(side_effect=lambda *_: {"scope": SCOPE, "database": str(path),
                                         "metadata": meta, "sessions": _sessions(path, SCOPE)})
    monkeypatch.setattr(client, "_run", helper)
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=" + journal)
        client.catalog()
        assert not client.links_changed()
        add("unconfirmed", 1, state="pending")
        add("other", 2, actor="other")
        assert not client.links_changed()
        add("one", 3, action="conversation.link")
        assert client.links_changed()
        client.catalog()
        assert not client.links_changed()
        add("one", 4, bound=False)
        assert client.links_changed()
        client.catalog()
        writer.execute("DELETE FROM pb_session_bindings WHERE item_id='one'")
        writer.commit()
        assert client.links_changed()
    writer.close()
    assert helper.call_count == 3


def test_mutations_use_verified_capture_and_only_requested_payloads(monkeypatch):
    client = TrackerClient()
    run = Mock(side_effect=[
        {"native_id": "session", "provider": "claude", "association_id": "a"},
        {"record": {"id": "p"}}, {"record": {"id": "i"}}, {"record": {"id": "i"}},
        {"state": "linked", "item_id": "i", "association_id": "a"},
        {"native_id": "wrong", "provider": "codex", "association_id": "b"},
    ])
    monkeypatch.setattr(client, "_run", run)
    monkeypatch.setattr(client, "_check_scope", lambda: None)
    assert client.capture("claude", "session", "/work") == "a"
    assert client.create_project("Project", "s", None) == "p"
    assert client.create_item("p", "Title") == "i"
    client.link("a", "i")
    client.link("a", "i")
    with pytest.raises(TrackerError):
        client.capture("codex", "session", "/work")
    assert run.call_args_list[0].args[0][-3:] == ["--provider=claude", "--id=session", "--cwd=/work"]
    assert run.call_args_list[1].args[1] == {"name": "Project", "space_id": "s", "folder_id": None}
    assert run.call_args_list[2].args[1] == {"context_id": "p", "title": "Title"}
    assert run.call_args_list[3].args[0][1:] == ["session", "link", "--", "a", "i"]


def test_cli_failure_does_not_expose_diagnostics(monkeypatch):
    run = Mock(return_value=CompletedProcess([], 2, "private transcript", "private diagnostics"))
    monkeypatch.setattr("subprocess.run", run)
    with pytest.raises(TrackerError) as exc:
        TrackerClient._run(["tracker"], {"title": "Secret"})
    assert "private" not in str(exc.value)
    assert "Secret" not in str(run.call_args.args[0])
    assert json.loads(run.call_args.kwargs["input"])["title"] == "Secret"

def test_check_identity_before_shared_mutations(monkeypatch):
    client = TrackerClient()
    client._cache = {"scope": SCOPE}
    run = Mock(return_value={"scope": [SCOPE[0], "other", *SCOPE[2:]]})
    monkeypatch.setattr(client, "_run", run)
    with pytest.raises(TrackerError, match="sign-in changed"):
        client.create_item("p", "Private thread title")
    assert run.call_count == 1
    assert run.call_args.args[0][-1] == "--scope"


def test_catalog_provides_stable_opaque_scope_without_private_identity(monkeypatch):
    client = TrackerClient()
    meta = {"projects": [], "items": [], "spaces": []}
    run = Mock(side_effect=[
        {"scope": SCOPE, "sessions": [], "metadata": meta},
        {"scope": SCOPE, "sessions": []},
        {"scope": [*SCOPE[:3], "new-generation"], "sessions": [], "metadata": meta},
    ])
    monkeypatch.setattr(client, "_run", run)
    initial = client.catalog()
    assert "scope" not in initial
    assert len(initial["scope_id"]) == 64
    assert initial == client.catalog()
    assert initial["scope_id"] != client.catalog()["scope_id"]
