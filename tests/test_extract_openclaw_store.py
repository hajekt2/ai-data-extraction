import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

import extract_openclaw


def compress_zstd(data):
    """Compress with whatever zstd support this interpreter has.

    CI runs Python 3.12, where the standard library has no compression.zstd module;
    the extractor itself falls back the same way, so the fixture does too.
    """
    try:
        from compression import zstd as stdlib_zstd  # Python 3.14+
        return stdlib_zstd.compress(data)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdCompressor().compress(data)
    except ImportError:
        pass
    zstd = shutil.which('zstd')
    if not zstd:
        raise unittest.SkipTest('no zstd implementation available')
    return subprocess.run([zstd, '-q', '-c'], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=True).stdout

SESSION_ID = '4e48fccb-3984-4031-8551-f243ca1f4fa4'
ARCHIVE_ONLY_ID = '03ed27f1-ab5e-4697-9523-7d3e9c832d76'

SESSION_EVENT = {
    'type': 'session', 'version': 3, 'id': SESSION_ID,
    'timestamp': '2026-11-07T01:33:36.283Z', 'cwd': '/home/haja/.openclaw/workspace',
}
USER_EVENT = {
    'type': 'message', 'id': 'm1', 'timestamp': '2026-11-07T01:33:40.000Z',
    'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'nightly bookmarks?'}]},
}
ASSISTANT_EVENT = {
    'type': 'message', 'id': 'm2', 'timestamp': '2026-11-07T01:33:42.000Z',
    'message': {
        'role': 'assistant', 'model': 'gpt-6-luna', 'provider': 'codex-lb',
        'content': [{'type': 'text', 'text': 'Nothing new today.'}],
        'usage': {'input': 100, 'output': 20, 'cacheRead': 300, 'cacheWrite': 0,
                  'reasoning': 5, 'totalTokens': 420,
                  'cost': {'input': 0.001, 'output': 0.002, 'total': 0.003}},
    },
}
TOOL_RESULT_EVENT = {
    'type': 'message', 'id': 'm3', 'timestamp': '2026-11-07T01:33:43.000Z',
    'message': {'role': 'toolResult', 'toolCallId': 'call-1', 'toolName': 'exec',
                'content': [{'type': 'text', 'text': 'ok'}]},
}


def _connect(path):
    return sqlite3.connect(str(path))


def build_store(root):
    """Write one agent store with a zstd event, a plain event, and metadata."""
    agent = root / 'agents' / 'main'
    (agent / 'agent').mkdir(parents=True)
    (agent / 'sessions').mkdir()
    (agent / 'session-sqlite-import-archive').mkdir()

    db = _connect(agent / 'agent' / 'openclaw-agent.sqlite')
    db.execute('CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, '
               'event_json TEXT, event_zstd BLOB, created_at INTEGER, message_role TEXT)')
    zipped = compress_zstd(json.dumps(ASSISTANT_EVENT).encode())
    rows = [
        (SESSION_ID, 0, json.dumps(SESSION_EVENT), None),
        (SESSION_ID, 1, json.dumps(USER_EVENT), None),
        (SESSION_ID, 2, None, zipped),
        (SESSION_ID, 3, json.dumps(TOOL_RESULT_EVENT), None),
    ]
    db.executemany('INSERT INTO transcript_events (session_id, seq, event_json, event_zstd) '
                   'VALUES (?,?,?,?)', rows)
    db.execute('CREATE TABLE session_windows (session_id TEXT, session_key TEXT, channel TEXT, '
               'chat_type TEXT, display_name TEXT, status TEXT, primary_conversation_id TEXT, '
               'started_at INTEGER, ended_at INTEGER, spawned_by TEXT, parent_session_key TEXT, '
               'agent_harness_id TEXT)')
    db.execute('INSERT INTO session_windows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
               (SESSION_ID, 'agent:main:discord:channel:1', 'discord', 'channel', 'discord#private',
                'done', 'conv_1', 1793231234567, 1793231299999, None, None, 'openclaw'))
    db.execute('CREATE TABLE conversations (conversation_id TEXT, label TEXT)')
    db.execute('INSERT INTO conversations VALUES (?,?)',
               ('conv_1', 'discord:1353119464140443722#private'))
    db.commit()
    db.close()

    # A session the store has dropped, recoverable only from the import archive.
    archive = agent / 'session-sqlite-import-archive' / (
        'archive-tier.{}.jsonl.imported-1794022920952'.format(ARCHIVE_ONLY_ID))
    lines = [
        {'type': 'session', 'version': 3, 'id': ARCHIVE_ONLY_ID,
         'timestamp': '2026-10-01T10:00:00.000Z', 'cwd': '/home/haja/work/docengine'},
        {'type': 'message', 'id': 'a1', 'timestamp': '2026-10-01T10:00:05.000Z',
         'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'older task'}]}},
        {'type': 'message', 'id': 'a2', 'timestamp': '2026-10-01T10:00:09.000Z',
         'message': {'role': 'assistant', 'model': 'glm-5.2', 'provider': 'zai',
                     'content': [{'type': 'text', 'text': 'done'}]}},
    ]
    archive.write_text('\n'.join(json.dumps(line) for line in lines) + '\n', encoding='utf-8')

    # A reset snapshot that the old *.jsonl glob never read.
    reset = agent / 'sessions' / (SESSION_ID + '.jsonl.reset.2026-11-11T07-01-18.121Z')
    reset.write_text(json.dumps(SESSION_EVENT) + '\n' + json.dumps(USER_EVENT) + '\n', encoding='utf-8')
    # Derived lifecycle metadata must be ignored.
    (agent / 'sessions' / (SESSION_ID + '.trajectory.jsonl')).write_text('{}\n', encoding='utf-8')
    return agent


class ExtractOpenclawStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / '.openclaw'
        self.agent = build_store(self.root)
        self.previous = os.environ.get('OPENCLAW_HOME')
        os.environ['OPENCLAW_HOME'] = str(self.root)

    def tearDown(self):
        if self.previous is None:
            os.environ.pop('OPENCLAW_HOME', None)
        else:
            os.environ['OPENCLAW_HOME'] = self.previous
        self.tmp.cleanup()

    def collect(self):
        conversations, counts = extract_openclaw.collect_conversations()
        return {conversation['session_id']: conversation for conversation in conversations}, counts

    def test_reads_zstd_events_from_the_store(self):
        found, counts = self.collect()
        self.assertEqual(counts['sqlite'], 1)
        session = found[SESSION_ID]
        # the zstd assistant event and the plain user event both survive
        self.assertEqual([message['role'] for message in session['messages']],
                         ['user', 'assistant'])
        self.assertEqual(session['messages'][1]['content'], 'Nothing new today.')
        self.assertEqual(session['messages'][1]['model'], 'gpt-6-luna')
        # tool results attach to the assistant turn that called them
        self.assertEqual(session['messages'][1]['tool_results'][0]['tool'], 'exec')
        self.assertEqual(session['messages'][1]['tool_results'][0]['content'], 'ok')

    def test_keeps_the_canonical_source_file_and_the_origin(self):
        found, _ = self.collect()
        session = found[SESSION_ID]
        self.assertEqual(session['source_file'],
                         str(self.agent / 'sessions' / (SESSION_ID + '.jsonl')))
        self.assertEqual(session['stored_in'], 'sqlite')
        # the reset snapshot has fewer events, so the store copy wins on message count
        self.assertEqual(session['stored_in'], 'sqlite')

    def test_attaches_window_metadata_and_channel_label(self):
        found, _ = self.collect()
        session = found[SESSION_ID]
        self.assertEqual(session['session_key'], 'agent:main:discord:channel:1')
        self.assertEqual(session['channel'], 'discord')
        self.assertEqual(session['chat_type'], 'channel')
        self.assertEqual(session['display_name'], 'discord#private')
        self.assertEqual(session['channel_label'], 'discord:1353119464140443722#private')
        self.assertEqual(session['window_status'], 'done')
        self.assertTrue(session['window_started_at'].startswith('2026-1'))

    def test_captures_tokens_and_cost(self):
        found, _ = self.collect()
        usage = found[SESSION_ID]['token_usage']
        self.assertEqual(usage['input_tokens'], 100)
        self.assertEqual(usage['output_tokens'], 20)
        self.assertEqual(usage['cached_input_tokens'], 300)
        self.assertEqual(usage['reasoning_output_tokens'], 5)
        self.assertEqual(usage['total_tokens'], 420)
        self.assertAlmostEqual(usage['cost_usd'], 0.003)
        self.assertEqual(found[SESSION_ID]['messages'][1]['token_usage']['total_tokens'], 420)

    def test_recovers_a_session_only_present_in_the_import_archive(self):
        found, counts = self.collect()
        self.assertEqual(counts['import-archive'], 1)
        archived = found[ARCHIVE_ONLY_ID]
        self.assertEqual(archived['stored_in'], 'import-archive')
        self.assertEqual(archived['project_path'], '/home/haja/work/docengine')
        self.assertEqual(archived['source_file'],
                         str(self.agent / 'sessions' / (ARCHIVE_ONLY_ID + '.jsonl')))

    def test_ignores_trajectory_files_and_deduplicates_by_session(self):
        found, _ = self.collect()
        self.assertEqual(set(found), {SESSION_ID, ARCHIVE_ONLY_ID})
        self.assertTrue(all(session['source'].endswith('openclaw')
                            or session['source'] == 'openclaw' for session in found.values()))

    def test_richest_copy_wins(self):
        # Grow the reset snapshot beyond the store copy; it must replace it.
        reset = self.agent / 'sessions' / (SESSION_ID + '.jsonl.reset.2026-11-11T07-01-18.121Z')
        extra = json.dumps({
            'type': 'message', 'id': 'm9', 'timestamp': '2026-11-07T01:33:50.000Z',
            'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'later turn'}]},
        })
        reset.write_text('\n'.join([
            json.dumps(SESSION_EVENT), json.dumps(USER_EVENT), json.dumps(ASSISTANT_EVENT),
            extra,
        ]) + '\n', encoding='utf-8')

        found, _ = self.collect()
        session = found[SESSION_ID]
        self.assertEqual(session['stored_in'], 'session-file')
        self.assertEqual(session['messages'][-1]['content'], 'later turn')
        self.assertEqual(len(session['messages']), 3)


if __name__ == '__main__':
    unittest.main()
