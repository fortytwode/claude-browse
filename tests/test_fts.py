"""Tests for claude_browse.fts: SQLite FTS5 indexer + search.

Each test gets its own temp database; nothing touches the user's real
~/.claude/cache/claude-browse-index.db.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import urllib.error
from collections import OrderedDict
from email.message import Message
from pathlib import Path

import pytest

from claude_browse import fts
from claude_browse.query import build_query_plan

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def db():
    """Fresh in-memory-equivalent FTS db for each test."""
    path = tempfile.mktemp(suffix=".db")
    conn = fts.open_db(path)
    yield conn
    conn.close()
    if os.path.exists(path):
        os.unlink(path)


@pytest.fixture(autouse=True)
def _isolated_index_environment(monkeypatch):
    monkeypatch.delenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_EMBEDDING_BATCH_SIZE", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_EMBEDDING_WINDOWS_PER_RUN", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_EMBEDDING_RETRIES", raising=False)
    monkeypatch.delenv("CLAUDE_BROWSE_DENSE_MIN_SCORE", raising=False)
    # Reindex tests control their provider record stream explicitly; never let
    # the developer's live CodeX corpus leak into an in-memory fixture.
    monkeypatch.setattr(fts.codex_provider, "list_metadata_records", lambda known=None: [])


def test_open_db_sets_busy_timeout(tmp_path):
    path = tmp_path / "index.db"
    conn = fts.open_db(str(path))
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == (
            fts.SQLITE_BUSY_TIMEOUT_MS
        )
    finally:
        conn.close()


def test_open_db_read_only_skips_schema_setup(monkeypatch, tmp_path):
    path = tmp_path / "index.db"
    conn = fts.open_db(str(path))
    conn.close()

    def fail_init(_conn):
        raise AssertionError("read-only opens must not initialize schema")

    monkeypatch.setattr(fts, "_init_schema", fail_init)
    read_conn = fts.open_db(str(path), read_only=True)
    try:
        assert read_conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert read_conn.execute("PRAGMA busy_timeout").fetchone()[0] == (
            fts.SQLITE_BUSY_TIMEOUT_MS
        )
        with pytest.raises(sqlite3.OperationalError):
            read_conn.execute("CREATE TABLE read_only_probe (id INTEGER)")
    finally:
        read_conn.close()


def _seed(conn, sid: str, corpus: str, **meta) -> None:
    """Insert one session with a synthetic corpus, bypassing the file walk.

    `corpus` is treated as user_text by default (preserves pre-v3 test
    semantics: 'this text exists' -> findable). Per-column overrides via
    fts_cwd / fts_title / fts_first_msg / fts_user / fts_asst / fts_boiler
    let v1-ranker tests target specific fields.
    """
    now = time.time()
    timestamp = meta.get("timestamp", "2026-05-01T10:00:00Z")
    conn.execute(
        """
        INSERT INTO sessions (sid, path, provider, cwd, timestamp, last_timestamp,
                              title, first_msg, last_msg, msg_count, mtime,
                              indexed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            sid,
            meta.get("path", f"/tmp/{sid}.jsonl"),
            meta.get("provider", "claude"),
            meta.get("cwd", "/tmp"),
            timestamp,
            meta.get("last_timestamp", timestamp),
            meta.get("title", f"Title for {sid}"),
            meta.get("first_msg", f"first message for {sid}"),
            meta.get("last_msg", ""),
            meta.get("msg_count", 4),
            meta.get("mtime", now),
            now,
        ),
    )
    conn.execute(
        """INSERT INTO sessions_fts
           (sid, cwd, title, first_msg, user_text, asst_text, boilerplate)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            sid,
            meta.get("fts_cwd", meta.get("cwd", "")),
            meta.get("fts_title", ""),
            meta.get("fts_first_msg", ""),
            meta.get("fts_user", corpus),
            meta.get("fts_asst", ""),
            meta.get("fts_boiler", ""),
        ),
    )
    segments = meta.get("segments")
    if segments is None:
        segments = [
            (
                "user",
                corpus,
                meta.get("last_timestamp", timestamp),
            )
        ]
    for idx, (role, text, segment_ts) in enumerate(segments, 1):
        cur = conn.execute(
            """
            INSERT INTO segments (sid, segment_idx, role, timestamp, text)
            VALUES (?, ?, ?, ?, ?)
            """,
            (sid, idx, role, segment_ts, text),
        )
        conn.execute(
            """
            INSERT INTO segments_fts (rowid, sid, role, segment_idx, timestamp, text)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cur.lastrowid, sid, role, idx, segment_ts, text),
        )
    conn.commit()


def _refresh_semantic(conn) -> None:
    for (sid,) in conn.execute("SELECT sid FROM sessions").fetchall():
        fts._reindex_semantic_windows_from_segments(conn, sid)
    fts._refresh_semantic_index(conn)
    conn.commit()


def _dense_vector_for_text(text: str) -> list[float]:
    lowered = text.lower()
    if "ravi" in lowered or "performance review" in lowered:
        return [1.0, 0.0]
    return [0.0, 1.0]


# --- normalize_query -------------------------------------------------------


def test_normalize_single_word_is_token_match():
    """'runna' should query as a quoted FTS5 token, not a fuzzy match."""
    assert fts.normalize_query("runna") == '"runna"'


def test_normalize_two_words_is_phrase():
    """'runna sca2' typed bare is one FTS5 phrase clause, not two AND tokens."""
    assert fts.normalize_query("runna sca2") == '"runna sca2"'


def test_normalize_wildcard_words_stay_AND():
    """A prefix wildcard cannot live inside a phrase, so the terms stay AND."""
    assert fts.normalize_query("runna sca*") == '"runna" "sca"*'


def test_normalize_quoted_is_phrase():
    """'"runna sca2"' (quoted) becomes an FTS5 phrase clause."""
    assert fts.normalize_query('"runna sca2"') == '"runna sca2"'


def test_normalize_mixed_word_and_phrase():
    assert (
        fts.normalize_query('runna "sca2 v3"')
        == '"runna" "sca2 v3"'
    )


def test_normalize_bare_AND_quoted_as_literal():
    """Bare 'AND' must be quoted so it doesn't trigger FTS5's operator."""
    assert fts.normalize_query("AND") == '"AND"'


def test_normalize_empty():
    assert fts.normalize_query("") == ""
    assert fts.normalize_query("   ") == ""


def test_normalize_internal_quote_escaped():
    """Embedded double-quote becomes "" inside an FTS5 phrase."""
    assert fts.normalize_query('say "hi"') == '"say" "hi"'


def test_normalize_descriptive_query_drops_filler_words():
    assert (
        fts.normalize_query("bring me the thread where i was asking about nevena feedback")
        == '"nevena" "feedback"'
    )


# --- search semantics ------------------------------------------------------


def test_search_single_word_exact_token(db):
    _seed(db, "s1", "the runna deck is ready")
    _seed(db, "s2", "running fast and loose")
    _seed(db, "s3", "rangoon was nice")

    sids = [r["session_id"] for r in fts.search(db, "runna")]
    # Only s1 has the literal token 'runna' (s2 has 'running', s3 'rangoon')
    assert sids == ["s1"]


def test_search_two_words_is_phrase(db):
    _seed(db, "s1", "the runna sca2 deck is ready")
    _seed(db, "s2", "runna and sca2 mentioned with gap")
    _seed(db, "s3", "only sca2 mentioned here")

    results = fts.search(db, "runna sca2")
    # Bare words typed together are a phrase: s2 mentions both words but not
    # adjacent, so it must not surface as a broad AND match.
    assert [r["session_id"] for r in results] == ["s1"]
    assert "phrase_fallback" not in results[0]


def test_matching_session_ids_two_words_is_phrase_then_relaxes(db):
    _seed(db, "s1", "the runna sca2 deck is ready")
    _seed(db, "s2", "runna and sca2 mentioned with gap")

    # Work search follows the picker: the phrase wins while it has hits...
    assert fts.matching_session_ids(db, "runna sca2") == ["s1"]
    # ...and relaxes to AND over the same words only when nothing has it.
    assert sorted(fts.matching_session_ids(db, "sca2 runna")) == ["s1", "s2"]


def test_matching_session_ids_scoped_work_search_relaxes_after_outside_phrase_hit(db):
    _seed(db, "outside_work", "the runna sca2 deck is ready")
    _seed(db, "task_thread", "runna and sca2 are mentioned with a gap")

    # A global phrase hit must not stop the fallback sequence before it finds
    # the relaxed lexical hit that belongs to the supplied Work task set.
    assert fts.matching_session_ids(
        db,
        "runna sca2",
        candidate_sids=["task_thread"],
    ) == ["task_thread"]


def test_matching_session_ids_scoped_work_search_adds_sparse_semantic_hits(db):
    """Natural-language Work queries inspect only task-linked sessions."""
    _seed(
        db,
        "anna_review",
        "We had our regular 1:1 check-in with Anna and agreed her next steps.",
    )
    _seed(
        db,
        "unrelated_anna",
        "Anna's birthday gathering for the office is ready.",
    )
    _refresh_semantic(db)

    query = "find threads where I did a one-on-one review of Anna"

    # The phrase-aware lexical path cannot turn one-on-one into 1:1. The
    # scoped sparse window index recovers the task session, and must never
    # add a similarly named session outside the visible Work candidates.
    assert fts.matching_session_ids(db, query) == []
    assert fts.matching_session_ids(
        db,
        query,
        candidate_sids=["anna_review"],
    ) == ["anna_review"]


def test_matching_session_ids_scoped_work_search_uses_dense_vectors(db, monkeypatch):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    _seed(db, "career_chat", "I met Bianca to talk through her next role.")
    _seed(db, "outside_work", "We discussed an unrelated product roadmap.")
    _refresh_semantic(db)

    def fake_embeddings(texts, *, model, dimensions):
        assert dimensions == 2
        vectors = []
        for text in texts:
            lowered = text.lower()
            vectors.append(
                [1.0, 0.0]
                if "bianca" in lowered or "leadership conversation" in lowered
                else [0.0, 1.0]
            )
        return vectors

    monkeypatch.setattr(fts, "_request_openai_embeddings", fake_embeddings)
    fts._sync_dense_embeddings(db)

    assert fts.matching_session_ids(
        db,
        "find my private leadership conversation",
        candidate_sids=["career_chat"],
    ) == ["career_chat"]


def test_scoped_work_dense_search_caches_query_and_matches_for_read_only_db(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    path = tmp_path / "index.db"
    writer = fts.open_db(str(path))
    _seed(writer, "career_chat", "I met Bianca to talk through her next role.")
    _refresh_semantic(writer)

    monkeypatch.setattr(
        fts,
        "_request_openai_embeddings",
        lambda texts, *, model, dimensions: [[1.0, 0.0] for _ in texts],
    )
    fts._sync_dense_embeddings(writer)
    writer.close()

    # The board uses a read-only SQLite handle, so its persistent query-cache
    # write is intentionally rejected. Process memory must still prevent the
    # same poll/search from making another embedding request or vector scan.
    monkeypatch.setattr(fts, "_DENSE_QUERY_MEMORY_CACHE", OrderedDict())
    monkeypatch.setattr(fts, "_WORK_DENSE_MATCH_CACHE", OrderedDict())
    calls = []

    def fake_query_embedding(texts, *, model, dimensions):
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(fts, "_request_openai_embeddings", fake_query_embedding)
    reader = fts.open_db(str(path), read_only=True)
    try:
        query = "find my private leadership conversation"
        assert fts.matching_session_ids(
            reader, query, candidate_sids=["career_chat"]
        ) == ["career_chat"]
        assert fts.matching_session_ids(
            reader, query, candidate_sids=["career_chat"]
        ) == ["career_chat"]
    finally:
        reader.close()

    assert calls == [["find my private leadership conversation"]]


def test_search_two_words_relax_to_AND_only_without_phrase_hit(db):
    _seed(db, "s2", "runna and sca2 mentioned with gap")
    _seed(db, "s3", "only sca2 mentioned here")

    results = fts.search(db, "runna sca2")
    assert [r["session_id"] for r in results] == ["s2"]
    assert results[0]["phrase_fallback"] is True
    assert results[0]["phrase_fallback_from"] == "runna sca2"


def test_search_phrase_requires_adjacency(db):
    _seed(db, "s1", "the runna sca2 deck is ready")
    _seed(db, "s2", "runna and sca2 mentioned with gap")

    sids = sorted(r["session_id"] for r in fts.search(db, '"runna sca2"'))
    # Phrase requires adjacency — s2's "runna and sca2" is not adjacent.
    assert sids == ["s1"]


def test_search_ranked_quoted_phrase_no_hit_falls_back_to_meaningful_terms(db):
    _seed(
        db,
        "near_phrase",
        "I built the MaxRewards list for Morgan yesterday.",
        timestamp="2026-05-20T00:00:00Z",
        last_timestamp="2026-05-20T01:00:00Z",
        segments=[
            (
                "assistant",
                "I built the MaxRewards list for Morgan yesterday.",
                "2026-05-20T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, '"MaxRewards built me a list"')

    assert [r["session_id"] for r in results] == ["near_phrase"]
    assert results[0]["phrase_fallback"] is True
    assert results[0]["phrase_fallback_from"] == "maxrewards built me a list"
    assert results[0]["phrase_fallback_terms"] == "maxrewards, list"


def test_search_ranked_no_hit_falls_back_to_last_token_prefix(db):
    _seed(
        db,
        "candidate_review",
        "Ayan Kartik Tanushree assignment review notes.",
        timestamp="2026-06-02T00:00:00Z",
        last_timestamp="2026-06-02T01:00:00Z",
        segments=[
            (
                "assistant",
                "Ayan Kartik Tanushree assignment review notes.",
                "2026-06-02T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "ayan kar")

    assert [r["session_id"] for r in results] == ["candidate_review"]
    assert results[0]["prefix_fallback"] is True
    assert "phrase_fallback" not in results[0]
    assert results[0]["prefix_fallback_from"] == "ayan, kar"
    assert results[0]["prefix_fallback_terms"] == "ayan, kar*"


def test_search_ranked_unfinished_quoted_phrase_falls_back_to_last_word_prefix(db):
    _seed(
        db,
        "chess_pitch",
        'The call described the game as "Guitar Hero for chess" and named the skill floor.',
        timestamp="2026-06-02T00:00:00Z",
        last_timestamp="2026-06-02T01:00:00Z",
        segments=[
            (
                "assistant",
                'The call described the game as "Guitar Hero for chess" and named the skill floor.',
                "2026-06-02T01:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "noise_che",
        "The unrelated training thread mentioned Guitar Hero for CHE certification. Checklist follows.",
        timestamp="2026-06-03T00:00:00Z",
        last_timestamp="2026-06-03T01:00:00Z",
        segments=[
            (
                "assistant",
                "The unrelated training thread mentioned Guitar Hero for CHE certification. Checklist follows.",
                "2026-06-03T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, '"Guitar Hero for che')

    assert [r["session_id"] for r in results][:2] == ["chess_pitch", "noise_che"]
    assert results[0]["prefix_fallback"] is True
    assert "phrase_fallback" not in results[0]
    assert results[0]["prefix_fallback_from"] == "guitar hero for che"
    assert results[0]["prefix_fallback_terms"] == "guitar, hero, che*"


def test_search_ranked_glued_punctuation_falls_back_to_retokenized_terms(db):
    _seed(
        db,
        "bounty_design",
        "The op design doc covers the bounty coin payout flow.",
        timestamp="2026-06-28T00:00:00Z",
        last_timestamp="2026-06-28T01:00:00Z",
        segments=[
            (
                "assistant",
                "The op design doc covers the bounty coin payout flow.",
                "2026-06-28T01:00:00Z",
            ),
        ],
    )

    # Terminal-typed parens glue into the token `op(the`, which matches
    # nothing even though every word is in the corpus.
    results = fts.search_ranked(db, "op(the bounty coin)")

    assert [r["session_id"] for r in results] == ["bounty_design"]
    assert results[0]["retokenize_fallback"] is True
    assert "op(the" in results[0]["retokenize_fallback_from"]
    assert "bounty" in results[0]["retokenize_fallback_terms"]


def test_search_ranked_overtyped_token_falls_back_to_trimmed_prefix(db):
    _seed(
        db,
        "tiktok_pipeline",
        "Set up the tiktok creator pipeline for the ads review.",
        timestamp="2026-06-28T00:00:00Z",
        last_timestamp="2026-06-28T01:00:00Z",
        segments=[
            (
                "assistant",
                "Set up the tiktok creator pipeline for the ads review.",
                "2026-06-28T01:00:00Z",
            ),
        ],
    )

    # `tiktoker` overshoots the indexed token; appending `*` can't recover
    # it, only trimming back to `tiktok*` can.
    results = fts.search_ranked(db, "tiktoker")

    assert [r["session_id"] for r in results] == ["tiktok_pipeline"]
    assert results[0]["prefix_fallback"] is True
    assert results[0]["prefix_fallback_from"] == "tiktoker"
    assert results[0]["prefix_fallback_terms"] == "tiktok*"


def test_search_ranked_suffix_trim_never_displaces_strict_matches(db):
    _seed(
        db,
        "exact_hit",
        "The tiktoker outreach list is ready.",
        timestamp="2026-06-28T00:00:00Z",
        last_timestamp="2026-06-28T01:00:00Z",
        segments=[
            (
                "assistant",
                "The tiktoker outreach list is ready.",
                "2026-06-28T01:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "trim_only",
        "Set up the tiktok creator pipeline for the ads review.",
        timestamp="2026-06-29T00:00:00Z",
        last_timestamp="2026-06-29T01:00:00Z",
        segments=[
            (
                "assistant",
                "Set up the tiktok creator pipeline for the ads review.",
                "2026-06-29T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "tiktoker")

    # Strict match exists, so no fallback fires — the newer trim-only
    # session must not appear at all.
    assert [r["session_id"] for r in results] == ["exact_hit"]
    assert "prefix_fallback" not in results[0]


def test_search_ranked_unfinished_quote_demotes_search_diagnostic_artifact(db):
    _seed(
        db,
        "source_thread",
        'The call described the game as "Guitar Hero for chess" and named the skill floor.',
        timestamp="2026-06-02T00:00:00Z",
        last_timestamp="2026-06-02T01:00:00Z",
        segments=[
            (
                "assistant",
                'The call described the game as "Guitar Hero for chess" and named the skill floor.',
                "2026-06-02T01:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "diagnostic_artifact",
        "claude-browse diagnostic: search_ranked returns Guitar Hero for chess at rank 1.",
        timestamp="2026-06-03T00:00:00Z",
        last_timestamp="2026-06-03T01:00:00Z",
        segments=[
            (
                "assistant",
                "claude-browse diagnostic: search_ranked returns Guitar Hero for chess at rank 1.",
                "2026-06-03T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, '"Guitar Hero for che')

    assert results[0]["session_id"] == "source_thread"
    assert "diagnostic_artifact" not in [r["session_id"] for r in results]


def test_search_ranked_partial_phrase_prefers_continuation_context(db):
    _seed(
        db,
        "source_thread",
        'The call gives us their own words ("Guitar Hero for chess," "skill floor"). '
        "Later I reused the shorter Guitar Hero label in a heading.",
        segments=[
            (
                "assistant",
                'The call gives us their own words ("Guitar Hero for chess," "skill floor").',
                "2026-06-02T01:00:00Z",
            ),
            ("user", "Now update a different part of the deck.", "2026-06-02T01:10:00Z"),
            ("assistant", "I changed the investment slide.", "2026-06-02T01:12:00Z"),
            (
                "assistant",
                "Later I reused the shorter Guitar Hero label in a heading.",
                "2026-06-02T01:20:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "guitar hero")

    assert results[0]["session_id"] == "source_thread"
    context = results[0]["context"].replace("\x01", "").replace("\x02", "")
    assert "Guitar Hero for chess" in context
    assert "shorter Guitar Hero" not in context


def test_search_ranked_phrase_fallback_prefers_compact_phrase_match(db):
    _seed(
        db,
        "scattered_recent",
        "MaxRewards notes. Later, a generic cleanup list.",
        timestamp="2026-05-21T00:00:00Z",
        last_timestamp="2026-05-21T01:00:00Z",
    )
    _seed(
        db,
        "compact_older",
        "Created tasks in the MaxRewards list.",
        timestamp="2026-05-20T00:00:00Z",
        last_timestamp="2026-05-20T01:00:00Z",
    )

    results = fts.search_ranked(db, '"MaxRewards built me a list"')

    assert [r["session_id"] for r in results][:2] == [
        "compact_older",
        "scattered_recent",
    ]


def test_search_ranked_descriptive_phrase_like_query_prefers_compact_phrase_match(db):
    _seed(
        db,
        "field_collision_recent",
        "Task details. List: MaxRewards. Description: just the title.",
        timestamp="2026-05-21T00:00:00Z",
        last_timestamp="2026-05-21T01:00:00Z",
    )
    _seed(
        db,
        "compact_older",
        "Created tasks in the MaxRewards list.",
        timestamp="2026-05-20T00:00:00Z",
        last_timestamp="2026-05-20T01:00:00Z",
    )

    results = fts.search_ranked(db, "MaxRewards built me a list")

    assert [r["session_id"] for r in results][:2] == [
        "compact_older",
        "field_collision_recent",
    ]
    assert results[0]["match_phrase_score"] > 0


def test_search_ranked_descriptive_phrase_hits_sort_by_match_recency(db):
    _seed(
        db,
        "older_metadata_heavy",
        "Created tasks in the MaxRewards list.",
        cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        title="MaxRewards list planning",
        first_msg="MaxRewards list planning",
        timestamp="2026-05-20T00:00:00Z",
        last_timestamp="2026-05-20T01:00:00Z",
        fts_cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        fts_title="MaxRewards list planning",
        fts_first_msg="MaxRewards list planning",
        segments=[
            (
                "assistant",
                "Created tasks in the MaxRewards list.",
                "2026-05-20T01:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "newer_plain_phrase",
        "Created tasks in the MaxRewards list.",
        timestamp="2026-05-21T00:00:00Z",
        last_timestamp="2026-05-21T01:00:00Z",
        segments=[
            (
                "assistant",
                "Created tasks in the MaxRewards list.",
                "2026-05-21T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "MaxRewards built me a list")

    assert [r["session_id"] for r in results][:2] == [
        "newer_plain_phrase",
        "older_metadata_heavy",
    ]


def test_search_ranked_quoted_phrase_hit_stays_strict(db):
    _seed(db, "exact", "the runna sca2 deck is ready")
    _seed(db, "near", "runna and sca2 mentioned with gap")

    results = fts.search_ranked(db, '"runna sca2"')

    assert [r["session_id"] for r in results] == ["exact"]
    assert "phrase_fallback" not in results[0]


def test_search_ranked_unquoted_short_phrase_prefers_exact_phrase(db):
    _seed(
        db,
        "separate_words",
        "CFO planning and update notes",
        timestamp="2026-05-12T00:00:00Z",
        last_timestamp="2026-05-12T01:00:00Z",
        segments=[
            ("user", "Can you review CFO planning?", "2026-05-12T00:00:00Z"),
            ("assistant", "The update notes are later in the file.", "2026-05-12T01:00:00Z"),
        ],
    )
    _seed(
        db,
        "exact_phrase",
        "CFO update notes",
        timestamp="2026-05-11T00:00:00Z",
        last_timestamp="2026-05-11T01:00:00Z",
        segments=[
            ("user", "Please find the CFO update.", "2026-05-11T00:00:00Z"),
            ("assistant", "The CFO update is ready.", "2026-05-11T01:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "cfo update")
    # Bare words are a phrase: the thread with "CFO planning and update"
    # mentions both words but never the phrase, so it does not surface.
    assert [r["session_id"] for r in results] == ["exact_phrase"]
    assert "phrase_fallback" not in results[0]
    assert "CFO update" in results[0]["context"]


def test_search_ranked_unquoted_words_relax_to_AND_only_without_phrase_hit(db):
    _seed(
        db,
        "separate_words",
        "CFO planning and update notes",
        timestamp="2026-05-12T00:00:00Z",
        last_timestamp="2026-05-12T01:00:00Z",
        segments=[
            ("user", "Can you review CFO planning?", "2026-05-12T00:00:00Z"),
            ("assistant", "The update notes are later in the file.", "2026-05-12T01:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "cfo update")
    assert [r["session_id"] for r in results] == ["separate_words"]
    assert results[0]["phrase_fallback"] is True
    assert results[0]["phrase_fallback_terms"] == "cfo, update"


def test_search_ranked_short_anchor_search_sorts_phrase_hits_by_match_recency(db):
    _seed(
        db,
        "older_title_match",
        "CFO update historical",
        title="CFO Update",
        first_msg="CFO Update kickoff",
        timestamp="2026-05-20T00:00:00Z",
        last_timestamp="2026-05-20T01:00:00Z",
        segments=[
            ("user", "Let's do the CFO update.", "2026-05-20T00:00:00Z"),
            ("assistant", "CFO update notes are drafted.", "2026-05-20T01:00:00Z"),
        ],
    )
    _seed(
        db,
        "newer_phrase_match",
        "CFO update recent",
        title="Finance check",
        first_msg="Quick finance check",
        timestamp="2026-05-28T00:00:00Z",
        last_timestamp="2026-05-28T01:00:00Z",
        segments=[
            ("user", "Can you pull the CFO update?", "2026-05-28T00:00:00Z"),
            ("assistant", "Here is the CFO update.", "2026-05-28T01:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "cfo update")
    assert [r["session_id"] for r in results][:2] == [
        "newer_phrase_match",
        "older_title_match",
    ]


def test_search_short_query_no_fuzzy_flood(db):
    """The original bug: fzf fuzzy-matched 'sca2' against 99/100 sessions."""
    _seed(db, "s1", "the SCA2 deck shipped")
    for i in range(20):
        _seed(db, f"noise{i}", "scattered semantics about agile testing")

    sids = [r["session_id"] for r in fts.search(db, "sca2")]
    assert sids == ["s1"]


def test_search_empty_returns_recent(db):
    _seed(db, "older", "x", mtime=1.0, timestamp="2026-01-01T00:00:00Z")
    _seed(db, "newer", "y", mtime=99.0, timestamp="2026-05-01T00:00:00Z")

    results = fts.search(db, "")
    assert [r["session_id"] for r in results] == ["newer", "older"]


def test_recent_sorts_by_last_activity_not_start(db):
    """An old session resumed today should outrank a newer session that
    hasn't been touched in months."""
    _seed(
        db,
        "old_resumed",
        "x",
        mtime=99.0,
        timestamp="2026-01-01T00:00:00Z",
        last_timestamp="2026-05-05T00:00:00Z",
    )
    _seed(
        db,
        "newer_dormant",
        "y",
        mtime=1.0,
        timestamp="2026-04-01T00:00:00Z",
        last_timestamp="2026-04-01T00:30:00Z",
    )

    results = fts.list_recent(db)
    assert [r["session_id"] for r in results] == ["old_resumed", "newer_dormant"]


def test_sessions_for_cwd_matches_folder_and_subdirs(db):
    _seed(db, "same", "x", cwd="/w/family", mtime=1.0)
    _seed(db, "sub", "y", cwd="/w/family/sub", mtime=2.0)
    _seed(db, "sibling", "z", cwd="/w/family-ops", mtime=3.0)
    _seed(db, "elsewhere", "w", cwd="/w/other", mtime=4.0)

    sids = {r["session_id"] for r in fts.sessions_for_cwd(db, "/w/family")}
    assert sids == {"same", "sub"}


def test_sessions_for_cwd_respects_limit_and_recency(db):
    _seed(db, "old", "x", cwd="/w/family", mtime=1.0, timestamp="2026-01-01T00:00:00Z")
    _seed(db, "new", "y", cwd="/w/family", mtime=2.0, timestamp="2026-05-01T00:00:00Z")

    sids = [r["session_id"] for r in fts.sessions_for_cwd(db, "/w/family", limit=1)]
    assert sids == ["new"]


def test_sessions_for_cwd_escapes_like_wildcards_in_folder_name(db):
    """An underscore in a folder name is a literal character, not a SQL
    LIKE single-char wildcard -- a sibling folder differing only at that
    position must not match. Regression test: an earlier version built the
    LIKE pattern from the raw path with no wildcard escaping."""
    _seed(db, "real", "x", cwd="/w/my_project", mtime=1.0)
    _seed(db, "decoy", "y", cwd="/w/myXproject", mtime=2.0)

    sids = {r["session_id"] for r in fts.sessions_for_cwd(db, "/w/my_project")}
    assert sids == {"real"}


def test_list_recent_cwd_none_is_unchanged(db):
    """Passing no cwd must behave exactly like before -- pure global recency."""
    _seed(db, "a", "x", cwd="/w/one", mtime=1.0, timestamp="2026-01-01T00:00:00Z")
    _seed(db, "b", "y", cwd="/w/two", mtime=2.0, timestamp="2026-05-01T00:00:00Z")

    with_cwd_none = [r["session_id"] for r in fts.list_recent(db, cwd=None)]
    without_cwd_arg = [r["session_id"] for r in fts.list_recent(db)]
    assert with_cwd_none == without_cwd_arg == ["b", "a"]


def test_list_recent_guarantees_folder_session_outside_top_limit(db):
    """A folder session older than the global top-N slice must still surface,
    not just be silently squeezed out -- the bug this fix addresses."""
    _seed(
        db,
        "home_but_old",
        "x",
        cwd="/w/home",
        mtime=1.0,
        timestamp="2020-01-01T00:00:00Z",
    )
    for i in range(5):
        _seed(
            db,
            f"busy{i}",
            "y",
            cwd="/w/busy",
            mtime=10.0 + i,
            timestamp=f"2026-05-0{i + 1}T00:00:00Z",
        )

    # Global top-3 would exclude "home_but_old" entirely without the guarantee.
    results = fts.list_recent(db, limit=3, cwd="/w/home")
    sids = [r["session_id"] for r in results]
    assert "home_but_old" in sids
    assert sids[0] == "home_but_old"
    assert len(sids) == 3


def test_list_recent_cwd_dedupes_when_folder_session_already_in_top_slice(db):
    """A folder session recent enough to already be in the global slice
    shouldn't be duplicated by the guarantee merge."""
    _seed(db, "home_recent", "x", cwd="/w/home", mtime=5.0)
    _seed(db, "other", "y", cwd="/w/other", mtime=1.0)

    results = fts.list_recent(db, limit=10, cwd="/w/home")
    sids = [r["session_id"] for r in results]
    assert sids.count("home_recent") == 1
    assert sids[0] == "home_recent"


def test_list_recent_floats_folder_session_already_in_slice_but_not_first(db):
    """A folder session that's present in the global top-N slice, but not
    naturally first, must still be floated to the top -- not just left
    wherever plain recency put it. Regression test: an earlier version of
    this merge only prepended folder sessions *missing* from the slice,
    leaving an already-present-but-buried one un-floated."""
    _seed(db, "home_older", "x", cwd="/w/home", mtime=1.0)
    for i in range(3):
        _seed(db, f"other{i}", "y", cwd="/w/other", mtime=10.0 + i)

    results = fts.list_recent(db, limit=10, cwd="/w/home")
    sids = [r["session_id"] for r in results]
    assert sids[0] == "home_older"
    assert set(sids) == {"home_older", "other0", "other1", "other2"}


def test_list_recent_cwd_guarantee_does_not_evict_all_recent_activity(db):
    """A folder with a lot of old history must not push every genuinely
    recent cross-project session out of the display -- at least half of
    `limit` stays reserved for pure global recency. Regression test: an
    earlier version prepended every matching folder session unconditionally,
    which could evict 100% of real recent activity for a small limit."""
    for i in range(5):
        _seed(
            db,
            f"home_old{i}",
            "x",
            cwd="/w/home",
            mtime=1.0 + i,
            timestamp="2020-01-01T00:00:00Z",
        )
    for i in range(3):
        _seed(
            db,
            f"other_new{i}",
            "y",
            cwd="/w/other",
            mtime=100.0 + i,
            timestamp=f"2026-05-0{i + 1}T00:00:00Z",
        )

    results = fts.list_recent(db, limit=3, cwd="/w/home")
    sids = [r["session_id"] for r in results]
    assert any(sid.startswith("home_old") for sid in sids), "folder must still surface"
    assert any(
        sid.startswith("other_new") for sid in sids
    ), "recent cross-project activity must not be fully evicted"


def test_search_invalid_fts_query_returns_empty(db):
    """Invalid FTS5 syntax should not crash; we degrade to no results."""
    _seed(db, "s1", "anything")
    # Force a query that bypasses normalize_query and is invalid for FTS5.
    # normalize_query would normally protect us, but defensive fallback matters.
    results = fts.search(db, "(((")
    # normalize_query escapes everything; should still be a valid FTS5 query.
    assert isinstance(results, list)


def test_search_ranked_returns_matches_without_crashing(db):
    _seed(db, "s1", "the pokpok rollout is ready")
    _seed(db, "s2", "unrelated topic only")

    results = fts.search_ranked(db, "pokpok")
    assert [r["session_id"] for r in results] == ["s1"]


def test_search_ranked_uses_last_activity_for_recency(db):
    _seed(
        db,
        "old_resumed",
        "pokpok appears here",
        timestamp="2026-01-01T00:00:00Z",
        last_timestamp="2026-05-05T00:00:00Z",
        mtime=1.0,
    )
    _seed(
        db,
        "newer_dormant",
        "pokpok appears here",
        timestamp="2026-04-01T00:00:00Z",
        last_timestamp="2026-04-01T00:30:00Z",
        mtime=2.0,
    )

    results = fts.search_ranked(db, "pokpok")
    assert [r["session_id"] for r in results][:2] == [
        "old_resumed",
        "newer_dormant",
    ]


def test_search_ranked_prefers_real_work_over_instruction_boilerplate(db):
    for idx in range(5):
        _seed(
            db,
            f"instruction_dump_{idx}",
            "",
            timestamp=f"2026-05-1{idx}T00:00:00Z",
            last_timestamp=f"2026-05-1{idx}T01:00:00Z",
            title="",
            first_msg="Continue the imported context.",
            fts_boiler=(
                "# AGENTS.md instructions\n"
                "<INSTRUCTIONS>\n"
                "| CFO | Vela | Finance, cash flow, client profitability |\n"
                "</INSTRUCTIONS>"
            ),
            segments=[
                (
                    "user",
                    "Continue the imported context.",
                    f"2026-05-1{idx}T00:00:00Z",
                )
            ],
        )
    _seed(
        db,
        "real_cfo_work",
        "The CFO weekly report is generated and ready for review.",
        timestamp="2026-05-09T00:00:00Z",
        last_timestamp="2026-05-09T01:00:00Z",
        segments=[
            (
                "assistant",
                "The CFO weekly report is generated and ready for review.",
                "2026-05-09T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "cfo")

    assert results[0]["session_id"] == "real_cfo_work"


def test_search_ranked_uses_latest_matching_mention_not_later_unrelated_activity(db):
    _seed(
        db,
        "drifted_thread",
        "pokpok brief discussion plus later unrelated work",
        timestamp="2026-05-01T00:00:00Z",
        last_timestamp="2026-05-10T00:00:00Z",
        segments=[
            ("user", "Can you review the pokpok brief?", "2026-05-01T00:00:00Z"),
            ("assistant", "I checked the pokpok opportunities.", "2026-05-01T00:10:00Z"),
            ("user", "Now switch to backup cleanup.", "2026-05-10T00:00:00Z"),
        ],
    )
    _seed(
        db,
        "recent_match",
        "pokpok brief discussion only",
        timestamp="2026-05-08T00:00:00Z",
        last_timestamp="2026-05-08T01:00:00Z",
        segments=[
            ("user", "Can you review the pokpok brief?", "2026-05-08T00:00:00Z"),
            ("assistant", "Yes, the pokpok opportunities feel forced.", "2026-05-08T01:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "pokpok")
    assert [r["session_id"] for r in results][:2] == [
        "recent_match",
        "drifted_thread",
    ]
    assert results[0]["match_timestamp"] == "2026-05-08T01:00:00Z"


def test_search_uses_latest_matching_segment_as_context(db):
    _seed(
        db,
        "s1",
        "nevena thread with multiple topics",
        segments=[
            ("user", "Old unrelated opener", "2026-05-01T00:00:00Z"),
            ("assistant", "More unrelated context", "2026-05-01T00:05:00Z"),
            ("user", "Can you send Nevena the feedback summary?", "2026-05-09T00:00:00Z"),
            ("assistant", "Yes, I'll draft the Nevena feedback summary.", "2026-05-09T00:05:00Z"),
        ],
    )

    results = fts.search(db, "where i was asking nevena about feedback")
    assert [r["session_id"] for r in results] == ["s1"]
    assert "Nevena" in results[0]["context"] or "feedback" in results[0]["context"]
    assert results[0]["match_timestamp"] == "2026-05-09T00:05:00Z"


def test_search_ranked_descriptive_phrase_boost_is_not_required_for_recall(db):
    _seed(
        db,
        "spaced_terms",
        "Nevena reviewed the ClickUp task and later sent detailed feedback.",
        segments=[
            (
                "assistant",
                "Nevena reviewed the ClickUp task and later sent detailed feedback.",
                "2026-05-09T00:05:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "where i was asking Nevena about feedback")

    assert [r["session_id"] for r in results] == ["spaced_terms"]
    assert results[0]["match_phrase_score"] == 0.0


def test_search_ranked_context_uses_combined_exchange_window(db):
    _seed(
        db,
        "s1",
        "team management discussion",
        segments=[
            ("user", "Can we talk about Neil?", "2026-05-09T00:00:00Z"),
            (
                "assistant",
                "Yes. Nevena thinks his performance needs more support this quarter.",
                "2026-05-09T00:05:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "Neil performance with Nevena")
    assert [r["session_id"] for r in results] == ["s1"]
    assert "Neil" in results[0]["context"]
    assert "Nevena" in results[0]["context"]
    assert "performance" in results[0]["context"]


def test_search_ranked_closeout_query_prefers_closeout_like_thread(db):
    _seed(
        db,
        "closeout_thread",
        "musopia closeout wrapup",
        timestamp="2026-05-10T00:00:00Z",
        last_timestamp="2026-05-10T01:00:00Z",
        segments=[
            ("user", "Can you close out Musopia after the final session?", "2026-05-10T00:00:00Z"),
            ("assistant", "Yes, I will finalize the Musopia handoff summary.", "2026-05-10T01:00:00Z"),
        ],
    )
    _seed(
        db,
        "generic_thread",
        "musopia dashboard work",
        timestamp="2026-05-11T00:00:00Z",
        last_timestamp="2026-05-11T01:00:00Z",
        segments=[
            ("user", "Can you check the Musopia dashboard?", "2026-05-11T00:00:00Z"),
            ("assistant", "Yes, I am looking at Musopia metrics now.", "2026-05-11T01:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "last closeout session for Musopia")
    assert [r["session_id"] for r in results][:2] == [
        "closeout_thread",
        "generic_thread",
    ]
    assert "Musopia" in results[0]["context"]


def test_search_ranked_demotes_planning_thread_for_closeout_query(db):
    _seed(
        db,
        "planning_thread",
        "musopia closeout mentioned in planning",
        title="End of day review",
        timestamp="2026-05-12T19:00:00Z",
        last_timestamp="2026-05-12T19:42:00Z",
        first_msg="Can we do our end of day review please?",
        last_msg="Reflections for tomorrow: finalize and close out Musopia final session.",
        segments=[
            ("user", "Can we do our end of day review please?", "2026-05-12T19:00:00Z"),
            ("assistant", "Reflections for tomorrow: finalize and close out Musopia final session.", "2026-05-12T19:42:00Z"),
        ],
    )
    _seed(
        db,
        "closeout_thread",
        "musopia closeout session draft",
        title="Musopia Closeout Session Draft",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        timestamp="2026-05-13T06:40:00Z",
        last_timestamp="2026-05-13T06:44:00Z",
        first_msg="Please open the Musopia Closeout Session Draft and revise the closeout notes.",
        segments=[
            ("user", "Please open the Musopia Closeout Session Draft.", "2026-05-13T06:40:00Z"),
            ("assistant", "I am revising the Musopia closeout notes now.", "2026-05-13T06:44:00Z"),
        ],
    )

    results = fts.search_ranked(db, "last closeout session for Musopia")
    assert [r["session_id"] for r in results][:2] == [
        "closeout_thread",
        "planning_thread",
    ]


def test_search_ranked_demotes_self_referential_debug_threads(db):
    _seed(
        db,
        "debug_thread",
        "browse debug thread",
        title="So we have something called Claude Browse",
        cwd="/Users/Shamanth/team-operations",
        first_msg="So we have something called Claude Browse. Could we make it better?",
        segments=[
            (
                "user",
                "The team management thread where I discussed Neil performance with Nevena is ranking badly in claude-browse.",
                "2026-05-13T03:05:00Z",
            ),
            ("assistant", "I see the search bug in claude-browse.", "2026-05-13T03:05:21Z"),
        ],
    )
    _seed(
        db,
        "real_thread",
        "team management review",
        title="Review Neil with Nevena",
        cwd="/Users/Shamanth/team-operations/team-management",
        first_msg="Need to review Neil performance with Nevena.",
        segments=[
            ("user", "Need to review Neil performance with Nevena.", "2026-05-09T00:00:00Z"),
            ("assistant", "Yes, let's go through the feedback.", "2026-05-09T00:05:00Z"),
        ],
    )

    results = fts.search_ranked(db, "Neil performance with Nevena")
    assert results[0]["session_id"] == "real_thread"
    assert "debug_thread" not in [r["session_id"] for r in results]


def test_search_ranked_demotes_imported_session_artifacts(db):
    _seed(
        db,
        "imported_thread",
        "imported context about pokpok opportunities",
        title="Continue the imported Claude session context from /var/folders/.../claude_browse_import_123.md",
        cwd="/Users/Shamanth/team-operations",
        first_msg="Continue the imported Claude session context from /var/folders/... Treat it as prior conversation state.",
        segments=[
            (
                "user",
                "I am asking about the Pokpok brief from before and whether the opportunities are forced.",
                "2026-05-12T08:55:00Z",
            ),
            ("assistant", "I have loaded the imported Claude context.", "2026-05-12T08:55:11Z"),
        ],
    )
    _seed(
        db,
        "real_thread",
        "pokpok deconstruction",
        title="Finalize Pokpok deconstruction",
        cwd="/Users/Shamanth/team-operations/content-marketing",
        first_msg="Please review the Pokpok brief and tell me whether the opportunities are forced.",
        segments=[
            ("user", "Please review the Pokpok brief.", "2026-05-03T18:00:00Z"),
            ("assistant", "The Pokpok opportunities feel forced and need better evidence.", "2026-05-03T18:03:00Z"),
        ],
    )

    results = fts.search_ranked(db, "pokpok brief where we questioned the opportunities")
    assert [r["session_id"] for r in results][:2] == ["real_thread", "imported_thread"]


def test_search_ranked_does_not_demote_later_work_in_imported_continuation(db):
    _seed(
        db,
        "older_thread",
        "artem asc historical snapshot",
        title="Historical snapshot check",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Check whether the snapshot was shared.",
        timestamp="2026-04-20T08:00:00Z",
        last_timestamp="2026-04-20T08:10:00Z",
        segments=[
            (
                "assistant",
                "Artem has not shared historical ASC snapshots yet.",
                "2026-04-20T08:10:00Z",
            ),
        ],
    )
    _seed(
        db,
        "continued_thread",
        "Artem ASC imported continuation with later real work",
        title="Continue the imported Claude session context from /var/folders/.../claude_browse_import_123.md",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Continue the imported Claude session context from /var/folders/... Treat it as prior conversation state.",
        timestamp="2026-05-20T07:00:00Z",
        last_timestamp="2026-05-20T07:20:00Z",
        segments=[
            (
                "user",
                "Continue the imported Claude session context from /var/folders/... Treat it as prior conversation state.",
                "2026-05-20T07:00:00Z",
            ),
            ("assistant", "I loaded the handoff.", "2026-05-20T07:01:00Z"),
            (
                "user",
                "Please send the clarified note to Artem.",
                "2026-05-20T07:18:00Z",
            ),
            (
                "assistant",
                "Sent the clarified reply to Artem in the ASA/ASC thread.",
                "2026-05-20T07:20:00Z",
            ),
        ],
    )

    plan = build_query_plan("Artem ASC")
    continued_row = next(
        r
        for r in fts.search_ranked(db, "Artem ASC")
        if r["session_id"] == "continued_thread"
    )
    assert fts._artifact_penalty(continued_row, plan, "Artem ASC") == 0.0

    results = fts.search_ranked(db, "Artem ASC")
    assert [r["session_id"] for r in results][:2] == [
        "continued_thread",
        "older_thread",
    ]


def test_search_ranked_keeps_import_penalty_for_broad_single_acronym(db):
    _seed(
        db,
        "real_thread",
        "ASC source bucket analysis",
        title="Source bucket analysis",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Review the source bucket analysis.",
        timestamp="2026-05-19T08:00:00Z",
        last_timestamp="2026-05-19T08:10:00Z",
        segments=[
            (
                "assistant",
                "The ASC source-bucket analysis is ready.",
                "2026-05-19T08:10:00Z",
            ),
        ],
    )
    _seed(
        db,
        "continued_thread",
        "ASC imported continuation with later work",
        title="Continue the imported Claude session context from /var/folders/.../claude_browse_import_123.md",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Continue the imported Claude session context from /var/folders/... Treat it as prior conversation state.",
        timestamp="2026-05-20T07:00:00Z",
        last_timestamp="2026-05-20T07:20:00Z",
        segments=[
            (
                "user",
                "Continue the imported Claude session context from /var/folders/... Treat it as prior conversation state.",
                "2026-05-20T07:00:00Z",
            ),
            ("assistant", "I loaded the handoff.", "2026-05-20T07:01:00Z"),
            (
                "assistant",
                "Sent the reply in the ASA/ASC thread.",
                "2026-05-20T07:20:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "ASC")
    assert [r["session_id"] for r in results][:2] == [
        "real_thread",
        "continued_thread",
    ]


def test_search_ranked_demotes_session_handover_artifacts(db):
    _seed(
        db,
        "handover_thread",
        "musopia handover instructions",
        title="Read clients/musopia/SESSION_HANDOVER_2026-05-11.md for the full context",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Read clients/musopia/SESSION_HANDOVER_2026-05-11.md for the full context. Use git rigorously; commit per logical change. Run the QA scripts.",
        segments=[
            (
                "user",
                "Read clients/musopia/SESSION_HANDOVER_2026-05-11.md for the full context.",
                "2026-05-11T09:49:00Z",
            ),
            (
                "assistant",
                "Use git rigorously; commit per logical change. Run the QA scripts.",
                "2026-05-11T09:49:38Z",
            ),
        ],
    )
    _seed(
        db,
        "closeout_thread",
        "musopia closeout session draft",
        title="Musopia Closeout Session Draft",
        cwd="/Users/Shamanth/team-operations/clients/musopia",
        first_msg="Please look at the outline for the closeout session and prepare slides for the final session.",
        segments=[
            ("user", "Please look at the outline for the closeout session.", "2026-05-13T06:40:00Z"),
            ("assistant", "I am preparing slides for the Musopia final session.", "2026-05-13T06:44:00Z"),
        ],
    )

    results = fts.search_ranked(db, "last closeout session for Musopia")
    assert results[0]["session_id"] == "closeout_thread"
    assert "handover_thread" not in [r["session_id"] for r in results]


def test_search_ranked_uses_metadata_anchor_score_for_feedback_queries(db):
    _seed(
        db,
        "generic_thread",
        "team ops discussion",
        cwd="/Users/Shamanth/team-operations",
        segments=[
            (
                "assistant",
                "Let me check the Notion analysis page Nevena referenced. The task is in review awaiting your call.",
                "2026-04-24T16:34:00Z",
            ),
        ],
    )
    _seed(
        db,
        "review_thread",
        "review nevena feedback",
        title="Review Nevena's feedback on ClickUp task",
        cwd="/Users/Shamanth/team-operations",
        first_msg="I'll look at Nevena's feedback here and see what the next steps are.",
        segments=[
            (
                "user",
                "I'll look at Nevena's feedback here and see what the next steps are.",
                "2026-05-04T18:30:00Z",
            ),
            ("assistant", "Nevena confirmed she has read the SOP.", "2026-05-04T18:31:00Z"),
        ],
    )

    results = fts.search_ranked(db, "where i was asking nevena about feedback")
    assert results[0]["session_id"] == "review_thread"


def test_search_ranked_descriptive_query_uses_semantic_anchor_terms(db):
    plan = build_query_plan("pokpok brief where we questioned the opportunities")
    assert fts._semantic_anchor_terms(plan) == ("pokpok",)


def test_search_ranked_critique_query_prefers_critique_exchange_context(db):
    _seed(
        db,
        "generic_thread",
        "pokpok task draft",
        title="Finalize Pokpok deck",
        first_msg="Finalize the Pokpok deck and opportunity slides.",
        segments=[
            ("user", "Finalize the Pokpok deck and opportunities slides.", "2026-05-08T10:00:00Z"),
            ("assistant", "Yes, I will finalize the Pokpok opportunities slides.", "2026-05-08T10:05:00Z"),
        ],
    )
    _seed(
        db,
        "critique_thread",
        "pokpok brief review",
        title="Review Pokpok brief",
        first_msg="Please review the Pokpok brief.",
        segments=[
            ("user", "Please review the Pokpok brief.", "2026-05-09T10:00:00Z"),
            (
                "assistant",
                "The opportunities feel forced and need better evidence.",
                "2026-05-09T10:05:00Z",
            ),
        ],
    )

    results = fts.search_ranked(
        db,
        "pokpok brief where we questioned the opportunities",
    )
    assert results[0]["session_id"] == "critique_thread"
    assert "forced" in results[0]["context"].lower()


def test_search_ranked_performance_review_query_demotes_performance_marketing(db):
    _seed(
        db,
        "marketing_thread",
        "campaign planning",
        title="Campaign planning with Neil and Nevena",
        first_msg="Nevena said we should remove the performance marketing section for Neil.",
        segments=[
            (
                "user",
                "Nevena said we should remove the performance marketing section for Neil.",
                "2026-05-08T09:00:00Z",
            ),
            ("assistant", "I can update that marketing plan.", "2026-05-08T09:05:00Z"),
        ],
    )
    _seed(
        db,
        "review_thread",
        "neil review",
        title="Review Neil with Nevena",
        first_msg="Need to review Neil with Nevena in the next 1:1.",
        segments=[
            ("user", "Need to review Neil with Nevena in the next 1:1.", "2026-05-09T09:00:00Z"),
            (
                "assistant",
                "Let's go through his feedback and support plan.",
                "2026-05-09T09:05:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "Neil performance with Nevena")
    assert results[0]["session_id"] == "review_thread"


def test_search_ranked_metadata_anchor_score_downweights_very_late_prompt_mentions(db):
    _seed(
        db,
        "late_prompt_thread",
        "mixed thread",
        title=("Filler " * 4000) + " pokpok",
        first_msg="General project planning without the target brand.",
        segments=[
            ("assistant", "One passing mention of Pokpok inside a giant pasted prompt.", "2026-05-10T00:00:00Z"),
        ],
    )
    _seed(
        db,
        "real_thread",
        "pokpok deconstruction review",
        title="Finalize Pokpok deconstruction",
        first_msg="Please review the Pokpok brief.",
        segments=[
            ("user", "Please review the Pokpok brief.", "2026-05-09T00:00:00Z"),
            ("assistant", "Yes, the Pokpok brief needs work.", "2026-05-09T00:05:00Z"),
        ],
    )

    results = fts.search_ranked(db, "pokpok")
    assert results[0]["session_id"] == "real_thread"


def test_search_ranked_plain_entity_query_demotes_code_reference_mentions(db):
    _seed(
        db,
        "code_ref_thread",
        "artifact thread",
        title="MaxRewards prompt audit",
        first_msg="I pointed Claude at build_pokpok_deck.py and pokpok_strategy.md to inspect the prompts.",
        segments=[
            (
                "assistant",
                "This references the same recent scripts (Pokpok, Zeta, BeFreed) and build_pokpok_deck.py to inspect the prompt.",
                "2026-05-10T00:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "real_thread",
        "pokpok deconstruction review",
        title="Finalize Pokpok deconstruction",
        first_msg="Please review the Pokpok brief.",
        segments=[
            ("user", "Please review the Pokpok brief.", "2026-05-09T00:00:00Z"),
            ("assistant", "Yes, the Pokpok brief needs work.", "2026-05-09T00:05:00Z"),
        ],
    )

    plan = build_query_plan("pokpok")
    code_row = fts.get_by_sid(db, "code_ref_thread")
    real_row = fts.get_by_sid(db, "real_thread")
    assert fts._artifact_penalty(code_row, plan, "pokpok") >= 5.0
    assert fts._artifact_penalty(real_row, plan, "pokpok") == 0.0

    results = fts.search_ranked(db, "pokpok")
    assert results[0]["session_id"] == "real_thread"


def test_code_reference_penalty_exempts_title_anchored_threads(db):
    """A thread whose TITLE carries the anchor must not be buried just
    because its matched snippet mentions the anchor inside a backticked
    file path. Regression test for the live bug where 'Upload MaxRewards
    testing tasks to Frame.io' ranked 33/39 for 'maxrewards' because its
    snippet contained `clients/maxrewards/FRAME_IO_UPLOAD_WORKFLOW.md`."""
    _seed(
        db,
        "title_anchored",
        "acmeco upload runbook now live in `clients/acmeco/UPLOAD_WORKFLOW.md` on main",
        title="Upload AcmeCo testing tasks to Frame.io",
        first_msg="Set up the AcmeCo upload workflow.",
        segments=[
            (
                "assistant",
                "The runbook (now live in `clients/acmeco/UPLOAD_WORKFLOW.md` on main) is ready.",
                "2026-05-10T00:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "path_only",
        "check `clients/acmeco/UPLOAD_WORKFLOW.md` while fixing the build",
        title="Fix build pipeline flakiness",
        first_msg="The build is flaky again.",
        segments=[
            (
                "assistant",
                "Also check `clients/acmeco/UPLOAD_WORKFLOW.md` while fixing the build.",
                "2026-05-10T00:00:00Z",
            ),
        ],
    )

    plan = build_query_plan("acmeco")
    anchored_row = fts.get_by_sid(db, "title_anchored")
    anchored_row["context"] = "runbook `clients/acmeco/UPLOAD_WORKFLOW.md` on main"
    path_row = fts.get_by_sid(db, "path_only")
    path_row["context"] = "check `clients/acmeco/UPLOAD_WORKFLOW.md` while fixing"

    # Title evidence exempts; a genuine path-only mention stays penalized.
    assert fts._artifact_penalty(anchored_row, plan, "acmeco") == 0.0
    assert fts._artifact_penalty(path_row, plan, "acmeco") >= 5.0

    results = fts.search_ranked(db, "acmeco")
    sids = [r["session_id"] for r in results]
    assert sids.index("title_anchored") < sids.index("path_only")


def test_search_ranked_single_anchor_workspace_match_beats_incidental_mention(db):
    _seed(
        db,
        "workspace_thread",
        "workspace thread",
        cwd="/Users/Shamanth/tiktoker",
        title="Verify Maxrewards automation health check issue",
        first_msg="Investigate the latest automation issue in this repo.",
        last_msg="Still working in the local repo.",
        fts_cwd="/Users/Shamanth/tiktoker",
        segments=[
            ("user", "Investigate the latest automation issue in this repo.", "2026-05-10T00:00:00Z"),
        ],
    )
    _seed(
        db,
        "incidental_thread",
        "incidental mention",
        cwd="/Users/Shamanth/team-operations",
        title="Review Immutable audit and consolidate findings",
        first_msg="AppsFlyer Search Ads API check (Tiktoker context).",
        segments=[
            ("assistant", "AppsFlyer Search Ads API check (Tiktoker context).", "2026-05-11T00:00:00Z"),
        ],
    )

    results = fts.search_ranked(db, "tiktoker")
    assert results[0]["session_id"] == "workspace_thread"


def test_search_ranked_single_anchor_sorts_workspace_matches_by_match_recency(db):
    _seed(
        db,
        "older_workspace",
        "MaxRewards older work.",
        cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        timestamp="2026-05-10T00:00:00Z",
        last_timestamp="2026-05-10T01:00:00Z",
        fts_cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        segments=[
            ("assistant", "MaxRewards older work.", "2026-05-10T01:00:00Z"),
        ],
    )
    _seed(
        db,
        "newer_workspace",
        "MaxRewards newer work.",
        cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        timestamp="2026-05-11T00:00:00Z",
        last_timestamp="2026-05-11T01:00:00Z",
        fts_cwd="/Users/Shamanth/team-operations/clients/maxrewards",
        segments=[
            ("assistant", "MaxRewards newer work.", "2026-05-11T01:00:00Z"),
        ],
    )
    _seed(
        db,
        "newest_incidental",
        "MaxRewards appears in an unrelated planning note.",
        cwd="/Users/Shamanth/team-operations",
        timestamp="2026-05-12T00:00:00Z",
        last_timestamp="2026-05-12T01:00:00Z",
        segments=[
            (
                "assistant",
                "MaxRewards appears in an unrelated planning note.",
                "2026-05-12T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "maxrewards")

    assert [r["session_id"] for r in results][:3] == [
        "newer_workspace",
        "older_workspace",
        "newest_incidental",
    ]


def test_search_ranked_softly_prefers_current_cwd_matches(db):
    _seed(
        db,
        "root_recap",
        "Ayan Kartik Tanushree assignment review recap.",
        cwd="/Users/Shamanth/team-operations",
        timestamp="2026-06-02T00:00:00Z",
        last_timestamp="2026-06-02T01:00:00Z",
        segments=[
            (
                "assistant",
                "Ayan Kartik Tanushree assignment review recap.",
                "2026-06-02T01:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "hiring_thread",
        "Ayan Kartik Tanushree assignment review notes.",
        cwd="/Users/Shamanth/team-operations/team-management/hiring",
        timestamp="2026-06-01T00:00:00Z",
        last_timestamp="2026-06-01T01:00:00Z",
        segments=[
            (
                "assistant",
                "Ayan Kartik Tanushree assignment review notes.",
                "2026-06-01T01:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(
        db,
        "ayan kartik tanushree",
        current_cwd="/Users/Shamanth/team-operations/team-management/hiring",
    )

    assert [r["session_id"] for r in results][:2] == [
        "hiring_thread",
        "root_recap",
    ]
    assert results[0]["current_cwd_score"] == 3.0


def test_search_ranked_descriptive_single_anchor_query_demotes_code_reference_mentions(db):
    _seed(
        db,
        "code_ref_thread",
        "artifact thread",
        title="Prompt audit",
        first_msg="I pointed Claude at build_pokpok_deck.py to inspect the prompt before changing the opportunities slide.",
        segments=[
            (
                "assistant",
                "The prompt in build_pokpok_deck.py mentions Pokpok and opportunities repeatedly.",
                "2026-05-10T00:00:00Z",
            ),
        ],
    )
    _seed(
        db,
        "real_thread",
        "pokpok deconstruction review",
        title="Finalize Pokpok deconstruction",
        first_msg="Please review the Pokpok brief.",
        segments=[
            ("user", "Please review the Pokpok brief.", "2026-05-09T00:00:00Z"),
            (
                "assistant",
                "The opportunities feel forced and need better evidence.",
                "2026-05-09T00:05:00Z",
            ),
        ],
    )

    results = fts.search_ranked(
        db,
        "pokpok brief where we questioned the opportunities",
    )
    assert results[0]["session_id"] == "real_thread"


def test_search_ranked_low_confidence_descriptive_query_falls_back_to_recent(db):
    _seed(
        db,
        "older",
        "anything",
        timestamp="2026-05-01T00:00:00Z",
        last_timestamp="2026-05-01T01:00:00Z",
        mtime=1.0,
    )
    _seed(
        db,
        "newer",
        "more anything",
        timestamp="2026-05-02T00:00:00Z",
        last_timestamp="2026-05-02T01:00:00Z",
        mtime=2.0,
    )

    results = fts.search_ranked(db, "that we discussed, please?")
    assert [r["session_id"] for r in results][:2] == ["newer", "older"]


def test_search_ranked_descriptive_query_matches_local_window(db):
    _seed(
        db,
        "s1",
        "team management discussion",
        segments=[
            ("user", "Need to discuss Neil today.", "2026-05-09T00:00:00Z"),
            ("assistant", "Sure, what part?", "2026-05-09T00:02:00Z"),
            ("user", "His performance review with Nevena.", "2026-05-09T00:04:00Z"),
            ("assistant", "I can help with that.", "2026-05-09T00:06:00Z"),
        ],
    )

    results = fts.search_ranked(db, "where i was discussing neil performance with nevena")
    assert [r["session_id"] for r in results] == ["s1"]
    assert "Neil" in results[0]["context"]
    assert "Nevena" in results[0]["context"]


def test_search_ranked_exact_url_matches_codex_transcript(db):
    page_id = "38652e2d5fd981c7ad1ad62e7dc0743e"
    url = (
        "https://app.notion.com/p/rocketshiphq/"
        "Note-to-Nevena-creative-strategy-reset-the-Neil-conversation-"
        f"{page_id}?source=copy_link"
    )
    _seed(
        db,
        "codex_url_thread",
        f"Please inspect this Notion page: {url}",
        provider="codex",
        title="Note to Nevena creative strategy reset",
        first_msg=f"Please inspect this Notion page: {url}",
        segments=[
            (
                "user",
                f"Please inspect this Notion page: {url}",
                "2026-05-12T00:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, page_id)

    assert results[0]["session_id"] == "codex_url_thread"
    assert results[0]["exact_identifier_match"] == page_id
    assert page_id in results[0]["context"]


def test_search_ranked_descriptive_query_uses_semantic_window(db):
    query = "Hey, please look at the thread when I had a discussion about Neil's performance."
    plan = build_query_plan(query)
    assert "hey" in plan.anchor_terms
    assert "when" in plan.anchor_terms

    for idx in range(5):
        _seed(
            db,
            f"generic_{idx}",
            "hey when should we look at the planning thread",
            timestamp=f"2026-05-1{idx}T00:00:00Z",
            last_timestamp=f"2026-05-1{idx}T00:05:00Z",
        )
    _seed(
        db,
        "target_thread",
        "Neil performance review with Nevena focused on feedback and support.",
        timestamp="2026-05-09T00:00:00Z",
        last_timestamp="2026-05-09T00:05:00Z",
        segments=[
            (
                "user",
                "Neil performance review with Nevena focused on feedback and support.",
                "2026-05-09T00:00:00Z",
            ),
        ],
    )
    _refresh_semantic(db)

    results = fts.search_ranked(db, query)

    assert results[0]["session_id"] == "target_thread"
    assert results[0]["match_semantic_score"] > 0


def test_dense_embedding_sync_disabled_does_not_call_api(db, monkeypatch):
    _seed(db, "local_thread", "Local transcript window about a roadmap decision.")
    _refresh_semantic(db)

    def fail_embeddings(texts, *, model, dimensions):
        raise AssertionError("embedding API should not be called by default")

    monkeypatch.setattr(fts, "_request_openai_embeddings", fail_embeddings)

    fts._sync_dense_embeddings(db)

    count = db.execute("SELECT COUNT(*) FROM dense_embeddings").fetchone()[0]
    assert count == 0


def test_dense_embedding_sync_skips_unchanged_windows(db, monkeypatch):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    _seed(db, "target_thread", "We discussed Ravi's support plan and manager feedback.")
    _seed(db, "noise_thread", "We planned the billing dashboard rollout.")
    _refresh_semantic(db)
    calls = []

    def fake_embeddings(texts, *, model, dimensions):
        calls.append(list(texts))
        return [_dense_vector_for_text(text) for text in texts]

    monkeypatch.setattr(fts, "_request_openai_embeddings", fake_embeddings)

    fts._sync_dense_embeddings(db)
    fts._sync_dense_embeddings(db)

    assert len(calls) == 1
    assert len(calls[0]) == 2


def test_dense_embedding_sync_caps_each_reindex_run_and_resumes(db, monkeypatch):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_BATCH_SIZE", "1")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_WINDOWS_PER_RUN", "2")
    for idx in range(3):
        _seed(db, f"thread_{idx}", f"Transcript window {idx} about a roadmap.")
    _refresh_semantic(db)
    calls = []

    def fake_embeddings(texts, *, model, dimensions):
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(fts, "_request_openai_embeddings", fake_embeddings)
    fts._sync_dense_embeddings(db)
    assert db.execute("SELECT COUNT(*) FROM dense_embeddings").fetchone()[0] == 2

    fts._sync_dense_embeddings(db)
    assert db.execute("SELECT COUNT(*) FROM dense_embeddings").fetchone()[0] == 3
    assert [len(batch) for batch in calls] == [1, 1, 1]


def test_dense_embedding_request_retries_rate_limit_with_retry_after(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_RETRIES", "1")
    headers = Message()
    headers["Retry-After"] = "7"
    responses = [
        urllib.error.HTTPError("https://example.test", 429, "slow down", headers, None),
        type(
            "Response",
            (),
            {
                "__enter__": lambda self: self,
                "__exit__": lambda self, *args: None,
                "read": lambda self: b'{"data":[{"index":0,"embedding":[1,0]}]}',
            },
        )(),
    ]
    delays = []

    def fake_urlopen(_request, timeout):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(fts.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(fts.time, "sleep", delays.append)

    assert fts._request_openai_embeddings(
        ["retry this"], model="text-embedding-3-small", dimensions=2
    ) == [[1.0, 0.0]]
    assert delays == [7.0]


def test_dense_embedding_sync_resumes_after_a_failed_batch(db, monkeypatch):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_BATCH_SIZE", "1")
    _seed(db, "first", "First pending transcript window.")
    _seed(db, "second", "Second pending transcript window.")
    _refresh_semantic(db)
    calls = 0

    def flaky_embeddings(texts, *, model, dimensions):
        nonlocal calls
        calls += 1
        if calls == 2:
            return []
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(fts, "_request_openai_embeddings", flaky_embeddings)
    fts._sync_dense_embeddings(db)
    assert db.execute("SELECT COUNT(*) FROM dense_embeddings").fetchone()[0] == 1

    fts._sync_dense_embeddings(db)
    assert db.execute("SELECT COUNT(*) FROM dense_embeddings").fetchone()[0] == 2


def test_search_ranked_uses_dense_embeddings_when_enabled(db, monkeypatch):
    monkeypatch.setenv("CLAUDE_BROWSE_DENSE_EMBEDDINGS", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("CLAUDE_BROWSE_EMBEDDING_DIMENSIONS", "2")
    _seed(
        db,
        "target_thread",
        "We discussed Ravi's support plan and manager feedback.",
        timestamp="2026-05-09T00:00:00Z",
        last_timestamp="2026-05-09T00:05:00Z",
    )
    _seed(
        db,
        "noise_thread",
        "We planned the billing dashboard rollout.",
        timestamp="2026-05-10T00:00:00Z",
        last_timestamp="2026-05-10T00:05:00Z",
    )
    _refresh_semantic(db)

    def fake_embeddings(texts, *, model, dimensions):
        assert dimensions == 2
        return [_dense_vector_for_text(text) for text in texts]

    monkeypatch.setattr(fts, "_request_openai_embeddings", fake_embeddings)

    fts._sync_dense_embeddings(db)
    results = fts.search_ranked(db, "performance review discussion for Ravi")

    assert results[0]["session_id"] == "target_thread"
    assert results[0]["match_dense_score"] > 0.9
    assert results[0]["match_source"] == "dense"


def test_search_ranked_phrase_highlight_prefers_long_query_span(db):
    _seed(
        db,
        "s1",
        "placeholder",
        provider="codex",
        segments=[
            (
                "assistant",
                "This is not a blank-slate brief. Pokpok already has a real "
                "winning system. Later in the same note: Pokpok does not need "
                "a reinvention. It already has a working visual system.",
                "2026-05-12T00:00:00Z",
            ),
        ],
    )

    results = fts.search_ranked(db, "Pokpok does not need a re-invention")
    assert results[0]["session_id"] == "s1"
    assert "Pokpok does not need a reinvention" in results[0]["context"]
    assert "blank-slate brief" not in results[0]["context"]


# --- reindex ---------------------------------------------------------------


def test_reindex_picks_up_new_files(db, tmp_path, monkeypatch):
    """A new JSONL on disk shows up in the index after reindex()."""
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    target = sessions_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", target)

    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: [{
            "path": str(target),
            "provider": "claude",
            "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "first_msg": "the login page crashes when I click continue",
            "last_msg": "email validation should happen before the redirect",
            "timestamp": "2026-04-01T10:00:00Z",
            "last_timestamp": "2026-04-01T10:10:00Z",
            "cwd": "/Users/alice/code/webapp",
            "name": "Debug login flow",
            "msg_count": 4,
            "mtime": os.path.getmtime(target),
            "fields": {
                "cwd": "/users/alice/code/webapp",
                "title": "debug login flow",
                "first_msg": "the login page crashes when i click continue",
                "user_text": "email validation should happen before the redirect",
                "asst_text": "the login handler is short-circuiting on missing email validation",
                "boilerplate": "",
            },
        }],
    )

    added, updated, removed = fts.reindex(db)
    assert added == 1
    assert updated == 0
    assert removed == 0

    sids = [r["session_id"] for r in fts.list_recent(db)]
    assert "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" in sids


def test_reindex_refreshes_live_activity_before_full_parse(db, monkeypatch, tmp_path):
    old_mtime = time.time() - 60
    active_path = tmp_path / "active-session.jsonl"
    active_path.write_text("{}\n")
    _seed(
        db,
        "active-session",
        "existing transcript",
        path=str(active_path),
        mtime=old_mtime,
        last_timestamp="2026-05-12T08:00:00Z",
    )
    monkeypatch.setattr(
        fts.claude_provider,
        "get_live_activity",
        lambda _path: ("2026-05-12T08:02:00Z", old_mtime + 1),
    )

    changed = fts._refresh_live_activity_locked(db)

    assert changed == 1
    row = db.execute(
        "SELECT last_timestamp, mtime FROM sessions WHERE sid = ?",
        ("active-session",),
    ).fetchone()
    assert row == ("2026-05-12T08:02:00Z", old_mtime)


def test_reindex_commits_fresh_codex_manifest_before_content_parse(db, monkeypatch):
    record = {
        "path": "/tmp/fresh-codex.jsonl", "provider": "codex",
        "session_id": "fresh-codex", "cwd": "/work",
        "timestamp": "2026-08-17T11:00:00Z",
        "last_timestamp": "2026-08-17T11:36:00Z", "name": "fresh work",
        "first_msg": "fresh work", "last_msg": "", "msg_count": 0,
        "mtime": 1234.0, "source_size": 5_000_000_000, "coverage": "pending",
    }
    monkeypatch.setattr(fts.codex_provider, "list_metadata_records", lambda known: [record])
    # Simulate a body parser that has not returned yet: manifest work itself
    # must still leave a visible, current row.
    monkeypatch.setattr(fts, "list_index_records", lambda known_sessions=None: [])

    added, updated, removed = fts.reindex(db)

    row = fts.get_by_sid(db, "fresh-codex")
    assert (added, updated, removed) == (0, 0, 0)
    assert row["last_timestamp"] == "2026-08-17T11:36:00Z"
    assert row["coverage"] == "pending"
    assert row["source_size"] == 5_000_000_000


def test_codex_manifest_replaces_stale_parent_identity_for_same_path(
    db, monkeypatch
):
    path = "/tmp/rollout-2026-08-17T11-00-00-child-id.jsonl"
    _seed(db, "parent-id", "legacy parent text", provider="codex", path=path)
    db.execute(
        """INSERT INTO content_cursors
               (sid, path, byte_offset, source_size, source_mtime)
           VALUES ('parent-id', ?, 12, 12, 1.0)""",
        (path,),
    )
    db.commit()
    record = {
        "path": path,
        "provider": "codex",
        "session_id": "child-id",
        "cwd": "/work",
        "timestamp": "2026-08-17T11:00:00Z",
        "last_timestamp": "2026-08-17T12:00:00Z",
        "name": "correct child",
        "first_msg": "correct child",
        "mtime": 2.0,
        "source_size": 12,
    }
    monkeypatch.setattr(
        fts.codex_provider, "list_metadata_records", lambda _known: [record]
    )

    changed = fts._refresh_codex_manifest_locked(db)

    assert changed == 1
    assert db.execute(
        "SELECT sid, path FROM sessions ORDER BY sid"
    ).fetchall() == [("child-id", path)]
    assert db.execute(
        "SELECT COUNT(*) FROM sessions_fts WHERE sid='parent-id'"
    ).fetchone()[0] == 0
    assert db.execute(
        "SELECT COUNT(*) FROM content_cursors WHERE sid='parent-id'"
    ).fetchone()[0] == 0


def test_pending_codex_enrichment_advances_in_bounded_chunks(
    db, monkeypatch, tmp_path
):
    path = tmp_path / "rollout-child-id.jsonl"
    first = (
        b'{"type":"event_msg","payload":{"type":"user_message",'
        b'"message":"first bounded message"}}\n'
    )
    second = (
        b'{"type":"event_msg","payload":{"type":"agent_message",'
        b'"message":"second bounded reply"}}\n'
    )
    path.write_bytes(first + second)
    _seed(db, "child-id", "opening", provider="codex", path=str(path))
    fts._delete_segments_for_sid(db, "child-id")
    db.execute(
        """UPDATE sessions SET coverage='pending', source_size=?, source_mtime=?,
                                  content_mtime=0, mtime=? WHERE sid='child-id'""",
        (path.stat().st_size, path.stat().st_mtime, path.stat().st_mtime),
    )
    db.execute(
        """INSERT INTO content_cursors
               (sid, path, byte_offset, source_size, source_mtime)
           VALUES ('child-id', ?, 0, ?, ?)""",
        (str(path), path.stat().st_size, path.stat().st_mtime),
    )
    db.commit()
    monkeypatch.setenv(
        "CLAUDE_BROWSE_CODEX_ENRICH_BUDGET_BYTES", str(max(len(first), len(second)))
    )

    assert fts._enrich_pending_codex_append_only(db) == 1
    assert db.execute(
        "SELECT byte_offset FROM content_cursors WHERE sid='child-id'"
    ).fetchone()[0] == len(first)
    assert db.execute(
        "SELECT coverage FROM sessions WHERE sid='child-id'"
    ).fetchone()[0] == "pending"

    assert fts._enrich_pending_codex_append_only(db) == 1
    assert db.execute(
        "SELECT byte_offset FROM content_cursors WHERE sid='child-id'"
    ).fetchone()[0] == len(first + second)
    assert db.execute(
        "SELECT coverage FROM sessions WHERE sid='child-id'"
    ).fetchone()[0] == "complete"
    assert db.execute(
        "SELECT role, text FROM segments WHERE sid='child-id' ORDER BY segment_idx"
    ).fetchall() == [
        ("user", "first bounded message"),
        ("assistant", "second bounded reply"),
    ]


def test_pending_codex_enrichment_skips_oversized_record_as_partial(
    db, monkeypatch, tmp_path
):
    path = tmp_path / "rollout-child-id.jsonl"
    oversized = b'{"type":"compaction","blob":"' + b"x" * 256 + b'"}\n'
    searchable = (
        b'{"type":"event_msg","payload":{"type":"user_message",'
        b'"message":"searchable after skip"}}\n'
    )
    path.write_bytes(oversized + searchable)
    _seed(db, "child-id", "opening", provider="codex", path=str(path))
    fts._delete_segments_for_sid(db, "child-id")
    db.execute(
        """UPDATE sessions SET coverage='pending', source_size=?, source_mtime=?,
                                  content_mtime=0, mtime=? WHERE sid='child-id'""",
        (path.stat().st_size, path.stat().st_mtime, path.stat().st_mtime),
    )
    db.execute(
        """INSERT INTO content_cursors
               (sid, path, byte_offset, source_size, source_mtime)
           VALUES ('child-id', ?, 0, ?, ?)""",
        (str(path), path.stat().st_size, path.stat().st_mtime),
    )
    db.commit()
    monkeypatch.setenv(
        "CLAUDE_BROWSE_CODEX_ENRICH_BUDGET_BYTES", str(len(searchable))
    )

    for _ in range(10):
        fts._enrich_pending_codex_append_only(db)
        cursor = db.execute(
            """SELECT byte_offset, skip_record, lossy
               FROM content_cursors WHERE sid='child-id'"""
        ).fetchone()
        if cursor[0] == path.stat().st_size and cursor[1] == 0:
            break

    assert cursor == (path.stat().st_size, 0, 1)
    assert db.execute(
        "SELECT coverage FROM sessions WHERE sid='child-id'"
    ).fetchone()[0] == "partial"
    assert db.execute(
        "SELECT role, text FROM segments WHERE sid='child-id' ORDER BY segment_idx"
    ).fetchall() == [("user", "searchable after skip")]


def test_reindex_skips_unchanged(db, tmp_path, monkeypatch):
    """Second reindex with no mtime change does no work."""
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    target = sessions_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", target)

    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: [{
            "path": str(target),
            "provider": "claude",
            "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "first_msg": "the login page crashes when I click continue",
            "last_msg": "email validation should happen before the redirect",
            "timestamp": "2026-04-01T10:00:00Z",
            "last_timestamp": "2026-04-01T10:10:00Z",
            "cwd": "/Users/alice/code/webapp",
            "name": "Debug login flow",
            "msg_count": 4,
            "mtime": os.path.getmtime(target),
            "fields": {
                "cwd": "/users/alice/code/webapp",
                "title": "debug login flow",
                "first_msg": "the login page crashes when i click continue",
                "user_text": "email validation should happen before the redirect",
                "asst_text": "the login handler is short-circuiting on missing email validation",
                "boilerplate": "",
            },
        }],
    )

    fts.reindex(db)
    added2, updated2, removed2 = fts.reindex(db)
    assert (added2, updated2, removed2) == (0, 0, 0)


def test_reindex_removes_deleted_files(db, tmp_path, monkeypatch):
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    target = sessions_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", target)

    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: [{
            "path": str(target),
            "provider": "claude",
            "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "first_msg": "the login page crashes when I click continue",
            "last_msg": "email validation should happen before the redirect",
            "timestamp": "2026-04-01T10:00:00Z",
            "last_timestamp": "2026-04-01T10:10:00Z",
            "cwd": "/Users/alice/code/webapp",
            "name": "Debug login flow",
            "msg_count": 4,
            "mtime": os.path.getmtime(target),
            "fields": {
                "cwd": "/users/alice/code/webapp",
                "title": "debug login flow",
                "first_msg": "the login page crashes when i click continue",
                "user_text": "email validation should happen before the redirect",
                "asst_text": "the login handler is short-circuiting on missing email validation",
                "boilerplate": "",
            },
        }],
    )
    fts.reindex(db)
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1

    monkeypatch.setattr(fts, "list_index_records", lambda known_sessions=None: [])
    _, _, removed = fts.reindex(db)
    assert removed == 1
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_reindex_keeps_session_when_same_sid_moves_paths(db, tmp_path, monkeypatch):
    old_dir = tmp_path / "projects" / "old"
    new_dir = tmp_path / "projects" / "new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    old_target = old_dir / "session.jsonl"
    new_target = new_dir / "session.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", old_target)
    shutil.copy(FIXTURES / "sample_session.jsonl", new_target)

    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def _record(path: str, mtime: float) -> list[dict[str, object]]:
        return [{
            "path": path,
            "provider": "claude",
            "session_id": sid,
            "first_msg": "the login page crashes when I click continue",
            "last_msg": "email validation should happen before the redirect",
            "timestamp": "2026-04-01T10:00:00Z",
            "last_timestamp": "2026-04-01T10:10:00Z",
            "cwd": "/Users/alice/code/webapp",
            "name": "Debug login flow",
            "msg_count": 4,
            "mtime": mtime,
            "fields": {
                "cwd": "/users/alice/code/webapp",
                "title": "debug login flow",
                "first_msg": "the login page crashes when i click continue",
                "user_text": "email validation should happen before the redirect",
                "asst_text": "the login handler is short-circuiting on missing email validation",
                "boilerplate": "",
            },
        }]

    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: _record(str(old_target), os.path.getmtime(old_target)),
    )
    fts.reindex(db)

    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: _record(str(new_target), os.path.getmtime(new_target)),
    )
    added, updated, removed = fts.reindex(db)

    row = db.execute(
        "SELECT sid, path FROM sessions WHERE sid = ?",
        (sid,),
    ).fetchone()
    assert row == (sid, str(new_target))
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    assert removed == 0
    assert added + updated == 1


def test_reindex_dedupes_duplicate_session_ids(db, tmp_path, monkeypatch):
    sid = "duplicate-session-id"
    old_path = str(tmp_path / "old.jsonl")
    new_path = str(tmp_path / "new.jsonl")

    def _record(path: str, timestamp: str, mtime: float) -> dict[str, object]:
        return {
            "path": path,
            "provider": "claude",
            "session_id": sid,
            "first_msg": "Please inspect the duplicated thread",
            "last_msg": "The newer transcript should win",
            "timestamp": timestamp,
            "last_timestamp": timestamp,
            "cwd": "/Users/alice/code/webapp",
            "name": "Duplicated thread",
            "msg_count": 2,
            "mtime": mtime,
            "fields": {
                "cwd": "/users/alice/code/webapp",
                "title": "duplicated thread",
                "first_msg": "please inspect the duplicated thread",
                "user_text": "please inspect the duplicated thread",
                "asst_text": "the newer transcript should win",
                "boilerplate": "",
            },
        }

    records = [
        _record(old_path, "2026-04-01T10:00:00Z", 1.0),
        _record(new_path, "2026-04-01T10:10:00Z", 2.0),
    ]
    monkeypatch.setattr(fts, "list_index_records", lambda known_sessions=None: records)

    added, updated, removed = fts.reindex(db)
    added2, updated2, removed2 = fts.reindex(db)

    row = db.execute(
        "SELECT sid, path FROM sessions WHERE sid = ?",
        (sid,),
    ).fetchone()
    assert (added, updated, removed) == (1, 0, 0)
    assert (added2, updated2, removed2) == (0, 0, 0)
    assert row == (sid, new_path)


def test_get_by_sid_roundtrip(db):
    _seed(db, "s1", "hello world", title="My Session", cwd="/Users/me/proj")
    info = fts.get_by_sid(db, "s1")
    assert info is not None
    assert info["session_id"] == "s1"
    assert info["provider"] == "claude"
    assert info["name"] == "My Session"
    assert info["cwd"] == "/Users/me/proj"


def test_get_by_sid_missing(db):
    assert fts.get_by_sid(db, "does-not-exist") is None


# --- diagnostic-row suppression: evidence-based, never identity-based ---
# Regression for a live failure: a 1,550-message CFO/ops work session whose
# OPENING message referenced a claude-browse plan file was invisible to
# 'cfo'/'coo'/'healing' -- the old filter branded any session mentioning the
# tool anywhere in title/first/last message as diagnostic noise and hid it
# from every query. 6 of 317 indexed sessions were unfindable, including
# real work threads.


def test_real_work_session_mentioning_tool_in_metadata_is_not_suppressed():
    row = {
        "name": "Review chunking strategy",
        "cwd": "/Users/me/team-operations",
        "first_msg": "I updated the plan at /Users/me/claude-browse/docs/plans/foo.md",
        "last_msg": "give me the CFO update please",
        "context": "…the CFO weekly review pulls Client Planning and the ops update…",
    }
    assert fts._is_suppressible_diagnostic_row(row, "cfo") is False


def test_row_whose_match_evidence_is_tool_echo_is_suppressed():
    row = {
        "name": "Some session",
        "cwd": "/Users/me/proj",
        "first_msg": "hello",
        "last_msg": "bye",
        "context": "…I ran claude-browse to find the thread but session not found…",
    }
    assert fts._is_suppressible_diagnostic_row(row, "payments") is True


def test_search_system_queries_are_never_suppressed():
    row = {
        "name": "Fix claude browse database corruption",
        "cwd": "/Users/me/claude-browse",
        "first_msg": "claude-browse is broken",
        "last_msg": "fixed",
        "context": "…claude-browse database corruption fix…",
    }
    assert fts._is_suppressible_diagnostic_row(row, "claude-browse corruption") is False


def test_row_with_no_match_context_is_not_suppressed():
    row = {
        "name": "claude-browse dev session",
        "cwd": "/Users/me/claude-browse",
        "first_msg": "let's improve claude-browse search",
        "last_msg": "done",
        "context": "",
    }
    assert fts._is_suppressible_diagnostic_row(row, "search improvements") is False


def test_artifact_penalty_ignores_metadata_tool_mention_when_match_is_deep():
    """Ranking-layer sibling of the suppression bug: a session whose opening
    message mentioned the tool ranked 49/62 for 'cfo' from a -6 identity
    penalty, despite the match landing 100s of segments into real work."""
    from claude_browse.fts import _artifact_penalty, build_query_plan

    plan = build_query_plan("cfo")
    row_deep_match = {
        "name": "Review chunking strategy",
        "cwd": "/Users/me/team-operations",
        "first_msg": "I updated /Users/me/claude-browse/docs/plans/foo.md",
        "last_msg": "give me the CFO update",
        "context": "…the CFO weekly review pulls Client Planning…",
        "match_segment_idx": 400,
    }
    row_echo_match = dict(row_deep_match) | {
        "context": "…I ran claude-browse to find the thread…",
    }
    row_opening_match = dict(row_deep_match) | {"match_segment_idx": 1}

    assert _artifact_penalty(row_deep_match, plan, "cfo") == 0.0
    assert _artifact_penalty(row_echo_match, plan, "cfo") >= 6.0
    assert _artifact_penalty(row_opening_match, plan, "cfo") >= 6.0


def test_is_corruption_error_matches_file_level_markers():
    assert fts.is_corruption_error(
        sqlite3.DatabaseError("database disk image is malformed")
    )
    assert fts.is_corruption_error(
        sqlite3.DatabaseError("file is not a database")
    )
    # App-level errors prove nothing about the file by themselves.
    assert not fts.is_corruption_error(
        sqlite3.IntegrityError("UNIQUE constraint failed: semantic_terms.term")
    )
    assert not fts.is_corruption_error(
        sqlite3.OperationalError("no such table: semantic_windows")
    )


def test_integrity_ok_reports_healthy_and_missing_files(tmp_path):
    db_path = str(tmp_path / "index.db")
    conn = fts.open_db(db_path)
    conn.close()
    assert fts.integrity_ok(db_path)
    # Missing file counts as failed: the caller's answer is 'rebuild'.
    assert not fts.integrity_ok(str(tmp_path / "absent.db"))
    # A file that is not SQLite at all must fail, not raise.
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a database" * 100)
    assert not fts.integrity_ok(str(junk))


def test_reset_db_quarantines_corrupt_file_and_allows_fresh_open(tmp_path):
    """Startup self-heal: a corrupt index must never crash the tool.
    Observed live: B-tree corruption surfacing as 'UNIQUE constraint
    failed: semantic_terms.term' during reindex at launch."""
    import os

    db_path = str(tmp_path / "index.db")
    conn = fts.open_db(db_path)
    conn.execute("INSERT INTO schema_version (version) VALUES (999)")
    conn.commit()
    conn.close()
    # sidecar files as WAL mode would leave them
    (tmp_path / "index.db-wal").write_bytes(b"x")
    (tmp_path / "index.db-shm").write_bytes(b"x")

    fts.reset_db(db_path)

    assert not os.path.exists(db_path)
    assert not os.path.exists(db_path + "-wal")
    assert not os.path.exists(db_path + "-shm")
    quarantined = [p for p in os.listdir(tmp_path) if ".corrupt-" in p]
    # db + renamed -wal/-shm siblings, kept together for forensics.
    assert len(quarantined) == 3
    assert sum(1 for p in quarantined if p.endswith("-wal")) == 1
    assert sum(1 for p in quarantined if p.endswith("-shm")) == 1

    conn2 = fts.open_db(db_path)  # fresh open works
    assert conn2.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    conn2.close()


# --- WAL hygiene ------------------------------------------------------------


def _login_flow_record(target) -> dict:
    return {
        "path": str(target),
        "provider": "claude",
        "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "first_msg": "the login page crashes when I click continue",
        "last_msg": "email validation should happen before the redirect",
        "timestamp": "2026-04-01T10:00:00Z",
        "last_timestamp": "2026-04-01T10:10:00Z",
        "cwd": "/Users/alice/code/webapp",
        "name": "Debug login flow",
        "msg_count": 4,
        "mtime": os.path.getmtime(target),
        "fields": {
            "cwd": "/users/alice/code/webapp",
            "title": "debug login flow",
            "first_msg": "the login page crashes when i click continue",
            "user_text": "email validation should happen before the redirect",
            "asst_text": "the login handler short-circuits on missing email validation",
            "boilerplate": "",
        },
    }


def test_open_db_write_path_is_wal_with_normal_sync(tmp_path):
    conn = fts.open_db(str(tmp_path / "index.db"))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        # 1 == NORMAL: crash-safe in WAL mode without per-commit fsync.
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        conn.close()


def test_open_db_migrates_v9_without_dropping_existing_sessions(tmp_path):
    path = tmp_path / "v9.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
        INSERT INTO schema_version VALUES (9);
        CREATE TABLE sessions (
            sid TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, provider TEXT NOT NULL,
            cwd TEXT, timestamp TEXT, last_timestamp TEXT, title TEXT, first_msg TEXT,
            last_msg TEXT, msg_count INTEGER NOT NULL DEFAULT 0, mtime REAL NOT NULL,
            indexed_at REAL NOT NULL
        );
        INSERT INTO sessions VALUES ('old', '/tmp/old.jsonl', 'codex', '', '', '',
            'old', 'old message', '', 1, 123.0, 123.0);
        """
    )
    raw.close()

    conn = fts.open_db(str(path))
    try:
        row = conn.execute(
            "SELECT content_mtime, coverage FROM sessions WHERE sid = 'old'"
        ).fetchone()
        assert row == (123.0, "complete")
        assert conn.execute("SELECT version FROM schema_version").fetchone() == (11,)
    finally:
        conn.close()


def test_reindex_truncates_wal(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    conn = fts.open_db(str(path))
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    target = sessions_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", target)
    monkeypatch.setattr(fts, "list_index_records", lambda known_sessions=None: [_login_flow_record(target)])

    fts.reindex(conn)

    wal = str(path) + "-wal"
    assert os.path.exists(wal)
    assert os.path.getsize(wal) == 0, "reindex must leave the WAL truncated"
    conn.close()


def test_reindex_survives_reader_pinning_the_wal(tmp_path, monkeypatch):
    path = tmp_path / "index.db"
    conn = fts.open_db(str(path))
    conn.commit()
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    target = sessions_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    shutil.copy(FIXTURES / "sample_session.jsonl", target)
    monkeypatch.setattr(fts, "list_index_records", lambda known_sessions=None: [_login_flow_record(target)])

    reader = fts.open_db(str(path), read_only=True)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM sessions").fetchone()
    try:
        result = fts.reindex(conn)
        assert result is not None, "a pinned WAL must not fail the reindex"
    finally:
        reader.close()
        conn.close()


def test_prune_quarantines_keeps_newest_recent_generation_only(tmp_path):
    db_path = str(tmp_path / "index.db")
    old_stamp = time.strftime(
        "%Y%m%d-%H%M%S", time.localtime(time.time() - 10 * 86400)
    )
    fresh_stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 60))
    older_fresh_stamp = time.strftime(
        "%Y%m%d-%H%M%S", time.localtime(time.time() - 3600)
    )
    for stamp in (old_stamp, older_fresh_stamp, fresh_stamp):
        Path(f"{db_path}.corrupt-{stamp}").write_bytes(b"x")
        Path(f"{db_path}.corrupt-{stamp}-wal").write_bytes(b"x")

    fts._prune_quarantines(db_path)

    remaining = sorted(p for p in os.listdir(tmp_path) if ".corrupt-" in p)
    # Only the newest generation survives (db + wal); the aged-out and
    # over-quota generations are gone.
    assert remaining == [
        f"index.db.corrupt-{fresh_stamp}",
        f"index.db.corrupt-{fresh_stamp}-wal",
    ]


def test_prune_quarantines_drops_even_newest_when_aged_out(tmp_path):
    db_path = str(tmp_path / "index.db")
    old_stamp = time.strftime(
        "%Y%m%d-%H%M%S", time.localtime(time.time() - 10 * 86400)
    )
    Path(f"{db_path}.corrupt-{old_stamp}").write_bytes(b"x")

    fts._prune_quarantines(db_path)

    assert [p for p in os.listdir(tmp_path) if ".corrupt-" in p] == []


def test_default_db_path_is_per_host():
    import platform as _platform

    path = fts._default_db_path()
    host = _platform.node().split(".")[0] or "local"
    import re as _re

    safe_host = _re.sub(r"[^A-Za-z0-9_-]", "-", host)
    assert path.endswith(f"claude-browse-index.{safe_host}.db")


def test_open_db_reclaims_legacy_unsuffixed_cache(tmp_path, monkeypatch):
    legacy = tmp_path / "claude-browse-index.db"
    legacy.write_bytes(b"x")
    Path(str(legacy) + "-wal").write_bytes(b"x")
    Path(str(legacy) + "-shm").write_bytes(b"x")
    Path(str(legacy) + ".corrupt-20260704-101126").write_bytes(b"x")
    per_host = tmp_path / "claude-browse-index.testhost.db"
    monkeypatch.setattr(fts, "DB_PATH", str(per_host))
    monkeypatch.setattr(fts, "_LEGACY_DB_PATH", str(legacy))

    conn = fts.open_db(str(per_host))
    conn.close()

    assert not legacy.exists()
    assert not os.path.exists(str(legacy) + "-wal")
    assert not os.path.exists(str(legacy) + "-shm")
    assert not os.path.exists(str(legacy) + ".corrupt-20260704-101126")
    assert per_host.exists()


# --- stat-gate --------------------------------------------------------------


def _write_claude_session(sessions_dir: Path, i: int) -> Path:
    import json as _json

    sid = f"aaaaaaaa-bbbb-cccc-dddd-{i:012d}"
    path = sessions_dir / f"{sid}.jsonl"
    turns = [
        {
            "sessionId": sid,
            "cwd": "/Users/alice/code/webapp",
            "timestamp": "2026-04-01T10:00:00Z",
            "message": {
                "role": "user",
                "content": f"debug the login flow number {i} crashing on continue",
            },
        },
        {
            "sessionId": sid,
            "timestamp": "2026-04-01T10:05:00Z",
            "message": {
                "role": "assistant",
                "content": f"handler {i} short-circuits on missing email validation",
            },
        },
    ]
    path.write_text("\n".join(_json.dumps(t) for t in turns) + "\n")
    return path


def test_reindex_never_parses_unchanged_files(db, tmp_path, monkeypatch):
    """Steady-state reindex must be a stat() per file, not a full parse.
    (The docstring always claimed this; before the stat-gate it was false
    and warm launches paid a full JSON parse of every session on disk.)"""
    from claude_browse.providers import claude as claude_provider

    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    paths = [_write_claude_session(sessions_dir, i) for i in range(3)]

    info_calls: list[str] = []
    corpus_calls: list[str] = []
    real_info = claude_provider.get_session_info
    real_corpus = claude_provider.extract_fielded_corpus
    monkeypatch.setattr(
        claude_provider,
        "get_session_info",
        lambda p: info_calls.append(p) or real_info(p),
    )
    monkeypatch.setattr(
        claude_provider,
        "extract_fielded_corpus",
        lambda p: corpus_calls.append(p) or real_corpus(p),
    )
    monkeypatch.setattr(claude_provider, "SESSIONS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(claude_provider, "HISTORY_PATH", str(tmp_path / "no-history"))
    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: claude_provider.list_index_records(
            known_sessions=known_sessions
        ),
    )

    added, _, _ = fts.reindex(db)
    assert added == 3
    assert len(info_calls) == 3  # first run parses everything once

    info_calls.clear()
    corpus_calls.clear()
    assert fts.reindex(db) == (0, 0, 0)
    assert info_calls == [], "unchanged files must not be re-parsed"
    assert corpus_calls == []

    # Touching exactly one file re-parses exactly that file.
    bumped = time.time() + 5
    os.utime(paths[1], (bumped, bumped))
    info_calls.clear()
    added, updated, removed = fts.reindex(db)
    assert (added, updated, removed) == (0, 1, 0)
    assert info_calls == [str(paths[1])]

    # Deleting a file still removes its session despite the stat-gate.
    os.remove(paths[2])
    added, updated, removed = fts.reindex(db)
    assert (added, updated, removed) == (0, 0, 1)


def test_reindex_reports_progress_per_changed_session(db, tmp_path, monkeypatch):
    """on_progress fires once per changed/new session with a stable
    total, so the cold-build ticker can show 'indexed N/M sessions'."""
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    for i in range(3):
        _write_claude_session(sessions_dir, i)

    from claude_browse.providers import claude as claude_provider

    monkeypatch.setattr(claude_provider, "SESSIONS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(claude_provider, "HISTORY_PATH", str(tmp_path / "no-history"))
    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: claude_provider.list_index_records(
            known_sessions=known_sessions
        ),
    )

    calls: list[tuple[int, int]] = []
    fts.reindex(db, on_progress=lambda done, total: calls.append((done, total)))
    assert calls == [(1, 3), (2, 3), (3, 3)]

    # Steady state: nothing changed, so the ticker must stay silent.
    calls.clear()
    fts.reindex(db, on_progress=lambda done, total: calls.append((done, total)))
    assert calls == []


def test_incremental_semantic_terms_match_full_rebuild(db, tmp_path, monkeypatch):
    """The per-session df deltas must produce exactly the same
    semantic_terms content as the whole-corpus GROUP BY rebuild they
    replaced -- across adds, updates, and removals."""
    sessions_dir = tmp_path / "projects" / "demo"
    sessions_dir.mkdir(parents=True)
    paths = [_write_claude_session(sessions_dir, i) for i in range(4)]

    from claude_browse.providers import claude as claude_provider

    monkeypatch.setattr(claude_provider, "SESSIONS_DIR", str(tmp_path / "projects"))
    monkeypatch.setattr(claude_provider, "HISTORY_PATH", str(tmp_path / "no-history"))
    monkeypatch.setattr(
        fts,
        "list_index_records",
        lambda known_sessions=None: claude_provider.list_index_records(
            known_sessions=known_sessions
        ),
    )

    fts.reindex(db)

    # Update one session's content and remove another.
    paths[0].write_text(
        paths[0].read_text()
        + '{"sessionId": "aaaaaaaa-bbbb-cccc-dddd-000000000000", '
        '"timestamp": "2026-04-01T11:00:00Z", '
        '"message": {"role": "user", "content": '
        '"completely different follow-up about the paywall experiments"}}\n'
    )
    bumped = time.time() + 5
    os.utime(paths[0], (bumped, bumped))
    os.remove(paths[3])
    fts.reindex(db)

    incremental = sorted(
        db.execute("SELECT term, df FROM semantic_terms").fetchall()
    )
    fts._refresh_semantic_index(db)
    rebuilt = sorted(db.execute("SELECT term, df FROM semantic_terms").fetchall())
    assert incremental == rebuilt
    assert incremental, "corpus must actually have semantic terms"
    # Interned ids: every posting must resolve to a live term row, and no
    # surviving term may sit at df=0 with postings still attached.
    orphaned = db.execute(
        """
        SELECT COUNT(*) FROM semantic_postings p
        LEFT JOIN semantic_terms t ON t.term_id = p.term_id
        WHERE t.term_id IS NULL
        """
    ).fetchone()[0]
    assert orphaned == 0


@pytest.mark.parametrize("phrase", ["reopen the design review tomorrow", "The client asked for a preview before Friday"])
def test_unquoted_phrase_search_uses_word_order_in_browse_and_board(db, phrase):
    _seed(db, "exact", "Unrelated opening.", segments=[("assistant", phrase, "2026-05-02T00:00:00Z")])
    _seed(db, "scattered", " later ".join(phrase.split()))
    _seed(db, "other", "General planning.")
    _refresh_semantic(db)

    for search in (fts.search, fts.search_ranked):
        rows = search(db, phrase)
        assert [row["session_id"] for row in rows] == ["exact"]
        assert phrase.lower() in rows[0]["context"].lower()
    assert fts.matching_session_ids(db, phrase, candidate_sids=["exact", "scattered", "other"]) == ["exact"]


def test_pasted_url_matches_complete_link_in_later_turn_in_browse_and_board(db):
    url = "https://example.test/review/a_b?view=notes#draft"
    _seed(
        db, "mentions_link", "Unrelated opening.", provider="codex",
        segments=[("assistant", f"Here is [the document]({url}).", "2026-05-02T00:00:00Z")],
    )
    _seed(db, "different_link", url.replace("a_b", "a-b"))
    _seed(db, "longer_link", url + "-2")
    _seed(db, "different_query", url.replace("view=notes", "view=summary"))
    candidates = ["mentions_link", "different_link", "longer_link", "different_query"]

    for search in (fts.search, fts.search_ranked):
        assert [row["session_id"] for row in search(db, url)] == ["mentions_link"]
        assert search(db, url.replace("notes", "missing")) == []
    assert fts.matching_session_ids(db, url, candidate_sids=candidates) == ["mentions_link"]
    assert fts.matching_session_ids(db, url, candidate_sids=candidates[1:]) == []


@pytest.mark.parametrize("query", ["orbital", "orbital launch checklist"])
def test_ranked_keeps_nested_folder_in_large_candidate_pools(db, query):
    for i in range(205):
        _seed(db, f"remote-{i}", query, cwd="/work/app-old", timestamp="2026-05-01")
    _seed(db, "local", query, provider="codex", cwd="/work/app/apple", timestamp="2025-01-01")

    results = fts.search_ranked(db, query, limit=1, current_cwd="/work/app")
    assert [r["session_id"] for r in results] == ["local"]


@pytest.mark.parametrize("search", [fts.search, fts.search_ranked])
def test_folder_search_relaxes_only_within_the_requested_subtree(db, search):
    _seed(db, "other", "orbital launch", cwd="/work/app-old")
    _seed(db, "near", "orbital project launch", cwd="/work/app/ios", provider="codex")
    _seed(db, "case", "orbital launch", cwd="/work/APP/android")

    assert {r["session_id"] for r in search(db, "orbital launch")} == {"other", "case"}
    rows = search(db, "orbital launch", cwd_filter="/work/app/", limit=1)
    assert [r["session_id"] for r in rows] == ["near"]
    assert rows[0]["phrase_fallback"]


@pytest.mark.parametrize("query", ["orbital", '"the orbital capsule is ready to launch"'])
def test_fresh_turn_hits_survive_session_index_decoys(db, query):
    _seed(db, "decoy", "orbital elsewhere", cwd="/work/app-old")
    _seed(db, "fresh", "old project notes", provider="codex", cwd="/work/app/ios",
          segments=[("assistant", "The orbital capsule is ready to launch", "2026-05-02")])
    for search in (fts.search, fts.search_ranked):
        rows = search(db, query, cwd_filter="/work/app")
        assert [r["session_id"] for r in rows] == ["fresh"]
        assert rows[0]["match_segment_idx"] == 1
        assert "orbital" in rows[0]["context"].lower()
    assert fts.matching_session_ids(db, query, candidate_sids=["fresh"]) == ["fresh"]


def test_exact_sentence_keeps_verified_turn_when_keywords_match_elsewhere(db):
    sentence = "The orbital capsule has departed for Jupiter"
    _seed(db, "mixed", "intro", provider="codex", segments=[
        ("assistant", "The orbital capsule\nhas departed for Jupiter.", "2026-04-01"),
        *(("user", "unrelated", "2026-05-01") for _ in range(6)),
        ("assistant", "The orbital capsule has finally departed for Jupiter.", "2026-05-02"),
    ])
    row, = fts.search_ranked(db, sentence)
    excerpt = row["context"].replace("\x01", "").replace("\x02", "")
    assert sentence in " ".join(excerpt.split())
    assert row["match_timestamp"] == "2026-04-01"
    assert row["match_segment_idx"] == 1


def test_recent_turn_only_hit_survives_full_same_folder_candidate_pool(db):
    for i in range(205):
        _seed(db, f"indexed-{i}", "orbital observations", cwd="/work/app",
              timestamp="2026-01-01")
    _seed(db, "fresh", "Older unrelated opening.", provider="codex", cwd="/work/app",
          timestamp="2026-12-01", segments=[("user", "orbital observations", "2026-12-01")])

    for scope in (None, "/work/app"):
        row, = fts.search_ranked(db, "orbital", limit=1, current_cwd="/work/app", cwd_filter=scope)
        assert row["session_id"] == "fresh"
        assert "orbital" in row["context"]


@pytest.mark.parametrize("second", [
    {"index": 0, "embedding": [0, 1]}, {"index": 2, "embedding": [0, 1]},
    {"index": 1, "embedding": [0]}, {"index": 1, "embedding": ["NaN", 1]},
])
def test_embedding_batch_rejects_misaligned_or_invalid_results(monkeypatch, second):
    import io
    import json

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    response = {"data": [{"index": 0, "embedding": [1, 0]}, second]}
    monkeypatch.setattr(fts.urllib.request, "urlopen", lambda *_a, **_kw: io.BytesIO(json.dumps(response).encode()))
    assert fts._request_openai_embeddings(["first", "second"], model="test", dimensions=2) == []
