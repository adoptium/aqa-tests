import io
import json
import os
import tempfile
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

import backfill_test_failure_labels as backfill
from labeler_config import parse_config

CONFIG = """
version: v1
labels:
  - label: testFailure
    matcher:
      title: '(?<![A-Za-z0-9])FAILED(?![A-Za-z0-9])'
      body: '\\*\\*Failing Test Info\\*\\*'
  - label: windows
    matcher:
      title: '(?<![A-Za-z0-9])[Ww]indows(?![A-Za-z0-9])'
  - label: JDK21
    matcher:
      title: '(?<![A-Za-z0-9])jdk21(?![A-Za-z0-9])'
"""

ISSUES = [
    {'number': 1, 'title': 'Foo.java FAILED on windows jdk21', 'body': '**Failing Test Info**\nTest Name: Foo',
     'labels': [{'name': 'bug'}], 'url': 'https://github.com/o/r/issues/1'},
    {'number': 2, 'title': 'Bar.java FAILED on windows', 'body': '',
     'labels': [{'name': 'testFailure'}, {'name': 'windows'}], 'url': 'https://github.com/o/r/issues/2'},
    {'number': 3, 'title': 'Enhance windows reporting', 'body': 'nothing', 'labels': [], 'url': ''},
    {'number': 4, 'title': 'Baz FAILED in an epic', 'body': None, 'labels': [{'name': 'epic'}], 'url': ''},
]


class TestBackfill(TestCase):
    def setUp(self):
        self.rules = parse_config(CONFIG)
        self.candidates = backfill.classify_all(self.rules, ISSUES)

    def by_number(self, number):
        return next(c for c in self.candidates if c['number'] == number)

    def test_only_failure_issues_are_candidates_newest_first(self):
        self.assertEqual([4, 2, 1], [c['number'] for c in self.candidates])

    def test_proposals_only_add_missing_labels(self):
        self.assertEqual(['testFailure', 'windows', 'JDK21'], self.by_number(1)['add'])
        self.assertEqual([], self.by_number(2)['add'])

    def test_existing_labels_are_never_proposed_for_removal(self):
        self.assertEqual(['bug'], self.by_number(1)['current'])
        self.assertNotIn('bug', self.by_number(1)['add'])

    def test_confidence(self):
        self.assertEqual('High', self.by_number(1)['confidence'])
        self.assertEqual('Medium', self.by_number(2)['confidence'])
        self.assertEqual('Low', self.by_number(4)['confidence'])

    def test_summary_counts(self):
        text = backfill.summary_text(ISSUES, self.candidates, {'testFailure', 'windows', 'JDK21'})
        self.assertIn('Open issues evaluated:                         4', text)
        self.assertIn('Candidates (classified as testFailure):          3', text)
        self.assertIn('from the failing test report template:        1', text)
        self.assertIn('Candidates already labeled testFailure:           1', text)
        self.assertIn('Candidates that would gain testFailure:           2', text)
        self.assertIn('Proposed labels missing from the repository: none', text)

    def test_summary_reports_labels_missing_from_the_repository(self):
        text = backfill.summary_text(ISSUES, self.candidates, {'testFailure'})
        self.assertIn('Proposed labels missing from the repository: JDK21, windows', text)

    def test_detail_shows_evidence(self):
        text = backfill.detail_text(self.candidates)
        self.assertIn('#1  Foo.java FAILED on windows jdk21', text)
        self.assertIn('add:      testFailure, windows, JDK21', text)
        self.assertIn('nothing to add', text)
        self.assertIn("windows        <- title", text)

    def test_report_markdown_escapes_and_includes_review(self):
        issues = [{'number': 9, 'title': 'A|B FAILED', 'body': '', 'labels': [], 'url': 'u'}]
        candidates = backfill.classify_all(self.rules, issues)
        text = backfill.report_markdown('o/r', issues, candidates, {'9': {'confidence': 'High', 'note': 'ok|ok'}})
        self.assertIn('A\\|B FAILED', text)
        self.assertIn('| High | ok\\|ok |', text)

    def test_apply_adds_only_labels_that_exist_and_is_idempotent(self):
        calls = []
        with patch.object(backfill, 'run_gh', side_effect=lambda args: calls.append(args) or ''):
            with redirect_stdout(io.StringIO()):
                failures = backfill.apply_labels('o/r', self.candidates, set(), {'testFailure', 'windows'})
        self.assertEqual(0, failures)
        # #1 gains testFailure and windows (JDK21 is not a repository label here), #4 only testFailure,
        # and #2 already has everything so no call is made for it.
        self.assertEqual([['issue', 'edit', '4', '--repo', 'o/r', '--add-label', 'testFailure'],
                          ['issue', 'edit', '1', '--repo', 'o/r', '--add-label', 'testFailure,windows']],
                         calls)

    def test_apply_honours_only_filter(self):
        calls = []
        with patch.object(backfill, 'run_gh', side_effect=lambda args: calls.append(args) or ''):
            with redirect_stdout(io.StringIO()):
                backfill.apply_labels('o/r', self.candidates, {2}, {'testFailure', 'windows', 'JDK21'})
        self.assertEqual([], calls)

    def test_apply_counts_failures(self):
        with patch.object(backfill, 'run_gh', side_effect=backfill.GhError('boom')):
            with redirect_stdout(io.StringIO()), patch('sys.stderr', new=io.StringIO()):
                failures = backfill.apply_labels('o/r', self.candidates, set(), {'testFailure'})
        self.assertEqual(2, failures)

    def test_main_summary_from_issues_file_makes_no_gh_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, 'labeler.yml')
            issues_path = os.path.join(tmp, 'issues.json')
            with open(config_path, 'w') as f:
                f.write(CONFIG)
            with open(issues_path, 'w') as f:
                json.dump(ISSUES, f)
            out = io.StringIO()
            with patch.object(backfill, 'run_gh', side_effect=AssertionError('gh must not be called')):
                with redirect_stdout(out):
                    code = backfill.main(['--summary', '--config', config_path, '--issues-file', issues_path])
        self.assertEqual(0, code)
        self.assertIn('Candidates (classified as testFailure):          3', out.getvalue())

    def test_main_apply_refuses_issues_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, 'labeler.yml')
            issues_path = os.path.join(tmp, 'issues.json')
            with open(config_path, 'w') as f:
                f.write(CONFIG)
            with open(issues_path, 'w') as f:
                json.dump(ISSUES, f)
            with patch('sys.stderr', new=io.StringIO()):
                code = backfill.main(['--apply', '--config', config_path, '--issues-file', issues_path])
        self.assertEqual(2, code)

    def test_parse_issue_numbers(self):
        self.assertEqual({1, 22, 333}, backfill.parse_issue_numbers('#1, 22 333'))
        with self.assertRaises(Exception):
            backfill.parse_issue_numbers('abc')


class TestEventMode(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, 'labeler.yml')
        with open(self.config_path, 'w', encoding='utf-8') as f:
            f.write(CONFIG)

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_event(self, data):
        event_path = os.path.join(self.temp_dir.name, 'event.json')
        with open(event_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        return event_path

    def test_opened_payload_with_template_gets_labels(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 42,
                "title": "Foo.java FAILED on windows jdk21",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [{"name": "bug"}],
                "html_url": "https://github.com/o/r/issues/42"
            }
        }
        event_file = self.write_event(payload)
        
        calls = []
        def mock_run_gh(args):
            calls.append(args)
            if args[:2] == ['label', 'list']:
                return json.dumps([{"name": "testFailure"}, {"name": "windows"}, {"name": "JDK21"}])
            return ""

        with patch.object(backfill, 'run_gh', side_effect=mock_run_gh):
            with redirect_stdout(io.StringIO()):
                code = backfill.main(['--event', event_file, '--config', self.config_path])
        
        self.assertEqual(0, code)
        self.assertIn(['issue', 'edit', '42', '--repo', 'adoptium/aqa-tests', '--add-label', 'testFailure,windows,JDK21'], calls)

    def test_non_failure_issue_gets_nothing(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 43,
                "title": "Enhance windows reporting",
                "body": "nothing",
                "labels": [],
                "html_url": "https://github.com/o/r/issues/43"
            }
        }
        event_file = self.write_event(payload)
        
        calls = []
        with patch.object(backfill, 'run_gh', side_effect=calls.append):
            with redirect_stdout(io.StringIO()):
                code = backfill.main(['--event', event_file, '--config', self.config_path])
        
        self.assertEqual(0, code)
        self.assertEqual([], calls)

    def test_payload_with_no_issue_exits_cleanly(self):
        payload = {
            "action": "completed",
            "workflow_run": {}
        }
        event_file = self.write_event(payload)
        
        calls = []
        with patch.object(backfill, 'run_gh', side_effect=calls.append):
            code = backfill.main(['--event', event_file, '--config', self.config_path])
        
        self.assertEqual(0, code)
        self.assertEqual([], calls)

    def test_existing_labels_not_duplicated(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 44,
                "title": "Foo.java FAILED on windows jdk21",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [{"name": "testFailure"}, {"name": "bug"}],
                "html_url": "https://github.com/o/r/issues/44"
            }
        }
        event_file = self.write_event(payload)
        
        calls = []
        def mock_run_gh(args):
            calls.append(args)
            if args[:2] == ['label', 'list']:
                return json.dumps([{"name": "testFailure"}, {"name": "windows"}, {"name": "JDK21"}])
            return ""

        with patch.object(backfill, 'run_gh', side_effect=mock_run_gh):
            with redirect_stdout(io.StringIO()):
                code = backfill.main(['--event', event_file, '--config', self.config_path])
        
        self.assertEqual(0, code)
        # Should only add windows and JDK21 since testFailure already exists
        self.assertIn(['issue', 'edit', '44', '--repo', 'adoptium/aqa-tests', '--add-label', 'windows,JDK21'], calls)

    def test_label_missing_from_repo_is_skipped(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 45,
                "title": "Foo.java FAILED on windows jdk21",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [],
                "html_url": "https://github.com/o/r/issues/45"
            }
        }
        event_file = self.write_event(payload)
        
        calls = []
        def mock_run_gh(args):
            calls.append(args)
            if args[:2] == ['label', 'list']:
                return json.dumps([{"name": "testFailure"}, {"name": "JDK21"}]) # windows missing
            return ""

        with patch.object(backfill, 'run_gh', side_effect=mock_run_gh):
            with redirect_stdout(io.StringIO()), patch('sys.stderr', new=io.StringIO()):
                code = backfill.main(['--event', event_file, '--config', self.config_path])
        
        self.assertEqual(0, code)
        # Should only add testFailure and JDK21
        self.assertIn(['issue', 'edit', '45', '--repo', 'adoptium/aqa-tests', '--add-label', 'testFailure,JDK21'], calls)
