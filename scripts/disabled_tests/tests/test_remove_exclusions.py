"""
test_remove_exclusions.py

Unit and integration tests for remove_exclusions.py.

Run with:
    python3 sandbox/grinderMaker/tests/test_remove_exclusions.py

No Jenkins connectivity, no GitHub pushes. No third-party dependencies.
"""

import contextlib
import io
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Make the parent directory importable so we can import remove_exclusions directly.
sys.path.insert(0, str(Path(__file__).parent.parent))

import remove_exclusions
from remove_exclusions import (
    RecordKey,
    _alpine_coverage,
    _coverage,
    assert_valid_problemlist_line,
    comment_fully_covered,
    grinder_to_pl,
    is_no_problemlist_platform,
    parse_comment_line,
    parse_key,
    process_file,
    reduce_platforms,
    resolve_files,
    token_covered_by_passing,
    token_represented_in_comment_set,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_problemlist(content: str) -> Path:
    """Write `content` to a temporary file and return its Path."""
    f = tempfile.NamedTemporaryFile(
        mode='w', suffix='.txt', delete=False, encoding='utf-8'
    )
    f.write(content)
    f.close()
    return Path(f.name)


def read_and_delete(path: Path) -> str:
    text = path.read_text(encoding='utf-8')
    os.unlink(path)
    return text


# ===========================================================================
# grinder_to_pl — platform translation (format 3 → format 1)
# ===========================================================================

class TestGrinderToProblemlist(unittest.TestCase):

    def test_known_platforms(self):
        cases = [
            ('s390x_linux',     'linux-s390x'),
            ('ppc64le_linux',   'linux-ppc64le'),
            ('x86-64_linux',    'linux-x64'),
            ('aarch64_linux',   'linux-aarch64'),
            ('arm_linux',       'linux-arm'),
            ('riscv64_linux',   'linux-riscv64'),
            ('x86-64_windows',  'windows-x64'),
            ('x86-32_windows',  'windows-x86'),
            ('aarch64_windows', 'windows-aarch64'),
            ('x86-64_mac',      'macosx-x64'),
            ('aarch64_mac',     'macosx-aarch64'),
            ('ppc64_aix',       'aix-ppc64'),
            ('x86-64_alpine-linux',  'linux-x64'),
            ('aarch64_alpine-linux', 'linux-aarch64'),
        ]
        for grinder, expected in cases:
            with self.subTest(grinder=grinder):
                self.assertEqual(grinder_to_pl(grinder), expected)

    def test_ignored_platforms_return_none(self):
        for grinder in ('sparcv9_solaris', 'x86-64_solaris', 's390x_zos'):
            with self.subTest(grinder=grinder):
                self.assertIsNone(grinder_to_pl(grinder))

    def test_unknown_platform_passes_through(self):
        self.assertEqual(grinder_to_pl('some_unknown_platform'), 'some_unknown_platform')

    def test_case_insensitive(self):
        self.assertEqual(grinder_to_pl('X86-64_LINUX'), 'linux-x64')


# ===========================================================================
# is_no_problemlist_platform
# ===========================================================================

class TestIsNoProblemlistPlatform(unittest.TestCase):

    def test_ignored(self):
        # These are ProblemList format-1 tokens that have no meaning there.
        # Grinder format-3 tokens like sparcv9_solaris / x86-64_solaris are
        # filtered out earlier by grinder_to_pl() returning None, so they
        # never reach is_no_problemlist_platform().
        for token in ('solaris-sparc', 'solaris-x64', 's390x_zos'):
            with self.subTest(token=token):
                self.assertTrue(is_no_problemlist_platform(token))

    def test_not_ignored(self):
        for token in ('aix-ppc64', 'aix-all', 'linux-x64', 'linux-all',
                      'windows-x64', 'macosx-aarch64', 'generic-all'):
            with self.subTest(token=token):
                self.assertFalse(is_no_problemlist_platform(token))


# ===========================================================================
# Coverage map (_coverage)
# ===========================================================================

class TestCoverage(unittest.TestCase):

    def test_aix_all_always_present(self):
        for ver in (8, 11, 17, 21, 25, 26):
            with self.subTest(ver=ver):
                cov = _coverage(ver)
                self.assertIn('aix-all', cov)
                self.assertIn('aix-ppc64', cov['aix-all'])

    def test_linux_all_excludes_arm_and_riscv_all_versions(self):
        """arm and riscv64 are not retested, so must not be required for linux-all."""
        for ver in (8, 11, 17, 21, 25, 26):
            with self.subTest(ver=ver):
                cov = _coverage(ver)
                self.assertNotIn('linux-arm',     cov['linux-all'])
                self.assertNotIn('linux-riscv64', cov['linux-all'])
                self.assertNotIn('linux-arm',     cov['generic-all'])
                self.assertNotIn('linux-riscv64', cov['generic-all'])

    def test_linux_all_matches_pipeline_platforms(self):
        """linux-all must be satisfiable by exactly the platforms all_linux expands to."""
        self.assertEqual(
            _coverage(11)['linux-all'],
            frozenset({'linux-s390x', 'linux-ppc64le', 'linux-x64', 'linux-aarch64'}),
        )

    def test_macosx_all_jdk8_x64_only(self):
        self.assertEqual(_coverage(8)['macosx-all'], frozenset({'macosx-x64'}))

    def test_macosx_all_jdk11_both(self):
        self.assertEqual(
            _coverage(11)['macosx-all'], frozenset({'macosx-x64', 'macosx-aarch64'})
        )

    def test_macosx_all_jdk26_aarch64_only(self):
        self.assertEqual(_coverage(26)['macosx-all'], frozenset({'macosx-aarch64'}))

    def test_windows_all_jdk8_x64_only(self):
        self.assertEqual(_coverage(8)['windows-all'], frozenset({'windows-x64'}))

    def test_windows_all_jdk21_both(self):
        self.assertEqual(
            _coverage(21)['windows-all'], frozenset({'windows-x64', 'windows-aarch64'})
        )

    def test_generic_all_is_union(self):
        cov = _coverage(25)
        expected = frozenset().union(*[v for k, v in cov.items() if k != 'generic-all'])
        self.assertEqual(cov['generic-all'], expected)


# ===========================================================================
# token_covered_by_passing
# ===========================================================================

class TestTokenCoveredByPassing(unittest.TestCase):

    def setUp(self):
        self.cov25 = _coverage(25)

    def test_exact_specific_covered(self):
        self.assertTrue(token_covered_by_passing('linux-x64', {'linux-x64'}, self.cov25))

    def test_exact_specific_not_covered(self):
        self.assertFalse(token_covered_by_passing('linux-x64', {'linux-s390x'}, self.cov25))

    def test_broad_token_partially_covered(self):
        # windows-all on JDK25 needs x64 + aarch64; only x64 passed
        self.assertFalse(
            token_covered_by_passing('windows-all', {'windows-x64'}, self.cov25)
        )

    def test_broad_token_fully_covered(self):
        self.assertTrue(token_covered_by_passing(
            'windows-all', {'windows-x64', 'windows-aarch64'}, self.cov25
        ))

    def test_aix_all_covered_by_ppc64(self):
        self.assertTrue(token_covered_by_passing('aix-all', {'aix-ppc64'}, self.cov25))

    def test_aix_all_not_covered_empty(self):
        self.assertFalse(token_covered_by_passing('aix-all', set(), self.cov25))

    def test_solaris_always_covered(self):
        self.assertTrue(token_covered_by_passing('solaris-sparc', set(), self.cov25))

    def test_zos_always_covered(self):
        self.assertTrue(token_covered_by_passing('s390x_zos', set(), self.cov25))


# ===========================================================================
# comment_fully_covered
# ===========================================================================

class TestCommentFullyCovered(unittest.TestCase):

    def setUp(self):
        self.cov25 = _coverage(25)

    def test_specific_token_covered(self):
        self.assertTrue(
            comment_fully_covered('macosx-aarch64', {'macosx-aarch64'}, self.cov25)
        )

    def test_specific_token_not_covered(self):
        self.assertFalse(
            comment_fully_covered('macosx-aarch64', {'linux-x64'}, self.cov25)
        )

    def test_broad_token_partially_covered(self):
        self.assertFalse(
            comment_fully_covered('windows-all', {'windows-x64'}, self.cov25)
        )

    def test_broad_token_fully_covered(self):
        self.assertTrue(comment_fully_covered(
            'windows-all', {'windows-x64', 'windows-aarch64'}, self.cov25
        ))

    def test_solaris_only_is_covered(self):
        self.assertTrue(comment_fully_covered('solaris-sparc', set(), self.cov25))

    def test_zos_only_is_covered(self):
        self.assertTrue(comment_fully_covered('s390x_zos', set(), self.cov25))

    def test_solaris_mixed_with_covered(self):
        self.assertTrue(comment_fully_covered(
            'solaris-sparc,linux-x64', {'linux-x64'}, self.cov25
        ))

    def test_solaris_mixed_with_uncovered(self):
        self.assertFalse(
            comment_fully_covered('solaris-sparc,linux-x64', set(), self.cov25)
        )


# ===========================================================================
# reduce_platforms
# ===========================================================================

class TestReducePlatforms(unittest.TestCase):

    def test_generic_all_collapses_all(self):
        self.assertEqual(
            reduce_platforms(['linux-x64', 'generic-all', 'windows-x64']),
            ['generic-all']
        )

    def test_prefix_all_removes_specifics(self):
        result = reduce_platforms(['linux-all', 'linux-x64', 'linux-s390x', 'windows-x64'])
        self.assertEqual(result, ['linux-all', 'windows-x64'])

    def test_dedup_case_insensitive(self):
        self.assertEqual(
            reduce_platforms(['Linux-X64', 'linux-x64', 'LINUX-X64']), ['linux-x64']
        )

    def test_single_token_unchanged(self):
        self.assertEqual(reduce_platforms(['windows-x64']), ['windows-x64'])

    def test_output_is_sorted(self):
        result = reduce_platforms(['windows-x64', 'aix-ppc64', 'linux-x64'])
        self.assertEqual(result, sorted(result))

    def test_generic_all_beats_prefix_all(self):
        result = reduce_platforms(['linux-all', 'generic-all', 'linux-x64'])
        self.assertEqual(result, ['generic-all'])


# ===========================================================================
# parse_comment_line
# ===========================================================================

class TestParseCommentLine(unittest.TestCase):

    def test_valid_comment(self):
        line = '# Foo.java https://example.com/issue linux-x64\n'
        self.assertEqual(
            parse_comment_line(line),
            ('Foo.java', 'https://example.com/issue', 'linux-x64')
        )

    def test_active_line_returns_none(self):
        self.assertIsNone(parse_comment_line('Foo.java https://example.com linux-x64\n'))

    def test_section_heading_returns_none(self):
        self.assertIsNone(parse_comment_line('# jdk_lang\n'))

    def test_bare_comment_returns_none(self):
        self.assertIsNone(parse_comment_line('# just a comment\n'))

    def test_two_field_comment_returns_none(self):
        self.assertIsNone(parse_comment_line('# Foo.java notaurl\n'))

    def test_multi_platform_comment(self):
        line = '# Bar.java https://bugs.example.com linux-x64,windows-x64\n'
        self.assertEqual(
            parse_comment_line(line),
            ('Bar.java', 'https://bugs.example.com', 'linux-x64,windows-x64')
        )


# ===========================================================================
# parse_key
# ===========================================================================

class TestParseKey(unittest.TestCase):

    def test_valid_key(self):
        key = parse_key(
            'jdk25|x86-64_linux|com/example/Foo.java'
            '|openjdk/excludes/ProblemList_openjdk25.txt'
        )
        self.assertEqual(key.jdk_label, 'jdk25')
        self.assertEqual(key.platform, 'x86-64_linux')
        self.assertEqual(key.full_test_path, 'com/example/Foo.java')
        self.assertEqual(
            key.exclude_file, 'openjdk/excludes/ProblemList_openjdk25.txt'
        )

    def test_empty_exclude_file(self):
        key = parse_key('jdk11|aarch64_mac|some/Test.java|')
        self.assertEqual(key.exclude_file, '')

    def test_wrong_field_count_raises(self):
        with self.assertRaises(ValueError):
            parse_key('jdk25|x86-64_linux|com/example/Foo.java')

    def test_non_jdk_prefix_raises(self):
        with self.assertRaises(ValueError):
            parse_key('ver25|x86-64_linux|Foo.java|file.txt')


# ===========================================================================
# assert_valid_problemlist_line
# ===========================================================================

class TestAssertValidProblemlistLine(unittest.TestCase):

    def test_valid_line(self):
        # Should not raise
        assert_valid_problemlist_line('Foo.java https://example.com linux-x64\n', 'ctx')

    def test_valid_multi_platform(self):
        assert_valid_problemlist_line(
            'Foo.java https://example.com linux-x64,windows-x64\n', 'ctx'
        )

    def test_two_fields_raises(self):
        with self.assertRaises(ValueError):
            assert_valid_problemlist_line('Foo.java https://example.com\n', 'ctx')

    def test_four_fields_raises(self):
        with self.assertRaises(ValueError):
            assert_valid_problemlist_line(
                'Foo.java https://example.com linux-x64 extra\n', 'ctx'
            )

    def test_one_field_raises(self):
        with self.assertRaises(ValueError):
            assert_valid_problemlist_line('Foo.java\n', 'ctx')


# ===========================================================================
# process_file — unexclusion scenarios
# ===========================================================================

class TestProcessFileUnexclusion(unittest.TestCase):

    def test_full_unexclusion_single_platform(self):
        """Test passes on its only platform → line deleted entirely."""
        f = make_problemlist('Foo.java https://example.com linux-x64\n')
        n = process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(n, 1)
        self.assertEqual(read_and_delete(f), '')

    def test_full_unexclusion_preserves_surrounding_lines(self):
        """Only the matching line is removed; other tests are untouched."""
        content = (
            'Bar.java https://example.com windows-x64\n'
            'Foo.java https://example.com linux-x64\n'
            'Baz.java https://example.com aarch64_mac\n'
        )
        f = make_problemlist(content)
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        result = read_and_delete(f)
        self.assertNotIn('Foo.java', result)
        self.assertIn('Bar.java', result)
        self.assertIn('Baz.java', result)

    def test_partial_unexclusion_subset_of_platforms(self):
        """
        Test passes on linux-x64 but is also excluded for windows-x64.
        Only linux-x64 is removed; windows-x64 remains.
        """
        f = make_problemlist('Foo.java https://example.com linux-x64,windows-x64\n')
        n = process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(n, 1)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com windows-x64\n'
        )

    def test_no_change_when_platform_not_in_exclusion(self):
        """Passing platform not listed on the exclusion line — no modification."""
        content = 'Foo.java https://example.com windows-x64\n'
        f = make_problemlist(content)
        n = process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(n, 0)
        self.assertEqual(read_and_delete(f), content)

    def test_broad_token_not_removed_by_single_platform(self):
        """linux-all requires all linux platforms; a single linux-x64 must not remove it."""
        content = 'Foo.java https://example.com linux-all\n'
        f = make_problemlist(content)
        n = process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(n, 0)
        self.assertEqual(read_and_delete(f), content)

    def test_broad_token_removed_when_all_platforms_pass(self):
        """linux-all removed when all required linux platforms pass."""
        f = make_problemlist('Foo.java https://example.com linux-all\n')
        passing = {
            'linux-x64', 'linux-s390x', 'linux-ppc64le', 'linux-aarch64',
        }
        n = process_file(f, 'Foo.java', passing, 25)
        self.assertEqual(n, 1)
        self.assertEqual(read_and_delete(f), '')

    def test_linux_all_removed_without_arm_or_riscv(self):
        """arm and riscv64 results are not needed to remove linux-all."""
        f = make_problemlist('Foo.java https://example.com linux-all\n')
        passing = {'linux-x64', 'linux-s390x', 'linux-ppc64le', 'linux-aarch64'}
        self.assertNotIn('linux-arm', passing)
        self.assertNotIn('linux-riscv64', passing)
        n = process_file(f, 'Foo.java', passing, 25)
        self.assertEqual(n, 1)
        self.assertEqual(read_and_delete(f), '')

    def test_linux_all_not_removed_when_a_tested_platform_missing(self):
        """Dropping arm/riscv must not weaken the requirement for the other linux platforms."""
        content = 'Foo.java https://example.com linux-all\n'
        f = make_problemlist(content)
        passing = {'linux-x64', 'linux-s390x', 'linux-ppc64le'}  # aarch64 missing
        n = process_file(f, 'Foo.java', passing, 25)
        self.assertEqual(n, 0)
        self.assertEqual(read_and_delete(f), content)

    def test_solaris_token_never_removed(self):
        """Lines with only solaris platforms are never touched."""
        content = 'Foo.java https://example.com solaris-sparc\n'
        f = make_problemlist(content)
        n = process_file(f, 'Foo.java', set(), 25)
        self.assertEqual(n, 0)
        self.assertEqual(read_and_delete(f), content)

    def test_solaris_alongside_real_token(self):
        """Real token stripped, solaris token preserved on the rewritten line."""
        f = make_problemlist('Foo.java https://example.com linux-x64,solaris-sparc\n')
        n = process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(n, 1)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com solaris-sparc\n'
        )

    def test_aix_ppc64_exact_match(self):
        """aix-ppc64 exact match is removed correctly."""
        f = make_problemlist('Foo.java https://example.com aix-ppc64\n')
        process_file(f, 'Foo.java', {'aix-ppc64'}, 25)
        self.assertEqual(read_and_delete(f), '')

    def test_aix_all_covered_by_ppc64(self):
        """aix-all is satisfied by aix-ppc64 passing."""
        f = make_problemlist('Foo.java https://example.com aix-all\n')
        process_file(f, 'Foo.java', {'aix-ppc64'}, 25)
        self.assertEqual(read_and_delete(f), '')

    def test_id_suffix_exact_match(self):
        """Exclusion entry has #id0; key uses the same path — exact match."""
        f = make_problemlist(
            'java/lang/ProcessBuilder/Basic.java#id0 https://example.com linux-x64\n'
        )
        process_file(
            f, 'java/lang/ProcessBuilder/Basic.java#id0', {'linux-x64'}, 25
        )
        self.assertEqual(read_and_delete(f), '')

    def test_base_path_matching_strips_id(self):
        """Key uses base path (no #id); exclusion entry has #id0 — should still match."""
        f = make_problemlist(
            'java/lang/ProcessBuilder/Basic.java#id0 https://example.com linux-x64\n'
        )
        process_file(
            f, 'java/lang/ProcessBuilder/Basic.java', {'linux-x64'}, 25
        )
        self.assertEqual(read_and_delete(f), '')


# ===========================================================================
# process_file — commented-line promotion scenarios
# ===========================================================================

class TestProcessFileCommentPromotion(unittest.TestCase):

    def test_no_comments_clean_delete(self):
        """Active line deleted, no comments → file empty."""
        f = make_problemlist('Foo.java https://example.com linux-x64\n')
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(read_and_delete(f), '')

    def test_one_covered_comment_also_deleted(self):
        """Active line deleted + one comment that is also fully covered → both gone."""
        f = make_problemlist(
            '# Foo.java https://example.com/1 macosx-aarch64\n'
            'Foo.java https://example.com/2 linux-x64\n'
        )
        process_file(f, 'Foo.java', {'linux-x64', 'macosx-aarch64'}, 25)
        self.assertEqual(read_and_delete(f), '')

    def test_one_surviving_comment_promoted_no_residual(self):
        """
        Active line deleted; macosx comment covered (deleted); windows-all survives.
        Sole surviving comment promoted to active line — no residual comment.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 windows-all\n'
            '# Foo.java https://example.com/2 macosx-aarch64\n'
            'Foo.java https://example.com/3 linux-x64\n'
        )
        # windows-all needs x64+aarch64 on jdk25; only x64 passed → not covered
        # macosx-aarch64 passed → covered → deleted
        process_file(f, 'Foo.java', {'linux-x64', 'macosx-aarch64'}, 25)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com/1 windows-all\n'
        )

    def test_two_surviving_comments_last_promoted_first_kept_as_log(self):
        """
        Active line deleted; both comments survive.
        Last promoted to active with merged platforms; first kept as comment log.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 aix-ppc64\n'
            '# Foo.java https://example.com/2 windows-all\n'
            'Foo.java https://example.com/3 linux-x64\n'
        )
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(read_and_delete(f), (
            '# Foo.java https://example.com/1 aix-ppc64\n'
            'Foo.java https://example.com/2 aix-ppc64,windows-all\n'
        ))

    def test_all_comments_covered_and_active_deleted_file_empty(self):
        """All platforms pass; all comments covered → empty file."""
        f = make_problemlist(
            '# Foo.java https://example.com/1 windows-all\n'
            '# Foo.java https://example.com/2 macosx-aarch64\n'
            'Foo.java https://example.com/3 linux-x64,macosx-aarch64,windows-all\n'
        )
        passing = {'linux-x64', 'macosx-aarch64', 'windows-x64', 'windows-aarch64'}
        process_file(f, 'Foo.java', passing, 25)
        self.assertEqual(read_and_delete(f), '')

    def test_partial_pass_uncovered_comment_survives_and_is_promoted(self):
        """
        User-quoted example: linux and macos pass; windows-aarch64 did NOT pass.
        windows-all comment not fully covered → survives → promoted.
        macosx-aarch64 comment covered → deleted.
        Rewritten active line is redundant vs surviving comment → replaced.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 windows-all\n'
            '# Foo.java https://example.com/2 macosx-aarch64\n'
            'Foo.java https://example.com/3 linux-x64,macosx-aarch64,windows-all\n'
        )
        # windows-aarch64 did NOT pass → windows-all not fully covered
        process_file(f, 'Foo.java', {'linux-x64', 'macosx-aarch64', 'windows-x64'}, 25)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com/1 windows-all\n'
        )

    def test_partial_pass_covered_comment_deleted_active_kept_when_unique(self):
        """
        Active line partially rewritten; covered comment deleted.
        Remaining active token (linux-x64) not in any surviving comment → active stays.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 macosx-aarch64\n'
            'Foo.java https://example.com/2 linux-x64,macosx-aarch64\n'
        )
        # macosx-aarch64 passed → comment deleted
        # linux-x64 remains on active; no surviving comment covers it → active stays
        process_file(f, 'Foo.java', {'macosx-aarch64'}, 25)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com/2 linux-x64\n'
        )

    def test_partial_pass_active_replaced_when_redundant_vs_comment(self):
        """
        Active line partially rewritten to windows-all; surviving comment also has windows-all.
        Active is redundant → deleted; comment promoted.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 windows-all\n'
            'Foo.java https://example.com/2 linux-x64,windows-all\n'
        )
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(
            read_and_delete(f), 'Foo.java https://example.com/1 windows-all\n'
        )

    def test_partial_pass_active_kept_when_has_unique_platform(self):
        """
        Active rewritten to windows-all,aix-ppc64; comment has windows-all only.
        aix-ppc64 not covered by any comment → active is NOT redundant → stays.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 windows-all\n'
            'Foo.java https://example.com/2 linux-x64,windows-all,aix-ppc64\n'
        )
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        self.assertEqual(read_and_delete(f), (
            '# Foo.java https://example.com/1 windows-all\n'
            'Foo.java https://example.com/2 windows-all,aix-ppc64\n'
        ))

    def test_three_comments_mixed_coverage(self):
        """
        Three comments: one covered (macosx), two survive (aix, windows).
        Last survivor (windows) promoted with merged platforms aix-ppc64,windows-all.
        First survivor (aix) kept as comment log.
        """
        f = make_problemlist(
            '# Foo.java https://example.com/1 aix-ppc64\n'
            '# Foo.java https://example.com/2 macosx-aarch64\n'
            '# Foo.java https://example.com/3 windows-all\n'
            'Foo.java https://example.com/4 linux-x64\n'
        )
        process_file(f, 'Foo.java', {'linux-x64', 'macosx-aarch64'}, 25)
        self.assertEqual(read_and_delete(f), (
            '# Foo.java https://example.com/1 aix-ppc64\n'
            'Foo.java https://example.com/3 aix-ppc64,windows-all\n'
        ))

    def test_section_headings_not_treated_as_comment_exclusions(self):
        """Section heading lines (# jdk_lang) must not be parsed as comment exclusions."""
        content = (
            '# jdk_lang\n'
            '\n'
            'Foo.java https://example.com linux-x64\n'
        )
        f = make_problemlist(content)
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        result = read_and_delete(f)
        self.assertIn('# jdk_lang\n', result)
        self.assertNotIn('Foo.java', result)

    def test_unrelated_tests_not_affected_by_comment_promotion(self):
        """Comments and active lines for a different test are never touched."""
        content = (
            '# Other.java https://example.com/x linux-x64\n'
            'Other.java https://example.com/y linux-x64\n'
            'Foo.java https://example.com/z linux-x64\n'
        )
        f = make_problemlist(content)
        process_file(f, 'Foo.java', {'linux-x64'}, 25)
        result = read_and_delete(f)
        self.assertIn('Other.java', result)
        self.assertNotIn('Foo.java', result)


# ===========================================================================
# process_file — JDK version coverage variation
# ===========================================================================

class TestJdkVersionCoverage(unittest.TestCase):

    def test_windows_all_jdk8_requires_only_x64(self):
        f = make_problemlist('Foo.java https://example.com windows-all\n')
        process_file(f, 'Foo.java', {'windows-x64'}, 8)
        self.assertEqual(read_and_delete(f), '')

    def test_windows_all_jdk25_requires_both(self):
        content = 'Foo.java https://example.com windows-all\n'
        f = make_problemlist(content)
        process_file(f, 'Foo.java', {'windows-x64'}, 25)   # aarch64 missing
        self.assertEqual(read_and_delete(f), content)

    def test_macosx_all_jdk26_aarch64_only(self):
        f = make_problemlist('Foo.java https://example.com macosx-all\n')
        process_file(f, 'Foo.java', {'macosx-aarch64'}, 26)
        self.assertEqual(read_and_delete(f), '')

    def test_macosx_all_jdk25_requires_both(self):
        content = 'Foo.java https://example.com macosx-all\n'
        f = make_problemlist(content)
        process_file(f, 'Foo.java', {'macosx-aarch64'}, 25)   # x64 missing
        self.assertEqual(read_and_delete(f), content)


class TestResolveFilesFallback(unittest.TestCase):
    """Fallback glob must never return impl-suffixed (-openj9, -sap) files."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.excludes = self.ws / 'openjdk' / 'excludes'
        self.excludes.mkdir(parents=True)
        for name in ('ProblemList_openjdk21.txt',
                     'ProblemList_openjdk21-openj9.txt',
                     'ProblemList_openjdk21-sap.txt',
                     'ProblemList_openjdk2.txt'):
            (self.excludes / name).write_text('', encoding='utf-8')

    def test_fallback_returns_only_plain_hotspot_file(self):
        result = resolve_files('jdk21', '', self.ws)
        self.assertEqual([p.name for p in result], ['ProblemList_openjdk21.txt'])

    def test_missing_exclude_file_fallback_excludes_openj9(self):
        result = resolve_files('jdk21', 'openjdk/excludes/does_not_exist.txt', self.ws)
        self.assertNotIn('ProblemList_openjdk21-openj9.txt', [p.name for p in result])

    def test_explicit_exclude_file_still_honoured(self):
        explicit = 'openjdk/excludes/ProblemList_openjdk21-openj9.txt'
        result = resolve_files('jdk21', explicit, self.ws)
        self.assertEqual(result, [self.ws / explicit])

class TestAlpineCoverage(unittest.TestCase):
    """Files in openjdk/excludes/alpine only need the Alpine platforms to pass."""

    def _process(self, content, passing, jdk, directory='alpine'):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / directory / 'ProblemList_openjdk.txt'
            f.parent.mkdir()
            f.write_text(content, encoding='utf-8')
            process_file(f, 'Foo.java', passing, jdk)
            return f.read_text(encoding='utf-8')

    LINE = 'Foo.java https://example.com/1 linux-all\n'

    def test_linux_all_needs_only_x64_and_aarch64_from_jdk_21(self):
        self.assertEqual(_alpine_coverage(21)['linux-all'], frozenset({'linux-x64', 'linux-aarch64'}))
        self.assertEqual(_alpine_coverage(25)['generic-all'], frozenset({'linux-x64', 'linux-aarch64'}))

    def test_before_jdk_21_only_x64_is_needed(self):
        self.assertEqual(_alpine_coverage(17)['linux-all'], frozenset({'linux-x64'}))

    def test_linux_all_is_removed_when_both_alpine_platforms_pass(self):
        self.assertEqual(self._process(self.LINE, {'linux-x64', 'linux-aarch64'}, 21), '')

    def test_linux_all_is_removed_before_jdk_21_on_x64_alone(self):
        self.assertEqual(self._process(self.LINE, {'linux-x64'}, 17), '')

    def test_linux_all_is_kept_when_alpine_aarch64_did_not_pass(self):
        self.assertEqual(self._process(self.LINE, {'linux-x64'}, 21), self.LINE)

    def test_the_main_directory_still_needs_all_four_linux_platforms(self):
        self.assertEqual(self._process(self.LINE, {'linux-x64', 'linux-aarch64'}, 21, directory='excludes'),
                         self.LINE)


class TestMainGroupsByExcludeFile(unittest.TestCase):
    """The same test excluded in several ProblemLists is judged per file."""

    MAIN_FILE   = 'openjdk/excludes/ProblemList_openjdk25.txt'
    ALPINE_FILE = 'openjdk/excludes/alpine/ProblemList_openjdk25.txt'
    TEST        = 'com/example/Foo.java'
    LINE        = 'com/example/Foo.java https://example.com/1 linux-x64\n'

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        for rel in (self.MAIN_FILE, self.ALPINE_FILE):
            path = self.ws / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.LINE, encoding='utf-8')

    def _run_main(self, keys):
        keys_file = self.ws / 'keys.txt'
        keys_file.write_text('\n'.join(keys) + '\n', encoding='utf-8')
        argv = ['remove_exclusions.py', '--keys-file', str(keys_file),
                '--workspace', str(self.ws)]
        with mock.patch.object(sys, 'argv', argv), \
                contextlib.redirect_stdout(io.StringIO()):
            remove_exclusions.main()

    def _read(self, rel):
        return (self.ws / rel).read_text(encoding='utf-8')

    def test_only_the_file_that_passed_is_edited(self):
        self._run_main([f'jdk25|x86-64_linux|{self.TEST}|{self.MAIN_FILE}'])
        self.assertNotIn(self.TEST, self._read(self.MAIN_FILE))
        self.assertEqual(self._read(self.ALPINE_FILE), self.LINE)

    def test_each_file_is_judged_on_its_own_results(self):
        # Main passes on linux-x64; the alpine job for the same test only
        # passes on an unrelated platform, so its line must survive.
        self._run_main([
            f'jdk25|x86-64_linux|{self.TEST}|{self.MAIN_FILE}',
            f'jdk25|aarch64_mac|{self.TEST}|{self.ALPINE_FILE}',
        ])
        self.assertNotIn(self.TEST, self._read(self.MAIN_FILE))
        self.assertEqual(self._read(self.ALPINE_FILE), self.LINE)

    def test_both_files_edited_when_both_pass(self):
        self._run_main([
            f'jdk25|x86-64_linux|{self.TEST}|{self.MAIN_FILE}',
            f'jdk25|x86-64_linux|{self.TEST}|{self.ALPINE_FILE}',
        ])
        self.assertNotIn(self.TEST, self._read(self.MAIN_FILE))
        self.assertNotIn(self.TEST, self._read(self.ALPINE_FILE))


if __name__ == '__main__':
    unittest.main(verbosity=2)
