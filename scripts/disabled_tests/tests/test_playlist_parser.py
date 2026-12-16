import contextlib
import io
import json
import os
import re
import sys
import tempfile
from unittest import TestCase, SkipTest, mock

import lxml.etree

import playlist_parser
from playlist_parser import parse_all_files


class Test(TestCase):

    def test_parse_file(self):
        test_data_dir = os.path.join(os.path.dirname(__file__), 'data')
        input_file = os.path.join(test_data_dir, 'playlist_input.xml')
        expected_out_file = os.path.join(test_data_dir, 'playlist_out.json')
        with open(expected_out_file) as f:
            expected = json.load(f)
        actual = [excl.to_scheme() for excl in parse_all_files([input_file])]
        self.assertEqual(expected, actual)



DATA_DIR = os.path.join(os.path.dirname(__file__), 'data')
VALID = os.path.join(DATA_DIR, 'playlist_valid_minimal.xml')
TWO_COMMENTS = os.path.join(DATA_DIR, 'playlist_two_comments.xml')
MISSING_COMMENT = os.path.join(DATA_DIR, 'playlist_missing_comment.xml')
MALFORMED = os.path.join(DATA_DIR, 'playlist_malformed.xml')


def find_xsd():
    """Locate playlist.xsd: in-repo TKG checkout first, then $TKG_DIR, otherwise None."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
    candidates = [os.path.join(repo_root, 'TKG', 'resources', 'playlist.xsd')]
    tkg_dir = os.environ.get('TKG_DIR')
    if tkg_dir:
        candidates.append(os.path.join(tkg_dir, 'resources', 'playlist.xsd'))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


class FailingStdin:
    """Stands in for stdin and fails the test if the file list is read."""

    def readlines(self):
        raise AssertionError('stdin was read')


def run_main(args, stdin_text=''):
    """Run playlist_parser.main() with the given CLI args; return captured stdout."""
    stdin = FailingStdin() if stdin_text is None else io.StringIO(stdin_text)
    stdout = io.StringIO()
    with mock.patch.object(sys, 'argv', ['playlist_parser.py', *args]), \
            mock.patch.object(sys, 'stdin', stdin), \
            contextlib.redirect_stdout(stdout):
        playlist_parser.main()
    return stdout.getvalue()


class TestNoXsd(TestCase):
    """Behavior that does not need the TKG schema."""

    def test_two_comments_without_xsd_unchanged(self):
        # without --xsd the parser accepts the file and joins the comments
        output = json.loads(run_main([], stdin_text=TWO_COMMENTS + '\n'))
        self.assertEqual(1, len(output))
        self.assertEqual(
            'https://github.com/adoptium/aqa-tests/issues/1,https://github.com/adoptium/aqa-tests/issues/2',
            output[0]['ISSUE_TRACKER'])

    def test_missing_xsd_path_fails_before_reading_stdin(self):
        missing = os.path.join(DATA_DIR, 'does_not_exist.xsd')
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
            run_main(['--xsd', missing], stdin_text=None)
        self.assertEqual(1, cm.exception.code)
        self.assertIn(missing, '\n'.join(logs.output))

    def test_malformed_xsd_fails_before_reading_stdin(self):
        with tempfile.NamedTemporaryFile('w', suffix='.xsd') as bad_xsd:
            bad_xsd.write('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:bogus/></xs:schema>')
            bad_xsd.flush()
            with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
                run_main(['--xsd', bad_xsd.name], stdin_text=None)
        self.assertEqual(1, cm.exception.code)
        self.assertIn(bad_xsd.name, '\n'.join(logs.output))


class TestXsdValidation(TestCase):
    """Tests that validate playlists against the real TKG playlist.xsd."""

    @classmethod
    def setUpClass(cls):
        cls.xsd_path = find_xsd()
        if cls.xsd_path is None:
            raise SkipTest('playlist.xsd not found: expected <repo>/TKG/resources/playlist.xsd '
                           'or $TKG_DIR/resources/playlist.xsd')
        cls.schema = lxml.etree.XMLSchema(lxml.etree.parse(cls.xsd_path))

    def test_valid_file_passes(self):
        self.assertEqual(0, playlist_parser.validate_all_files([VALID], self.schema))

    def test_invalid_file_exits_with_code_1(self):
        with self.assertLogs(level='ERROR'), self.assertRaises(SystemExit) as cm:
            playlist_parser.validate_all_files([TWO_COMMENTS], self.schema)
        self.assertEqual(1, cm.exception.code)

    def test_errors_logged_with_path_line_and_message(self):
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit):
            playlist_parser.validate_all_files([TWO_COMMENTS], self.schema)
        # the second <comment> is on line 8 of the fixture
        expected_prefix = f'{TWO_COMMENTS}:8 : '
        matching = [o for o in logs.output if expected_prefix in o]
        self.assertEqual(1, len(matching), logs.output)
        self.assertIn("Element 'comment'", matching[0])

    def test_all_invalid_files_reported_before_single_exit(self):
        files = [TWO_COMMENTS, VALID, MISSING_COMMENT, MALFORMED]
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
            playlist_parser.validate_all_files(files, self.schema)
        self.assertEqual(1, cm.exception.code)
        output = '\n'.join(logs.output)
        self.assertIn(f'{TWO_COMMENTS}:8 : ', output)
        self.assertIn(f'{MISSING_COMMENT}:6 : ', output)
        self.assertIn(f'{MALFORMED}:', output)
        self.assertNotIn(VALID, output)

    def test_malformed_xml_reported(self):
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
            playlist_parser.validate_all_files([MALFORMED], self.schema)
        self.assertEqual(1, cm.exception.code)
        self.assertRegex('\n'.join(logs.output), re.escape(MALFORMED) + r':\d+ : .+')

    def test_unreadable_file_reported(self):
        missing = os.path.join(DATA_DIR, 'does_not_exist.xml')
        with self.assertLogs(level='ERROR') as logs, self.assertRaises(SystemExit) as cm:
            playlist_parser.validate_all_files([missing], self.schema)
        self.assertEqual(1, cm.exception.code)
        self.assertIn(missing, '\n'.join(logs.output))

    def test_cli_xsd_flag_rejects_invalid_file(self):
        with self.assertLogs(level='ERROR'), self.assertRaises(SystemExit) as cm:
            run_main(['--xsd', self.xsd_path], stdin_text=TWO_COMMENTS + '\n')
        self.assertEqual(1, cm.exception.code)

    def test_cli_xsd_flag_accepts_valid_file(self):
        output = json.loads(run_main(['--xsd', self.xsd_path], stdin_text=VALID + '\n'))
        self.assertEqual(1, len(output))
