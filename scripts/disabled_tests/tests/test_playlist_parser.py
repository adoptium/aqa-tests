import json
import os
from unittest import TestCase

from playlist_parser import parse_all_files

TEST_DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')


class Test(TestCase):

    def test_parse_file(self):
        input_file = os.path.join(TEST_DATA_DIR, 'playlist_input.xml')
        expected_out_file = os.path.join(TEST_DATA_DIR, 'playlist_out.json')
        with open(expected_out_file) as f:
            expected = json.load(f)
        actual = [excl.to_scheme() for excl in parse_all_files([input_file])]
        self.assertEqual(expected, actual)

    def test_unknown_variation_exits_with_error(self):
        """A disable node naming a variation the test does not define is a fatal
        error: the parser logs it (with file and line) and exits with status 1."""
        input_file = os.path.join(TEST_DATA_DIR, 'playlist_input_invalid_variation.xml')
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
            parse_all_files([input_file])
        self.assertEqual(cm.exception.code, 1)
        output = '\n'.join(logs.output)
        self.assertIn("could not find 'misspelled-variation' in defined variations", output)
        self.assertIn('playlist_input_invalid_variation.xml:6', output)
