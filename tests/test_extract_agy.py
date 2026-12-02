import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from extract_agy import _db_step_count, _read_summaries, _workspace, extract_conversation

CONVERSATION_ID = 'cfa91c0a-1071-445f-ae80-3da86fbf537c'

STEPS = [
    {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
     'created_at': '2026-11-25T20:47:47Z', 'content': '<USER_REQUEST>\nlabel the PDFs'},
    {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
     'created_at': '2026-11-25T20:47:48Z', 'model': 'gemini-4-neon-high',
     'input_tokens': 15596, 'cache_read_tokens': 1024, 'output_tokens': 235,
     'thinking': 'Read the handoff first.',
     'tool_calls': [{'name': 'read_file', 'args': {'Path': 'handoff.md'}}]},
    {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
     'created_at': '2026-11-25T20:47:51Z', 'content': 'Showing lines 1-34 of 34'},
    {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
     'created_at': '2026-11-25T20:47:52Z', 'content': 'System notice'},
    {'step_index': 4, 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE',
     'created_at': '2026-11-25T21:00:00Z', 'content': '# Resuming from a compaction'},
    {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
     'created_at': '2026-11-25T21:00:05Z', 'model': 'gemini-4-neon-high',
     'input_tokens': 44352, 'cache_read_tokens': 0, 'output_tokens': 7123,
     'content': 'Done, labelled 34 files.'},
    {'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'RUNNING',
     'created_at': '2026-11-25T21:00:09Z', 'model': 'gemini-4-neon-high', 'content': 'still going'},
]

SUMMARY = {
    'conversation_id': CONVERSATION_ID,
    'title': 'PDF Accessibility Training Data Handoff',
    'workspace_uris': json.dumps(['file:///home/haja/work/pdf-eval']),
    'parent_conversation_id': '',
    'nesting_depth': 0,
    'agent_name': '',
    'project_id': 'default-cli-project',
    'status': 'CASCADE_RUN_STATUS_IDLE',
}


def write_transcript(root, rows, conversation_id=CONVERSATION_ID):
    path = (root / 'brain' / conversation_id / '.system_generated' / 'logs' / 'transcript_full.jsonl')
    path.parent.mkdir(parents=True)
    with open(path, 'w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row) + '\n')
    return path


class ExtractAgyTests(unittest.TestCase):
    def test_maps_steps_to_messages_and_skips_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = write_transcript(root, STEPS)
            summary = dict(SUMMARY)
            summary['_db_steps'] = None

            conv = extract_conversation(transcript, CONVERSATION_ID, 'agy', summary)

            self.assertEqual(conv['source'], 'agy')
            self.assertEqual(conv['session_id'], CONVERSATION_ID)
            self.assertEqual(conv['session_file'], str(transcript))
            self.assertEqual(conv['cwd'], '/home/haja/work/pdf-eval')
            self.assertEqual(conv['title'], 'PDF Accessibility Training Data Handoff')
            self.assertEqual(conv['timestamp'], '2026-11-25T20:47:47Z')
            self.assertEqual(conv['session_end'], '2026-11-25T21:00:05Z')
            self.assertEqual(
                [m['role'] for m in conv['messages']],
                ['user', 'assistant', 'tool', 'system', 'user', 'assistant'],
            )
            assistant = conv['messages'][1]
            self.assertEqual(assistant['reasoning'], 'Read the handoff first.')
            self.assertEqual(assistant['model'], 'gemini-4-neon-high')
            self.assertEqual(assistant['tool_calls'][0]['name'], 'read_file')
            self.assertEqual(assistant['token_usage'],
                             {'input_tokens': 15596, 'cached_input_tokens': 1024, 'output_tokens': 235})
            self.assertTrue(conv['messages'][4]['synthetic'])
            self.assertEqual(conv['messages'][4]['event'], 'checkpoint')

            # totals only count the two finished model turns, not the running step
            self.assertEqual(conv['token_usage']['input_tokens'], 15596 + 44352)
            self.assertEqual(conv['token_usage']['cached_input_tokens'], 1024)
            self.assertEqual(conv['token_usage']['output_tokens'], 235 + 7123)
            self.assertEqual(conv['token_usage']['total_tokens'], 15596 + 44352 + 235 + 7123)
            self.assertEqual(conv['steps'], len(STEPS))

    def test_prompt_only_conversation_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = write_transcript(root, [STEPS[0]])
            conv = extract_conversation(transcript, CONVERSATION_ID, 'agy', dict(SUMMARY))
            self.assertIsNotNone(conv)
            self.assertEqual([m['role'] for m in conv['messages']], ['user'])
            self.assertNotIn('token_usage', conv)

    def test_empty_transcript_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = write_transcript(root, [])
            self.assertIsNone(extract_conversation(transcript, CONVERSATION_ID, 'agy', dict(SUMMARY)))

    def test_reads_index_and_db_step_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'conversations').mkdir()
            con = sqlite3.connect(root / 'conversation_summaries.db')
            con.execute('''CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, step_count INTEGER,
                last_modified_time TEXT, workspace_uris TEXT, status TEXT, source TEXT,
                project_id TEXT, agent_name TEXT, parent_conversation_id TEXT, nesting_depth INTEGER,
                battle_id TEXT, winning_conversation_id TEXT, not_fully_idle INTEGER, killed INTEGER,
                last_user_input_time TEXT, last_user_input_step_index INTEGER, app_data_dir TEXT,
                raw_summary BLOB, group_id TEXT)''')
            con.execute('INSERT INTO conversation_summaries VALUES '
                        '(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (CONVERSATION_ID, 'Title', '', 2, '2026-11-25 21:00:00+00:00',
                         '["file:///home/haja/"]', 'IDLE', '', 'project', '', '', 0,
                         '', '', 0, 0, '', -1, 'antigravity-cli', b'', ''))
            con.commit()
            con.close()

            summaries = _read_summaries(root)
            self.assertEqual(summaries[CONVERSATION_ID]['title'], 'Title')
            self.assertEqual(_workspace(summaries[CONVERSATION_ID]), '/home/haja')

            db = sqlite3.connect(root / 'conversations' / f'{CONVERSATION_ID}.db')
            db.execute('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_payload BLOB)')
            db.executemany('INSERT INTO steps (idx, step_type, status, step_payload) VALUES (?,?,?,?)',
                           [(0, 14, 3, b'x'), (1, 15, 3, b'y')])
            db.commit()
            db.close()
            self.assertEqual(_db_step_count(root, CONVERSATION_ID), 2)
            self.assertIsNone(_db_step_count(root, 'missing-id'))

    def test_workspace_returns_none_without_file_uri(self):
        self.assertIsNone(_workspace({'workspace_uris': '[]'}))
        self.assertIsNone(_workspace({'workspace_uris': 'not json'}))
        self.assertIsNone(_workspace({}))


if __name__ == '__main__':
    unittest.main()
