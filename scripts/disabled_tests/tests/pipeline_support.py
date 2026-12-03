"""
Support code for tests that run the REAL buildenv/jenkins/retestClosedIssues.groovy.

A PipelineWorkspace builds a throw-away Jenkins WORKSPACE:

    <root>/ws/                          the "SCM checkout" ($WORKSPACE)
        scripts/disabled_tests/         real issue_status.py and remove_exclusions.py
    <root>/ws/aqa-tests/                the "upstream clone" (a real git repo)
        scripts/disabled_tests/         real exclude_parser.py and common/
        openjdk/excludes/...            ProblemList files supplied by the test

and runs the pipeline through pipeline_harness.groovy.  Jenkins steps are stubbed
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
        self.aqa = self.ws / 'aqa-tests'
        self.http: Dict[str, object] = {}
        self._committed = False

        # "SCM checkout": the scripts the pipeline copies into the upstream clone.
        scm_scripts = self.ws / 'scripts' / 'disabled_tests'
        scm_scripts.mkdir(parents=True)
        for name in ('issue_status.py', 'remove_exclusions.py'):
            shutil.copy2(DISABLED_TESTS_DIR / name, scm_scripts / name)

        # "Upstream clone": parser + shared modules, as in adoptium/aqa-tests.
        clone_scripts = self.aqa / 'scripts' / 'disabled_tests'
        clone_scripts.mkdir(parents=True)
        shutil.copy2(DISABLED_TESTS_DIR / 'exclude_parser.py', clone_scripts / 'exclude_parser.py')
        shutil.copytree(DISABLED_TESTS_DIR / 'common', clone_scripts / 'common',
                        ignore=shutil.ignore_patterns('__pycache__'))

        # Stage 1 runs "find openjdk/excludes/alpine" under "set -e", so the real
        # repo's directory layout must exist even when a scenario has no alpine file.
        (self.aqa / 'openjdk' / 'excludes' / 'alpine').mkdir(parents=True)


    # -- building the scenario ------------------------------------------------

    def add_problemlist(self, rel_path: str, *lines: str) -> None:
        path = self.aqa / rel_path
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
        return (self.aqa / rel_path).read_text(encoding='utf-8')

    def _git(self, *args: str) -> str:
        proc = subprocess.run(['git', *args], cwd=self.aqa, capture_output=True, text=True)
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

    # -- running --------------------------------------------------------------

    def run(self, params: Optional[dict] = None, job_results: Optional[dict] = None,
            default_result: str = 'SUCCESS', existing_contains=None,
            push_fails: bool = False) -> PipelineRun:
        """
        Run the whole pipeline.
          params          Jenkins job parameters (strings), e.g. {'MAX_GRINDERS': '6'}
          job_results     {"jdk<VER>|<PLATFORM>|<TEST>": 'FAILURE'|'ABORTED'|'THROW'|...}
          existing_contains  None = every probed raw.githubusercontent.com URL exists;
                          otherwise a list of substrings, one of which must be in the URL
        """
        self._commit_baseline()
        http_file = self.root / 'fake_http.json'
        http_file.write_text(json.dumps(self.http), encoding='utf-8')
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
            },
            'jobResults': job_results or {},
            'defaultJobResult': default_result,
            'existingContains': existing_contains,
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