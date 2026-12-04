"""
Support code for tests that run the REAL buildenv/jenkins/retestClosedIssues.groovy.

A PipelineWorkspace builds a throw-away Jenkins WORKSPACE:

    <root>/ws/                          the "SCM checkout" ($WORKSPACE), a real git repo
        scripts/disabled_tests/         the real scripts (issue_status.py,
                                        remove_exclusions.py, exclude_parser.py, common/)
        openjdk/excludes/...            ProblemList files supplied by the test

The pipeline works only in this checkout; it must not clone anything.  The
checkout has an "origin" remote (see origin_url), which is where the pipeline
decides to push.  Pushes are recorded by the harness, never executed.

The pipeline runs through pipeline_harness.groovy.  Jenkins steps are stubbed
by the harness; the shell steps (exclude_parser.py, issue_status.py,
remove_exclusions.py, git) really run.  Only the network is faked: issue tracker
and raw.githubusercontent.com answers come from the test, and Grinder results
come from the test.

Requires: groovy, bash, jq, git, python3 on PATH, on a POSIX system.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Optional

DISABLED_TESTS_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = DISABLED_TESTS_DIR.parent.parent
PIPELINE_SCRIPT = REPO_ROOT / 'buildenv' / 'jenkins' / 'retestClosedIssues.groovy'
HARNESS = TESTS_DIR / 'pipeline_harness.groovy'
FAKE_HTTP_DIR = TESTS_DIR / 'fake_http'

_REQUIRED_TOOLS = ('groovy', 'bash', 'jq', 'git', 'python3')

PLATFORM_CONFIG_PATH = 'buildenv/jenkins/config/temurin/default.json'
DEFAULT_PLATFORM_CONFIG = [{
    'PLATFORM_ADDITIONAL_TEST_LABELS': {'ppc64_aix': 'sw.os.aix.test'},
    'PLATFORM_ADDITIONAL_TEST_PARAMS': {
        'x86-64_linux': {'CLOUD_PROVIDER': 'azure'},
        'x86-64_mac': {'CLOUD_PROVIDER': 'gha'},
    },
}]


SUPPORTED_PLATFORMS_CATEGORIES = (
    'Windows (x64)', 'Windows (aarch64)', 'Linux (x64)', 'Linux (ARM 64-bit)',
    'Linux (ARM 32-bit Hard-Float)', 'Linux (PowerPC 64-bit Little Endian)',
    'Linux (s390x)', 'Linux (riscv64)', 'Alpine Linux (x64)', 'Alpine Linux (ARM 64-bit)',
    'macOS (x64)', 'macOS (Apple Silicon)', 'AIX (PowerPC 64-bit)',
)
SUPPORTED_PLATFORMS_VERSIONS = ('8', '11', '17', '21', '25', '27')


def supported_platforms_data(unsupported=None, only=None) -> dict:
    """
    Data in the format of adoptium.net's supported-platforms.json.

    By default every category supports every version, so tests that are not about
    this check are not affected by it.
      unsupported  {category: [versions]} that no distro supports, e.g.
                   {'Linux (s390x)': ['8']}
      only         {category: {version: [bool, ...]}} gives a category one distro per
                   bool, to test distros that disagree; replaces the default for it
    """
    unsupported = unsupported or {}
    only = only or {}
    platforms = []
    for category in SUPPORTED_PLATFORMS_CATEGORIES:
        if category in only:
            versions_per_distro = [
                {v: {'supported': flags[i], 'docker': False} for v, flags in only[category].items()}
                for i in range(len(next(iter(only[category].values()))))
            ]
        else:
            versions_per_distro = [{
                v: {'supported': v not in unsupported.get(category, ()), 'docker': False}
                for v in SUPPORTED_PLATFORMS_VERSIONS
            }]
        platforms.append({
            'category': category,
            'distros': [{'name': f'distro {i}', 'versions': versions}
                        for i, versions in enumerate(versions_per_distro)],
        })
    return {'platforms': platforms}


def _skip_reason() -> Optional[str]:
    if sys.platform == 'win32':
        return 'pipeline tests need a POSIX shell (run them on Linux or in WSL)'
    missing = [t for t in _REQUIRED_TOOLS if shutil.which(t) is None]
    if missing:
        return 'pipeline tests need these tools on PATH: ' + ', '.join(missing)
    return None


SKIP_REASON = _skip_reason()
requires_pipeline_tools = unittest.skipIf(SKIP_REASON is not None, SKIP_REASON or '')


def github_issue(state: str, labels=()) -> dict:
    """Body of GET https://api.github.com/repos/<o>/<r>/issues/<n>."""
    return {'state': state, 'labels': [{'name': n} for n in labels]}


def gh_issue_api_url(number: int, repo: str = 'adoptium/aqa-tests') -> str:
    return f'https://api.github.com/repos/{repo}/issues/{number}'


def gh_issue_web_url(number: int, repo: str = 'adoptium/aqa-tests') -> str:
    return f'https://github.com/{repo}/issues/{number}'


class PipelineRun:
    """What happened in one run of the pipeline."""

    def __init__(self, data: dict, workspace: 'PipelineWorkspace'):
        self.data = data
        self.ws = workspace
        self.failure = data.get('failure')
        self.echoes = data['echoes']
        self.launched = data['launched']
        self.probes = data['probes']
        self.platform_fetches = data['platformFetches']
        self.archived = data['archived']
        self.shell = data['shell']
        self.pushes = data['pushes']
        self.push_env = data['pushEnv']
        self.env = data['env']
        self.build_result = data['build']['result']
        self.description = data['build']['description'] or ''

    @property
    def echo_text(self) -> str:
        return '\n'.join(self.echoes)

    def launched_tests(self):
        """Sorted list of (JDK_VERSION, CUSTOM_TARGET, PLATFORM) for each Grinder launched."""
        return sorted((j['params']['JDK_VERSION'], j['params']['CUSTOM_TARGET'], j['params']['PLATFORM'])
                      for j in self.launched)

    def platforms_for(self, test: str):
        return sorted(j['params']['PLATFORM'] for j in self.launched
                      if j['params']['CUSTOM_TARGET'] == test)


class PipelineWorkspace:
    def __init__(self, owner):
        # owner: a TestCase instance, or a TestCase class when used from setUpClass.
        self.root = Path(tempfile.mkdtemp(prefix='retest-pipeline-'))
        if isinstance(owner, type):
            owner.addClassCleanup(shutil.rmtree, self.root, True)
        else:
            owner.addCleanup(shutil.rmtree, self.root, True)
        self.ws = self.root / 'ws'
        self.http: Dict[str, object] = {}
        # What the Adoptium supported-platforms download returns; None = the download fails.
        self.supported_platforms: Optional[object] = supported_platforms_data()
        self._committed = False
        # The remote the SCM checkout was cloned from; the pipeline pushes there.
        self.origin_url = 'https://github.com/adoptium/aqa-tests.git'

        scripts = self.ws / 'scripts' / 'disabled_tests'
        scripts.mkdir(parents=True)
        for name in ('issue_status.py', 'remove_exclusions.py', 'exclude_parser.py'):
            shutil.copy2(DISABLED_TESTS_DIR / name, scripts / name)
        shutil.copytree(DISABLED_TESTS_DIR / 'common', scripts / 'common',
                        ignore=shutil.ignore_patterns('__pycache__'))

        # Stage 1 runs "find openjdk/excludes/alpine" under "set -e", so the real
        # repo's directory layout must exist even when a scenario has no alpine file.
        (self.ws / 'openjdk' / 'excludes' / 'alpine').mkdir(parents=True)

        # The pipeline reads per-platform Grinder settings from this file in the
        # checkout.  A fixed fixture keeps tests independent of the real file's values.
        self.set_platform_config(DEFAULT_PLATFORM_CONFIG)

    # -- building the scenario ------------------------------------------------

    def set_platform_config(self, config) -> None:
        """Write the platform test config; a str is written as given (to test bad files)."""
        path = self.ws / PLATFORM_CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        text = config if isinstance(config, str) else json.dumps(config)
        path.write_text(text, encoding='utf-8')

    def remove_platform_config(self) -> None:
        (self.ws / PLATFORM_CONFIG_PATH).unlink()

    def set_supported_platforms(self, data) -> None:
        """Set the supported-platforms download: a dict or str as the body, None to make it fail."""
        self.supported_platforms = data

    def add_problemlist(self, rel_path: str, *lines: str) -> None:
        path = self.ws / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def fake_github_issue(self, number: int, state: str, labels=()) -> None:
        self.http[gh_issue_api_url(number)] = github_issue(state, labels)

    def fake_http_error(self, url: str, code: int, headers: Optional[dict] = None) -> None:
        """Make *url* answer with an HTTP error (e.g. 429 with a Retry-After header)."""
        self.http[url] = {'__error__': code, 'headers': headers or {}}

    def auth_headers_sent(self):
        """Authorization header of each issue tracker request in the last run ('-' = none)."""
        return self.http_log.read_text(encoding='utf-8').splitlines()

    def read_problemlist(self, rel_path: str) -> str:
        return (self.ws / rel_path).read_text(encoding='utf-8')

    def _git(self, *args: str) -> str:
        proc = subprocess.run(['git', *args], cwd=self.ws, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout

    def git_log_subjects(self):
        return self._git('log', '--format=%s').splitlines()

    def current_branch(self) -> str:
        return self._git('rev-parse', '--abbrev-ref', 'HEAD').strip()

    def _commit_baseline(self) -> None:
        if self._committed:
            return
        self._git('init', '-q', '-b', 'master')
        self._git('add', '-A')
        self._git('-c', 'user.name=test', '-c', 'user.email=test@example.com',
                  'commit', '-q', '-m', 'baseline')
        self._committed = True

    def _apply_origin(self) -> None:
        """Make the checkout's "origin" remote point at self.origin_url ('' = no remote)."""
        subprocess.run(['git', 'config', '--unset', 'remote.origin.url'], cwd=self.ws,
                       capture_output=True)
        if self.origin_url:
            self._git('config', 'remote.origin.url', self.origin_url)

    # -- running --------------------------------------------------------------

    def run(self, params: Optional[dict] = None, job_results: Optional[dict] = None,
            default_result: str = 'SUCCESS', existing_contains=None,
            push_fails: bool = False, env: Optional[dict] = None) -> PipelineRun:
        """
        Run the whole pipeline.
          params          Jenkins job parameters (strings), e.g. {'MAX_GRINDERS': '6'}
          job_results     {"jdk<VER>|<PLATFORM>|<TEST>": 'FAILURE'|'ABORTED'|'THROW'|...}
          existing_contains  None = every probed raw.githubusercontent.com URL exists;
                          otherwise a list of substrings, one of which must be in the URL
          env             extra Jenkins environment variables, e.g. {'BRANCH_NAME': 'release'}
        """
        self._commit_baseline()
        self._apply_origin()
        http_file = self.root / 'fake_http.json'
        http_file.write_text(json.dumps(self.http), encoding='utf-8')
        platforms_file = self.root / 'supported-platforms.json'
        body = self.supported_platforms
        platforms_file.write_text(body if isinstance(body, str) else json.dumps(body),
                                  encoding='utf-8')
        self.http_log = self.root / 'fake_http_auth.log'
        self.http_log.write_text('', encoding='utf-8')
        cfg = {
            'script': str(PIPELINE_SCRIPT),
            'workspace': str(self.ws),
            'params': {'AQA_GITHUB_USER': 'tester', **(params or {})},
            'env': {
                'FAKE_HTTP_FILE': str(http_file),
                'FAKE_HTTP_LOG': str(self.http_log),
                'PYTHONPATH': str(FAKE_HTTP_DIR),
                **(env or {}),
            },
            'jobResults': job_results or {},
            'defaultJobResult': default_result,
            'existingContains': existing_contains,
            'supportedPlatformsFile': str(platforms_file),
            'supportedPlatformsFail': self.supported_platforms is None,
            'pushFails': push_fails,
        }
        data = self._invoke(cfg)
        return PipelineRun(data, self)

    def _invoke(self, cfg: dict) -> dict:
        cfg_file = self.root / 'harness_config.json'
        out_file = self.root / 'harness_result.json'
        cfg_file.write_text(json.dumps(cfg), encoding='utf-8')
        proc = subprocess.run(['groovy', str(HARNESS), str(cfg_file), str(out_file)],
                              capture_output=True, text=True, timeout=600)
        if not out_file.exists():
            raise RuntimeError(f'harness produced no result (exit {proc.returncode}):\n'
                               f'{proc.stdout}\n{proc.stderr}')
        return json.loads(out_file.read_text(encoding='utf-8'))


def call_pipeline_functions(owner, calls: list) -> list:
    """
    Call functions defined in retestClosedIssues.groovy directly (no stages run).

    owner: a TestCase instance or class, used only to register temp-dir cleanup.
    calls: [{'method': 'stripTestSuffix', 'args': ['a/B.java#id0'],
             'existingContains': [...]  # optional, for functions that probe URLs
            }, ...]
    Returns one {'value': ..., 'probes': [...]} per call, in order.

    Starting Groovy is slow, so put every call a test class needs into ONE list
    (e.g. in setUpClass) instead of calling this once per test.
    """
    root = Path(tempfile.mkdtemp(prefix='retest-call-'))
    if isinstance(owner, type):
        owner.addClassCleanup(shutil.rmtree, root, True)
    else:
        owner.addCleanup(shutil.rmtree, root, True)
    cfg = {'script': str(PIPELINE_SCRIPT), 'workspace': str(root), 'calls': calls}
    (root / 'cfg.json').write_text(json.dumps(cfg), encoding='utf-8')
    proc = subprocess.run(['groovy', str(HARNESS), str(root / 'cfg.json'), str(root / 'out.json')],
                          capture_output=True, text=True, timeout=300)
    out = root / 'out.json'
    if not out.exists():
        raise RuntimeError(f'harness produced no result (exit {proc.returncode}):\n'
                           f'{proc.stdout}\n{proc.stderr}')
    return json.loads(out.read_text(encoding='utf-8'))['calls']