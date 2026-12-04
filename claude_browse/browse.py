"""Interactive session browser. SQLite FTS5 search + preview pane over fzf.

fzf is used purely as a picker (--disabled). All query matching is done by
SQLite FTS5 via a keystroke-driven reload binding. This gives us proper
token-level search with phrase queries, instead of fzf's character-level
fuzzy match (which floods short queries like "sca2" with false positives).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime

from . import fts, search_log
from .core import (
    build_handoff_markdown,
    build_import_markdown,
    display_cwd,
    folder_name,
    format_date,
    newest_ts,
    provider_display_name,
    write_import_file,
)
from .providers import get_provider, provider_entries, provider_ids
from .providers.codex import has_missing_history_ancestor
from .providers.common import canonicalize_path
from .query import QueryPlan, build_query_plan
from .work_state import (
    build_work_state,
    render_restart_card_terminal,
    render_status_update_terminal,
)

DEFAULT_LIMIT = 100
ROW_META_SEP = "\x1f"
COACH_SESSION_ID = "__coach__"
COACH_PROVIDER = "coach"
_UI_CRITIQUE_TERMS = frozenset(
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
_UI_FEEDBACK_TERMS = frozenset(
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
_UI_REVIEW_TERMS = frozenset({"performance"})


def _encode_row_metadata(
    visible: str,
    sid: str,
    cwd: str,
    provider: str,
    *,
    match_label: str = "",
    match_timestamp: str = "",
    match_confidence: str = "",
    match_segment_idx: str = "",
    query: str = "",
) -> str:
    parts = (
        visible,
        _sanitize_row_meta_value(sid),
        _sanitize_row_meta_value(cwd),
        _sanitize_row_meta_value(provider),
        _sanitize_row_meta_value(match_label),
        _sanitize_row_meta_value(match_timestamp),
        _sanitize_row_meta_value(match_confidence),
        _sanitize_row_meta_value(match_segment_idx),
        _sanitize_row_meta_value(query),
    )
    return ROW_META_SEP.join(parts)


def _sanitize_row_meta_value(value: object) -> str:
    return (
        str(value or "")
        .replace(ROW_META_SEP, " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .strip()
    )


def _decode_row_metadata(line: str) -> dict[str, str] | None:
    if ROW_META_SEP not in line:
        return None
    parts = line.rsplit(ROW_META_SEP, 8)
    if len(parts) == 4:
        visible, sid, cwd, provider = parts
        match_label = ""
        match_timestamp = ""
        match_confidence = ""
        match_segment_idx = ""
        query = ""
    elif len(parts) == 7:
        (
            visible,
            sid,
            cwd,
            provider,
            match_label,
            match_timestamp,
            match_confidence,
        ) = parts
        match_segment_idx = ""
        query = ""
    elif len(parts) == 8:
        (
            visible,
            sid,
            cwd,
            provider,
            match_label,
            match_timestamp,
            match_confidence,
            query,
        ) = parts
        match_segment_idx = ""
    elif len(parts) == 9:
        (
            visible,
            sid,
            cwd,
            provider,
            match_label,
            match_timestamp,
            match_confidence,
            match_segment_idx,
            query,
        ) = parts
    else:
        return None
    return {
        "visible": visible,
        "session_id": sid.strip(),
        "cwd": cwd.strip(),
        "provider": provider.strip(),
        "match_label": match_label.strip(),
        "match_timestamp": match_timestamp.strip(),
        "match_confidence": match_confidence.strip(),
        "match_segment_idx": match_segment_idx.strip(),
        "query": query.strip(),
    }


def _split_row_metadata(line: str) -> tuple[str, str, str, str] | None:
    data = _decode_row_metadata(line)
    if not data:
        return None
    return (
        data["visible"],
        data["session_id"],
        data["cwd"],
        data["provider"],
    )


def _query_feedback_terms(plan: QueryPlan) -> list[str]:
    terms = list(plan.anchor_terms[:3])
    if plan.wants_closeout and "closeout" not in terms:
        terms.append("closeout")
    elif plan.wants_recent and "latest" not in terms:
        terms.append("latest")
    return terms[:4]


def _is_drifted_match(info: Mapping[str, object]) -> bool:
    match_timestamp = str(info.get("match_timestamp") or "").strip()
    last_timestamp = str(info.get("last_timestamp") or info.get("timestamp") or "").strip()
    return bool(match_timestamp and last_timestamp and match_timestamp != last_timestamp)


def _match_provenance(info: Mapping[str, object], query: str) -> dict[str, str]:
    if not query.strip():
        return {
            "match_label": "",
            "match_confidence": "",
        }

    match_kind = info.get("search_match_kind")
    if match_kind in ("url", "phrase"):
        return {
            "match_label": "exact URL" if match_kind == "url" else "exact phrase",
            "match_confidence": "high",
        }

    plan = build_query_plan(query)
    anchor_terms = [str(term).strip(".*").lower() for term in plan.anchor_terms if term]
    normalized = set(plan.normalized_terms)
    drifted = _is_drifted_match(info)
    metadata_anchor_score = float(info.get("_metadata_anchor_score") or 0.0)
    quality_score = float(info.get("_quality_score") or 0.0)
    match_term_count = int(info.get("match_term_count") or 0)
    title_text = str(info.get("name") or "").lower()
    opening_text = str(info.get("first_msg") or "").lower()
    cwd_segments = _normalized_path_segments(info.get("cwd"))

    match_label = ""
    match_confidence = "medium"

    if info.get("phrase_fallback"):
        return {
            "match_label": "near phrase",
            "match_confidence": "medium",
        }
    if info.get("prefix_fallback"):
        return {
            "match_label": "prefix match",
            "match_confidence": "medium",
        }

    context_text = (
        str(info.get("context") or "")
        .replace("\x01", "")
        .replace("\x02", "")
        .lower()
    )
    phrase_candidates = [
        term
        for term in (*plan.exact_phrase_terms, *plan.highlight_terms)
        if " " in term
    ]
    if any(term and term in context_text for term in phrase_candidates):
        return {
            "match_label": "exact phrase",
            "match_confidence": "medium" if drifted else "high",
        }

    if len(anchor_terms) == 1:
        anchor = anchor_terms[0]
        if anchor and anchor == (cwd_segments[-1] if cwd_segments else None):
            match_label = "folder match"
            match_confidence = "high"
        elif anchor and anchor in title_text:
            match_label = "title match"
            match_confidence = "high" if not drifted else "medium"
        elif anchor and anchor in opening_text:
            match_label = "opening match"
            match_confidence = "medium"
        elif anchor:
            match_label = "mentioned later"
            match_confidence = "low" if drifted else "medium"
    else:
        opening_anchor_hits = sum(1 for anchor in anchor_terms if anchor and anchor in opening_text)
        if opening_anchor_hits >= max(1, min(2, len(anchor_terms))):
            match_label = "opening match"
            match_confidence = "high" if not drifted else "medium"
        elif metadata_anchor_score >= 4.5 or (
            match_term_count >= max(2, min(3, len(anchor_terms)))
            and quality_score >= 6.0
        ):
            match_label = "primary subject"
            match_confidence = "high" if quality_score >= 7.5 else "medium"
        else:
            match_label = "mentioned later"
            match_confidence = "low" if drifted else "medium"

    if not match_label and plan.wants_closeout and float(info.get("match_lifecycle_score") or 0.0) > 0:
        match_label = "primary subject"
        match_confidence = "medium"
    elif not match_label and normalized:
        match_label = "mentioned later"
        match_confidence = "low" if drifted else "medium"

    return {
        "match_label": match_label,
        "match_confidence": match_confidence,
    }


def _query_coach_summary(plan: QueryPlan) -> str:
    if plan.low_confidence:
        return "Add one anchor: person, client, brand, or folder"

    terms = _query_feedback_terms(plan)
    if len(terms) == 1 and not plan.descriptive:
        return f"Looking for threads about: {terms[0]}"
    if terms:
        return f"Looking for: {' + '.join(terms)}"
    return "Describe one thread with a person, client, brand, or folder"


def format_query_coach_row(query: str) -> str | None:
    if not query.strip():
        return None
    plan = build_query_plan(query)
    summary = _query_coach_summary(plan)
    visible = (
        "\033[2mTip\033[0m      "
        "\033[2mcoach\033[0m "
        f"{'':<15} \033[1;36m{summary}\033[0m  "
    )
    return _encode_row_metadata(
        visible,
        COACH_SESSION_ID,
        "",
        COACH_PROVIDER,
        query=query,
    )


def render_query_coach_preview(query: str) -> str:
    plan = build_query_plan(query)
    stripped = query.strip()
    if not stripped:
        return (
            "Query coaching\n\n"
            "Describe the thread you want in a short sentence.\n\n"
            "Examples:\n"
            "  where i was asking about teammate feedback\n"
            "  last closeout session for client\n"
            "  brand brief where we questioned the opportunities"
        )

    lines = ["Query coaching", "", _query_coach_summary(plan)]
    if plan.low_confidence:
        lines.extend(
            [
                "",
                "Add one concrete anchor so the search can stop guessing.",
                "Good anchors: person, client, brand, folder, or exact phrase.",
                "",
                "Try something like:",
                "  teammate feedback",
                "  client closeout",
                "  brand opportunities",
            ]
        )
        return "\n".join(lines)

    if plan.implicit_phrase:
        lines.append("")
        lines.append(f"Phrase: {' '.join(plan.fts_terms)}")
    elif plan.anchor_terms:
        lines.append("")
        lines.append(f"Anchors: {', '.join(plan.anchor_terms)}")
    if plan.exact_phrase_terms and not plan.implicit_phrase:
        if plan.descriptive:
            lines.append(f"Phrase boost: {', '.join(plan.exact_phrase_terms)}")
        else:
            lines.append(f"Exact phrase boost: {', '.join(plan.exact_phrase_terms)}")
    if plan.phrase_fallback_terms and not plan.descriptive:
        lines.append(
            "No-hit fallback: "
            f"{' + '.join(plan.phrase_fallback_terms)}"
        )

    intents: list[str] = []
    if plan.wants_recent:
        intents.append("latest / last")
    if plan.wants_closeout:
        intents.append("closeout / wrap-up")
    if intents:
        lines.append(f"Intent: {', '.join(intents)}")

    lines.extend(
        [
            "",
            (
                "Sentence-style query detected. The ranker will prefer these anchors "
                "over filler words."
                if plan.descriptive
                else (
                    "Phrase search: these words must appear together, in order. "
                    "Only if nothing matches does it relax to all words anywhere."
                    if plan.implicit_phrase
                    else "Exact anchor search. Add more context if the results still feel broad."
                )
            ),
        ]
    )
    return "\n".join(lines)


def _folder_prefixes() -> tuple[str, ...]:
    """Optional prefix list for shortening folder display.

    Example: if CLAUDE_BROWSE_FOLDER_PREFIXES="monorepo/apps/:monorepo/lib/",
    a cwd of ~/monorepo/apps/checkout shows as "checkout" not "monorepo".
    """
    raw = os.environ.get("CLAUDE_BROWSE_FOLDER_PREFIXES", "")
    return tuple(p.strip() for p in raw.split(":") if p.strip())


def _normalized_path_segments(path: str | None) -> list[str]:
    if not path:
        return []
    segments: list[str] = []
    for part in str(path).split("/"):
        cleaned = "".join(ch for ch in part.lower() if ch.isalnum())
        if cleaned:
            segments.append(cleaned)
    return segments


def _match_reason_tags(
    info: dict,
    query: str,
    match_date: str,
    thread_date: str,
) -> list[str]:
    if not query.strip():
        return []

    plan = build_query_plan(query)
    tags: list[str] = []
    normalized = set(plan.normalized_terms)
    intent_score = float(info.get("match_intent_score") or 0.0) - float(
        info.get("match_mismatch_penalty") or 0.0
    )
    provenance = _match_provenance(info, query)
    if provenance["match_label"]:
        tags.append(provenance["match_label"])

    if plan.wants_closeout and float(info.get("match_lifecycle_score") or 0.0) > 0:
        tags.append("closeout")
    elif intent_score > 0 and normalized & _UI_FEEDBACK_TERMS:
        tags.append("feedback")
    elif intent_score > 0 and normalized & _UI_CRITIQUE_TERMS:
        tags.append("critique")
    elif (
        intent_score > 0
        and normalized & _UI_REVIEW_TERMS
        and any(term not in _UI_REVIEW_TERMS for term in plan.anchor_terms)
    ):
        tags.append("review")

    if _is_drifted_match(info):
        tags.append("drifted")

    deduped: list[str] = []
    for tag in tags:
        if tag not in deduped:
            deduped.append(tag)
    return deduped[:3]


def format_row(
    info: dict, query: str = "", prefixes: tuple[str, ...] = ()
) -> str:
    """Render one session as a fzf row line.

    Layout:
      `{visible}{ROW_META_SEP}{sid}{ROW_META_SEP}{cwd}{ROW_META_SEP}{provider}`

    The suffix is FTS5's matched-context snippet when a query is active, or a
    topic-drift hint (latest user message) when the title looks stale.
    """
    query_active = bool(query.strip())
    # mtime beats the indexed timestamp for a thread that is still being
    # written: the picker paints from the previous index, so a live session
    # would otherwise show the age it had at the last completed index pass.
    thread_date = format_date(
        newest_ts(
            info.get("last_timestamp") or info.get("timestamp"),
            info.get("mtime"),
        )
    )
    match_date = format_date(info.get("match_timestamp"))
    date = thread_date
    provider = (info.get("provider") or "claude").lower()
    cwd = info.get("cwd")
    fname = folder_name(cwd, prefixes)
    title = (
        ((info.get("name") or info.get("first_msg") or "")[:60])
        .replace("\n", " ")
        .replace(ROW_META_SEP, " ")
    )
    sid = info.get("session_id") or "?"
    ffolder = display_cwd(cwd)
    provenance = _match_provenance(info, query)

    suffix_parts: list[str] = []
    if query_active and _is_drifted_match(info):
        suffix_parts.append(f"\033[2mmatched {match_date}\033[0m")

    if query_active and info.get("context"):
        # FTS5 snippet: \x01 wraps matched terms, \x02 ends the wrap. Render
        # them as bold yellow inside dim grey text so matched terms pop.
        raw_context = info["context"]
        # FTS5 centers the snippet on the match (~12 tokens of lead), so in a
        # narrow list pane the highlighted term is truncated off-screen and the
        # row shows only leading filler. Trim the lead so the first matched term
        # leads the snippet and stays visible while scanning.
        first_hit = raw_context.find("\x01")
        if first_hit > 8:
            raw_context = "…" + raw_context[first_hit:]
        snippet = (
            raw_context
            .replace("\x01", "\033[0m\033[1;33m")
            .replace("\x02", "\033[0m\033[2m")
            .replace("\n", " ")
            .replace("\r", " ")
            .replace("\t", " ")
            .replace(ROW_META_SEP, " ")
        )
        body = f"\033[2m→ {snippet}\033[0m"
        reason_tags = _match_reason_tags(info, query, date, thread_date)
        meta_parts: list[str] = []
        if reason_tags:
            meta_parts.append(" · ".join(reason_tags))
        if title:
            meta_parts.append(title[:30])
        if query_active and _is_drifted_match(info):
            meta_parts.append(f"matched {match_date}")
        meta = (
            f"  \033[2m[{ ' · '.join(meta_parts) }]\033[0m"
            if meta_parts
            else ""
        )
        visible = f"{date:<8} {provider:<6} {fname:<15} {body}{meta}  "
        return _encode_row_metadata(
            visible,
            sid,
            ffolder,
            provider,
            match_label=provenance["match_label"],
            match_timestamp=str(info.get("match_timestamp") or ""),
            match_confidence=provenance["match_confidence"],
            match_segment_idx=str(info.get("match_segment_idx") or ""),
            query=query,
        )
    else:
        msgs = f"{info.get('msg_count', 0)}msg"
        if info.get("coverage") in {"pending", "partial"}:
            msgs = f"{info.get('coverage')}"
        last = (
            (info.get("last_msg") or "")
            .strip()
            .replace("\n", " ")
            .replace("\r", " ")
            .replace("\t", " ")
            .replace(ROW_META_SEP, " ")
        )
        title_words = {w for w in title.lower().split() if len(w) >= 4}
        last_words = {w for w in last.lower().split() if len(w) >= 4}
        if last and last_words and len(title_words & last_words) <= 1:
            suffix_parts.append(f"\033[2m→ {last[:70]}\033[0m")

    suffix = f"  {' · '.join(suffix_parts)}" if suffix_parts else ""

    visible = f"{date:<8} {provider:<6} {fname:<15} {msgs:<7} {title}{suffix}  "
    return _encode_row_metadata(
        visible,
        sid,
        ffolder,
        provider,
        match_label=provenance["match_label"],
        match_timestamp=str(info.get("match_timestamp") or ""),
        match_confidence=provenance["match_confidence"],
        match_segment_idx=str(info.get("match_segment_idx") or ""),
        query=query,
    )


def _format_thread_span(
    start_ts: str | None, last_ts: str | None, min_drift_days: int = 2
) -> str:
    """One-line 'this thread is older than its displayed date' banner.

    The list column shows last-activity, so a long-running or resumed thread
    that began weeks earlier reads as recent. When start and last activity
    drift by more than a couple of days, surface the true start date at the top
    of the preview so the displayed date isn't mistaken for when it began.
    Returns "" when there's no meaningful drift (same-session threads).
    """
    if not start_ts or not last_ts:
        return ""
    try:
        start = datetime.fromisoformat(start_ts.replace("Z", "+00:00"))
        last = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
    except ValueError:
        return ""
    drift = (last - start).days
    if drift < min_drift_days:
        return ""
    began = start.astimezone().strftime("%b %-d, %Y")
    last_str = last.astimezone().strftime("%b %-d")
    return f"Began {began} ({drift}d before last activity, {last_str})"


def _write_preview_script(
    script_path: str, db_path: str, package_dir: str
) -> None:
    """Write a helper script fzf calls to render session previews."""
    script = f"""#!/usr/bin/env python3
import os
import sqlite3
import sys

sys.path.insert(0, {package_dir!r})

from claude_browse import fts
from claude_browse.core import (
    extract_query_terms,
    format_local,
    highlight_terms,
    provider_display_name,
)
from claude_browse.browse import COACH_SESSION_ID, _decode_row_metadata, render_query_coach_preview, _format_thread_span
from claude_browse.work_state import build_work_state, render_restart_card_terminal

DB_PATH = {db_path!r}
ROW_META_SEP = {ROW_META_SEP!r}


def _lookup_session(session_id):
    try:
        conn = fts.open_db(DB_PATH, read_only=True)
    except sqlite3.Error:
        # Index mid-rebuild (quarantine window) -- treat as not-found.
        return None
    try:
        return conn.execute(
            '''
            SELECT provider, path, cwd, timestamp, last_timestamp, title,
                   first_msg, last_msg, msg_count, coverage, source_size
            FROM sessions
            WHERE sid = ?
            ''',
            (session_id,),
        ).fetchone()
    finally:
        conn.close()


def get_preview(row_meta, query=""):
    session_id = row_meta.get("session_id", "")
    if session_id == COACH_SESSION_ID:
        print(render_query_coach_preview(query))
        return

    session = _lookup_session(session_id)
    if not session:
        print("Session not found.")
        return

    (
        provider,
        path,
        cwd,
        timestamp,
        last_timestamp,
        name,
        first_msg,
        last_msg,
        msg_count, coverage, source_size,
    ) = session
    state = build_work_state(
        {{
            "provider": provider,
            "path": path,
            "cwd": cwd,
            "timestamp": timestamp,
            "last_timestamp": last_timestamp,
            "name": name,
            "first_msg": first_msg,
            "last_msg": last_msg,
            "msg_count": msg_count,
            "coverage": coverage,
            "source_size": source_size,
            "session_id": session_id,
            "match_label": row_meta.get("match_label", ""),
            "match_timestamp": row_meta.get("match_timestamp", ""),
            "match_confidence": row_meta.get("match_confidence", ""),
            "match_segment_idx": row_meta.get("match_segment_idx", ""),
        }},
        query,
    )
    terms = extract_query_terms(query)

    def hl(text):
        return highlight_terms(text, terms) if terms else text

    # Surface the true start date first: the list column shows last-activity,
    # so an old-but-resumed thread reads as recent. Only prints on real drift.
    span_line = _format_thread_span(timestamp, last_timestamp)
    if span_line:
        print(span_line)
        print()

    # Lead with the matched snippet so scanning results shows WHERE the query
    # hit before the metadata/restart-card header pushes it below the fold.
    lead = state.get("matched_exchange") or state.get("matching_turns") or []
    if query.strip() and lead:
        conf = str(state.get("match_confidence") or "")
        bits = [
            b
            for b in (
                str(state.get("match_label") or ""),
                (conf + " confidence") if conf else "",
            )
            if b
        ]
        suffix = (" (" + " · ".join(bits) + ")") if bits else ""
        query_label = query.strip().strip('"') or query.strip()
        print(hl('Matches "' + query_label + '"' + suffix + ":"))
        print()
        for role, text in lead:
            label = "User" if role == "user" else "Assistant"
            print(hl("  " + label + ": " + text))
        if state.get("thread_continued_after_match"):
            print()
            print("  ↪ Thread moved on afterward; newer turns are further down.")
        print()
        print("─" * 40)
        print()

    print(f"Source:  {{provider_display_name(provider)}}")
    if name:
        print(f"Session: {{hl(name)}}")
    if cwd:
        home = os.path.expanduser("~")
        if cwd.startswith(home):
            cwd = "~" + cwd[len(home):]
        print(f"Folder:  {{cwd}}")
    if timestamp:
        print(f"Started: {{format_local(timestamp)}}")
    if last_timestamp and last_timestamp != timestamp:
        print(f"Last activity: {{format_local(last_timestamp)}}")
    print(f"Messages: {{msg_count or 0}}")
    print()
    print(hl(render_restart_card_terminal(state, show_match_block=not (query.strip() and lead))))


if __name__ == "__main__":
    line = sys.argv[1] if len(sys.argv) > 1 else ""
    row_meta = _decode_row_metadata(line)
    query = (
        (row_meta or {{}}).get("query", "")
        or os.environ.get("FZF_QUERY", "")
    )
    if row_meta and row_meta.get("session_id"):
        get_preview(row_meta, query)
"""

    with open(script_path, "w") as f:
        f.write(script)
    os.chmod(script_path, 0o755)


def _write_search_script(
    script_path: str,
    db_path: str,
    package_dir: str,
    cwd_filter: str | None,
    current_cwd: str | None,
    limit: int,
) -> None:
    """Write the keystroke-driven search helper invoked by fzf change:reload."""
    script = f"""#!/usr/bin/env python3
import os
import sqlite3
import sys
import time
sys.path.insert(0, {package_dir!r})

from claude_browse import fts, search_log
from claude_browse.browse import (
    _folder_first_order,
    format_query_coach_row,
    format_row,
)

DB_PATH = {db_path!r}
CWD_FILTER = {cwd_filter!r}
CURRENT_CWD = {current_cwd!r}
LIMIT = {limit}

q = os.environ.get("FZF_QUERY", "")
if q.strip():
    # A warm picker paints from the existing DB while a detached refresh
    # indexes new or changed threads. If the user starts searching during
    # that refresh, don't silently search the stale snapshot. Wait briefly;
    # continue with an explicit notice if indexing is unusually slow.
    refresh_lock = fts.acquire_reindex_lock(DB_PATH, block=False)
    if refresh_lock is None:
        print("(updating search index; waiting for recent threads)", flush=True)
        refresh_lock = fts.acquire_reindex_lock(
            DB_PATH, block=True, poll_interval=0.25, timeout_s=30
        )
        if refresh_lock is None:
            print("(index refresh is still running; results may be stale)", flush=True)
        else:
            fts.release_reindex_lock(refresh_lock)
    else:
        fts.release_reindex_lock(refresh_lock)

try:
    conn = fts.open_db(DB_PATH, read_only=True)
except sqlite3.Error:
    # The index is mid-rebuild (quarantine window) -- degrade, don't traceback.
    print("(search index rebuilding -- type another key to retry)")
    sys.exit(0)
ranker = "recent"
start = time.perf_counter()
try:
    if q.strip():
        # ranker_v1: multi-column BM25 + exp-decay recency. See fts.search_ranked.
        # Set CLAUDE_BROWSE_RANKER=current to fall back to recency-only.
        import os as _os
        if _os.environ.get("CLAUDE_BROWSE_RANKER") == "current":
            ranker = "current"
            results = fts.search(conn, q, limit=LIMIT)
        else:
            ranker = "v1"
            results = fts.search_ranked(conn, q, limit=LIMIT, current_cwd=CURRENT_CWD)
    else:
        if CWD_FILTER:
            results = fts.sessions_for_cwd(conn, CWD_FILTER, limit=LIMIT)
        else:
            results = fts.list_recent(conn, limit=LIMIT, cwd=CURRENT_CWD)
            # Match the initial paint: float current-folder threads to the top when
            # the query is empty (including after the user types then clears it).
            results = _folder_first_order(results, CURRENT_CWD)
finally:
    # A leaked read connection pins the WAL against checkpoints for the
    # process lifetime; close before the (non-DB) logging work below.
    conn.close()

if CWD_FILTER:
    # Boundary-aware: /w/app must not match /w/app-legacy. Mirrors
    # fts.sessions_for_cwd's exact-or-subdirectory semantics so the typed-query
    # path scopes identically to the empty-query path.
    _base = CWD_FILTER.rstrip("/")
    results = [
        r for r in results
        if (r.get("cwd") or "") == _base
        or (r.get("cwd") or "").startswith(_base + "/")
    ]

search_log.log_search(
    q,
    results,
    ranker=ranker,
    cwd_filter=CWD_FILTER,
    current_cwd=CURRENT_CWD,
    limit=LIMIT,
    elapsed_ms=(time.perf_counter() - start) * 1000,
)

coach_row = format_query_coach_row(q)
if coach_row:
    print(coach_row)

for r in results:
    print(format_row(r, q))
"""
    with open(script_path, "w") as f:
        f.write(script)
    os.chmod(script_path, 0o755)


def _write_enter_guard_script(script_path: str, state_path: str) -> None:
    """Write a helper that guards Enter right after a query-changing paste.

    fzf treats carriage return as accept. Multi-line terminal pastes can
    therefore auto-open the current top result before the user has a chance
    to inspect the list. The tricky part is that fzf can dispatch the paste's
    newline-triggered Enter before our change hook finishes updating state.
    So we keep both a timed guard and an explicit one-shot confirmation for
    paste-like query jumps.
    """
    script = f"""#!/usr/bin/env python3
import json
import os
import sys
import time

STATE_PATH = {state_path!r}
THRESHOLD_MS = 250
PASTE_JUMP_CHARS = 16
PASTE_GUARD_MS = 1500


def _read_state():
    try:
        with open(STATE_PATH) as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {{
        "last_change_ms": 0,
        "last_query": "",
        "paste_guard_until_ms": 0,
        "guard_pending_query": "",
    }}


def _write_state(state):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(state, f)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "note-change":
        now_ms = int(time.time() * 1000)
        state = _read_state()
        query = os.environ.get("FZF_QUERY", "")
        prev_query = state.get("last_query", "")
        jump_chars = abs(len(query) - len(prev_query))
        paste_guard_until_ms = int(state.get("paste_guard_until_ms", 0) or 0)
        if jump_chars >= PASTE_JUMP_CHARS:
            paste_guard_until_ms = max(paste_guard_until_ms, now_ms + PASTE_GUARD_MS)
        elif paste_guard_until_ms <= now_ms:
            paste_guard_until_ms = 0
        guard_pending_query = state.get("guard_pending_query", "")
        if query != prev_query:
            guard_pending_query = ""
        _write_state(
            {{
                "last_change_ms": now_ms,
                "last_query": query,
                "paste_guard_until_ms": paste_guard_until_ms,
                "guard_pending_query": guard_pending_query,
            }}
        )
        return
    if mode == "maybe-accept":
        now_ms = int(time.time() * 1000)
        state = _read_state()
        query = os.environ.get("FZF_QUERY", "")
        last_query = state.get("last_query", "")
        guard_pending_query = state.get("guard_pending_query", "")
        paste_guard_until_ms = int(state.get("paste_guard_until_ms", 0) or 0)
        jump_chars = abs(len(query) - len(last_query))
        paste_like_jump = jump_chars >= PASTE_JUMP_CHARS
        if guard_pending_query == query and query:
            print("accept")
            return
        if paste_guard_until_ms > now_ms or paste_like_jump:
            _write_state(
                {{
                    "last_change_ms": max(
                        int(state.get("last_change_ms", 0) or 0),
                        now_ms,
                    ),
                    "last_query": query,
                    "paste_guard_until_ms": paste_guard_until_ms,
                    "guard_pending_query": query,
                }}
            )
            print(
                "ignore+change-header(Pasted query detected. Review the list, then press Enter again to open. Ctrl-O opens immediately.)"
            )
            return
        age_ms = now_ms - int(state.get("last_change_ms", 0) or 0)
        if age_ms >= THRESHOLD_MS:
            print("accept")
        else:
            print(
                "ignore+change-header(Type or paste your query, review the list, then press Enter to open. Ctrl-O opens immediately.)"
            )


if __name__ == "__main__":
    main()
"""
    with open(script_path, "w") as f:
        f.write(script)
    os.chmod(script_path, 0o755)


def _build_fzf_cmd(
    target_name: str,
    search_script_path: str,
    preview_script_path: str,
    enter_guard_script_path: str,
) -> list[str]:
    return [
        "fzf",
        "--ansi",
        "--no-sort",
        "--reverse",
        "--height=90%",
        "--border=rounded",
        "--prompt=Find thread where... ",
        (
            "--header="
            'Type a sentence, not just keywords. Try: "where i was asking about teammate feedback" | '
            '"last closeout session for client" | '
            '"brand brief where we questioned the opportunities". '
            f"Enter: resume in {target_name} (yolo) | "
            f"Ctrl-O: resume in {target_name} immediately | "
            f"Ctrl-T: re-enter matched topic in {target_name} | "
            f"Ctrl-S: open in {target_name} (safe) | "
            "Ctrl-Y: next prompt | Ctrl-B: restart card | "
            "Ctrl-H: handoff brief | Ctrl-U: status update | "
            "Esc: quit | Shift-Up/Down: scroll preview"
        ),
        "--header-first",
        f"--delimiter={ROW_META_SEP}",
        "--with-nth=1",
        "--print-query",
        "--disabled",
        f"--bind=change:execute-silent(python3 {enter_guard_script_path} note-change)+reload(python3 {search_script_path})",
        f"--preview=python3 {preview_script_path} {{}}",
        "--preview-window=right:45%:wrap",
        "--bind=shift-up:preview-up,shift-down:preview-down",
        f"--bind=enter:transform(python3 {enter_guard_script_path} maybe-accept)",
        "--bind=ctrl-o:accept",
        "--bind=ctrl-s:print(SAFE:)+accept",
        "--bind=ctrl-t:print(TOPIC:)+accept",
        "--bind=ctrl-y:print(PROMPT:)+accept",
        "--bind=ctrl-b:print(BRIEF:)+accept",
        "--bind=ctrl-h:print(HANDOFF:)+accept",
        "--bind=ctrl-u:print(STATUS:)+accept",
    ]


def _check_fzf() -> None:
    if shutil.which("fzf"):
        return
    print("Error: fzf is required but not installed.", file=sys.stderr)
    print(file=sys.stderr)
    print("Install it with:", file=sys.stderr)
    if sys.platform == "darwin":
        print("  brew install fzf", file=sys.stderr)
    elif sys.platform.startswith("linux"):
        print("  apt install fzf        # Debian / Ubuntu", file=sys.stderr)
        print("  dnf install fzf        # Fedora / RHEL", file=sys.stderr)
        print("  pacman -S fzf          # Arch", file=sys.stderr)
    else:
        print("  https://github.com/junegunn/fzf#installation", file=sys.stderr)
    sys.exit(1)


def _default_target_provider(argv0: str) -> str:
    program = os.path.basename(argv0 or "claude-browse")
    if program.endswith("-browse"):
        provider = program[:-len("-browse")].lower()
        if provider in provider_ids(target_capable=True):
            return provider
    return "claude"


def _parse_target_provider(args: list[str], argv0: str) -> tuple[str, list[str]]:
    target_provider = _default_target_provider(argv0)
    valid_targets = provider_ids(target_capable=True)
    remaining: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--target":
            if i + 1 >= len(args):
                print("Missing value for --target", file=sys.stderr)
                sys.exit(2)
            target_provider = args[i + 1].strip().lower()
            i += 2
            continue
        if arg.startswith("--target="):
            target_provider = arg.split("=", 1)[1].strip().lower()
            i += 1
            continue
        remaining.append(arg)
        i += 1

    if target_provider not in valid_targets:
        print(
            f"Unknown target provider: {target_provider}. "
            f"Expected one of: {', '.join(valid_targets)}",
            file=sys.stderr,
        )
        sys.exit(2)
    return target_provider, remaining


def _print_usage(argv0: str, target_provider: str) -> None:
    program = os.path.basename(argv0 or "claude-browse")
    target_name = provider_display_name(target_provider)
    valid_targets = "`, `".join(provider_ids(target_capable=True))
    print(
        f"Usage: {program} [options]\n"
        "\n"
        "Options:\n"
        "  --all                 Include every session, not just the most recent 100\n"
        "  --here                Only sessions started in the current directory\n"
        "  --relocate            Force relocate: resume the chosen thread HERE\n"
        "                        (current dir) even when it is the thread's own\n"
        "                        folder. Cross-folder threads already relocate\n"
        "                        automatically; this flag forces it always.\n"
        "  --fork                Always branch the chosen thread into a new,\n"
        "                        diverging one instead of re-attaching to it\n"
        "  --no-fork             Never branch; attach to the thread even if it\n"
        "                        is already open elsewhere (may fail: a thread\n"
        "                        allows only one writer). By default a thread\n"
        "                        already open in another terminal is forked so\n"
        "                        the two sessions diverge.\n"
        "  --web                 Open a local browser tab to read full past\n"
        "                        transcripts and scan sessions (no fzf needed)\n"
        "  --list-providers      Show built-in and external provider availability\n"
        f"  --target PROVIDER     Override launch target (`{valid_targets}`)\n"
        "  -h, --help            Show this help\n"
        "\n"
        "Type a sentence inside the picker, not just one or two words:\n"
        "  brand brief where we questioned the opportunities\n"
        "  where i was asking about teammate feedback\n"
        "  last closeout session for client\n"
        "  runna sca2            Words typed together match as that phrase\n"
        "                        (relaxed to all-words-anywhere only when\n"
        "                        nothing contains the phrase)\n"
        '  "runna sca2"          Quotes force a phrase inside a longer query\n'
        "  runna*                Prefix match: runna, runnathon, runna2026, ...\n"
        "  Longer descriptive queries are reduced to the most specific anchors.\n"
        "\n"
        "Keys while browsing:\n"
        f"  Enter                 Fork the selected thread in {target_name} (yolo)\n"
        f"  Ctrl-O                Fork immediately in {target_name} (bypasses paste guard)\n"
        f"  Ctrl-T                Re-enter the matched topic in a new {target_name} session (yolo)\n"
        f"  Ctrl-S                Open in {target_name} (safe)\n"
        "  Ctrl-Y                Print the suggested next prompt for the selection\n"
        "  Ctrl-B                Print the restart card for the selection\n"
        "  Ctrl-H                Print a reusable handoff brief\n"
        "  Ctrl-U                Print a concise status update\n"
        "  Shift-Up / Shift-Down Scroll the preview pane\n"
        "  Esc                   Quit\n"
        "\n"
        "Environment:\n"
        "  CLAUDE_BROWSE_PATH_ALIASES      src=dst[:src2=dst2...] custom cwd aliases\n"
        "  CLAUDE_BROWSE_FOLDER_PREFIXES   colon-separated prefixes for short folder names"
    )


def _join_with_or(values: list[str]) -> str:
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]} or {values[1]}"
    return f"{', '.join(values[:-1])}, or {values[-1]}"


def _require_binary(provider: str) -> None:
    binary = get_provider(provider).binary
    if shutil.which(binary):
        return
    print(f"Target app not found on PATH: {binary}", file=sys.stderr)
    sys.exit(1)


def _use_codex_inline_mode(provider: str) -> bool:
    return (
        provider == "codex"
        and bool(os.environ.get("SSH_CONNECTION"))
        and not os.environ.get("CODEX_BROWSE_MOBILE_DISABLE")
        and not os.environ.get("CODEX_NO_MOBILE")
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )


def _board_managed_title_cmd(cmd: list[str], provider: str) -> list[str]:
    """Add Codex terminal compatibility options while preserving Board titles."""
    if provider == "codex":
        cmd = _codex_daemon_fallback_cmd(cmd)
        # These are native interactive launches (new/resume/fork). Keep the
        # local session in its terminal process so Agent Board can establish
        # its identity without guessing a shared-daemon client association.
        # Remote and SSH launches keep their explicitly selected backend.
        if not os.environ.get("SSH_CONNECTION") and not any(
            arg in ("--no-daemon", "--remote") or arg.startswith("--remote=")
            for arg in cmd[1:]
        ):
            cmd = [cmd[0], "--no-daemon", *cmd[1:]]
    if _use_codex_inline_mode(provider):
        # Inline partial scroll regions aren't reliable scrollback on phones.
        # Codex must own the complete transcript and handle scroll events.
        # Compact presentation collapses tool dumps without removing answers.
        # Later explicit config arguments retain precedence.
        cmd = [
            cmd[0],
            "-c", 'tui.alternate_screen="always"',
            "-c", "tui.fullscreen_transcript=true",
            "-c", "tui.raw_output_mode=false",
            *cmd[1:],
        ]
    if (
        provider == "codex"
        and os.environ.get("AGENT_BOARD_MANAGED_TERMINAL_TITLE") == "1"
        and not any(cmd[index : index + 2] == ["-c", "tui.terminal_title=[]"] for index in range(len(cmd)))
    ):
        return [cmd[0], "-c", "tui.terminal_title=[]", *cmd[1:]]
    return cmd


def _codex_daemon_fallback_cmd(cmd: list[str]) -> list[str]:
    """Bypass a deleted daemon endpoint without killing its active sessions."""
    if any(arg in ("--no-daemon", "--remote") or arg.startswith("--remote=") for arg in cmd[1:]):
        return cmd
    codex_home = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
    endpoint = os.path.join(codex_home, "app-server-control", "app-server-control.sock")
    # An absent endpoint is normal before first startup. A dangling link means
    # the managed daemon's temporary socket was deleted while it was running;
    # Codex keeps finding that live process and cannot recreate its listener.
    if os.path.islink(endpoint) and not os.path.exists(endpoint):
        print(
            "Codex daemon socket is missing; using a private server "
            "(--no-daemon) and leaving active sessions running.",
            file=sys.stderr,
        )
        return [cmd[0], "--no-daemon", *cmd[1:]]
    return cmd


def _session_holder(session_id: str, binary: str) -> tuple[int, str] | None:
    """Return (pid, tty) of a live provider process attached to session_id.

    A thread is single-writer: CodeX refuses the second attach with JSON-RPC
    -32600 ("already has an active writer"), and because resume is an
    os.execvp we cannot catch that failure after the fact. So detect the
    collision BEFORE handing off, while we are still the running process.

    Both conditions are required: the session id in argv AND argv[0] being
    the provider's own binary. Matching the id alone produces false
    positives from anything that merely mentions it -- the shell that
    launched us, an editor on the rollout file, a grep.
    """
    if not session_id or not binary:
        return None
    try:
        proc = subprocess.run(
            ["ps", "-Ao", "pid=,tty=,command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    me = os.getpid()
    for line in proc.stdout.splitlines():
        if session_id not in line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == me:
            continue
        command = parts[2]
        argv0 = command.split(None, 1)[0]
        if os.path.basename(argv0) != binary:
            continue
        tty = parts[1]
        return pid, (tty if tty and tty != "??" else "another terminal")
    return None


def _native_resume(
    session: dict,
    provider: str,
    session_id: str,
    cwd: str,
    prefixes: tuple[str, ...],
    yolo: bool,
    fork: bool | None = True,
) -> None:
    """Open session_id natively, forking by default.

    fork=True branches, fork=False attaches to the original thread, and
    fork=None preserves the legacy collision-only behavior for compatibility.
    """
    _require_binary(provider)
    spec = get_provider(provider)

    # Codex can retain state and user history after its rollout is removed.
    # Native fork and resume both require the rollout.
    if provider == "codex" and (session_path := session.get("path")):
        if not os.path.isfile(session_path):
            print("CodeX rollout is missing; starting a continuation from saved history...")
            _continue_in_provider(
                session, "codex", "codex", cwd, prefixes, yolo, relocate=True,
            )
            return
        if has_missing_history_ancestor(session_path):
            print(
                "CodeX ancestor rollout is missing; starting a continuation "
                "from the selected thread's recent messages..."
            )
            _continue_in_provider(
                session, "codex", "codex", cwd, prefixes, yolo,
                wait_for_input=True,
            )
            return

    # CodeX's native fork materializes the parent transcript.  It is the
    # right semantic default for ordinary threads, but a multi-gigabyte parent
    # can leave the terminal apparently hung for minutes.  Keep the policy
    # local and explicit; zero/missing metadata retains native behavior.
    source_size = int(session.get("source_size") or 0)
    compact_limit = int(os.environ.get("CLAUDE_BROWSE_CODEX_FORK_MAX_BYTES", 128 * 1024 * 1024))
    if (
        provider == "codex"
        and fork is not False
        and source_size > compact_limit
    ):
        print(
            "Starting a compact continuation instead of a native CodeX fork "
            f"({source_size / (1024 * 1024):.0f} MiB source exceeds the "
            f"{compact_limit / (1024 * 1024):.0f} MiB safety limit)..."
        )
        _continue_in_provider(
            session, "codex", "codex", cwd, prefixes, yolo,
            relocate=True, compact_continuation=True,
        )
        return

    holder = None if fork is False else _session_holder(session_id, spec.binary)
    if fork or holder:
        fork_cmd = spec.native_fork_cmd(session_id, yolo)
        if fork_cmd is not None:
            mode = " (yolo)" if yolo else ""
            if holder:
                print(
                    f"Thread is already open in {holder[1]} (pid {holder[0]}); "
                    "forking into a new thread so the two diverge."
                )
            print(
                f"Forking{mode} in {spec.display_name} "
                f"({folder_name(cwd, prefixes)})..."
            )
            fork_cmd = _board_managed_title_cmd(fork_cmd, provider)
            os.execvp(fork_cmd[0], fork_cmd)
            return
        if holder:
            print(
                f"Thread is already open in {holder[1]} (pid {holder[0]}), and "
                f"{spec.display_name} cannot fork a thread. Attach to that "
                "terminal, or close it and try again.",
                file=sys.stderr,
            )
            sys.exit(1)

    cmd = spec.native_resume_cmd(session_id, yolo)
    mode = " (yolo)" if yolo else ""
    from claude_browse.board import commands as board_commands

    reservation_fd = None
    reserved = True
    if fork is not False:
        reservation_fd, reserved = board_commands._reserve_native_launch(
            session_id, provider
        )
    if not reserved:
        fork_cmd = spec.native_fork_cmd(session_id, yolo)
        if fork_cmd is None:
            print(
                f"Thread launch is already in progress, and {spec.display_name} "
                "cannot fork it. Wait a moment and try again.",
                file=sys.stderr,
            )
            sys.exit(1)
        print(
            f"Thread launch is already in progress; forking{mode} in "
            f"{spec.display_name} ({folder_name(cwd, prefixes)})..."
        )
        fork_cmd = _board_managed_title_cmd(fork_cmd, provider)
        os.execvp(fork_cmd[0], fork_cmd)
        return
    print(f"Resuming{mode} in {spec.display_name} ({folder_name(cwd, prefixes)})...")
    try:
        cmd = _board_managed_title_cmd(cmd, provider)
        os.execvp(cmd[0], cmd)
    finally:
        if reservation_fd is not None:
            os.close(reservation_fd)


def _continue_in_provider(
    session: dict,
    source_provider: str,
    target_provider: str,
    cwd: str,
    prefixes: tuple[str, ...],
    yolo: bool = True,
    selection_query: str = "",
    *,
    reenter_topic: bool = False,
    relocate: bool = False,
    compact_continuation: bool = False,
    wait_for_input: bool = False,
) -> None:
    target_spec = get_provider(target_provider)
    target_name = target_spec.display_name

    _require_binary(target_provider)

    # When relocating, grant the new session access to the directory holding the
    # original transcript (--add-dir, a read+write working-dir grant) so it can
    # pull the full history on demand. Scoped to the user's own ~/.claude history
    # for this project. Never the source/project cwd -- that would re-attach the
    # folder we are deliberately leaving.
    extra_dirs: tuple[str, ...] = ()
    if relocate:
        transcript_path = session.get("path") or ""
        transcript_dir = os.path.dirname(transcript_path) if transcript_path else ""
        if transcript_dir and (source_provider != "codex" or os.path.isfile(transcript_path)):
            extra_dirs = (transcript_dir,)

    if target_spec.handoff_via_file:
        try:
            kwargs = {"reenter_topic": reenter_topic, "relocate": relocate}
            if compact_continuation:
                kwargs["compact_continuation"] = True
            import_path = write_import_file(session, target_provider, selection_query, **kwargs)
        except OSError as exc:
            print(f"Could not write import brief: {exc}", file=sys.stderr)
            sys.exit(1)

        import_dir = os.path.dirname(import_path) or cwd
        if wait_for_input:
            prompt = (
                f"Read the recovered conversation brief at {import_path} as historical context. "
                "Some earlier messages are unavailable. Summarize where the conversation left off, "
                "then wait for my next message before taking further action."
            )
        elif reenter_topic:
            prompt = (
                f"Continue the imported {provider_display_name(source_provider)} session "
                f"context from {import_path}. Treat it as prior conversation state, "
                "read that file first, use the Reopen Intent section as the reason "
                "this thread was selected, re-enter the earlier matched topic "
                "instead of resuming the full thread from the end, use later turns "
                "only as context about what happened afterward, then continue the "
                "work in this directory."
            )
        else:
            prompt = (
                f"Continue the imported {provider_display_name(source_provider)} session "
                f"context from {import_path}. Treat it as prior conversation state, "
                "read that file first, use the Reopen Intent section as the reason "
                "this thread was selected, prioritize the end-of-thread state and "
                "most recent turns over the original opening prompt, then continue "
                "the work in this directory."
            )
    else:
        import_dir = None
        kwargs = {"reenter_topic": reenter_topic, "relocate": relocate}
        if compact_continuation:
            kwargs["compact_continuation"] = True
        import_markdown = build_import_markdown(session, target_provider, selection_query, **kwargs)
        if reenter_topic:
            prompt = (
                f"Continue the imported {provider_display_name(source_provider)} session "
                "context below. Treat it as prior conversation state, use the "
                "Reopen Intent section as the reason this thread was selected, "
                "re-enter the earlier matched topic instead of resuming the "
                "full thread from the end, use later turns only as context "
                "about what happened afterward, then continue the work in "
                f"this directory.\n\n{import_markdown}"
            )
        else:
            prompt = (
                f"Continue the imported {provider_display_name(source_provider)} session "
                "context below. Treat it as prior conversation state, use the "
                "Reopen Intent section as the reason this thread was selected, "
                "prioritize the end-of-thread state and most recent turns over "
                "the original opening prompt, then continue the work in this "
                f"directory.\n\n{import_markdown}"
            )
    cmd = target_spec.handoff_cmd(import_dir, prompt, yolo, extra_dirs=extra_dirs)
    mode = " (yolo)" if yolo else ""
    action = "Re-entering topic" if reenter_topic else (
        "Starting compact continuation" if compact_continuation else "Continuing"
    )
    print(f"{action}{mode} in {target_name} from {folder_name(cwd, prefixes)}...")
    cmd = _board_managed_title_cmd(cmd, target_provider)
    os.execvp(target_spec.binary, cmd)


def _open_in_target_provider(
    session: dict,
    source_provider: str,
    target_provider: str,
    session_id: str,
    cwd: str,
    prefixes: tuple[str, ...],
    yolo: bool,
    selection_query: str = "",
    *,
    reenter_topic: bool = False,
    relocate: bool = False,
    fork: bool | None = None,
) -> None:
    if source_provider == target_provider and not reenter_topic and not relocate:
        _native_resume(
            session, source_provider, session_id, cwd, prefixes, yolo, fork=fork
        )
        return
    _continue_in_provider(
        session,
        source_provider,
        target_provider,
        cwd,
        prefixes,
        yolo,
        selection_query,
        reenter_topic=reenter_topic,
        relocate=relocate,
    )


def _parse_fzf_output(
    output: str,
    target_provider: str,
) -> tuple[str, str, str, str] | None:
    text = output.strip()
    if not text:
        return None

    lines = [line for line in text.split("\n") if line]
    if not lines:
        return None

    # fzf --print-query prints the query first. Control-key actions add a
    # separate marker line via print(...)+accept before the selected row.
    selection_query = lines[0]
    marker = ""
    row_lines = lines[1:]

    if row_lines and row_lines[0] == "SAFE:":
        marker = row_lines.pop(0)
    elif row_lines and row_lines[0] == "TOPIC:":
        marker = row_lines.pop(0)
    elif row_lines and row_lines[0] == "PROMPT:":
        marker = row_lines.pop(0)
    elif row_lines and row_lines[0] == "BRIEF:":
        marker = row_lines.pop(0)
    elif row_lines and row_lines[0] == "HANDOFF:":
        marker = row_lines.pop(0)
    elif row_lines and row_lines[0] == "STATUS:":
        marker = row_lines.pop(0)
    elif selection_query.startswith("SAFE:"):
        original = selection_query
        marker = selection_query[:5]
        selection_query = ""
        row_lines = [original[5:]] + row_lines

    selected_target = target_provider
    action = "open_yolo"
    if marker == "SAFE:":
        action = "open_safe"
    elif marker == "TOPIC:":
        action = "reenter_topic"
    elif marker == "PROMPT:":
        action = "print_prompt"
    elif marker == "BRIEF:":
        action = "print_brief"
    elif marker == "HANDOFF:":
        action = "print_handoff"
    elif marker == "STATUS:":
        action = "print_status"

    row = next((line for line in reversed(row_lines) if ROW_META_SEP in line), "")
    if not row and ROW_META_SEP in selection_query:
        row = selection_query
        selection_query = ""

    if not row or ROW_META_SEP not in row:
        return None
    return row, selected_target, action, selection_query


def _providers_with_local_state() -> list[str]:
    return [
        provider
        for provider in provider_ids(source_capable=True)
        if get_provider(provider).has_local_state()
    ]


def _source_provider_descriptions() -> tuple[str, str]:
    provider_names = [
        get_provider(provider).display_name
        for provider in provider_ids(source_capable=True)
    ]
    provider_binaries = [
        f"`{get_provider(provider).binary}`"
        for provider in provider_ids(source_capable=True)
    ]
    return _join_with_or(provider_names), _join_with_or(provider_binaries)


def _print_provider_list() -> None:
    print(
        f"{'provider':<10} {'type':<8} {'src':<3} {'dst':<3} "
        f"{'avail':<5} {'exp':<3} {'binary':<16} auth"
    )
    for entry in provider_entries():
        spec = entry.spec
        auth = spec.auth_status() or "-"
        print(
            f"{spec.provider_id:<10} {entry.source_type:<8} "
            f"{'yes' if spec.source_capable else 'no':<3} "
            f"{'yes' if spec.target_capable else 'no':<3} "
            f"{'yes' if spec.is_available() else 'no':<5} "
            f"{'yes' if spec.experimental else 'no':<3} "
            f"{spec.binary:<16} {auth}"
        )
        if entry.source_type != "builtin":
            print(f"  origin: {entry.origin}")


def _folder_first_order(sessions: list[dict], current_cwd: str | None) -> list[dict]:
    """Float threads from the current directory (or a subdirectory) to the top.

    Sessions are assumed already recency-ordered. Returns current-folder sessions
    first (preserving recency), then everything else (preserving recency). Paths
    are canonicalized on both sides so casing/host differences still match.
    """
    base = canonicalize_path(current_cwd)
    if not base:
        return sessions
    base = base.rstrip("/")
    base_prefix = base + "/"
    under_cwd: list[dict] = []
    rest: list[dict] = []
    for session in sessions:
        stored = canonicalize_path(session.get("cwd") or "")
        if stored and (stored == base or stored.startswith(base_prefix)):
            under_cwd.append(session)
        else:
            rest.append(session)
    return under_cwd + rest


def _should_auto_relocate(origin_cwd: str | None, launch_cwd: str | None) -> bool:
    """Decide whether Enter should relocate instead of resuming natively.

    Native resume chdir's back to the thread's origin folder, which yanks the
    user out of the directory they launched from (and fails outright when the
    origin is gone or its transcript was pruned). So when the origin differs
    from the launch dir -- or the origin is unknown -- relocate: graft context
    into a fresh session here. Same-folder threads still resume natively.

    Paths are canonicalized on both sides so the /Users vs /users casing split
    still counts as the same folder.
    """
    origin = canonicalize_path(origin_cwd or "")
    launch = canonicalize_path(launch_cwd or "")
    return not origin or origin != launch


def _is_sqlite_lock_error(exc: sqlite3.Error) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _spawn_background_index_refresh() -> None:
    """Fire-and-forget child that syncs the index while fzf paints.

    Detached (new session, no inherited stdio) so it survives the picker
    closing and can't scribble on the terminal. The child is a fresh
    interpreter, so the package root must go onto its sys.path
    explicitly: the git-clone shim imports claude_browse via a sys.path
    hack that does not propagate to subprocesses, and the resulting
    silent ModuleNotFoundError froze the index at its last refresh date
    for days. For the same reason the child's stderr goes to a logfile,
    not DEVNULL -- the next silent death must leave a corpse. Failure to
    spawn is non-fatal: the picker still works on the existing index and
    the next launch tries again.
    """
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child_code = (
        "import sys; "
        f"sys.path.insert(0, {pkg_root!r}); "
        "from claude_browse.browse import _refresh_index_once; "
        "_refresh_index_once()"
    )
    stderr_target: object = subprocess.DEVNULL
    try:
        log_path = os.path.join(
            os.path.dirname(fts.DB_PATH), "claude-browse-refresh.log"
        )
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        stderr_target = open(log_path, "wb")
    except OSError:
        stderr_target = subprocess.DEVNULL
    try:
        subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            start_new_session=True,
        )
    except OSError:
        pass
    finally:
        if stderr_target is not subprocess.DEVNULL:
            stderr_target.close()


def _refresh_index_once() -> None:
    """Background-refresh entry: sync the index, healing corruption.

    Runs in the detached child spawned at warm launch. An election loss
    (None) means another window's refresher is already at it. Corruption
    goes through the same locked quarantine+rebuild as a cold launch --
    without this, a warm-start world would never repair a corrupt index.
    """
    conn = fts.open_db()
    try:
        try:
            fts.reindex(conn)
        except sqlite3.DatabaseError as exc:
            if _is_sqlite_lock_error(exc):
                return
            conn.close()
            if not fts.is_corruption_error(exc) and fts.integrity_ok():
                # App-level failure on a healthy file (e.g. an
                # IntegrityError from an indexing bug). Rebuilding would
                # destroy a good index to mask a code bug -- and the
                # rebuild is itself the heaviest writer in the system.
                # Leave the index stale; the picker keeps working. Emit to
                # the detached child's refresh log so another application
                # bug cannot silently freeze discovery again.
                print(f"claude-browse refresh failed: {exc}", file=sys.stderr)
                return
            conn, _counts = fts.rebuild_from_scratch()
    finally:
        conn.close()


def _make_index_progress(interval_s: float = 5.0):
    """Periodic 'indexed N/M sessions...' ticker for the cold build.

    Must stay visible for the same reason as the wait ticker below:
    users SIGKILL anything that looks hung, and a cold build sits
    silently for minutes on big corpora. First tick prints immediately
    so the build looks alive from the start.
    """
    last = [0.0]

    def tick(done: int, total: int) -> None:
        now = time.monotonic()
        if done == total or now - last[0] >= interval_s:
            last[0] = now
            print(f"  indexed {done}/{total} sessions...", file=sys.stderr)

    return tick


def _make_wait_progress():
    """Elapsed-time ticker for waiting on another window's index build.

    Must stay visible: users SIGKILL anything that looks hung, and
    mid-write kills are the original corruption cause.
    """
    started = time.monotonic()

    def tick() -> None:
        elapsed = int(time.monotonic() - started)
        if elapsed and elapsed % 5 == 0:
            print(
                f"\r  still waiting ({elapsed}s)...",
                end="",
                file=sys.stderr,
                flush=True,
            )

    return tick


def _load_session_by_id(session_id: str) -> dict | None:
    conn = fts.open_db(read_only=True)
    try:
        return fts.get_by_sid(conn, session_id)
    finally:
        conn.close()


def main() -> None:
    target_provider, args = _parse_target_provider(sys.argv[1:], sys.argv[0])

    if "-h" in args or "--help" in args:
        _print_usage(sys.argv[0], target_provider)
        return

    if "--shared-search" in args:
        position = args.index("--shared-search")
        query = " ".join(args[position + 1 :]).strip()
        if not query:
            print("Usage: claude-browse --shared-search <query>", file=sys.stderr)
            raise SystemExit(2)
        from . import shared_search, shared_search_query
        from .board.sync import _load_env_fallback

        _load_env_fallback()
        os.environ[shared_search.ENV_FLAG] = "1"
        try:
            matches = shared_search_query.search(query)
        except Exception as exc:
            print(f"Shared search unavailable: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        if not matches:
            print("No cross-machine semantic matches.")
            return
        for match in matches:
            score = float(match["score"])
            title = " ".join(str(match["title"] or "(untitled)").split())[:120]
            snippet = " ".join(str(match["snippet"] or "").split())[:360]
            print(f"{title}  [{match['host']}, {score:.2f}]")
            print(f"  {match['provider']} · {match['cwd']} · {match['last_timestamp'] or ''}")
            print(f"  {snippet}")
            print("  Read-only result; continue on the source Mac.\n")
        return

    show_all = "--all" in args
    if show_all:
        args.remove("--all")

    list_providers = "--list-providers" in args
    if list_providers:
        args.remove("--list-providers")

    cwd_filter: str | None = None
    if "--here" in args:
        args.remove("--here")
        cwd_filter = os.getcwd()

    web_mode = "--web" in args
    if web_mode:
        args.remove("--web")

    # --relocate resumes the chosen thread in the CURRENT directory instead of
    # returning to its original folder. Native `claude --resume <id>` is bound
    # to the thread's original project dir, so this routes through the handoff
    # path (grafts context into a fresh session that runs here).
    relocate = "--relocate" in args
    if relocate:
        args.remove("--relocate")

    # Every picker selection opens a new branch by default. A native thread is
    # single-writer, so attaching to the original would make a second browser
    # window fail with "already has an active writer". --no-fork remains an
    # explicit escape hatch for callers that deliberately want to attach.
    fork: bool | None = True
    if "--fork" in args:
        args.remove("--fork")
        fork = True
    if "--no-fork" in args:
        args.remove("--no-fork")
        fork = False

    # --no-canonicalize is a legacy flag; canonicalization now happens at
    # index time, not at display time. Accept and ignore for compat.
    if "--no-canonicalize" in args:
        args.remove("--no-canonicalize")

    if args:
        print(f"Unknown argument: {args[0]}", file=sys.stderr)
        _print_usage(sys.argv[0], target_provider)
        sys.exit(2)

    if list_providers:
        _print_provider_list()
        return

    if not web_mode:
        # Web mode has no fzf dependency -- it's a plain local HTTP server.
        _check_fzf()

    available_providers = _providers_with_local_state()
    if not available_providers:
        provider_names, provider_binaries = _source_provider_descriptions()
        print(f"No local {provider_names} sessions found.")
        print(
            f"Run {provider_binaries} at least once to create session history."
        )
        sys.exit(1)

    conn = fts.open_db()
    total_pre = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]

    if total_pre > 0:
        # Warm start: paint immediately from the existing index and refresh
        # it in a detached child. Per-keystroke search reloads re-query the
        # DB, so results freshen while the picker is already open.
        conn.close()
        _spawn_background_index_refresh()
        added = updated = removed = 0
    else:
        print("Indexing sessions for the first time...", file=sys.stderr)
        try:
            result = fts.reindex(conn, on_progress=_make_index_progress())
            if result is None:
                # Cold start lost the writer election: another window is
                # building the very index we need. Wait for it visibly -- a
                # silent exit here is how windows used to just disappear.
                print(
                    "Another claude-browse window is building the search "
                    "index; waiting for it to finish...",
                    file=sys.stderr,
                )
                probe = fts.acquire_reindex_lock(
                    fts.DB_PATH, block=True, on_wait=_make_wait_progress()
                )
                if probe is None:
                    print(
                        "\nTimed out waiting for the other window's index "
                        "build; try again.",
                        file=sys.stderr,
                    )
                    conn.close()
                    sys.exit(1)
                fts.release_reindex_lock(probe)
                print("", file=sys.stderr)
                # Reopen: the winner may have quarantined/replaced the DB
                # file, leaving this connection on a stale inode.
                conn.close()
                conn = fts.open_db()
                # No-op if the winner finished; full takeover if it was
                # killed (flock releases with its process).
                result = fts.reindex(
                    conn, on_progress=_make_index_progress()
                )
            added, updated, removed = result or (0, 0, 0)
        except sqlite3.DatabaseError as exc:
            if _is_sqlite_lock_error(exc):
                # SQLITE_BUSY that survived the writer election (e.g. a
                # stray non-elected writer).
                print(
                    "Search index is locked by another process; try again "
                    "after it finishes.",
                    file=sys.stderr,
                )
                conn.close()
                sys.exit(1)
            conn.close()
            if not fts.is_corruption_error(exc) and fts.integrity_ok():
                # The error came from our own indexing code, not the
                # file: quarantining a healthy 1 GB index over an app
                # bug is how rebuild churn masked real bugs. Keep the
                # existing index and surface the failure instead.
                print(
                    f"Search index refresh failed ({exc}); the index "
                    "file is healthy, so this is an indexing bug -- "
                    "continuing with the existing index.",
                    file=sys.stderr,
                )
                conn = fts.open_db()
                added = updated = removed = 0
            else:
                # The index is a derived cache over the session JSONL
                # files -- when it corrupts (observed live: 'UNIQUE
                # constraint failed: semantic_terms.term' from B-tree
                # pages with out-of-order rowids, likely a mid-write kill
                # under many concurrent sessions), the right move is a
                # transparent rebuild from source, never a startup crash.
                # rebuild_from_scratch quarantines under the reindex lock
                # so two windows cannot both diagnose corruption and both
                # mass-rebuild.
                print(
                    f"Search index corrupted ({exc}); rebuilding from "
                    "scratch...",
                    file=sys.stderr,
                )
                conn, counts = fts.rebuild_from_scratch()
                added, updated, removed = counts or (0, 0, 0)
                print(f"  rebuilt: {added} sessions reindexed", file=sys.stderr)
        if added + updated + removed > 0:
            print(f"  indexed {added} sessions", file=sys.stderr)
        conn.close()

    prefixes = _folder_prefixes()
    limit = 999 if show_all else DEFAULT_LIMIT

    if web_mode:
        from claude_browse import web

        web.run_server(os.getcwd(), prefixes, cwd_filter, limit=limit)
        return

    conn = fts.open_db(read_only=True)
    if cwd_filter:
        # --here: sessions under this folder specifically, fetched directly
        # rather than filtered out of the global top-`limit` slice -- a
        # folder that's aged out of that slice would otherwise wrongly
        # report "no sessions" even though real ones exist.
        initial = fts.sessions_for_cwd(conn, cwd_filter, limit=limit)
    else:
        # Pre-search: guarantee current-folder threads are present and float
        # them to the top. Once a query is typed, fts.search_ranked governs
        # ordering instead. _folder_first_order re-runs the float with path
        # canonicalization (fts's guarantee is a raw-string match), keeping
        # this paint consistent with the reload script's empty-query branch.
        initial = fts.list_recent(conn, limit=limit, cwd=os.getcwd())
        initial = _folder_first_order(initial, os.getcwd())
    conn.close()

    if not initial:
        print("No sessions found.")
        sys.exit(1)

    initial_lines = [format_row(r, "", prefixes) for r in initial]
    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    preview_script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, prefix="claude_browse_preview_"
    )
    preview_script.close()
    _write_preview_script(preview_script.name, fts.DB_PATH, package_dir)

    search_script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, prefix="claude_browse_search_"
    )
    search_script.close()
    _write_search_script(
        search_script.name, fts.DB_PATH, package_dir, cwd_filter, os.getcwd(), limit
    )
    enter_guard_script = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, prefix="claude_browse_enter_guard_"
    )
    enter_guard_script.close()
    enter_guard_state = tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, prefix="claude_browse_enter_state_"
    )
    enter_guard_state.close()
    _write_enter_guard_script(
        enter_guard_script.name,
        enter_guard_state.name,
    )

    try:
        target_name = provider_display_name(target_provider)
        fzf_cmd = _build_fzf_cmd(
            target_name,
            search_script.name,
            preview_script.name,
            enter_guard_script.name,
        )

        result = subprocess.run(
            fzf_cmd,
            input="\n".join(initial_lines),
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            sys.exit(0)

        parsed = _parse_fzf_output(result.stdout, target_provider)
        if not parsed:
            sys.exit(0)

        output, selected_target, action, selection_query = parsed

        row_meta = _decode_row_metadata(output)
        if not row_meta:
            print("Could not parse selected session.", file=sys.stderr)
            sys.exit(1)
        session_id = row_meta["session_id"]
        provider = row_meta["provider"]

        if session_id == COACH_SESSION_ID:
            print(render_query_coach_preview(selection_query))
            return

        session = _load_session_by_id(session_id)
        if not session:
            print(f"Session not found: {session_id}", file=sys.stderr)
            sys.exit(1)
        session = {
            **session,
            "match_label": row_meta.get("match_label", ""),
            "match_timestamp": row_meta.get("match_timestamp", ""),
            "match_confidence": row_meta.get("match_confidence", ""),
        }
        search_log.log_selection(
            selection_query,
            action=action,
            target_provider=selected_target,
            session=session,
        )

        state = None
        if action in {"print_prompt", "print_brief", "print_status", "reenter_topic"}:
            state = build_work_state(session, selection_query)

        if action == "print_prompt":
            print(state["suggested_next_prompt"])
            return

        if action == "print_brief":
            print(render_restart_card_terminal(state))
            return

        if action == "print_handoff":
            print(build_handoff_markdown(session, selection_query))
            return

        if action == "print_status":
            print(render_status_update_terminal(state))
            return

        if action == "reenter_topic":
            if not selection_query.strip():
                print(
                    "Topic re-entry needs a descriptive query. Search for the earlier topic first, then use Ctrl-T.",
                    file=sys.stderr,
                )
                sys.exit(1)
            if not state or not state.get("matched_exchange"):
                print(
                    "No matching exchange found for this query in the selected thread. Refine the query or resume the thread normally.",
                    file=sys.stderr,
                )
                sys.exit(1)

        cwd = session.get("cwd")
        here = os.getcwd()
        relocate_explicit = relocate
        if not relocate and _should_auto_relocate(cwd, here):
            relocate = True
        if relocate:
            # Stay in the launch directory and graft context in via the handoff
            # path. The original folder need not exist; we are not going there.
            if not relocate_explicit and cwd:
                print(
                    f"Thread is from {folder_name(cwd, prefixes)}; relocating into "
                    f"{folder_name(here, prefixes)} (current dir) instead of "
                    "resuming there."
                )
            if not cwd:
                cwd = here
            os.chdir(here)
        else:
            if not cwd or not os.path.isdir(cwd):
                print(f"Original folder no longer exists: {cwd}", file=sys.stderr)
                suggestion = get_provider(provider).native_resume_cmd(session_id, False)
                print(f"Try: {' '.join(suggestion)}", file=sys.stderr)
                sys.exit(1)
            os.chdir(cwd)

        _open_in_target_provider(
            session,
            provider,
            selected_target,
            session_id,
            cwd,
            prefixes,
            action == "open_yolo",
            selection_query,
            reenter_topic=(action == "reenter_topic"),
            relocate=relocate,
            fork=fork,
        )

    finally:
        for path in (
            preview_script.name,
            search_script.name,
            enter_guard_script.name,
            enter_guard_state.name,
        ):
            try:
                os.unlink(path)
            except OSError:
                pass


if __name__ == "__main__":
    main()
