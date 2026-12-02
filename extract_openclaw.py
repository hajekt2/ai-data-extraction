#!/usr/bin/env python3
"""Extract OpenClaw agent session history.

OpenClaw used to write one JSONL file per session under agents/<agent>/sessions/.
Current builds keep the same events in the per-agent SQLite store
agents/<agent>/agent/openclaw-agent.sqlite: one row per event in transcript_events,
with the event JSON in event_json or zstd-compressed in event_zstd.

A session can live in three places, in order of freshness:

1. the SQLite store (live transcript)
2. leftover session files under agents/<agent>/sessions/, including the
   .jsonl.reset.<stamp> and .jsonl.deleted.<stamp>.<hash>.zst variants that the old
   *.jsonl glob missed
3. agents/<agent>/session-sqlite-import-archive/, the one-shot copy of every JSONL
   file that was imported into SQLite. It is the only copy for sessions that the
   store has since dropped.

Each record keeps the canonical legacy path agents/<agent>/sessions/<id>.jsonl in
source_file, so the corpus key stays stable across the migration, and records where
the data actually came from in stored_in and stored_path.
"""

import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from extract_common import (decode_zstd, parse_pi_style_events,
                            parse_pi_style_session, print_summary,
                            write_conversations)

STORE_NAME = "openclaw-agent.sqlite"
ARCHIVE_NAME = "session-sqlite-import-archive"

# Session files that still carry a conversation. .trajectory.jsonl and
# .trajectory-path.json are derived lifecycle metadata, not messages.
SESSION_FILE_MARKERS = (".jsonl", ".jsonl.reset.", ".jsonl.deleted.")


def find_openclaw_home():
    configured = os.environ.get("OPENCLAW_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".openclaw"


def find_agent_directories():
    root = find_openclaw_home() / "agents"
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


def _iso_from_ms(value):
    if not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_session_file(agent_dir, session_id):
    """Path the session had before the SQLite migration, used as the stable key."""
    return agent_dir / "sessions" / "{}.jsonl".format(session_id)


def _window_metadata(connection, agent_id):
    """Session metadata from session_windows, plus the channel label it points to."""
    labels = {}
    try:
        for conversation_id, label in connection.execute(
            "select conversation_id, label from conversations"
        ):
            labels[conversation_id] = label
    except sqlite3.Error:
        pass

    metadata = {}
    try:
        rows = connection.execute("select * from session_windows")
        columns = [description[0] for description in rows.description]
    except sqlite3.Error:
        return metadata

    for row in rows:
        record = {columns[index]: value for index, value in enumerate(row)}
        session_id = record.get("session_id")
        if not session_id:
            continue
        entry = {"agent_id": agent_id}
        for key, target in (
            ("session_key", "session_key"),
            ("channel", "channel"),
            ("chat_type", "chat_type"),
            ("display_name", "display_name"),
            ("status", "window_status"),
            ("spawned_by", "spawned_by"),
            ("parent_session_key", "parent_session_key"),
            ("agent_harness_id", "agent_harness_id"),
        ):
            value = record.get(key)
            if value not in (None, "", "None"):
                entry[target] = value
        label = labels.get(record.get("primary_conversation_id"))
        if label:
            entry["channel_label"] = label
        for key, target in (("started_at", "window_started_at"), ("ended_at", "window_ended_at")):
            stamp = _iso_from_ms(record.get(key))
            if stamp:
                entry[target] = stamp
        metadata[session_id] = entry
    return metadata


def read_store_sessions(db_path):
    """Return conversations held in one agent's SQLite transcript store."""
    conversations = []
    try:
        connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as error:
        print("   ⚠️  {} unreadable: {}".format(db_path, error))
        return conversations

    agent_dir = db_path.parent.parent
    agent_id = agent_dir.name
    try:
        windows = _window_metadata(connection, agent_id)
        events_by_session = defaultdict(list)
        for session_id, seq, event_json, event_zstd in connection.execute(
            "select session_id, seq, event_json, event_zstd from transcript_events"
        ):
            if event_json is not None:
                events_by_session[session_id].append((seq, event_json))
            elif event_zstd is not None:
                try:
                    events_by_session[session_id].append((seq, decode_zstd(event_zstd).decode("utf-8", "replace")))
                except (RuntimeError, OSError, ValueError):
                    continue
    finally:
        connection.close()

    for session_id, encoded_events in events_by_session.items():
        events = []
        for _, raw_event in sorted(encoded_events, key=lambda item: item[0]):
            try:
                event = json.loads(raw_event)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        metadata = dict(windows.get(session_id) or {})
        metadata.update({"session_id": session_id, "stored_in": "sqlite", "stored_path": str(db_path)})
        conversation = parse_pi_style_events(
            events, "openclaw", metadata, source_file=canonical_session_file(agent_dir, session_id)
        )
        if conversation:
            conversations.append(conversation)
    return conversations


def _is_session_file(name):
    if ".trajectory.jsonl" in name or name.endswith(".trajectory-path.json"):
        return False
    return any(marker in name for marker in SESSION_FILE_MARKERS)


def find_session_files():
    """Session files left in agents/<agent>/sessions/, including reset and deleted ones."""
    files = []
    for agent_dir in find_agent_directories():
        sessions_dir = agent_dir / "sessions"
        if sessions_dir.is_dir():
            files.extend(path for path in sessions_dir.iterdir() if path.is_file() and _is_session_file(path.name))
    return sorted(files)


def find_archive_files():
    """JSONL session files kept in the one-shot SQLite import archive."""
    files = []
    for agent_dir in find_agent_directories():
        archive_dir = agent_dir / ARCHIVE_NAME
        if archive_dir.is_dir():
            files.extend(path for path in archive_dir.iterdir() if path.is_file() and _is_session_file(path.name))
    return sorted(files)


def read_session_file(session_file, stored_in):
    """Parse one session file, decompressing .zst archives when present."""
    agent_id = session_file.parent.parent.name
    agent_dir = session_file.parent.parent
    stem = session_file.name.split(".jsonl")[0]
    session_id = stem.rsplit(".", 1)[-1]
    metadata = {"agent_id": agent_id, "stored_in": stored_in, "stored_path": str(session_file)}
    if session_file.name.endswith(".zst"):
        try:
            text = decode_zstd(session_file.read_bytes()).decode("utf-8", "replace")
        except (RuntimeError, OSError, ValueError):
            return None
        events = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return parse_pi_style_events(
            events, "openclaw", dict(metadata, session_id=session_id),
            source_file=canonical_session_file(agent_dir, session_id),
        )
    conversation = parse_pi_style_session(
        session_file, "openclaw", dict(metadata, session_id=session_id)
    )
    if conversation and conversation.get("session_id"):
        conversation["source_file"] = str(
            canonical_session_file(agent_dir, conversation["session_id"])
        )
    return conversation


def keep_richest(conversations):
    """One record per session, holding the version with the most messages."""
    best = {}
    for conversation in conversations:
        session_id = conversation.get("session_id")
        if not session_id:
            continue
        current = best.get(session_id)
        if current is None or len(conversation["messages"]) > len(current["messages"]):
            best[session_id] = conversation
    return list(best.values())


def collect_conversations():
    conversations = []
    counts = {"sqlite": 0, "session-file": 0, "import-archive": 0}

    for agent_dir in find_agent_directories():
        db_path = agent_dir / "agent" / STORE_NAME
        if not db_path.exists():
            continue
        found = read_store_sessions(db_path)
        if found:
            print("   {}: {} sessions in the SQLite store".format(agent_dir.name, len(found)))
            counts["sqlite"] += len(found)
            conversations.extend(found)

    for session_file in find_session_files():
        conversation = read_session_file(session_file, "session-file")
        if conversation:
            counts["session-file"] += 1
            conversations.append(conversation)

    for session_file in find_archive_files():
        conversation = read_session_file(session_file, "import-archive")
        if conversation:
            counts["import-archive"] += 1
            conversations.append(conversation)

    return keep_richest(conversations), counts


def main():
    print("=" * 80)
    print("OPENCLAW COMPLETE DATA EXTRACTION")
    print("=" * 80)
    print()
    print("Searching for OpenClaw agent data...")
    agents = find_agent_directories()
    if not agents:
        print("No OpenClaw agents found!")
        return
    for agent_dir in agents:
        print("   - {}".format(agent_dir))

    conversations, counts = collect_conversations()
    print()
    print("EXTRACTION COMPLETE")
    print("Total conversations: {:,}".format(len(conversations)))
    print("Sessions read from SQLite store: {:,}".format(counts["sqlite"]))
    print("Sessions read from session files: {:,}".format(counts["session-file"]))
    print("Sessions read from import archive: {:,}".format(counts["import-archive"]))
    if not conversations:
        print("No conversations found!")
        return
    print()
    print_summary(conversations)
    output_file = write_conversations(conversations, "openclaw_conversations")
    print("Saved to: {}".format(output_file))
    print("Format: JSONL (one conversation per line)")


if __name__ == "__main__":
    main()
