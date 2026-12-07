"""
test_pipeline.py

Tests that run the REAL buildenv/jenkins/retestClosedIssues.groovy.

The pipeline script is loaded by pipeline_harness.groovy, which stubs only the
Jenkins steps (stage, node, build, ...). The shell steps really run, so these
tests exercise, in one pass:

    exclude_parser.py -> issue_status.py -> (Groovy filtering, platform expansion,
    target resolution, deduplication, job selection, result classification,
    summary) -> remove_exclusions.py -> git

Only the network is faked: issue tracker answers (via tests/fake_http), the
raw.githubusercontent.com existence probes, and Grinder job results.

These tests replace the earlier pure-Python "mirrors" of the Groovy logic, which
could not notice when the Groovy changed.

Requires groovy, bash, jq, git and python3 on a POSIX system (Linux or WSL);
otherwise the tests are skipped.

Run with:
    python3 -m unittest discover -s scripts/disabled_tests/tests -p 'test_pipeline*.py'
"""

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline_support import (  # noqa: E402
    PIPELINE_SCRIPT,
    PLATFORM_CONFIG_PATH,
    REPO_ROOT,
    PipelineWorkspace,
    call_pipeline_functions,
    gh_issue_web_url,
    requires_pipeline_tools,
    supported_platforms_data,
)

MAIN_PL = 'openjdk/excludes/ProblemList_openjdk21.txt'


def issue(n: int) -> str:
    return gh_issue_web_url(n)


def pl(test: str, n: int, platform: str) -> str:
    """One ProblemList line."""
    return f'{test} {issue(n)} {platform}'


# ===========================================================================
# Helper functions defined in the pipeline script.
# Each class makes ONE Groovy call in setUpClass: starting Groovy is slow.
# ===========================================================================

NOTHING = ['/no-url-contains-this/']        # every existence probe answers "not found"


@requires_pipeline_tools
class TestStripTestSuffix(unittest.TestCase):
    """stripTestSuffix() in retestClosedIssues.groovy."""

    CASES = {
        'com/sun/jdi/Test.java':    'com/sun/jdi/Test.java',   # nothing to strip
        'java/lang/Basic.java#id0': 'java/lang/Basic.java',    # exclusion id
        'java/lang/Basic.java#123': 'java/lang/Basic.java',
        'java/net/test.sh#foo':     'java/net/test.sh',
        'NoExtension':              'NoExtension',             # no extension
        'a/b.c/Test.java#id1':      'a/b.c/Test.java',         # dots in directories
        'a/b.tar.gz#x':             'a/b.tar.gz',              # keeps the last extension
        'a/Test.JAVA#x':            'a/Test.JAVA#x',           # only lower-case extensions
    }

    @classmethod
    def setUpClass(cls):
        calls = [{'method': 'stripTestSuffix', 'args': [p]} for p in cls.CASES]
        cls.results = dict(zip(cls.CASES, (r['value'] for r in call_pipeline_functions(cls, calls))))

    def test_suffixes(self):
        for path, expected in self.CASES.items():
            with self.subTest(path=path):
                self.assertEqual(self.results[path], expected)


@requires_pipeline_tools
class TestResolveTarget(unittest.TestCase):
    """resolveTarget() and githubFileExists() in retestClosedIssues.groovy."""

    RAW = 'https://raw.githubusercontent.com/'

    @classmethod
    def setUpClass(cls):
        def call(test, jdk, existing=None):
            c = {'method': 'resolveTarget', 'args': [test, jdk]}
            if existing is not None:
                c['existingContains'] = existing
            return c

        names = ['jdk8_none', 'jdk8_langtools', 'jdk25_none', 'jdk25_first_hit',
                 'jdk25_plain_repo', 'jdk21_raw_url']
        calls = [
            call('a/T.java', '8', NOTHING),
            call('tools/T.java', '8', ['/langtools/test/']),
            call('a/T.java', '25', NOTHING),
            call('a/T.java', '25', ['jdk25u/master/test/jdk/']),
            call('a/T.java', '25', ['openjdk/jdk25/master/test/hotspot/jtreg/']),
            call('a/T.java', '21', ['/test/jdk/']),
        ]
        for version in ('all', '8+', 'valhalla'):
            names.append('nonnumeric_' + version)
            calls.append(call('a/T.java', version, NOTHING))
        cls.r = dict(zip(names, call_pipeline_functions(cls, calls)))

    def test_jdk8_probes_jdk_hotspot_langtools_in_order(self):
        r = self.r['jdk8_none']
        self.assertEqual(r['value'], {'target': None, 'url': None})
        self.assertEqual(r['probes'], [
            self.RAW + 'openjdk/jdk8u/master/jdk/test/a/T.java',
            self.RAW + 'openjdk/jdk8u/master/hotspot/test/a/T.java',
            self.RAW + 'openjdk/jdk8u/master/langtools/test/a/T.java',
        ])

    def test_jdk8_langtools_fallback(self):
        self.assertEqual(self.r['jdk8_langtools']['value']['target'], 'langtools_custom')

    def test_jdk11_plus_probes_six_urls_u_repo_first(self):
        base_u, base = 'openjdk/jdk25u/master', 'openjdk/jdk25/master'
        self.assertEqual([p.split('githubusercontent.com/')[1] for p in self.r['jdk25_none']['probes']], [
            f'{base_u}/test/jdk/a/T.java', f'{base_u}/test/hotspot/jtreg/a/T.java',
            f'{base_u}/test/langtools/a/T.java',
            f'{base}/test/jdk/a/T.java', f'{base}/test/hotspot/jtreg/a/T.java',
            f'{base}/test/langtools/a/T.java',
        ])

    def test_first_hit_wins_and_stops_probing(self):
        r = self.r['jdk25_first_hit']
        self.assertEqual(r['value']['target'], 'jdk_custom')
        self.assertIn('jdk25u', r['value']['url'])
        self.assertEqual(len(r['probes']), 1)

    def test_falls_through_to_plain_repo(self):
        r = self.r['jdk25_plain_repo']
        self.assertEqual(r['value']['target'], 'hotspot_custom')
        self.assertNotIn('jdk25u', r['value']['url'])

    def test_returned_url_is_the_github_blob_url(self):
        r = self.r['jdk21_raw_url']
        self.assertTrue(r['value']['url'].startswith('https://github.com/openjdk/jdk21u/blob/master/'))
        self.assertEqual(r['probes'], [self.RAW + 'openjdk/jdk21u/master/test/jdk/a/T.java'])

    def test_non_numeric_version_makes_no_probes(self):
        for version in ('all', '8+', 'valhalla'):
            with self.subTest(version=version):
                r = self.r['nonnumeric_' + version]
                self.assertEqual(r['value'], {'target': None, 'url': None})
                self.assertEqual(r['probes'], [])


@requires_pipeline_tools
class TestSelectJobGroups(unittest.TestCase):
    """selectJobGroups() keeps every test's platforms together when capping jobs."""

    LINUX = ('s390x_linux', 'ppc64le_linux', 'x86-64_linux', 'aarch64_linux')

    @staticmethod
    def job(jdk, test, platform):
        return {'JDK_VERSION': jdk, 'CUSTOM_TARGET': test, 'TARGET': 'jdk_custom', 'PLATFORM': platform}

    @classmethod
    def setUpClass(cls):
        job, linux = cls.job, cls.LINUX
        mixed = [job('21', f'l/T{n}.java', p) for n in range(10) for p in linux]
        mixed += [job('21', f's/S{n}.java', 'x86-64_mac') for n in range(5)]
        three = [job('21', f'l/T{n}.java', p) for n in range(3) for p in linux]
        one_group = [job('21', 'l/T.java', p) for p in linux] + [job('21', 's/S.java', 'x86-64_mac')]
        two_jdks = [job('17', 'a/X.java', 'x86-64_linux'), job('21', 'a/X.java', 'x86-64_linux')]
        singles = [job('21', f'a/T{n}.java', 'x86-64_linux') for n in range(6)]

        calls, cls.names = [], []

        def add(name, jobs, cap, seed=1):
            cls.names.append(name)
            calls.append({'method': 'selectJobGroups', 'args': [jobs, cap, seed]})

        for i in range(8):                       # vary the seed to catch a split group
            add(f'mixed{i}', mixed, 18, i)
        add('oversized', one_group, 3)
        add('fits', three, 100)
        add('skips_one', three, 8)
        add('two_jdks', two_jdks, 1)
        for i in range(40):                      # vary the seed: every group should come up
            add(f'single{i}', singles, 2, i)
        add('same_seed_a', singles, 2, 7)
        add('same_seed_b', singles, 2, 7)
        cls.r = {n: r['value'] for n, r in zip(cls.names, call_pipeline_functions(cls, calls))}

    def test_groups_are_never_split(self):
        for i in range(8):
            sel = self.r[f'mixed{i}']
            self.assertLessEqual(len(sel['selected']), 18)
            by_test = {}
            for j in sel['selected']:
                by_test.setdefault(j['CUSTOM_TARGET'], []).append(j['PLATFORM'])
            for test, plats in by_test.items():
                want = 4 if test.startswith('l/') else 1
                self.assertEqual(len(plats), want, f'{test} was split: {plats}')

    def test_group_larger_than_cap_is_reported_not_split(self):
        sel = self.r['oversized']
        self.assertEqual(sel['oversized'], ['jdk21|l/T.java'])
        self.assertEqual([j['CUSTOM_TARGET'] for j in sel['selected']], ['s/S.java'])

    def test_everything_fits_everything_selected(self):
        sel = self.r['fits']
        self.assertEqual(len(sel['selected']), 12)
        self.assertEqual(sel['skipped'], [])

    def test_skipped_groups_are_reported(self):
        sel = self.r['skips_one']
        self.assertEqual(len(sel['selected']), 8)
        self.assertEqual(len(sel['skipped']), 1)

    def test_same_test_on_different_jdks_is_separate_groups(self):
        self.assertEqual(len(self.r['two_jdks']['selected']), 1)

    def test_every_group_is_eventually_chosen(self):
        seen = set()
        for i in range(40):
            seen.update(j['CUSTOM_TARGET'] for j in self.r[f'single{i}']['selected'])
        self.assertEqual(len(seen), 6)

    def test_the_same_seed_gives_the_same_selection(self):
        self.assertEqual(self.r['same_seed_a']['selected'], self.r['same_seed_b']['selected'])

    def test_different_seeds_give_different_selections(self):
        picks = {tuple(j['CUSTOM_TARGET'] for j in self.r[f'single{i}']['selected'])
                 for i in range(40)}
        self.assertGreater(len(picks), 5)


@requires_pipeline_tools
class TestShuffleWithSeed(unittest.TestCase):
    """shuffleWithSeed() is hand-written, so check that it really shuffles."""

    ITEMS = list(range(10))

    @classmethod
    def setUpClass(cls):
        calls = [{'method': 'shuffleWithSeed', 'args': [cls.ITEMS, s]} for s in range(1, 301)]
        calls += [{'method': 'shuffleWithSeed', 'args': [[], 5]},
                  {'method': 'shuffleWithSeed', 'args': [['only'], 5]},
                  {'method': 'shuffleWithSeed', 'args': [cls.ITEMS, 0]},
                  {'method': 'shuffleWithSeed', 'args': [cls.ITEMS, 2147483646]},
                  {'method': 'shuffleWithSeed', 'args': [cls.ITEMS, 1]}]
        out = [r['value'] for r in call_pipeline_functions(cls, calls)]
        cls.shuffles = out[:300]
        cls.empty, cls.single, cls.zero, cls.big, cls.again = out[300:]

    def test_every_result_is_a_permutation(self):
        for s in self.shuffles:
            self.assertEqual(sorted(s), self.ITEMS)

    def test_the_same_seed_gives_the_same_order(self):
        self.assertEqual(self.shuffles[0], self.again)

    def test_different_seeds_give_different_orders(self):
        self.assertGreater(len({tuple(s) for s in self.shuffles}), 250)

    def test_consecutive_seeds_are_not_correlated(self):
        firsts = [s[0] for s in self.shuffles]
        for item in self.ITEMS:                      # each item should lead about 30 times in 300
            self.assertGreater(firsts.count(item), 10, item)
            self.assertLess(firsts.count(item), 60, item)

    def test_edge_cases(self):
        self.assertEqual(self.empty, [])
        self.assertEqual(self.single, ['only'])
        self.assertEqual(sorted(self.zero), self.ITEMS)
        self.assertEqual(sorted(self.big), self.ITEMS)


class TestPipelineAvoidsSandboxedLibraryCalls(unittest.TestCase):
    """
    The Jenkins script sandbox blocks some library calls until an administrator
    approves them. The random selection must therefore not use them.
    """

    def test_no_shuffle_or_random_library_calls(self):
        text = PIPELINE_SCRIPT.read_text(encoding='utf-8')
        code = '\n'.join(re.sub(r'//.*', '', line) for line in text.splitlines())
        for forbidden in (r'Collections\.', r'\bRandom\b', r'\.shuffle\(', r'Math\.random',
                          r'SecureRandom'):
            self.assertIsNone(re.search(forbidden, code), forbidden)


# ===========================================================================
# Whole pipeline: the real scripts end to end.
# Each class runs the pipeline ONCE in setUpClass; its tests assert on the run.
# ===========================================================================

def _closed(ws, *numbers, labels=('fixed',)):
    for n in numbers:
        ws.fake_github_issue(n, 'closed', labels)


@requires_pipeline_tools
class TestEndToEndUnexclusion(unittest.TestCase):
    """
    One run covering the behaviours that matter most:
    parse -> filter -> expand platforms -> Grinder -> summary -> unexclude -> commit.
    """

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.add_problemlist(
            MAIN_PL,
            pl('t/AllLinux.java', 1, 'linux-all'),           # needs all 4 linux jobs to pass
            pl('t/Single.java', 2, 'linux-x64'),             # one platform
            pl('t/OneFails.java', 3, 'linux-all'),           # one platform fails -> kept
            pl('t/StillOpen.java', 4, 'linux-x64'),          # issue still open -> not retested
            pl('t/Multi.java#id0', 5, 'linux-x64'),          # exclusion id suffix
            pl('t/Multi.java#id1', 5, 'linux-x64'),          # duplicate after the suffix is stripped
            pl('t/Aborted.java', 6, 'linux-x64'),
        )
        _closed(ws, 1, 2, 3, 5, 6)
        ws.fake_github_issue(4, 'open')
        cls.run_ = ws.run(
            params={'JDK_VERSIONS': '21'},
            job_results={
                'jdk21|aarch64_linux|t/OneFails.java': 'FAILURE',
                'jdk21|x86-64_linux|t/Aborted.java': 'ABORTED',
            })
        cls.final = ws.read_problemlist(MAIN_PL)

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)

    def test_exclude_file_travels_from_parser_to_remover(self):
        """The parser's EXCLUDE_FILE must reach the record keys the remover receives."""
        keys = self.run_.env['PASSING_KEYS'].splitlines()
        self.assertTrue(keys)
        self.assertTrue(all(k.endswith('|' + MAIN_PL) for k in keys), keys)

    def test_only_closed_issues_are_retested(self):
        tests = {t for _, t, _ in self.run_.launched_tests()}
        self.assertNotIn('t/StillOpen.java', tests)

    def test_linux_all_expands_to_four_platforms(self):
        self.assertEqual(self.run_.platforms_for('t/AllLinux.java'),
                         ['aarch64_linux', 'ppc64le_linux', 's390x_linux', 'x86-64_linux'])

    def test_exclusion_id_suffix_is_stripped_and_duplicates_collapse(self):
        self.assertEqual(self.run_.platforms_for('t/Multi.java'), ['x86-64_linux'])

    def test_grinder_gets_a_resolved_target_and_no_tracker_fields(self):
        params = next(j['params'] for j in self.run_.launched if j['params']['CUSTOM_TARGET'] == 't/Single.java')
        self.assertEqual(params['TARGET'], 'jdk_custom')
        for field in ('ISSUE_TRACKER', 'ISSUE_TRACKER_STATUS', 'EXCLUDE_FILE', 'ISSUE_TRACKED_FIXED_JDKS'):
            self.assertNotIn(field, params)

    def test_passing_all_platforms_removes_the_whole_line(self):
        self.assertNotIn('t/AllLinux.java', self.final)
        self.assertNotIn('t/Single.java', self.final)

    def test_one_failing_platform_keeps_the_exclusion(self):
        """linux-all cannot be removed unless every linux platform passed."""
        self.assertIn('t/OneFails.java', self.final)

    def test_open_issue_is_untouched(self):
        self.assertIn('t/StillOpen.java', self.final)

    def test_aborted_grinder_is_reported_and_keeps_the_exclusion(self):
        self.assertIn('aborted', self.run_.description)
        self.assertIn('t/Aborted.java', self.final)

    def test_summary_counts(self):
        self.assertTrue(self.run_.description.startswith('jdk21: '), self.run_.description)

    def test_change_is_committed_on_a_new_branch(self):
        self.assertEqual(self.ws.current_branch(), 'auto-unexclude-42')
        self.assertEqual(self.ws.git_log_subjects()[0], 'chore: remove exclusions for tests that now pass')

    def test_no_push_without_github_user_but_a_patch_is_archived(self):
        self.assertEqual(self.run_.pushes, [])
        self.assertEqual(self.run_.archived, ['unexclude-build-42.patch'])
        self.assertIn('No push (GITHUB_USER blank)', self.run_.description)


@requires_pipeline_tools
class TestMultipleTrackerEligibility(unittest.TestCase):
    """Every issue URL on a source exclusion must be checked and eligible."""

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.add_problemlist(
            MAIN_PL,
            f't/OneOpen.java {issue(31)},{issue(32)} linux-x64',
            f't/AllFixed.java {issue(33)},{issue(34)} linux-x64',
        )
        _closed(ws, 31, 33, 34)
        ws.fake_github_issue(32, 'open')
        cls.run_ = ws.run(params={'JDK_VERSIONS': '21'})
        cls.final = ws.read_problemlist(MAIN_PL)

    def test_only_exclusion_with_all_trackers_eligible_is_retested(self):
        self.assertEqual([test for _, test, _ in self.run_.launched_tests()], ['t/AllFixed.java'])

    def test_open_tracker_keeps_shared_exclusion(self):
        self.assertIn('t/OneOpen.java', self.final)
        self.assertNotIn('t/AllFixed.java', self.final)


@requires_pipeline_tools
class TestMultipleTrackersRespectMaxFixed(unittest.TestCase):
    """An early stop leaves unqueried trackers ineligible."""

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.add_problemlist(
            MAIN_PL,
            f't/PartiallyChecked.java {issue(35)},{issue(36)} linux-x64',
        )
        _closed(ws, 35, 36)
        cls.run_ = ws.run(params={'JDK_VERSIONS': '21', 'MAX_FIXED': '1'})

    def test_unchecked_tracker_prevents_grinder_run(self):
        self.assertEqual(self.run_.launched, [])

    def test_unchecked_tracker_keeps_source_exclusion(self):
        self.assertIn('t/PartiallyChecked.java', self.ws.read_problemlist(MAIN_PL))


+@requires_pipeline_tools
class TestSameBasenameProblemLists(unittest.TestCase):
    """
    The main, alpine and vendors/* directories each have a ProblemList_openjdk21.txt.
    A pass must only unexclude the line in the file it came from (EXCLUDE_FILE).
    """

    ALPINE = 'openjdk/excludes/alpine/ProblemList_openjdk21.txt'
    VENDOR = 'openjdk/excludes/vendors/eclipse/ProblemList_openjdk21.txt'

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.add_problemlist(MAIN_PL, pl('t/Same.java', 10, 'linux-x64'))     # open: must survive
        ws.add_problemlist(cls.ALPINE, pl('t/Same.java', 11, 'linux-x64'))  # closed + passes
        ws.add_problemlist(cls.VENDOR, pl('t/Same.java', 12, 'linux-x64'))  # closed + passes
        ws.fake_github_issue(10, 'open')
        _closed(ws, 11, 12)
        cls.run_ = ws.run(params={'JDK_IMPL': 'eclipse'})

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)

    def test_each_closed_file_is_retested_separately(self):
        self.assertEqual(len(self.run_.launched), 2)
        keys = sorted(self.run_.env['PASSING_KEYS'].splitlines())
        self.assertEqual(keys, sorted([
            f'jdk21|x86-64_alpine-linux|t/Same.java|{self.ALPINE}',
            f'jdk21|x86-64_linux|t/Same.java|{self.VENDOR}',
        ]))

    def test_only_the_files_that_passed_are_edited(self):
        self.assertNotIn('t/Same.java', self.ws.read_problemlist(self.ALPINE))
        self.assertNotIn('t/Same.java', self.ws.read_problemlist(self.VENDOR))

    def test_main_file_with_an_open_issue_is_untouched(self):
        """Regression: without EXCLUDE_FILE the remover edited the main file."""
        self.assertIn('t/Same.java', self.ws.read_problemlist(MAIN_PL))


@requires_pipeline_tools
class TestVendorDirectoriesNeedJdkImpl(unittest.TestCase):
    """vendors/<JDK_IMPL> is only scanned when JDK_IMPL names it."""

    VENDOR = 'openjdk/excludes/vendors/eclipse/ProblemList_openjdk21.txt'

    @classmethod
    def setUpClass(cls):
        def run(params):
            ws = PipelineWorkspace(cls)
            ws.add_problemlist(MAIN_PL, pl('t/Main.java', 1, 'linux-x64'))
            ws.add_problemlist(cls.VENDOR, pl('t/Vendor.java', 2, 'linux-x64'))
            _closed(ws, 1, 2)
            return ws.run(params=params)
        cls.without = run({})
        cls.with_impl = run({'JDK_IMPL': 'eclipse'})

    def test_vendor_file_ignored_by_default(self):
        self.assertEqual([t for _, t, _ in self.without.launched_tests()], ['t/Main.java'])

    def test_vendor_file_scanned_when_selected(self):
        self.assertEqual([t for _, t, _ in self.with_impl.launched_tests()], ['t/Main.java', 't/Vendor.java'])


@requires_pipeline_tools
class TestPlatformExpansionEndToEnd(unittest.TestCase):
    """What ProblemList platform tokens become in Grinder launches."""

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist(
            MAIN_PL,
            pl('t/Generic.java', 1, 'generic-all'),
            pl('t/Mixed.java', 2, 'macosx-all,linux-ppc64le'),
            pl('t/Solaris.java', 3, 'solaris-sparcv9'),
            pl('t/Windows.java', 4, 'windows-all'),
            pl('t/Aix.java', 5, 'aix-all'),
        )
        _closed(ws, 1, 2, 3, 4, 5)
        cls.run_ = ws.run()

    def test_generic_all_is_nine_platforms(self):
        self.assertEqual(len(self.run_.platforms_for('t/Generic.java')), 9)

    def test_comma_separated_tokens_are_each_expanded(self):
        self.assertEqual(self.run_.platforms_for('t/Mixed.java'),
                         ['aarch64_mac', 'ppc64le_linux', 'x86-64_mac'])

    def test_a_platform_without_a_supported_platforms_category_is_not_run(self):
        self.assertEqual(self.run_.platforms_for('t/Solaris.java'), [])

    def test_windows_and_aix(self):
        self.assertEqual(self.run_.platforms_for('t/Windows.java'), ['aarch64_windows', 'x86-64_windows'])
        self.assertEqual(self.run_.platforms_for('t/Aix.java'), ['ppc64_aix'])

    def test_a_platform_the_remover_does_not_know_never_blocks_the_run(self):
        self.assertIsNone(self.run_.failure)


@requires_pipeline_tools
class TestPlatformLabelsAndCloudProvider(unittest.TestCase):
    """LABEL_ADDITION and CLOUD_PROVIDER come from default.json, per platform."""

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist(
            MAIN_PL,
            pl('t/Aix.java', 1, 'aix-all'),             # label only
            pl('t/Linux.java', 2, 'linux-x64'),         # cloud provider only
            pl('t/Unlisted.java', 3, 'linux-aarch64'),  # in neither section
        )
        _closed(ws, 1, 2, 3)
        cls.run_ = ws.run()

    def _params(self, test):
        return next(j['params'] for j in self.run_.launched if j['params']['CUSTOM_TARGET'] == test)

    def test_platform_with_a_label_gets_label_addition(self):
        self.assertEqual(self._params('t/Aix.java')['LABEL_ADDITION'], 'sw.os.aix.test')

    def test_platform_with_a_cloud_provider_gets_it(self):
        self.assertEqual(self._params('t/Linux.java')['CLOUD_PROVIDER'], 'azure')

    def test_only_listed_settings_are_passed(self):
        self.assertNotIn('CLOUD_PROVIDER', self._params('t/Aix.java'))
        self.assertNotIn('LABEL_ADDITION', self._params('t/Linux.java'))

    def test_unlisted_platform_gets_neither(self):
        params = self._params('t/Unlisted.java')
        self.assertNotIn('LABEL_ADDITION', params)
        self.assertNotIn('CLOUD_PROVIDER', params)

    def test_label_is_never_set(self):
        for job in self.run_.launched:
            self.assertNotIn('LABEL', job['params'])


@requires_pipeline_tools
class TestPlatformConfigErrors(unittest.TestCase):
    """A missing or unparseable default.json stops the run before anything is launched."""

    def _run(self, config=None, remove=False):
        ws = PipelineWorkspace(self)
        ws.add_problemlist(MAIN_PL, pl('t/Any.java', 1, 'linux-x64'))
        _closed(ws, 1)
        if remove:
            ws.remove_platform_config()
        else:
            ws.set_platform_config(config)
        return ws.run()

    def test_missing_file_is_an_error(self):
        run = self._run(remove=True)
        self.assertIn('Platform test config not found', run.failure)
        self.assertIn(PLATFORM_CONFIG_PATH, run.failure)
        self.assertEqual(run.launched, [])

    def test_invalid_json_is_an_error(self):
        run = self._run('{ this is not json')
        self.assertIn('Cannot parse platform test config', run.failure)
        self.assertEqual(run.launched, [])

    def test_wrong_top_level_type_is_an_error(self):
        run = self._run({'PLATFORM_ADDITIONAL_TEST_LABELS': {}})
        self.assertIn('must be a non-empty JSON array', run.failure)
        self.assertEqual(run.launched, [])

    def test_empty_array_is_an_error(self):
        run = self._run([])
        self.assertIn('must be a non-empty JSON array', run.failure)


@requires_pipeline_tools
class TestRealPlatformConfig(unittest.TestCase):
    """The default.json in this repository is accepted and its values are passed on."""

    @classmethod
    def setUpClass(cls):
        text = (REPO_ROOT / PLATFORM_CONFIG_PATH).read_text(encoding='utf-8')
        cls.config = json.loads(text)[0]
        ws = PipelineWorkspace(cls)
        ws.set_platform_config(text)
        ws.add_problemlist(MAIN_PL,
                           pl('t/Aix.java', 1, 'aix-all'),
                           pl('t/Linux.java', 2, 'linux-x64'))
        _closed(ws, 1, 2)
        cls.run_ = ws.run()

    def test_run_completes(self):
        self.assertIsNone(self.run_.failure)

    def test_values_come_from_the_file(self):
        by_test = {j['params']['CUSTOM_TARGET']: j['params'] for j in self.run_.launched}
        self.assertEqual(by_test['t/Aix.java']['LABEL_ADDITION'],
                         self.config['PLATFORM_ADDITIONAL_TEST_LABELS']['ppc64_aix'])
        self.assertEqual(by_test['t/Linux.java']['CLOUD_PROVIDER'],
                         self.config['PLATFORM_ADDITIONAL_TEST_PARAMS']['x86-64_linux']['CLOUD_PROVIDER'])


@requires_pipeline_tools
class TestSupportedPlatforms(unittest.TestCase):
    """A test is not run where its JDK version is not supported (Adoptium supported platforms)."""

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.set_supported_platforms(supported_platforms_data(
            unsupported={
                'Linux (s390x)': ['8', '11'],
                'macOS (Apple Silicon)': ['8'],
                'Windows (aarch64)': ['8', '11', '17', '25', '27'],
            },
            # Two distros that disagree about aarch64 Linux JDK 11: one is enough.
            only={'Linux (ARM 64-bit)': {'8': [True, True], '11': [False, True],
                                         '17': [True, True], '21': [True, True],
                                         '25': [False, False]}},
        ))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk11.txt',
                           pl('t/Eleven.java', 1, 'linux-all'))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk8.txt',
                           pl('t/Mac.java', 2, 'macosx-all'))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk25.txt',
                           pl('t/TwentyFive.java', 3, 'linux-aarch64,windows-all'))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk26.txt',
                           pl('t/TwentySix.java', 4, 'linux-x64,linux-s390x'))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk21.txt',
                           pl('t/Solaris.java', 5, 'solaris-sparcv9'))
        _closed(ws, 1, 2, 3, 4, 5)
        cls.run_ = ws.run(params={'GITHUB_USER': 'octocat'})
        # The PR description is only produced when something is unexcluded (t/TwentySix.java).
        cls.pr_body = '\n'.join(e for e in cls.run_.echoes if 'SUGGESTED PR DESCRIPTION' in e)

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)
        self.assertTrue(self.pr_body)

    def test_unsupported_platform_is_not_run(self):
        self.assertEqual(self.run_.platforms_for('t/Eleven.java'),
                         ['aarch64_linux', 'ppc64le_linux', 'x86-64_linux'])

    def test_supported_if_any_distro_supports_it(self):
        self.assertIn('aarch64_linux', self.run_.platforms_for('t/Eleven.java'))

    def test_a_platform_is_skipped_only_for_the_versions_it_lacks(self):
        # JDK 8 is not supported on macOS (Apple Silicon), only on macOS (x64).
        self.assertEqual(self.run_.platforms_for('t/Mac.java'), ['x86-64_mac'])

    def test_unsupported_in_every_distro_is_skipped(self):
        # aarch64 Linux 25 is false in both distros; windows-aarch64 has only 21.
        self.assertEqual(self.run_.platforms_for('t/TwentyFive.java'), ['x86-64_windows'])

    def test_a_jdk_missing_from_the_data_uses_the_highest_listed(self):
        # JDK 26 is not in the data; the highest is 27, which s390x supports.
        self.assertEqual(self.run_.platforms_for('t/TwentySix.java'), ['s390x_linux', 'x86-64_linux'])

    def test_a_platform_without_a_category_is_skipped_with_a_message(self):
        self.assertEqual(self.run_.platforms_for('t/Solaris.java'), [])
        self.assertIn('Not run: t/Solaris.java (JDK 21) on sparcv9_solaris. '
                      'sparcv9_solaris has no category in the supported platforms at '
                      'https://adoptium.net/en-GB/supported-platforms, so it cannot be '
                      'confirmed that JDK 21 is supported there.', self.pr_body)

    def test_skipped_combinations_are_listed_with_a_message(self):
        self.assertIn('Not run: t/Eleven.java (JDK 11) on s390x_linux', self.pr_body)
        self.assertIn('JDK 11 is not supported on Linux (s390x)', self.pr_body)
        self.assertIn('https://adoptium.net/en-GB/supported-platforms', self.pr_body)

    def test_a_supported_combination_is_not_listed(self):
        self.assertNotIn('t/Eleven.java (JDK 11) on x86-64_linux', self.pr_body)

    def test_heading_does_not_say_not_found_in_upstream_repos(self):
        self.assertIn('### Tests skipped', self.pr_body)
        self.assertNotIn('not found in upstream OpenJDK repos', self.pr_body)

    def test_the_data_is_fetched_once(self):
        self.assertEqual(len(self.run_.platform_fetches), 1)
        self.assertIn('adoptium/adoptium.net', self.run_.platform_fetches[0])


@requires_pipeline_tools
class TestSupportedPlatformsMissingJdkMessage(unittest.TestCase):
    """The skip message says when the highest listed JDK version was used instead."""

    def test_message_mentions_the_version_used(self):
        ws = PipelineWorkspace(self)
        ws.set_supported_platforms(supported_platforms_data(
            unsupported={'Linux (s390x)': ['27']}))
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk30.txt',
                           pl('t/Future.java', 1, 'linux-s390x'),
                           pl('t/Passes.java', 2, 'linux-x64'))     # so a PR description is made
        _closed(ws, 1, 2)
        run = ws.run(params={'GITHUB_USER': 'octocat'})
        self.assertEqual(run.platforms_for('t/Future.java'), [])
        self.assertIn('JDK 30 is not listed there, so JDK 27, the highest listed, was used',
                      run.echo_text)


@requires_pipeline_tools
class TestSupportedPlatformsUnavailable(unittest.TestCase):
    """If the data cannot be fetched or understood, the run fails before anything is launched."""

    def _run(self, data):
        ws = PipelineWorkspace(self)
        ws.set_supported_platforms(data)
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk11.txt',
                           pl('t/Any.java', 1, 'linux-s390x'))
        _closed(ws, 1)
        return ws.run()

    def test_failed_download_is_an_error(self):
        run = self._run(None)
        self.assertIn('Supported platforms check failed: cannot fetch', run.failure)
        self.assertEqual(run.launched, [])

    def test_unparseable_data_is_an_error(self):
        run = self._run('{ not json')
        self.assertIn('Supported platforms check failed: cannot understand the data', run.failure)
        self.assertEqual(run.launched, [])

    def test_data_without_platforms_is_an_error(self):
        run = self._run({'platforms': []})
        self.assertIn('Supported platforms check failed: no platforms in the data', run.failure)
        self.assertEqual(run.launched, [])

    def test_the_failure_happens_before_issue_tracker_calls(self):
        ws = PipelineWorkspace(self)
        ws.set_supported_platforms(None)
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk11.txt',
                           pl('t/Any.java', 1, 'linux-s390x'))
        _closed(ws, 1)
        run = ws.run()
        self.assertTrue(run.failure)
        self.assertEqual(ws.auth_headers_sent(), [])
        self.assertEqual(run.probes, [])


@requires_pipeline_tools
class TestAlpine(unittest.TestCase):
    """
    Entries from openjdk/excludes/alpine run on the Alpine Grinder platforms and are
    checked against the Alpine Linux categories of the supported platforms.
    """

    ALPINE_17 = 'openjdk/excludes/alpine/ProblemList_openjdk17.txt'
    ALPINE_21 = 'openjdk/excludes/alpine/ProblemList_openjdk21.txt'

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.set_supported_platforms(supported_platforms_data(
            unsupported={'Alpine Linux (ARM 64-bit)': ['8', '11', '17'],
                         'Linux (x64)': ['17']}))     # ordinary Linux is not what decides alpine
        ws.add_problemlist(cls.ALPINE_17,
                           pl('t/Old.java', 1, 'linux-all'),
                           pl('t/Mac.java', 2, 'macosx-x64,linux-x64'),
                           pl('t/S390.java', 3, 'linux-s390x'))
        ws.add_problemlist(cls.ALPINE_21,
                           pl('t/New.java', 4, 'linux-all'),
                           pl('t/Generic.java', 5, 'generic-all'),
                           pl('t/Aarch64.java', 6, 'linux-aarch64'))
        ws.add_problemlist(MAIN_PL, pl('t/Main.java', 7, 'linux-x64'))
        _closed(ws, 1, 2, 3, 4, 5, 6, 7)
        cls.run_ = ws.run(params={'GITHUB_USER': 'octocat'})
        cls.pr_body = '\n'.join(e for e in cls.run_.echoes if 'SUGGESTED PR DESCRIPTION' in e)

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)
        self.assertTrue(self.pr_body)

    def test_alpine_entries_run_on_alpine_platforms(self):
        self.assertEqual(self.run_.platforms_for('t/New.java'),
                         ['aarch64_alpine-linux', 'x86-64_alpine-linux'])
        self.assertEqual(self.run_.platforms_for('t/Aarch64.java'), ['aarch64_alpine-linux'])

    def test_generic_all_in_an_alpine_file_is_the_two_alpine_platforms(self):
        self.assertEqual(self.run_.platforms_for('t/Generic.java'),
                         ['aarch64_alpine-linux', 'x86-64_alpine-linux'])

    def test_main_entries_still_run_on_ordinary_linux(self):
        self.assertEqual(self.run_.platforms_for('t/Main.java'), ['x86-64_linux'])

    def test_alpine_support_comes_from_the_alpine_categories(self):
        # JDK 17 is unsupported on Linux (x64) here but supported on Alpine (x64).
        self.assertEqual(self.run_.platforms_for('t/Old.java'), ['x86-64_alpine-linux'])
        self.assertIn('Not run: t/Old.java (JDK 17) on aarch64_alpine-linux. JDK 17 is not '
                      'supported on Alpine Linux (ARM 64-bit)', self.pr_body)

    def test_alpine_platform_is_the_grinder_platform_parameter(self):
        for job in self.run_.launched:
            if job['params']['CUSTOM_TARGET'] == 't/New.java':
                self.assertIn(job['params']['PLATFORM'], ('x86-64_alpine-linux', 'aarch64_alpine-linux'))

    def test_platforms_alpine_does_not_have_are_skipped_with_a_message(self):
        self.assertEqual(self.run_.platforms_for('t/S390.java'), [])
        self.assertIn('Not run: t/S390.java (JDK 17) on s390x_linux. It is excluded in an Alpine '
                      'ProblemList file, and Alpine Linux is only available on x86-64 and aarch64.',
                      self.pr_body)
        self.assertEqual(self.run_.platforms_for('t/Mac.java'), ['x86-64_alpine-linux'])
        self.assertIn('Not run: t/Mac.java (JDK 17) on x86-64_mac. It is excluded in an Alpine',
                      self.pr_body)

    def test_alpine_aarch64_that_the_data_does_not_support_does_not_block_unexclusion(self):
        # Alpine aarch64 has no JDK 17, so linux-all is removed on alpine x64 alone.
        self.assertNotIn('t/Old.java', self.ws.read_problemlist(self.ALPINE_17))

    def test_alpine_linux_all_needs_both_alpine_platforms_from_jdk_21(self):
        self.assertNotIn('t/New.java', self.ws.read_problemlist(self.ALPINE_21))


@requires_pipeline_tools
class TestMaxGrinders(unittest.TestCase):
    """MAX_GRINDERS caps jobs without splitting a test's platforms."""

    @classmethod
    def setUpClass(cls):
        def run(cap):
            ws = PipelineWorkspace(cls)
            ws.add_problemlist(MAIN_PL, *[pl(f't/L{n}.java', n, 'linux-all') for n in range(1, 7)])
            _closed(ws, *range(1, 7))
            return ws, ws.run(params={'MAX_GRINDERS': str(cap)}, default_result='FAILURE')
        cls.fits = run(100)
        cls.capped = run(10)
        cls.too_small = run(3)

    def test_everything_runs_when_under_the_cap(self):
        self.assertEqual(len(self.fits[1].launched), 24)
        self.assertNotIn('exceed MAX_GRINDERS', self.fits[1].echo_text)

    def test_cap_is_respected_and_warned_about(self):
        run = self.capped[1]
        self.assertLessEqual(len(run.launched), 10)
        self.assertIn('exceed MAX_GRINDERS (10)', run.echo_text)

    def test_every_selected_test_has_all_four_linux_platforms(self):
        run = self.capped[1]
        tests = {t for _, t, _ in run.launched_tests()}
        self.assertEqual(len(tests), 2)             # 10 // 4 whole tests
        for test in tests:
            self.assertEqual(len(run.platforms_for(test)), 4, test)

    def test_unselected_tests_are_listed(self):
        self.assertIn('Not selected this run', self.capped[1].echo_text)

    def test_cap_smaller_than_one_test_runs_nothing_and_says_why(self):
        run = self.too_small[1]
        self.assertEqual(run.launched, [])
        self.assertIn('can never be selected', run.echo_text)


@requires_pipeline_tools
class TestJdkVersionsFilter(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        for ver in (11, 17, 21):
            ws.add_problemlist(f'openjdk/excludes/ProblemList_openjdk{ver}.txt',
                               pl(f't/V{ver}.java', ver, 'linux-x64'))
        _closed(ws, 11, 17, 21)
        cls.run_ = ws.run(params={'JDK_VERSIONS': '17, 21'})      # note the space

    def test_only_listed_versions_run(self):
        self.assertEqual([v for v, _, _ in self.run_.launched_tests()], ['17', '21'])


@requires_pipeline_tools
class TestSkippedUrls(unittest.TestCase):
    """A URL that issue_status.py gives up on (rate limiting) must not fail the run."""

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist(MAIN_PL,
                           pl('t/Limited.java', 20, 'linux-x64'),
                           pl('t/Fine.java', 21, 'linux-x64'))
        # Retry-After far beyond the per-URL wait cap: skipped at once, no sleeping.
        ws.fake_http_error('https://api.github.com/repos/adoptium/aqa-tests/issues/20', 429,
                           {'Retry-After': '3600'})
        _closed(ws, 21)
        cls.run_ = ws.run()

    def test_pipeline_still_succeeds(self):
        self.assertIsNone(self.run_.failure)

    def test_the_rate_limited_test_is_skipped_the_other_still_runs(self):
        self.assertEqual([t for _, t, _ in self.run_.launched_tests()], ['t/Fine.java'])

    def test_skip_is_reported_in_the_stage_1_log(self):
        stderr = '\n'.join(s['err'] for s in self.run_.shell)
        self.assertIn('1 issue tracker URL(s) were skipped', stderr)
        self.assertIn('issues/20', stderr)


@requires_pipeline_tools
class TestUnreachableIssueFailsStage1(unittest.TestCase):
    """Any other tracker error is still fatal."""

    def test_unknown_issue_url_fails_the_stage(self):
        ws = PipelineWorkspace(self)
        ws.add_problemlist(MAIN_PL, pl('t/Gone.java', 30, 'linux-x64'))   # never faked: 404
        run = ws.run()
        self.assertIsNotNone(run.failure)
        self.assertEqual(run.launched, [])


@requires_pipeline_tools
class TestMaxFixed(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist(MAIN_PL, *[pl(f't/F{n}.java', n, 'linux-x64') for n in range(1, 9)])
        _closed(ws, *range(1, 9))
        cls.run_ = ws.run(params={'MAX_FIXED': '2'})

    def test_flag_is_passed_to_issue_status(self):
        self.assertEqual(self.run_.env['S1_MAX_FIXED_ARG'], '--max-fixed 2')

    def test_stops_after_the_requested_number_of_fixed_issues(self):
        self.assertEqual(len(self.run_.launched), 2)


@requires_pipeline_tools
class TestIssueTrackerCredentials(unittest.TestCase):
    """Stage 1 gives issue_status.py its credentials by environment, never by argument."""

    @classmethod
    def setUpClass(cls):
        cls.ws = PipelineWorkspace(cls)
        cls.ws.add_problemlist(MAIN_PL, pl('t/A.java', 1, 'linux-x64'))
        _closed(cls.ws, 1)
        cls.run_ = cls.ws.run()
        stage1 = [s['script'] for s in cls.run_.shell if 'issue_status.py' in s['script']]
        cls.stage1_script = stage1[-1]

    def test_stage_1_command_line_has_no_credentials(self):
        self.assertNotIn('--github-token', self.stage1_script)
        self.assertNotIn('--github-user', self.stage1_script)
        self.assertNotIn('test-token', self.stage1_script)

    def test_issue_status_still_receives_the_token(self):
        # "dGVzdGVyOnRlc3QtdG9rZW4=" is base64("tester:test-token"): the user from
        # AQA_GITHUB_USER and the token from the credential binding.
        headers = self.ws.auth_headers_sent()
        self.assertTrue(headers)
        self.assertEqual(set(headers), {'Basic dGVzdGVyOnRlc3QtdG9rZW4='})

    def test_the_token_is_not_left_in_the_environment(self):
        self.assertNotIn('AQA_ISSUE_TRACKER_GITHUB_TOKEN', self.run_.env)

    def test_the_user_comes_from_the_job_parameter(self):
        self.assertEqual(self.run_.env['AQA_ISSUE_TRACKER_GITHUB_USER'], 'tester')


@requires_pipeline_tools
class TestFixedJdkFilter(unittest.TestCase):
    """bugs.openjdk.org 'Unexclude for JDK: 22+' must not retest older JDKs."""

    BUG = 'https://bugs.openjdk.org/browse/JDK-8000042'

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk21.txt', f't/Old.java {cls.BUG} linux-x64')
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk25.txt', f't/New.java {cls.BUG} linux-x64')
        ws.http['https://bugs.openjdk.java.net/rest/api/latest/issue/JDK-8000042'] = {
            'key': 'JDK-8000042',
            'fields': {
                'status': {'name': 'Closed'},
                'resolution': {'name': 'Fixed'},
                'issuelinks': [],
                'comment': {'comments': [{
                    'author': {'name': 'dukebot'},
                    'body': 'Changeset\nURL: https://git.openjdk.org/jdk/commit/abc123',
                }]},
            },
        }
        ws.http['https://github.com/openjdk/jdk/branch_commits/abc123'] = 'text:<li><a>x</a>>jdk-22+5<</li>'
        cls.run_ = ws.run()

    def test_jdk_before_the_fix_is_not_retested(self):
        self.assertEqual([(v, t) for v, t, _ in self.run_.launched_tests()], [('25', 't/New.java')])


@requires_pipeline_tools
class TestTargetResolutionEndToEnd(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        ws.add_problemlist('openjdk/excludes/ProblemList_openjdk8.txt', pl('a/Lang.java', 1, 'linux-x64'))
        ws.add_problemlist(MAIN_PL,
                           pl('a/Found.java', 2, 'linux-x64'),
                           pl('a/Missing.java', 3, 'linux-x64'))
        _closed(ws, 1, 2, 3)
        cls.run_ = ws.run(existing_contains=['langtools/test/a/Lang.java', 'a/Found.java'])

    def test_target_follows_where_the_file_was_found(self):
        targets = {j['params']['CUSTOM_TARGET']: j['params']['TARGET'] for j in self.run_.launched}
        self.assertEqual(targets, {'a/Lang.java': 'langtools_custom', 'a/Found.java': 'jdk_custom'})

    def test_a_test_that_cannot_be_located_is_not_run(self):
        self.assertNotIn('a/Missing.java', {t for _, t, _ in self.run_.launched_tests()})

    def test_the_skipped_test_is_named_in_the_pr_description(self):
        self.assertIn('Tests skipped', self.run_.echo_text)
        self.assertIn('a/Missing.java', self.run_.echo_text)


@requires_pipeline_tools
class TestPublishing(unittest.TestCase):
    """Stage 4: push, failed push, and nothing to push."""

    @classmethod
    def setUpClass(cls):
        def make():
            ws = PipelineWorkspace(cls)
            ws.add_problemlist(MAIN_PL, pl('t/Pass.java', 1, 'linux-x64'))
            _closed(ws, 1)
            return ws
        cls.pushed_ws = make()
        cls.pushed = cls.pushed_ws.run(params={'GITHUB_USER': 'octocat'})
        cls.failed_ws = make()
        cls.failed = cls.failed_ws.run(params={'GITHUB_USER': 'octocat'}, push_fails=True)

        none_ws = cls.none_ws = PipelineWorkspace(cls)
        none_ws.add_problemlist(MAIN_PL, pl('t/Fail.java', 2, 'linux-x64'),
                                pl('t/Abort.java', 3, 'linux-x64'), pl('t/Err.java', 4, 'linux-x64'))
        _closed(none_ws, 2, 3, 4)
        cls.none = none_ws.run(job_results={
            'jdk21|x86-64_linux|t/Fail.java': 'FAILURE',
            'jdk21|x86-64_linux|t/Abort.java': 'ABORTED',
            'jdk21|x86-64_linux|t/Err.java': 'THROW',
        })

    def test_successful_push_targets_the_auto_unexclude_branch(self):
        self.assertEqual(len(self.pushed.pushes), 1)
        self.assertIn('HEAD:refs/heads/"$S4_BRANCH"', self.pushed.pushes[0])
        self.assertEqual(self.pushed.env['S4_BRANCH'], 'auto-unexclude-42')

    def test_token_is_not_in_the_push_command_or_url(self):
        push = self.pushed.pushes[0]
        self.assertNotIn('test-token', push)
        self.assertNotIn('GH_TOKEN', push)
        self.assertNotIn('x-access-token:', push)     # no "user:password@" in the URL
        self.assertIn('https://x-access-token@github.com/', push)

    def test_git_is_given_the_token_through_an_askpass_helper(self):
        seen = self.pushed.push_env[0]
        self.assertTrue(seen['exists'])
        self.assertTrue(seen['executable'])
        self.assertTrue(seen['tokenInEnv'])
        self.assertEqual(seen['output'], 'test-token')

    def test_the_askpass_helper_holds_no_secret(self):
        self.assertFalse(self.pushed.push_env[0]['helperHasToken'])

    def test_the_askpass_helper_is_removed_after_the_push(self):
        self.assertFalse((self.pushed_ws.ws / 'aqa-askpass.sh').exists())

    def test_the_askpass_helper_is_removed_even_if_the_push_fails(self):
        self.assertFalse((self.failed_ws.ws / 'aqa-askpass.sh').exists())

    def test_the_token_is_not_left_in_the_environment(self):
        self.assertNotIn('GH_TOKEN', self.pushed.env)

    def test_successful_push_links_to_the_pr_page(self):
        self.assertIn('compare/master...auto-unexclude-42', self.pushed.description)
        self.assertIsNone(self.pushed.build_result)
        self.assertEqual(self.pushed.archived, [])

    def test_failed_push_marks_the_build_unstable_and_archives_a_patch(self):
        self.assertEqual(self.failed.build_result, 'UNSTABLE')
        self.assertEqual(self.failed.archived, ['unexclude-build-42.patch'])
        self.assertIn('Push failed', self.failed.description)

    def test_the_line_is_removed_even_if_the_push_fails(self):
        self.assertNotIn('t/Pass.java', self.failed_ws.read_problemlist(MAIN_PL))

    def test_nothing_passing_means_no_branch_and_no_push(self):
        self.assertEqual(self.none.pushes, [])
        self.assertEqual(self.none.archived, [])
        self.assertEqual(self.none_ws.current_branch(), 'master')
        self.assertEqual(self.none_ws.git_log_subjects(), ['baseline'])

    def test_failure_abort_and_error_are_not_passes(self):
        self.assertEqual(self.none.env['PASSING_KEYS'], '')
        self.assertIn('0 test(s) now passing (of 3 retested)', self.none.description)

    def test_aborted_is_called_out_in_the_summary(self):
        self.assertIn('1 aborted', self.none.description)

    def test_no_exclusions_are_removed_when_nothing_passes(self):
        text = self.none_ws.read_problemlist(MAIN_PL)
        for test in ('t/Fail.java', 't/Abort.java', 't/Err.java'):
            self.assertIn(test, text)


@requires_pipeline_tools
class TestWorksOnlyInTheScmCheckout(unittest.TestCase):
    """
    The pipeline must do everything in the SCM checkout: no second clone, no
    fetch or reset of anything, no aqa-tests sub-directory.
    """

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.add_problemlist(MAIN_PL, pl('t/Pass.java', 1, 'linux-x64'))
        _closed(ws, 1)
        cls.run_ = ws.run(params={'GITHUB_USER': 'octocat'})

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)

    def test_no_shell_step_clones_fetches_or_resets(self):
        scripts = [s['script'] for s in self.run_.shell] + self.run_.pushes
        self.assertTrue(scripts)
        for script in scripts:
            for forbidden in ('git clone', ' fetch', 'reset --hard'):
                self.assertNotIn(forbidden, script)

    def test_no_shell_step_uses_a_second_clone_directory(self):
        for step in self.run_.shell:
            self.assertNotIn('aqa-tests/', step['script'])
        self.assertFalse((self.ws.ws / 'aqa-tests').exists())

    def test_the_problemlist_edited_is_the_one_in_the_checkout(self):
        self.assertNotIn('t/Pass.java', self.ws.read_problemlist(MAIN_PL))

    def test_only_problemlist_files_are_committed(self):
        files = self.ws._git('show', '--name-only', '--format=', 'HEAD').split()
        self.assertEqual(files, [MAIN_PL])


@requires_pipeline_tools
class TestPushTargetComesFromTheScmCheckout(unittest.TestCase):
    """The branch goes to the repository the job was checked out from."""

    @classmethod
    def setUpClass(cls):
        def run(origin, params=None, env=None):
            ws = PipelineWorkspace(cls)
            ws.origin_url = origin
            ws.add_problemlist(MAIN_PL, pl('t/Pass.java', 1, 'linux-x64'))
            _closed(ws, 1)
            return ws.run(params={'GITHUB_USER': 'octocat', **(params or {})}, env=env)

        cls.https = run('https://github.com/adoptium/aqa-tests.git')
        cls.fork = run('https://github.com/someone/aqa-tests-fork')
        cls.ssh = run('git@github.com:someone/aqa-tests.git')
        cls.ssh_url = run('ssh://git@github.com/someone/aqa-tests.git')
        cls.with_creds = run('https://user:secret@github.com/someone/aqa-tests.git/')
        cls.not_github = run('https://gitlab.example.com/someone/aqa-tests.git')
        cls.no_origin = run('')
        cls.release = run('https://github.com/someone/aqa-tests.git', env={'BRANCH_NAME': 'release'})
        cls.pr_build = run('https://github.com/someone/aqa-tests.git',
                           env={'BRANCH_NAME': 'PR-7', 'CHANGE_TARGET': 'main'})
        cls.git_branch = run('https://github.com/someone/aqa-tests.git',
                             env={'GIT_BRANCH': 'origin/feature/x'})

    def test_https_origin(self):
        self.assertEqual(self.https.env['S4_REPO'], 'adoptium/aqa-tests')
        self.assertIn('https://github.com/adoptium/aqa-tests/compare/master...auto-unexclude-42',
                      self.https.description)

    def test_a_fork_is_pushed_to_the_fork(self):
        self.assertEqual(self.fork.env['S4_REPO'], 'someone/aqa-tests-fork')
        self.assertIn('https://github.com/someone/aqa-tests-fork/compare/', self.fork.description)

    def test_scp_style_ssh_origin(self):
        self.assertEqual(self.ssh.env['S4_REPO'], 'someone/aqa-tests')

    def test_ssh_url_origin(self):
        self.assertEqual(self.ssh_url.env['S4_REPO'], 'someone/aqa-tests')

    def test_credentials_in_origin_are_dropped(self):
        self.assertEqual(self.with_creds.env['S4_REPO'], 'someone/aqa-tests')
        self.assertNotIn('secret', self.with_creds.description)
        self.assertNotIn('secret', self.with_creds.pushes[0])
        self.assertNotIn('secret', self.with_creds.echo_text)

    def test_push_uses_the_token_free_url_of_the_derived_repo(self):
        self.assertIn('https://x-access-token@github.com/$S4_REPO.git', self.fork.pushes[0])

    def test_a_non_github_origin_is_not_pushed_to(self):
        self.assertEqual(self.not_github.pushes, [])
        self.assertEqual(self.not_github.build_result, 'UNSTABLE')
        self.assertEqual(self.not_github.archived, ['unexclude-build-42.patch'])
        self.assertIn('not a GitHub repository', self.not_github.description)

    def test_no_origin_is_not_pushed_to(self):
        self.assertEqual(self.no_origin.pushes, [])
        self.assertEqual(self.no_origin.archived, ['unexclude-build-42.patch'])

    def test_base_branch_defaults_to_master(self):
        self.assertIn('compare/master...', self.https.description)

    def test_base_branch_is_the_branch_the_job_runs_from(self):
        self.assertIn('compare/release...auto-unexclude-42', self.release.description)

    def test_a_pr_build_compares_against_its_target_branch(self):
        self.assertIn('compare/main...auto-unexclude-42', self.pr_build.description)

    def test_git_branch_loses_its_origin_prefix(self):
        self.assertIn('compare/feature/x...auto-unexclude-42', self.git_branch.description)


@requires_pipeline_tools
class TestPatchFallback(unittest.TestCase):
    """With no push, the patch is made from the SCM checkout and the steps say so."""

    @classmethod
    def setUpClass(cls):
        ws = cls.ws = PipelineWorkspace(cls)
        ws.origin_url = 'https://github.com/someone/aqa-tests.git'
        ws.add_problemlist(MAIN_PL, pl('t/Pass.java', 1, 'linux-x64'))
        _closed(ws, 1)
        cls.run_ = ws.run(env={'BRANCH_NAME': 'release'})

    def test_the_patch_is_written_in_the_workspace(self):
        self.assertTrue((self.ws.ws / 'unexclude-build-42.patch').exists())

    def test_manual_steps_name_the_scm_repository_and_branch(self):
        steps = next(e for e in self.run_.echoes if e.startswith('Manual steps'))
        self.assertIn('git clone https://github.com/someone/aqa-tests.git', steps)
        self.assertIn('cd aqa-tests ', steps)
        self.assertIn('origin/release', steps)

    def test_the_patch_may_not_apply_warning_is_shown(self):
        self.assertIn('may not apply cleanly', self.run_.echo_text)


@requires_pipeline_tools
class TestFixedJdksTokens(unittest.TestCase):
    """
    'Fixed. Action: Unexclude for JDK: 17,22+' must retest exactly the JDKs it covers:
    17 exactly, and 22 or later. Driven through the real BugsOpenJdkHandler.
    """

    BUG = 'https://bugs.openjdk.org/browse/JDK-8000100'
    API = 'https://bugs.openjdk.java.net/rest/api/latest/issue/JDK-8000100'
    VERSIONS = (8, 11, 17, 21, 22, 25)

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        for ver in cls.VERSIONS:
            ws.add_problemlist(f'openjdk/excludes/ProblemList_openjdk{ver}.txt',
                               f't/V{ver}.java {cls.BUG} linux-x64')
        ws.http[cls.API] = {
            'key': 'JDK-8000100',
            'fields': {
                'status': {'name': 'Closed'},
                'resolution': {'name': 'Fixed'},
                'issuelinks': [],
                'comment': {'comments': [
                    {'author': {'name': 'dukebot'}, 'body': 'URL: https://git.openjdk.org/jdk/commit/aaa111'},
                    {'author': {'name': 'dukebot'}, 'body': 'URL: https://git.openjdk.org/jdk17u/commit/bbb222'},
                ]},
            },
        }
        ws.http['https://github.com/openjdk/jdk/branch_commits/aaa111'] = 'text:<li>>jdk-22+10<</li>'
        cls.run_ = ws.run()

    def test_pipeline_completes(self):
        self.assertIsNone(self.run_.failure)

    def test_exact_token_and_plus_token(self):
        retested = sorted(int(v) for v, _, _ in self.run_.launched_tests())
        self.assertEqual(retested, [17, 22, 25])        # not 8, 11, 21

    def test_jdks_the_fix_does_not_cover_are_not_retested(self):
        retested = {int(v) for v, _, _ in self.run_.launched_tests()}
        self.assertTrue(retested.isdisjoint({8, 11, 21}))


@requires_pipeline_tools
class TestSummaryAcrossJdks(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        ws = PipelineWorkspace(cls)
        for ver in (25, 11, 17):                           # deliberately not in order
            ws.add_problemlist(f'openjdk/excludes/ProblemList_openjdk{ver}.txt',
                               pl(f't/S{ver}.java', ver, 'linux-x64'))
        _closed(ws, 11, 17, 25)
        cls.run_ = ws.run(job_results={'jdk25|x86-64_linux|t/S25.java': 'FAILURE'})

    def test_every_jdk_appears_sorted_even_with_no_passes(self):
        self.assertEqual(self.run_.description.split('<br>')[:3], [
            'jdk11: 1 test(s) now passing (of 1 retested)',
            'jdk17: 1 test(s) now passing (of 1 retested)',
            'jdk25: 0 test(s) now passing (of 1 retested)',
        ])

    def test_nothing_run_gives_the_fallback_text(self):
        ws = PipelineWorkspace(self)
        ws.add_problemlist(MAIN_PL, pl('t/Open.java', 1, 'linux-x64'))
        ws.fake_github_issue(1, 'open')
        run = ws.run()
        self.assertEqual(run.launched, [])
        self.assertIn('No tests passed on any platform in this run.', run.description)
