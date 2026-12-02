#!/usr/bin/env python3
"""
Extract ALL Antigravity CLI (agy) conversation data.

Antigravity CLI keeps every conversation twice:

  ~/.gemini/antigravity-cli/conversations/<conversation-id>.db
      SQLite, one file per conversation, steps stored as protobuf blobs
      (steps.step_payload). Authoritative, but opaque and large.
  ~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript_full.jsonl
      Rendered transcript, one JSON object per step, full (untruncated) content,
      per-turn token usage. About 15x smaller than the .db.

This script reads the rendered transcripts and the conversation index
(conversation_summaries.db) for metadata. It records the db step count next to the
transcript step count so a silently incomplete transcript is visible in the run.

Step sources and their mapping:
  USER_EXPLICIT / USER_INPUT      -> user
  MODEL / PLANNER_RESPONSE        -> assistant (content, thinking, tool_calls, usage)
  MODEL / GENERIC                 -> tool (tool result text; agy does not expose call ids)
  SYSTEM / SYSTEM_MESSAGE         -> system
  SYSTEM / CHECKPOINT             -> user, synthetic (compaction resume prompt)
"""

import json
import os
import sqlite3
from pathlib import Path
from datetime import datetime

from extract_common import write_jsonl

SKIP_STATUS = {'RUNNING'}

ROLE_BY_TYPE = {
    'USER_INPUT': 'user',
    'PLANNER_RESPONSE': 'assistant',
    'GENERIC': 'tool',
    'SYSTEM_MESSAGE': 'system',
}


def find_installations():
    """Find agy data roots: ~/.gemini/antigravity-cli"""
    roots = []
    env = os.environ.get('ANTIGRAVITY_HOME')
    if env:
        roots.append(Path(env))
    home = Path.home()
    roots.append(home / '.gemini' / 'antigravity-cli')
    return [r for r in dict.fromkeys(roots) if (r / 'conversations').is_dir()]


def _iso(ts):
    if not isinstance(ts, str):
        return ts
    return ts.replace('+00:00', 'Z')


def _read_summaries(root):
    """conversation_summaries.db: one row per conversation, including subagents."""
    db = root / 'conversation_summaries.db'
    if not db.exists():
        return {}
    out = {}
    try:
        con = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        for row in con.execute('SELECT * FROM conversation_summaries'):
            out[row['conversation_id']] = dict(row)
        con.close()
    except (sqlite3.Error, OSError) as e:
        print(f'   ⚠️  conversation index unreadable: {e}')
    return out


def _db_step_count(root, conversation_id):
    path = root / 'conversations' / f'{conversation_id}.db'
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
        n = con.execute('SELECT count(*) FROM steps').fetchone()[0]
        con.close()
        return n
    except (sqlite3.Error, OSError):
        return None


def _workspace(summary):
    uris = summary.get('workspace_uris') or '[]'
    if isinstance(uris, str):
        try:
            uris = json.loads(uris)
        except json.JSONDecodeError:
            uris = []
    for uri in uris or []:
        if isinstance(uri, str) and uri.startswith('file://'):
            return uri[len('file://'):].rstrip('/') or '/'
    return None


def _step_to_message(step):
    kind = step.get('type')
    role = ROLE_BY_TYPE.get(kind)
    if kind == 'CHECKPOINT':
        role = 'user'
    if role is None:
        return None

    message = {'role': role, 'timestamp': _iso(step.get('created_at'))}

    content = step.get('content')
    if content is not None:
        message['content'] = content
    else:
        message['content'] = ''

    if role == 'assistant':
        if step.get('thinking'):
            message['reasoning'] = step['thinking']
        if step.get('model'):
            message['model'] = step['model']
        usage = {
            'input_tokens': step.get('input_tokens'),
            'cached_input_tokens': step.get('cache_read_tokens'),
            'output_tokens': step.get('output_tokens'),
        }
        if any(v is not None for v in usage.values()):
            message['token_usage'] = {k: int(v or 0) for k, v in usage.items()}
        if step.get('tool_calls'):
            message['tool_calls'] = step['tool_calls']
    elif role == 'tool':
        message['name'] = 'antigravity'
        if step.get('error'):
            message['error'] = step['error']
    elif kind == 'CHECKPOINT':
        message['event'] = 'checkpoint'
        message['synthetic'] = True

    if step.get('media'):
        message['media'] = step['media']
    if step.get('truncated_fields'):
        message['truncated_fields'] = step['truncated_fields']
    return message


def extract_conversation(transcript_file, conversation_id, source, summary):
    steps = []
    bad = 0
    with open(transcript_file, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                steps.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1

    messages = []
    for step in sorted(steps, key=lambda s: s.get('step_index', 0)):
        if step.get('status') in SKIP_STATUS:
            continue
        message = _step_to_message(step)
        if message:
            messages.append(message)

    if not messages:
        return None

    usage = {}
    for m in messages:
        for key, value in (m.get('token_usage') or {}).items():
            usage[key] = usage.get(key, 0) + value
    if usage:
        usage['total_tokens'] = usage.get('input_tokens', 0) + usage.get('output_tokens', 0)

    conv = {
        'messages': messages,
        'source': source,
        'session_id': conversation_id,
        'session_file': str(transcript_file),
        'timestamp': _iso(messages[0].get('timestamp')),
        'session_end': _iso(messages[-1].get('timestamp')),
        'title': summary.get('title') or None,
        'cwd': _workspace(summary),
        'agent_name': summary.get('agent_name') or None,
        'project_id': summary.get('project_id') or None,
        'parent_session_id': summary.get('parent_conversation_id') or None,
        'nesting_depth': summary.get('nesting_depth'),
        'status': summary.get('status') or None,
        'token_usage': usage or None,
        'steps': len(steps),
        'db_steps': summary.get('_db_steps'),
    }
    return {k: v for k, v in conv.items() if v is not None}


def find_all_transcripts(root):
    brain = root / 'brain'
    if not brain.is_dir():
        return []
    return sorted(brain.glob('*/.system_generated/logs/transcript_full.jsonl'))


def run(source='agy', output_prefix='agy'):
    print('=' * 80)
    print('ANTIGRAVITY CLI DATA EXTRACTION')
    print('=' * 80)
    print()

    print('🔍 Searching for agy installations...')
    installations = find_installations()
    if not installations:
        print('❌ No agy installations found!')
        return []

    print(f'✅ Found {len(installations)} installation(s):')
    for inst in installations:
        print(f'   - {inst}')
    print()

    all_conversations = []
    for installation in installations:
        print(f'📂 Processing: {installation}')
        summaries = _read_summaries(installation)
        transcripts = find_all_transcripts(installation)
        print(f'   Found {len(transcripts)} transcripts, {len(summaries)} indexed conversations')
        count = 0
        skipped = 0
        incomplete = 0
        prompt_only = 0
        for transcript in transcripts:
            conversation_id = transcript.parent.parent.parent.name
            summary = dict(summaries.get(conversation_id) or {})
            db_steps = _db_step_count(installation, conversation_id)
            summary['_db_steps'] = db_steps
            conv = extract_conversation(transcript, conversation_id, source, summary)
            if conv is None:
                skipped += 1
                continue
            if db_steps is not None and conv['steps'] < db_steps:
                incomplete += 1
            if not any(m['role'] == 'assistant' for m in conv['messages']):
                prompt_only += 1
            conv['installation'] = str(installation)
            all_conversations.append(conv)
            count += 1
        print(f'   ✅ {count} conversations ({skipped} empty, {prompt_only} without a model reply, {incomplete} shorter than their db)')
    print()

    print('=' * 80)
    print('EXTRACTION COMPLETE')
    print('=' * 80)
    print(f'Total conversations: {len(all_conversations):,}')
    if not all_conversations:
        print('No conversations found!')
        return []

    total_messages = sum(len(c['messages']) for c in all_conversations)
    tool_calls = sum(
        len(m.get('tool_calls', []))
        for c in all_conversations
        for m in c['messages']
    )
    with_usage = sum(1 for c in all_conversations if c.get('token_usage'))
    tokens = {
        k: sum((c.get('token_usage') or {}).get(k, 0) for c in all_conversations)
        for k in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'total_tokens')
    }
    print(f'Total messages: {total_messages:,}')
    print(f'Tool calls: {tool_calls:,}')
    print(f'With token usage: {with_usage:,}')
    print(
        f'Tokens: input {tokens["input_tokens"]:,} (cached {tokens["cached_input_tokens"]:,}), '
        f'output {tokens["output_tokens"]:,}, turns total {tokens["total_tokens"]:,}'
    )
    print()

    output_dir = Path('extracted_data')
    output_dir.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    output_file = output_dir / f'{output_prefix}_conversations_{timestamp}.jsonl'
    write_jsonl(output_file, all_conversations)

    file_size = output_file.stat().st_size / 1024 / 1024
    print(f'✅ Saved to: {output_file}')
    print(f'   Size: {file_size:.2f} MB')
    print('   Format: JSONL (one conversation per line)')
    return all_conversations


def main():
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', default='agy', help='source label written into each record')
    p.add_argument('--output-prefix', default='agy', help='output file prefix')
    args = p.parse_args()
    run(args.source, args.output_prefix)


if __name__ == '__main__':
    main()
