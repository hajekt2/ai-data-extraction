#!/usr/bin/env python3
"""Shared helpers for the local agent conversation extractors."""

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path


def write_jsonl(path, records):
    """Write one JSON record per line, tolerating lone surrogates in the text.

    Agent transcripts occasionally keep a lone surrogate escape, such as '\\udcc2'
    from a mis-decoded byte. json.dumps carries it through, and strict UTF-8 encoding
    then raises UnicodeEncodeError partway through the corpus file, so the run ends
    with a silently truncated output. Replace the unencodable code unit instead.
    """
    with open(path, 'w', encoding='utf-8', errors='replace') as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')


def decode_zstd(data):
    """Decode a zstd-compressed byte string, preferring a standard library module."""
    try:
        from compression import zstd as stdlib_zstd  # Python 3.14+
        return stdlib_zstd.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdDecompressor().decompress(data)
    except ImportError:
        pass
    zstd = shutil.which('zstd') or shutil.which('pzstd')
    if not zstd:
        raise RuntimeError('zstd support is unavailable: install zstd, or use Python 3.14+')
    process = subprocess.run([zstd, '-dc'], input=data, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, check=True)
    return process.stdout


# pi-style usage counters mapped onto the corpus token_usage keys.
USAGE_KEYS = {
    'input': 'input_tokens',
    'output': 'output_tokens',
    'cacheRead': 'cached_input_tokens',
    'cacheWrite': 'cache_write_input_tokens',
    'reasoning': 'reasoning_output_tokens',
    'totalTokens': 'total_tokens',
}


def normalize_usage(usage):
    """Map a pi-style usage object onto corpus token_usage keys, with optional cost."""
    if not isinstance(usage, dict):
        return None
    normalized = {}
    for key, target in USAGE_KEYS.items():
        value = usage.get(key)
        if isinstance(value, (int, float)):
            normalized[target] = int(value)
    cost = usage.get('cost')
    if isinstance(cost, dict) and isinstance(cost.get('total'), (int, float)):
        normalized['cost_usd'] = round(float(cost['total']), 6)
    return normalized or None


def _content_parts(content):
    """Return visible text, thinking text, tool calls, and non-text parts."""
    if isinstance(content, str):
        return content, "", [], []

    if not isinstance(content, list):
        if content is None:
            return "", "", [], []
        return str(content), "", [], []

    text_parts = []
    thinking_parts = []
    tool_calls = []
    other_parts = []

    for item in content:
        if not isinstance(item, dict):
            if item is not None:
                other_parts.append(item)
            continue

        item_type = item.get("type")
        if item_type == "text":
            text = item.get("text", "")
            if text:
                text_parts.append(text)
        elif item_type == "thinking":
            thinking = item.get("thinking", "")
            if thinking:
                thinking_parts.append(thinking)
        elif item_type == "toolCall":
            tool_calls.append(item)
        else:
            other_parts.append(item)

    return "\n".join(text_parts), "\n".join(thinking_parts), tool_calls, other_parts


def _add_optional(message, key, value):
    if value is not None and value != "":
        message[key] = value


def _make_tool_result(message):
    text, _, _, other_parts = _content_parts(message.get("content"))
    result = {
        "tool": message.get("toolName"),
        "tool_call_id": message.get("toolCallId"),
        "content": text,
    }
    if other_parts:
        result["content_parts"] = other_parts
    if message.get("isError") is not None:
        result["is_error"] = message.get("isError")
    _add_optional(result, "error_message", message.get("errorMessage"))
    _add_optional(result, "details", message.get("details"))
    _add_optional(result, "timestamp", message.get("timestamp"))
    return result


def _attach_tool_result(messages, result, unclaimed):
    """Attach a tool result to its assistant call, preserving unpaired results."""
    call_id = result.get("tool_call_id")
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_uses", [])
        if call_id and any(call.get("id") == call_id for call in calls):
            message.setdefault("tool_results", []).append(result)
            return

    for message in reversed(messages):
        if message.get("role") == "assistant":
            message.setdefault("tool_results", []).append(result)
            return

    unclaimed.append(result)


def parse_pi_style_session(session_file, source, metadata=None):
    """Parse one pi/OpenClaw JSONL session file into a normalized conversation."""

    def events():
        with session_file.open("r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                if not raw_line.strip():
                    continue
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield event

    try:
        return parse_pi_style_events(events(), source, metadata, source_file=session_file)
    except (OSError, UnicodeDecodeError):
        return None


def parse_pi_style_events(events, source, metadata=None, source_file=None):
    """Parse pi/OpenClaw session events into one normalized conversation.

    OpenClaw keeps the same event shape in its SQLite agent store, so a caller that
    reads events from a database passes them here instead of opening a file.
    """
    metadata = dict(metadata or {})
    messages = []
    unclaimed_tool_results = []
    usage_totals = {}
    cost_total = 0.0

    for event in events:
        event_type = event.get("type")
        if event_type == "session":
            _add_optional(metadata, "session_id", event.get("id"))
            _add_optional(metadata, "project_path", event.get("cwd"))
            _add_optional(metadata, "session_version", event.get("version"))
            _add_optional(metadata, "parent_session_id", event.get("parentSession"))
            continue

        if event_type == "session.started":
            data = event.get("data") or {}
            _add_optional(metadata, "project_path", event.get("workspaceDir"))
            _add_optional(metadata, "project_path", data.get("workspaceDir"))
            _add_optional(metadata, "agent_id", data.get("agentId"))
            _add_optional(metadata, "trigger", data.get("trigger"))
            _add_optional(metadata, "session_key", event.get("sessionKey"))
            _add_optional(metadata, "model", event.get("modelId"))
            _add_optional(metadata, "provider", event.get("provider"))
            _add_optional(metadata, "started_at", event.get("ts"))
            continue

        if event_type == "session.ended":
            data = event.get("data") or {}
            _add_optional(metadata, "ended_at", event.get("ts"))
            _add_optional(metadata, "end_status", data.get("status"))
            continue

        message = event.get("message")
        if not isinstance(message, dict):
            continue

        role = message.get("role")
        timestamp = message.get("timestamp") or event.get("timestamp")
        if role == "toolResult":
            result = _make_tool_result(message)
            _add_optional(result, "timestamp", timestamp)
            _attach_tool_result(messages, result, unclaimed_tool_results)
            continue
        if role not in ("user", "assistant"):
            continue

        text, thinking, tool_calls, other_parts = _content_parts(
            message.get("content")
        )
        if not text and not thinking and not tool_calls and not other_parts:
            continue

        normalized = {
            "role": role,
            "content": text,
            "timestamp": timestamp,
        }
        usage = normalize_usage(message.get("usage")) if role == "assistant" else None
        if role == "assistant":
            _add_optional(normalized, "model", message.get("model"))
            _add_optional(normalized, "provider", message.get("provider"))
            _add_optional(normalized, "thinking", thinking)
            if usage:
                normalized["token_usage"] = usage
                for key, value in usage.items():
                    if key == "cost_usd":
                        cost_total += value
                    else:
                        usage_totals[key] = usage_totals.get(key, 0) + value
            if tool_calls:
                normalized["tool_uses"] = tool_calls
        if other_parts:
            normalized["content_parts"] = other_parts
        _add_optional(normalized, "details", message.get("details"))
        _add_optional(normalized, "stop_reason", message.get("stopReason"))
        messages.append(normalized)

    if not messages:
        return None

    conversation = {
        "messages": messages,
        "source": source,
        "session_id": metadata.pop("session_id", Path(source_file).stem if source_file else None),
        "source_file": str(source_file) if source_file else None,
    }
    for key, value in metadata.items():
        if value is not None and value != "":
            conversation[key] = value
    # Session-level time lets a corpus answer "what period does this source cover?"
    # without re-reading every message.
    stamps = [m["timestamp"] for m in messages if m.get("timestamp")]
    if stamps:
        conversation.setdefault("created_at", stamps[0])
        conversation.setdefault("updated_at", stamps[-1])
    if usage_totals:
        usage_totals.setdefault(
            "total_tokens", usage_totals.get("input_tokens", 0) + usage_totals.get("output_tokens", 0)
        )
        conversation["token_usage"] = usage_totals
    if cost_total:
        conversation.setdefault("token_usage", {})["cost_usd"] = round(cost_total, 6)
    if unclaimed_tool_results:
        conversation["tool_results"] = unclaimed_tool_results
    if conversation["source_file"] is None:
        conversation.pop("source_file")
    return conversation


def write_conversations(conversations, prefix):
    """Write normalized conversations and return the output path."""
    output_dir = Path("extracted_data")
    output_dir.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = output_dir / (prefix + "_" + timestamp + ".jsonl")
    write_jsonl(output_file, conversations)
    return output_file


def print_summary(conversations):
    """Print the common extraction statistics used by extract_all.sh."""
    total_messages = sum(len(item["messages"]) for item in conversations)
    with_tools = sum(
        1
        for item in conversations
        if "tool_results" in item
        or any("tool_uses" in message or "tool_results" in message for message in item["messages"])
    )
    complete = sum(
        1 for item in conversations if any(message["role"] == "assistant" for message in item["messages"])
    )
    print("Complete conversations: {:,}".format(complete))
    print("Total messages: {:,}".format(total_messages))
    print("With tool use/diffs: {:,}".format(with_tools))
