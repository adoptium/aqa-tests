import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase

from exclude_parser import transform_platform, parse_all_files, normalize_exclude_path

# scripts/disabled_tests, the directory exclude_parser.py lives in.  The paths in
# EXCLUDE_FILE are relative to the directory the parser is run from, so the
# fixtures use paths relative to the parent of that directory's tests/ folder.
DISABLED_TESTS_DIR = Path(__file__).resolve().parent.parent

platform_map = {
    "linux-aarch64": "aarch64_linux",
    "linux-ppc64le": "ppc64le_linux",
    "linux-arm": "arm_linux",
    "linux-s390x": "s390x_linux",
    "linux-x64": "x86-64_linux",
    "macosx-x64": "x86-64_mac",
    "windows-x64": "x86-64_windows",
    "windows-x86": "x86-32_windows",
    "z/OS-s390x": "s390x_zos",
    "linux-ppc32": "ppc32_linux",
    "linux-ppc64": "ppc64_linux",
    "linux-riscv64": "riscv64_linux",
    "linux-loongarch64": "loongarch64_linux",
    "linux-s390": "s390_linux",
    "solaris-sparcv9": "sparcv9_solaris",
    "solaris-x86-64": "x86-64_solaris",
    "linux-x86-32": "x86-32_linux",

    "linux-all": "all_linux",
    "macosx-all": "all_mac",
}


class Test(TestCase):
    def test_transform_platform_with_map(self):
        for k, v in platform_map.items():
            self.assertEqual(transform_platform(k), v)

    def test_transform_platform_invalid_os(self):
        invalid_os_platforms = [
            "linuxx-x64",
            "aixx-ppc64",
            "windoows-x64",
            "macox-aarch64",
        ]
        for platform in invalid_os_platforms:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for invalid OS in {platform!r}"):
                transform_platform(platform)

    def test_transform_platform_invalid_arch(self):
        invalid_arch_platforms = [
            "aix-pcc64",
            "linux-xyz",
            "linux-aarch65",
            "windows-x65",
        ]
        for platform in invalid_arch_platforms:
            with self.assertRaises(ValueError, msg=f"Expected ValueError for invalid ARCH in {platform!r}"):
                transform_platform(platform)

    def test_parse_file(self):
        # EXCLUDE_FILE echoes the path given to the parser, so use paths relative
        # to scripts/disabled_tests to get machine-independent output.
        test_data_dir = os.path.join(os.path.dirname(__file__), 'data')
        input_file1 = os.path.join('tests', 'data', 'ProblemList_openjdk13.txt')
        input_file2 = os.path.join('tests', 'data', 'ProblemList_openjdk11-openj9.txt')
        expected_out_file = os.path.join(test_data_dir, 'exclude_out.json')
        with open(expected_out_file, encoding='utf-8-sig') as f:
            expected = json.load(f)
        previous_cwd = os.getcwd()
        os.chdir(DISABLED_TESTS_DIR)
        try:
            actual = [excl.to_scheme() for excl in parse_all_files([input_file1, input_file2])]
        finally:
            os.chdir(previous_cwd)
        self.assertEqual(expected, actual)

    def test_normalize_exclude_path_uses_forward_slashes(self):
        self.assertEqual(
            normalize_exclude_path(os.path.join('openjdk', 'excludes', 'ProblemList_openjdk11.txt')),
            'openjdk/excludes/ProblemList_openjdk11.txt')

    def test_normalize_exclude_path_collapses_dot_segments(self):
        self.assertEqual(
            normalize_exclude_path('./openjdk/excludes/../excludes/ProblemList_openjdk11.txt'),
            'openjdk/excludes/ProblemList_openjdk11.txt')


class TestExcludeFileField(TestCase):
    """EXCLUDE_FILE must identify which ProblemList each entry came from."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.main = self._write('openjdk/excludes/ProblemList_openjdk11.txt')
        self.alpine = self._write('openjdk/excludes/alpine/ProblemList_openjdk11.txt')
        self.vendor = self._write('openjdk/excludes/vendors/eclipse/ProblemList_openjdk11.txt')

    def _write(self, rel):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        # The same test is excluded in every file; only the file differs.
        path.write_text('a/B.java https://github.com/adoptium/aqa-tests/issues/1 linux-x64\n')
        return rel

    def _parse(self, *rels):
        previous_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            return [e.to_scheme() for e in parse_all_files(list(rels))]
        finally:
            os.chdir(previous_cwd)

    def test_same_basename_files_are_distinguished(self):
        entries = self._parse(self.main, self.alpine, self.vendor)
        self.assertEqual(
            [e['EXCLUDE_FILE'] for e in entries],
            ['openjdk/excludes/ProblemList_openjdk11.txt',
             'openjdk/excludes/alpine/ProblemList_openjdk11.txt',
             'openjdk/excludes/vendors/eclipse/ProblemList_openjdk11.txt'])

    def test_every_entry_has_an_exclude_file(self):
        for entry in self._parse(self.main, self.alpine):
            self.assertTrue(entry['EXCLUDE_FILE'])

    def test_cli_emits_exclude_file_from_stdin_file_list(self):
        """Run the parser as Stage 1 does: file list on stdin, run from the checkout root."""
        proc = subprocess.run(
            [sys.executable, str(DISABLED_TESTS_DIR / 'exclude_parser.py')],
            input=f'{self.main}\n{self.alpine}\n', cwd=self.root,
            capture_output=True, text=True,
            env={**os.environ, 'PYTHONPATH': str(DISABLED_TESTS_DIR)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(
            sorted(e['EXCLUDE_FILE'] for e in out),
            sorted([self.main, self.alpine]))

