import io
import json
import os
import tempfile
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

import backfill_test_failure_labels as backfill
from labeler_config import labels_for, load_config, parse_config

REAL_CONFIG_PATH = os.path.join(os.path.dirname(__file__), '..', '..', '..', '.github', 'labeler.yml')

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
  - label: linux
    matcher:
      title: '(?<![A-Za-z0-9])[Ll]inux(?![A-Za-z0-9])'
"""

ISSUES = [
    {'number': 1, 'title': 'Foo.java FAILED on windows linux', 'body': '**Failing Test Info**\nTest Name: Foo',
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
        self.assertEqual(['testFailure', 'windows', 'linux'], self.by_number(1)['add'])
        self.assertEqual([], self.by_number(2)['add'])

    def test_existing_labels_are_never_proposed_for_removal(self):
        self.assertEqual(['bug'], self.by_number(1)['current'])
        self.assertNotIn('bug', self.by_number(1)['add'])

    def test_confidence(self):
        self.assertEqual('High', self.by_number(1)['confidence'])
        self.assertEqual('Medium', self.by_number(2)['confidence'])
        self.assertEqual('Low', self.by_number(4)['confidence'])

    def test_summary_counts(self):
        text = backfill.summary_text(ISSUES, self.candidates, {'testFailure', 'windows', 'linux'})
        self.assertIn('Open issues evaluated:                         4', text)
        self.assertIn('Candidates (classified as testFailure):          3', text)
        self.assertIn('from the failing test report template:        1', text)
        self.assertIn('Candidates already labeled testFailure:           1', text)
        self.assertIn('Candidates that would gain testFailure:           2', text)
        self.assertIn('Proposed labels missing from the repository: none', text)

    def test_summary_reports_labels_missing_from_the_repository(self):
        text = backfill.summary_text(ISSUES, self.candidates, {'testFailure'})
        self.assertIn('Proposed labels missing from the repository: linux, windows', text)

    def test_detail_shows_evidence(self):
        text = backfill.detail_text(self.candidates)
        self.assertIn('#1  Foo.java FAILED on windows linux', text)
        self.assertIn('add:      testFailure, windows, linux', text)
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
        # #1 gains testFailure and windows (linux is not a repository label here), #4 is tagged epic and is
        # skipped, and #2 already has everything so no call is made for it.
        self.assertEqual([['issue', 'edit', '1', '--repo', 'o/r', '--add-label', 'testFailure,windows']], calls)

    def test_apply_skips_non_failure_labels(self):
        issues = [
            {'number': number, 'title': 'Foo.java FAILED on windows', 'body': '', 'labels': [{'name': label}],
             'url': ''}
            for number, label in ((10, 'epic'), (11, 'enhancement'), (12, 'bug'))
        ]
        candidates = backfill.classify_all(self.rules, issues)
        calls = []
        out = io.StringIO()
        with patch.object(backfill, 'run_gh', side_effect=lambda args: calls.append(args) or ''):
            with redirect_stdout(out):
                failures = backfill.apply_labels('o/r', candidates, set(), {'testFailure', 'windows'})
        self.assertEqual(0, failures)
        self.assertEqual([['issue', 'edit', '12', '--repo', 'o/r', '--add-label', 'testFailure,windows']], calls)
        self.assertIn('#10: skipped, tagged epic', out.getvalue())
        self.assertIn('#11: skipped, tagged enhancement', out.getvalue())

    def test_apply_honours_only_filter(self):
        calls = []
        with patch.object(backfill, 'run_gh', side_effect=lambda args: calls.append(args) or ''):
            with redirect_stdout(io.StringIO()):
                backfill.apply_labels('o/r', self.candidates, {2}, {'testFailure', 'windows', 'linux'})
        self.assertEqual([], calls)

    def test_apply_counts_failures(self):
        with patch.object(backfill, 'run_gh', side_effect=backfill.GhError('boom')):
            with redirect_stdout(io.StringIO()), patch('sys.stderr', new=io.StringIO()):
                failures = backfill.apply_labels('o/r', self.candidates, set(), {'testFailure'})
        # Only #1 is edited: #2 has nothing to add and #4 is tagged epic.
        self.assertEqual(1, failures)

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


class TestSanitizeBody(TestCase):
    def test_empty_and_none_input(self):
        self.assertEqual('', backfill.sanitize_body())
        self.assertEqual('', backfill.sanitize_body(''))
        self.assertEqual('', backfill.sanitize_body(None))

    def test_template_marker_is_kept(self):
        self.assertEqual('**Failing Test Info**', backfill.sanitize_body('**Failing Test Info**\nTest Name: Foo'))

    def test_text_without_marker_or_job_name_is_dropped(self):
        self.assertEqual('', backfill.sanitize_body('Foo.java failed on windows aix\nMachine it fails on: mac'))

    def test_only_the_first_job_name_line_is_kept(self):
        body = ('**Failing Test Info**\n'
                'Jenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux\n'
                'Jenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_windows\n'
                '**Failing Test Info**\n')
        self.assertEqual('**Failing Test Info**\nJenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux',
                         backfill.sanitize_body(body))

    def test_backtick_fenced_block_is_removed(self):
        body = 'before\n```\nJenkins Test Job Name: x windows\n**Failing Test Info**\n```\nafter\n'
        self.assertEqual('', backfill.sanitize_body(body))

    def test_tilde_fenced_block_is_removed(self):
        body = 'before\n~~~text\nJenkins Test Job Name: x windows\n**Failing Test Info**\n~~~\nafter\n'
        self.assertEqual('', backfill.sanitize_body(body))

    def test_text_outside_the_fence_is_kept(self):
        body = ('**Failing Test Info**\n```\nJenkins Test Job Name: x windows\n```\n'
                'Jenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux\n')
        self.assertEqual('**Failing Test Info**\nJenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux',
                         backfill.sanitize_body(body))

    def test_crlf_line_endings_close_the_fence(self):
        # GitHub issue bodies often use CRLF. The closing fence must still match, otherwise the fence looks
        # unclosed and the job name line after it is lost.
        body = ('**Failing Test Info**\r\n```\r\nJenkins Test Job Name: x windows\r\n```\r\n'
                'Jenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux\r\n')
        self.assertEqual('**Failing Test Info**\nJenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_linux',
                         backfill.sanitize_body(body))

    def test_unclosed_fence_runs_to_the_end_of_the_body(self):
        body = '**Failing Test Info**\n```\nJenkins Test Job Name: x windows\nmore log output\n'
        self.assertEqual('**Failing Test Info**', backfill.sanitize_body(body))

    def test_longer_outer_fence_is_not_closed_by_a_shorter_inner_fence(self):
        body = ('**Failing Test Info**\n````\n```\nJenkins Test Job Name: x aix\n```\nJenkins Test Job Name: y mac\n````\n'
                'Jenkins Test Job Name: z linux\n')
        self.assertEqual('**Failing Test Info**\nJenkins Test Job Name: z linux', backfill.sanitize_body(body))

    def test_fence_is_not_closed_by_a_different_character(self):
        body = '**Failing Test Info**\n```\nJenkins Test Job Name: x aix\n~~~\nJenkins Test Job Name: y mac\n```\nJenkins Test Job Name: z linux\n'
        self.assertEqual('**Failing Test Info**\nJenkins Test Job Name: z linux', backfill.sanitize_body(body))

    def test_log_paste_in_a_code_fence_cannot_add_context_labels(self):
        rules = load_config(REAL_CONFIG_PATH)
        body = ('**Failing Test Info**\nTest Name: Foo\n'
                '```\nJenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_windows\n```\n')
        # The raw body would add context labels, the sanitized body must not.
        self.assertIn('windows', labels_for(rules, title='Foo.java FAILED', body=body))
        candidate = backfill.classify(rules, {'number': 7, 'title': 'Foo.java FAILED', 'body': body, 'labels': []})
        self.assertEqual(['testFailure'], candidate['proposed'])
        self.assertTrue(candidate['structured'])

    def test_log_paste_in_a_code_fence_cannot_make_a_candidate(self):
        rules = load_config(REAL_CONFIG_PATH)
        body = '```\n**Failing Test Info**\nJenkins Test Job Name: Test_openjdk8_hs_extended.openjdk_x86-64_windows\n```\n'
        self.assertIsNone(backfill.classify(rules, {'number': 8, 'title': 'Some chore', 'body': body, 'labels': []}))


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

    def run_event(self, payload, repo_labels=('testFailure', 'windows', 'linux'), current=None):
        """
        Run main() on an event payload with gh mocked. Return the exit code and the gh calls made.
        `gh issue view` returns `current` when given, otherwise the issue from the payload.
        """
        calls = []
        def mock_run_gh(args):
            calls.append(args)
            if args[:2] == ['label', 'list']:
                return json.dumps([{"name": name} for name in repo_labels])
            if args[:2] == ['issue', 'view']:
                return json.dumps(current if current is not None else payload['issue'])
            return ""

        with patch.object(backfill, 'run_gh', side_effect=mock_run_gh):
            with redirect_stdout(io.StringIO()), patch('sys.stderr', new=io.StringIO()):
                code = backfill.main(['--event', self.write_event(payload), '--config', self.config_path])
        return code, calls

    def test_opened_payload_with_template_gets_labels(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 42,
                "title": "Foo.java FAILED on windows linux",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [{"name": "bug"}],
                "html_url": "https://github.com/o/r/issues/42"
            }
        }
        code, calls = self.run_event(payload)

        self.assertEqual(0, code)
        self.assertIn(['issue', 'edit', '42', '--repo', 'adoptium/aqa-tests', '--add-label', 'testFailure,windows,linux'], calls)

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
        code, calls = self.run_event(payload)

        self.assertEqual(0, code)
        # The issue is fetched, but it is not a failure report, so nothing else is called.
        self.assertEqual([['issue', 'view', '43', '--repo', 'adoptium/aqa-tests', '--json',
                           'number,title,body,labels,url']], calls)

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
                "title": "Foo.java FAILED on windows linux",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [{"name": "testFailure"}, {"name": "bug"}],
                "html_url": "https://github.com/o/r/issues/44"
            }
        }
        code, calls = self.run_event(payload)

        self.assertEqual(0, code)
        # Should only add windows and linux since testFailure already exists
        self.assertIn(['issue', 'edit', '44', '--repo', 'adoptium/aqa-tests', '--add-label', 'windows,linux'], calls)

    def test_edited_event_adds_only_new_context_label(self):
        payload = {
            "action": "edited",
            "issue": {
                "number": 48,
                "title": "Foo.java FAILED on Windows",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [{"name": "testFailure"}],
                "html_url": "https://github.com/o/r/issues/48"
            }
        }
        code, calls = self.run_event(payload)

        self.assertEqual(0, code)
        # The issue already has testFailure, so only the newly matching platform label is added
        edits = [c for c in calls if c[:2] == ['issue', 'edit']]
        self.assertEqual([['issue', 'edit', '48', '--repo', 'adoptium/aqa-tests', '--add-label', 'windows']], edits)

    def test_current_issue_is_used_instead_of_the_payload(self):
        # The payload was written before a person tagged the issue with `epic` and edited the title again.
        payload = {
            "action": "edited",
            "issue": {
                "number": 49,
                "title": "Foo.java FAILED on windows",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [],
                "html_url": "https://github.com/o/r/issues/49"
            }
        }
        current = dict(payload['issue'], title="Foo.java FAILED on linux", labels=[{"name": "epic"}])
        code, calls = self.run_event(payload, current=current)

        self.assertEqual(0, code)
        self.assertEqual([], [c for c in calls if c[:2] == ['issue', 'edit']])

    def test_current_title_is_evaluated(self):
        payload = {
            "action": "edited",
            "issue": {
                "number": 50,
                "title": "Foo.java FAILED on windows",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [],
                "html_url": "https://github.com/o/r/issues/50"
            }
        }
        current = dict(payload['issue'], title="Foo.java FAILED on linux")
        code, calls = self.run_event(payload, current=current)

        self.assertEqual(0, code)
        edits = [c for c in calls if c[:2] == ['issue', 'edit']]
        self.assertEqual([['issue', 'edit', '50', '--repo', 'adoptium/aqa-tests', '--add-label',
                           'testFailure,linux']], edits)

    def test_label_missing_from_repo_is_skipped(self):
        payload = {
            "action": "opened",
            "issue": {
                "number": 45,
                "title": "Foo.java FAILED on windows linux",
                "body": "**Failing Test Info**\nTest Name: Foo",
                "labels": [],
                "html_url": "https://github.com/o/r/issues/45"
            }
        }
        code, calls = self.run_event(payload, repo_labels=('testFailure', 'linux'))  # windows missing

        self.assertEqual(0, code)
        # Should only add testFailure and linux
        self.assertIn(['issue', 'edit', '45', '--repo', 'adoptium/aqa-tests', '--add-label', 'testFailure,linux'], calls)

    def test_non_failure_labeled_issues_are_skipped(self):
        for number, label in ((46, 'epic'), (47, 'enhancement')):
            with self.subTest(label=label):
                payload = {
                    "action": "opened",
                    "issue": {
                        "number": number,
                        "title": "Foo.java FAILED on windows linux",
                        "body": "**Failing Test Info**\nTest Name: Foo",
                        "labels": [{"name": label}],
                        "html_url": f"https://github.com/o/r/issues/{number}"
                    }
                }
                event_file = self.write_event(payload)

                calls = []
                out = io.StringIO()
                with patch.object(backfill, 'fetch_issue', return_value=payload['issue']):
                    with patch.object(backfill, 'fetch_repo_labels', return_value={'testFailure', 'windows', 'linux'}):
                        with patch.object(backfill, 'run_gh', side_effect=calls.append):
                            with redirect_stdout(out):
                                code = backfill.main(['--event', event_file, '--config', self.config_path])

                self.assertEqual(0, code)
                self.assertEqual([], calls)
                self.assertIn(f'#{number}: skipped, tagged {label}', out.getvalue())
