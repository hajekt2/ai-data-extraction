import json
import tempfile
import unittest
from pathlib import Path

from extract_common import write_jsonl


class WriteJsonlTests(unittest.TestCase):
    def test_writes_one_record_per_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'out.jsonl'
            records = [{'a': 1}, {'b': 'two'}]
            write_jsonl(path, records)
            lines = path.read_text(encoding='utf-8').splitlines()
            self.assertEqual([json.loads(line) for line in lines], records)

    def test_lone_surrogate_does_not_truncate_the_file(self):
        """pi and claude-code transcripts carry escapes like \\udcc2; strict UTF-8 aborts."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'out.jsonl'
            records = [
                {'content': 'first record'},
                {'content': 'mis-decoded byte \udcc2 inside'},
                {'content': 'last record'},
            ]
            write_jsonl(path, records)

            lines = path.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(json.loads(lines[-1])['content'], 'last record')
            self.assertIn('mis-decoded byte', json.loads(lines[1])['content'])


if __name__ == '__main__':
    unittest.main()
