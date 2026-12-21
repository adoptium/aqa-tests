import os
from unittest import TestCase

from labeler_config import ConfigError, labels_for, load_config, parse_config, validate_pattern

CONFIG_PATH = os.path.join(os.path.dirname(__file__), '..', '..', '..', '.github', 'labeler.yml')
TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), '..', '..', '..', '.github', 'ISSUE_TEMPLATE', 'bug_report.md')

# Snapshot of the labels that exist in adoptium/aqa-tests (`gh label list -R adoptium/aqa-tests`).
REPO_LABELS = {
    'bug', 'duplicate', 'enhancement', 'help wanted', 'invalid', 'question', 'wontfix', 'docs', 'windows',
    'permissions', 'linux', 'missing file(s)', 'SIGSEGV', 'mac', 'good first issue', 'java8', 'java9',
    'java10', 'discussion', 'Reported/Fixed Upstream', 'arch:s390x', 'arch:x86-64', 'arch:ppc64le',
    'type:external', 'type:jck', 'type:openjdk', 'type:perf', 'type:system', 'type:functional', 'aix',
    'TSC-Agenda', 'JBS', 'test excluded', 'AQA', 'release triage', 'AQAvit Meeting', 'triage required',
    'exclude:permanent', 'failure:intermittent', 'exclude:temporary', 'canosp_w21', 'epic', 'Waiting on OP',
    'canosp_f21', 'solaris-sparc', 'alpine', 'canosp', 'java18', 'arch:armv7l', 'openforce', 'dependencies',
    'github_actions', 'gsoc', 'soc_24', "won't fix(upsteam)", 'soc_25', 'gsoc_25', 'python', 'JDK17',
    'JDK21', 'JDK8', 'JDK11', 'JDK25', 'JDK26', 'JDK27', 'testFailure',
}

TEMPLATE_BODY = (
    '**Failing Test Info**\n'
    'Test Name:  {test}\n'
    'Test Duration:  42 seconds\n'
    'Machine it fails on: some-node\n\n'
    '**Jenkins Test Job Info**\n'
    'Jenkins Test Job Name: {job}\n'
    'Jenkins Test Job URL: https://ci.adoptium.net/job/{job}/33/\n\n'
    '**Relevant Console Output (showing exceptions/errors/crashes)**\n'
    '```\n{console}\n```\n'
)


def report(test='Foo.java', job='Test_openjdk21_hs_extended.openjdk_x86-64_linux', console=''):
    return TEMPLATE_BODY.format(test=test, job=job, console=console)


class ConfigTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rules = load_config(CONFIG_PATH)

    def labels(self, title='', body='', comment=''):
        return labels_for(self.rules, title=title, body=body, comment=comment)


class TestConfigStructure(ConfigTestCase):
    def test_every_target_label_exists_in_repository(self):
        missing = {rule.label for rule in self.rules} - REPO_LABELS
        self.assertEqual(set(), missing)

    def test_all_planned_labels_are_configured(self):
        expected = {
            'testFailure', 'windows', 'linux', 'mac', 'aix', 'alpine',
            'arch:x86-64', 'arch:s390x', 'arch:ppc64le', 'arch:armv7l',
            'type:openjdk', 'type:functional', 'type:system', 'type:jck', 'type:perf', 'type:external',
        }
        self.assertEqual(expected, {rule.label for rule in self.rules})

    def test_jdk_labels_are_not_configured(self):
        self.assertEqual([], [rule.label for rule in self.rules if rule.label.startswith('JDK')])

    def test_obsolete_labels_are_never_applied(self):
        obsolete = {'java8', 'java9', 'java10', 'java18', 'solaris-sparc', 'canosp', 'AQA', 'SIGSEGV'}
        self.assertEqual(set(), obsolete & {rule.label for rule in self.rules})

    def test_labels_are_only_added_never_removed(self):
        self.assertEqual([], [rule.rule_id for rule in self.rules if rule.sync])


class TestStructuredReports(ConfigTestCase):
    """Issues created with the "Failing test report" template."""

    def test_issue_7782_windows_report(self):
        body = report('java/net/SocketOption/OptionsTest.java',
                      'Test_openjdk21_hs_extended.openjdk_x86-64_windows')
        found = self.labels('java/net/SocketOption/OptionsTest.java FAILED on Windows 11', body)
        self.assertEqual({'testFailure', 'windows', 'arch:x86-64', 'type:openjdk'}, set(found))

    def test_issue_8022_riscv_report(self):
        body = report('hotspot/jtreg/serviceability/sa/ClhsdbScanOops.java',
                      'Test_openjdk27_hs_extended.openjdk_riscv64_linux')
        found = self.labels('ClhsdbScanOops FAILED in Test_openjdk27_hs_extended.openjdk_riscv64_linux', body)
        self.assertEqual({'testFailure', 'linux', 'type:openjdk'}, set(found))

    def test_issue_6882_grinder_job_name_with_embedded_job(self):
        body = report('tools/javac/lambda/TestInvokeDynamic.java',
                      'Grinder (typically run in Test_openjdk8_hs_sanity.openjdk_arm_linux )')
        found = self.labels('tools/javac/lambda/TestInvokeDynamic.java FAILED in JDK8 on linux-arm', body)
        self.assertEqual({'testFailure', 'linux', 'arch:armv7l', 'type:openjdk'}, set(found))

    def test_issue_7920_template_with_free_form_title(self):
        body = report('hotspot_gc_0', 'Test_openjdk11_hs_extended.openjdk_x86-64_mac')
        found = self.labels('JDK11: hotspot_gc_0 appears to cause x64 Mac node failure', body)
        self.assertEqual({'testFailure', 'mac', 'arch:x86-64', 'type:openjdk'}, set(found))

    def test_template_body_alone_is_enough(self):
        self.assertIn('testFailure', self.labels('Something odd on a node', report()))

    def test_job_name_label_per_platform(self):
        cases = {
            'Test_openjdk8_hs_extended.openjdk_x86-64_windows_testList_0': {'windows', 'arch:x86-64', 'type:openjdk'},
            'Test_openjdk25_hs_extended.openjdk_x86-64_mac': {'mac', 'arch:x86-64', 'type:openjdk'},
            'Test_openjdk21_hs_sanity.openjdk_aarch64_alpine-linux': {'alpine', 'linux', 'type:openjdk'},
            'Test_openjdk11_hs_extended.openjdk_s390x_linux': {'linux', 'arch:s390x', 'type:openjdk'},
            'Test_openjdk17_hs_extended.openjdk_ppc64le_linux_testList_2': {'linux', 'arch:ppc64le', 'type:openjdk'},
            'Test_openjdk11_hs_extended.openjdk_ppc64_aix_testList_2': {'aix', 'type:openjdk'},
            'Test_openjdk25_hs_dev.functional_riscv64_linux': {'linux', 'type:functional'},
            'Test_openjdk17_hs_extended.system_x86-64_linux': {'linux', 'arch:x86-64', 'type:system'},
            'Test_openjdk8_hs_extended.perf_x86-64_mac': {'mac', 'arch:x86-64', 'type:perf'},
            'Test_openjdk17_hs_extended.external_x86-64_linux': {'linux', 'arch:x86-64', 'type:external'},
            'Test_openjdk21_hs_extended.jck_x86-64_linux': {'linux', 'arch:x86-64', 'type:jck'},
            'Test_openjdk8_hs_sanity.openjdk_arm_linux': {'linux', 'arch:armv7l', 'type:openjdk'},
        }
        for job, expected in cases.items():
            with self.subTest(job=job):
                found = set(self.labels('Foo.java FAILED in ' + job.split('_testList')[0], report(job=job)))
                self.assertEqual(expected | {'testFailure'}, found)

    def test_template_placeholder_job_name_adds_no_context_labels(self):
        for job in ('(Example: Test_openjdk8_hs_extended.openjdk_arm_linux_testList_0)',
                    'Test_openjdk8_hs_extended.openjdk_arm_linux_testList_0'):
            with self.subTest(job=job):
                found = self.labels('Foo.java FAILED on riscv64', report(job=job))
                self.assertEqual({'testFailure'}, set(found))

    def test_log_output_does_not_add_context_labels(self):
        console = 'C:\\windows\\system32 aix macOS alpine s390x jdk8 jdk25 arm32 sanity.perf'
        found = self.labels('Foo.java FAILED', report(job='Test_openjdk11_hs_extended.openjdk_s390x_linux',
                                                      console=console))
        self.assertEqual({'testFailure', 'linux', 'arch:s390x', 'type:openjdk'}, set(found))

    def test_context_labels_are_only_read_from_the_job_name_line(self):
        body = 'Test Name: x\nMachine it fails on: windows aix\n' + report(job='Test_openjdk8_hs_sanity.openjdk_x86-64_linux')
        found = self.labels('Foo.java FAILED', body)
        self.assertNotIn('windows', found)
        self.assertNotIn('aix', found)


class TestFreeFormReports(ConfigTestCase):
    """Older reports that do not use the template."""

    def test_failure_titles_are_testfailure(self):
        titles = [
            'vmTestbase/nsk/jvmti/IterateThroughHeap/callbacks/Callbacks.java fails on jdk25 + s39',
            'java/net/Socket/B8312065.java failing on some machines for JDK11 and 17',
            'jdk_net_0 randomly fail because BufferingSubscriberTest.java timeout on aarch64 platform',
            'extended.openjdk failure: java/rmi/registry/readTest/readTest.sh : unknown error?',
            'extended.openjdk jdk_tools windows jdk8 sun/tools/native2ascii/Native2AsciiTests.sh fails',
            'JShellHeapDumpTest fails consistently on Windows',
            'dacapo-lusearch-fix_0 fails intermittently',
            '`quarkus_test_0` in sanity.external is failing (Seen on jdk17u/linux/x64)',
            'hotspot_tier1_runtime CDS tests fail on Windows',
            'jdk_nio_0 and jdk_nio_1 FAILED in Test_openjdk18_hs_extended.openjdk_aarch64_linux',
            'Hotspot test failures on aix ppc64',
            'jdk25u Windows WIX tests fail with WIX v6',
            '[jdk8 linux-x64] : TestJlmRemoteMemoryNoAuth_1 fails on test-docker-ubuntu2004-x64-1',
        ]
        for title in titles:
            with self.subTest(title=title):
                self.assertIn('testFailure', self.labels(title))

    def test_jenkins_rerun_job_suffix_is_not_excluded(self):
        # The "rerun" exclusion is for titles about rerunning jobs, not for Jenkins `..._rerun` job names.
        title = 'UseCustomSocketFactory.java FAILED in Test_openjdk11_hs_extended.openjdk_arm_linux_rerun'
        found = self.labels(title)
        self.assertIn('testFailure', found)
        self.assertIn('linux', found)

    def test_excluded_platform_is_not_labeled(self):
        found = self.labels('Foo.java failed on jdk16 all platforms except windows')
        self.assertEqual({'testFailure'}, set(found))

    def test_title_context_labels(self):
        cases = {
            'JShellHeapDumpTest fails consistently on Windows': {'windows'},
            'jdk17+ tools/jlink/JLinkTest.java failed on window32, arm-linux': {'linux', 'arch:armv7l'},
            'java/lang/management/MemoryMXBean/LowMemoryTest2.sh Mac x64 test failure': {'mac', 'arch:x86-64'},
            'java/lang/String/concat/IntegerMinValue.java jdk21 failed on AIX': {'aix'},
            'jdk8 alpine x64 - tools/launcher/ExecutionEnvironment.java failed': {'alpine', 'arch:x86-64'},
            'JDK8 linux-arm Foo.java failed': {'linux', 'arch:armv7l'},
            'jdk25u Foo.java fails on s390x linux': {'arch:s390x', 'linux'},
            'JDK 17 Foo.java fails on ppc64le': {'arch:ppc64le'},
            'openjdk21 Foo.java fails': set(),
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                found = set(self.labels(title)) - {'testFailure'}
                self.assertEqual(expected, found)


class TestNegativeCases(ConfigTestCase):
    def test_enhancements_and_chores_are_not_testfailure(self):
        titles = [
            'Automate labeling of failing-test reports with testFailure',
            'Enhancement: arctic tests should fail fast when using wrong screen resolution',
            'Workflow cleanup-cherry-pick.yml fails with "Cannot delete this branch (HTTP 422)"',
            'Auto rerun FAILURE state test jobs in test pipeline',
            'Check build.xml files to ensure they fail fast when one of their targets fail',
            'Fail fast if JCK_GIT_REPO and JDK_VERSION has a mismatch',
            'Pre-built base images for external tests (reduce per-run build time and failures)',
            'parse_issues workflow is failing with \'openjdk/excludes/vendors\' is not a file',
            'EPIC: Provide AQA Test metrics per release',
            'trapme: tests failing when a testimage is not specified on a `CUSTOMIZED_SDK_URL`',
            'Update Contributing.md with steps for back-porting PR into release branch',
        ]
        for title in titles:
            with self.subTest(title=title):
                self.assertNotIn('testFailure', self.labels(title))

    def test_release_tracker_gets_no_failure_or_platform_labels(self):
        body = ('Pipeline URL: https://ci.adoptium.net/job/build-scripts/job/release-openjdk17-pipeline/128/\n'
                'Primary Platforms: aarch64_linux,aarch64_mac,x86-64_linux,x86-64_mac,x86-64_windows\n'
                '### Primary Tasks\n- [x] https://github.com/adoptium/aqa-tests/issues/7985\n')
        found = self.labels('November 2026 Release AQAvit Activities - JDK17', body)
        self.assertEqual([], found)

    def test_epic_body_is_ignored(self):
        body = 'This issue tracks per release metrics for windows linux aix mac, extended.openjdk and JDK21 runs.'
        self.assertEqual([], self.labels('EPIC: Provide AQA Test metrics per release', body))

    def test_words_that_merely_contain_a_label_name(self):
        for title in ('Machine learning on the macro level', 'Syntax of airbnb styles', 'Winston and Windowsill'):
            with self.subTest(title=title):
                self.assertEqual([], self.labels(title))

    def test_jdk_versions_are_never_labeled(self):
        for title in ('jdk8 Foo.java FAILED', 'JDK 17 Foo.java FAILED', 'jdk21u Foo.java FAILED', 'jdk18 Foo.java',
                      'JDK 80 something', 'jdk-1.8 thing', 'jdk118'):
            with self.subTest(title=title):
                self.assertEqual([], [x for x in self.labels(title) if x.startswith('JDK')])

    def test_workflow_failure_title_is_not_testfailure(self):
        self.assertNotIn('testFailure', self.labels('Workflow build FAILED on windows'))

    def test_failing_test_report_template_matches_testfailure(self):
        with open(TEMPLATE_PATH, encoding='utf-8') as f:
            template = f.read()
        self.assertIn('testFailure', self.labels(body=template))

    def test_bare_arm_is_not_armv7l(self):
        self.assertNotIn('arch:armv7l', self.labels('Foo.java FAILED on ARM macOS'))
        self.assertNotIn('arch:armv7l', self.labels('Foo.java FAILED on arm64 windows'))

    def test_empty_input(self):
        self.assertEqual([], self.labels())
        self.assertEqual([], self.labels(title=''))

    def test_comment_text_is_not_matched(self):
        self.assertEqual([], self.labels(comment='Foo.java FAILED on windows with jdk21'))


class TestEngine(TestCase):
    def test_validate_pattern_accepts_javascript_compatible_syntax(self):
        validate_pattern(r'(?<![A-Za-z0-9])(?:foo|bar)(?![A-Za-z0-9])')

    def test_validate_pattern_rejects_python_only_syntax(self):
        for pattern in ('(?i)foo', '(?i:foo)', '(?P<n>foo)', r'\Afoo', r'foo\Z', 'a++'):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ConfigError):
                    validate_pattern(pattern)

    def test_validate_pattern_rejects_invalid_regex(self):
        with self.assertRaises(ConfigError):
            validate_pattern('(unclosed')

    def test_parse_config_rejects_bad_documents(self):
        bad = [
            'labels: []',
            'version: v2\nlabels:\n  - label: a\n    matcher:\n      title: x',
            'version: v1',
            'version: v1\nlabels:\n  - matcher:\n      title: x',
            'version: v1\nlabels:\n  - label: a',
            'version: v1\nlabels:\n  - label: a\n    matcher:\n      files: x',
            'version: v1\nlabels:\n  - label: a\n    matcher:\n      nonsense: x',
            'version: v1\nlabels:\n  - label: a\n    sync: yes please\n    matcher:\n      title: x',
        ]
        for text in bad:
            with self.subTest(text=text):
                with self.assertRaises(ConfigError):
                    parse_config(text)

    def test_matchers_in_one_rule_are_ored_and_labels_deduplicated(self):
        rules = parse_config("version: v1\nlabels:\n  - label: a\n    matcher:\n      title: 'x'\n      body: 'y'\n"
                             "  - label: a\n    matcher:\n      title: 'x'\n")
        self.assertEqual(['a'], labels_for(rules, title='x', body='y'))
        self.assertEqual(['a'], labels_for(rules, title='', body='y'))
        self.assertEqual([], labels_for(rules, title='z', body='z'))
