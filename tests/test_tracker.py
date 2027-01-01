"""Conversation-specific selection and mutation safety for the desktop bridge."""

from unittest.mock import Mock

import pytest

from claude_browse.board.tracker import Catalog, Tracker

TASK = {"session_id": "thread", "session_provider": "codex", "project_key": "repo:github.com/org/repo"}
BODY = {"provider": "codex", "session_id": "thread", "scope_id": "owner"}


@pytest.fixture
def data():
    return {
        "scope_id": "owner",
        "projects": [{"id": p, "name": p, "space_id": "space", "folder_id": None,
                      "repositories": ["org/repo"]} for p in ("one", "two")],
        "spaces": [{"id": "space", "folders": [{"id": "folder"}]}],
        "items": [{"id": "a", "title": "A", "project_id": "one"},
                  {"id": "b", "title": "B", "project_id": "two"}],
        "sessions": [{"provider": "codex", "session_id": "thread", "association_id": "assoc",
                      "linked": ["a", "b"], "latest": None, "generation": 0}],
    }


@pytest.fixture
def tracker(data, tmp_path):
    client = Mock()
    client.catalog.return_value = data
    service = Tracker(client, tmp_path / "choices.json")
    service._load()
    return service


def test_unrelated_threads_and_ambiguous_links(data):
    tasks = [dict(TASK), dict(TASK, session_id="other"), dict(TASK, session_provider="claude")]
    Catalog(data, {}).annotate(tasks)
    assert all(t["tracker"]["current"] is None for t in tasks)
    assert tasks[0]["tracker"]["linked"] == ["one", "two"]
    assert tasks[1]["tracker"]["linked"] == tasks[2]["tracker"]["linked"] == []
    assert tasks[1]["tracker"]["suggested"] == ["one", "two"]
    data["sessions"][0]["linked"] = ["a"]
    assert Catalog(data, {}).rows["codex", "thread"]["current"] == "one"
    data["sessions"][0]["linked"].append("unknown")
    assert Catalog(data, {}).rows["codex", "thread"]["current"] is None


def test_selection_persists_until_later_confirmed_checkpoint(tracker, data):
    session = data["sessions"][0]
    session.update(latest="b", generation=1)
    assert tracker.save(TASK, dict(BODY, action="select", project_id="one")) == {"pending": False}
    tracker.client.link.assert_not_called()
    restarted = Tracker(tracker.client, tracker.path)
    restarted._load()
    assert restarted.snapshot.rows["codex", "thread"]["current"] == "one"
    session["generation"] = tracker._choices()["owner"]["assoc"][1] + 1
    restarted._load()
    assert restarted.snapshot.rows["codex", "thread"]["current"] == "two"
    assert session["linked"] == ["a", "b"]


@pytest.mark.parametrize("change", [
    {"session_id": "stale"}, {"provider": "claude"}, {"scope_id": "old"},
    {"project_id": "two"}, {"item_id": "unknown"}, {"action": "delete"},
    {"action": "create_project", "name": "New", "space_id": "space", "folder_id": "wrong", "title": "Work"},
])
def test_rejects_invalid_changes_before_writing(tracker, change):
    body = dict(BODY, action="link", item_id="a", project_id="one")
    body.update(change)
    tracker.client.reset_mock()
    with pytest.raises(ValueError):
        tracker.save(TASK, body)
    assert not tracker.client.mock_calls


def test_new_project_capture_and_link(tracker, data):
    client = tracker.client
    data["sessions"].clear()
    tracker._load()
    client.capture.return_value = "captured"
    client.create_project.return_value = "three"
    client.create_item.return_value = "c"
    # The same name is valid in another folder. Stale reads must not claim confirmed visibility.
    result = tracker.save(TASK, dict(BODY, action="create_project", space_id="space",
                                    folder_id="folder", name="one", title="Chosen title"))
    assert result["pending"]
    assert tracker._next == 0
    client.invalidate_metadata.assert_called_once_with()
    client.capture.assert_called_once_with("codex", "thread", None)
    client.create_project.assert_called_once_with("one", "space", "folder")
    client.create_item.assert_called_once_with("three", "Chosen title")
    client.link.assert_called_once_with("captured", "c")


def test_failed_link_does_not_change_selection(tracker):
    tracker.client.link.side_effect = RuntimeError("private")
    with pytest.raises(ValueError, match="conversation links") as error:
        tracker.save(TASK, dict(BODY, action="link", item_id="a", project_id="one"))
    assert "private" not in str(error.value)
    assert tracker._choices() == {}


def test_invalid_preferences_and_unavailable_tracker(tracker):
    tracker.path.write_text("{")
    tracker._load()
    assert tracker.items("one", "owner") == [{"id": "a", "title": "A"}]
    tracker.client.catalog.side_effect = RuntimeError()
    tracker._lock.acquire()
    tracker._refresh()
    tasks = [dict(TASK)]
    assert tracker.annotate(tasks) == {"status": "unavailable"}
    assert "tracker" not in tasks[0]


def test_link_watch_bypasses_the_normal_interval_and_coalesces_reads(tracker, data, monkeypatch):
    jobs = []
    monkeypatch.setattr("threading.Thread.start", lambda thread: jobs.append(thread))
    revision = tracker.snapshot.revision
    tracker._load()
    assert tracker.snapshot.revision == revision
    tracker.client.links_changed.return_value = False
    tracker.refresh_if_due(watch_links=True)
    assert not jobs
    tracker.client.links_changed.return_value = True
    data["sessions"][0].update(linked=["b"])
    tracker.refresh_if_due(watch_links=True)
    tracker.refresh_if_due(watch_links=True)
    assert len(jobs) == 1
    jobs.pop().run()
    assert tracker.snapshot.revision != revision
    assert tracker.snapshot.rows["codex", "thread"]["current"] == "two"
