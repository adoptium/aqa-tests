#!/usr/bin/env python3
"""
Dry-run, audit and backfill tooling for the ``testFailure`` labeler (adoptium/aqa-tests#8060).

It evaluates the rules in ``.github/labeler.yml`` (see ``labeler_config.py``) against the open issues of a
repository, so the rules can be reviewed before they are changed and the labels can be applied to issues
that were opened before the workflow existed.

Modes (exactly one):
  --summary   Dry-run 1: candidate counts and a statistical breakdown. Changes nothing.
  --detail    Dry-run 2: per-issue label diff and the matcher evidence behind every proposed label.
  --report    Write a Markdown audit report (issue, title, proposed labels, evidence, confidence).
  --apply     Add the proposed labels to the candidate issues. Idempotent. Never removes labels.
  --event     Used by .github/workflows/labeler.yml: read the issue number from a GitHub event payload file
              ($GITHUB_EVENT_PATH), fetch that issue as it is now and add its proposed labels. Same rules as
              --apply, one issue only.

Only issues that the configuration classifies as ``testFailure`` are candidates. Context labels
(OS, architecture, suite type) are only proposed for candidates. Candidates that already carry a
non-failure label (enhancement, epic, ...) are reported but never modified by --apply or --event.

Issues are read with the GitHub CLI (``gh``) or, for offline use and tests, from ``--issues-file``.
"""

import argparse
import json
import re
import subprocess
import sys
from collections import Counter

from labeler_config import evaluate, load_config

TEST_FAILURE_LABEL = 'testFailure'
DEFAULT_REPO = 'adoptium/aqa-tests'
DEFAULT_CONFIG = '.github/labeler.yml'
GH_TIMEOUT_SECONDS = 120

# Marker that identifies a report created from the "Failing test report" template.
TEMPLATE_MARKER = re.compile(r'^\*\*Failing Test Info\*\*')
JOB_NAME_PREFIX = 'Jenkins Test Job Name:'
CODE_BLOCK = re.compile(r'^[ ]{0,3}(?:((`)\2{2,})[^`\r\n]*|((~)\4{2,})[^\r\n]*)\r?\n.*?(?:^[ \t]*(?:\1\2*|\3\4*)[ \t]*\r?$|\Z)', re.MULTILINE | re.DOTALL)
NON_FAILURE_LABELS = ('enhancement', 'epic', 'release triage', 'discussion', 'docs')
# Test file paths in titles (``javax/crypto/Mac/Test.java``): not context, but evidence for ``testFailure``.
TEST_FILE_PATH = re.compile(r'\S*/\S*\.(?:java|sh)\S*')


class GhError(RuntimeError):
    pass


def run_gh(args):
    try:
        result = subprocess.run(['gh', *args], capture_output=True, text=True, check=False,
                                timeout=GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GhError(f'could not run gh: {e}') from e
    if result.returncode != 0:
        raise GhError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def fetch_issues(repo, issues_file=None, limit=1000):
    if issues_file:
        with open(issues_file, encoding='utf-8') as f:
            return json.load(f)
    out = run_gh(['issue', 'list', '--repo', repo, '--state', 'open', '--limit', str(limit),
                  '--json', 'number,title,body,labels,url'])
    return json.loads(out)


def fetch_issue(repo, number):
    out = run_gh(['issue', 'view', str(number), '--repo', repo, '--json', 'number,title,body,labels,url'])
    return json.loads(out)


def fetch_repo_labels(repo):
    out = run_gh(['label', 'list', '--repo', repo, '--limit', '200', '--json', 'name'])
    return {label['name'] for label in json.loads(out)}


def existing_labels(issue):
    return [label['name'] if isinstance(label, dict) else label for label in issue.get('labels') or []]


def sanitize_body(body=''):
    """
    Reduce an issue body to the parts the rules may look at: the ``**Failing Test Info**`` template marker
    at column 0 and the first ``Jenkins Test Job Name:`` line that follows it at column 0. Fenced code
    blocks (``` or ~~~, closed or not) are removed first, so console output pasted into the issue
    cannot trigger or poison any rule.
    """
    if not body:
        return ''
    lines = []
    has_marker = False
    has_job_name = False
    for line in CODE_BLOCK.sub('', body).splitlines():
        marker = TEMPLATE_MARKER.match(line)
        if marker and not has_marker:
            lines.append(marker.group(0))
            has_marker = True
        elif has_marker and line.startswith(JOB_NAME_PREFIX) and not has_job_name:
            lines.append(line.strip())
            has_job_name = True
    return '\n'.join(lines)


def classify(rules, issue):
    """Return the proposal for one issue, or None when it is not a failing-test candidate."""
    title = issue.get('title') or ''
    body = sanitize_body(issue.get('body'))
    # ``testFailure`` sees the original title, whose ``.java``/``.sh`` path is evidence. Context labels do not.
    hits = [hit for hit in evaluate(rules, title=title, body=body) if hit.label == TEST_FAILURE_LABEL]
    hits += [hit for hit in evaluate(rules, title=TEST_FILE_PATH.sub(' ', title), body=body)
             if hit.label != TEST_FAILURE_LABEL]
    proposed = []
    for hit in hits:
        if hit.label not in proposed:
            proposed.append(hit.label)
    if TEST_FAILURE_LABEL not in proposed:
        return None

    current = existing_labels(issue)
    structured = bool(TEMPLATE_MARKER.search(body))
    return {
        'number': issue['number'],
        'title': title,
        'url': issue.get('html_url') or issue.get('url', ''),
        'current': current,
        'proposed': proposed,
        'add': [label for label in proposed if label not in current],
        'evidence': hits,
        'structured': structured,
        'confidence': confidence(structured, current),
    }


def confidence(structured, current):
    """
    Heuristic first pass (High / Medium / Low). The qualitative review in the verification report can
    override it with --reviews.
    """
    flagged = [label for label in current if label in NON_FAILURE_LABELS]
    if flagged:
        return 'Low'
    if structured:
        return 'High'
    return 'Medium'


def classify_all(rules, issues):
    candidates = []
    for issue in issues:
        proposal = classify(rules, issue)
        if proposal:
            candidates.append(proposal)
    return sorted(candidates, key=lambda c: c['number'], reverse=True)


def summary_text(issues, candidates, repo_labels=None):
    structured = [c for c in candidates if c['structured']]
    free_form = [c for c in candidates if not c['structured']]
    already = [c for c in candidates if TEST_FAILURE_LABEL in c['current']]
    needs_label = [c for c in candidates if TEST_FAILURE_LABEL in c['add']]
    flagged = [c for c in candidates if c['confidence'] == 'Low']
    added = Counter(label for c in candidates for label in c['add'])
    by_confidence = Counter(c['confidence'] for c in candidates)

    lines = [
        'Dry-run summary (no changes made)',
        f'  Open issues evaluated:                         {len(issues)}',
        f'  Candidates (classified as {TEST_FAILURE_LABEL}):          {len(candidates)}',
        f'    from the failing test report template:        {len(structured)}',
        f'    free-form reports:                            {len(free_form)}',
        f'  Candidates already labeled {TEST_FAILURE_LABEL}:           {len(already)}',
        f'  Candidates that would gain {TEST_FAILURE_LABEL}:           {len(needs_label)}',
        f'  Candidates also tagged enhancement/epic/etc.:   {len(flagged)}',
        '  Candidate confidence: ' + ', '.join(f'{k}={by_confidence.get(k, 0)}' for k in ('High', 'Medium', 'Low')),
        '  Labels that would be added:',
    ]
    lines += [f'    {label:<16} {count}' for label, count in sorted(added.items(), key=lambda kv: (-kv[1], kv[0]))] \
        or ['    (none)']
    if repo_labels is not None:
        missing = sorted({label for c in candidates for label in c['proposed']} - repo_labels)
        lines.append('  Proposed labels missing from the repository: ' + (', '.join(missing) if missing else 'none'))
    return '\n'.join(lines)


def detail_text(candidates):
    out = []
    for c in candidates:
        out.append(f"#{c['number']}  {c['title']}")
        out.append(f"    existing: {', '.join(c['current']) or '-'}")
        out.append(f"    add:      {', '.join(c['add']) or '- (nothing to add)'}")
        out.append(f"    kept:     {', '.join(label for label in c['proposed'] if label in c['current']) or '-'}")
        out.append(f"    confidence: {c['confidence']}  ({'template' if c['structured'] else 'free-form'})")
        for hit in c['evidence']:
            snippet = hit.snippet.replace('\n', ' ')
            out.append(f"      {hit.label:<14} <- {hit.matcher:<5} {hit.rule_id:<18} {snippet[:70]!r}")
        out.append('')
    return '\n'.join(out)


def report_markdown(repo, issues, candidates, reviews):
    lines = [
        f'# Candidate review verification: `{repo}` testFailure labeler (#8060)',
        '',
        'Generated by `scripts/labeler/backfill_test_failure_labels.py --report`.',
        '',
        '```text',
        summary_text(issues, candidates),
        '```',
        '',
        '| Issue | Title | Existing labels | Labels to add | Evidence | Confidence | Review note |',
        '| :--- | :--- | :--- | :--- | :--- | :---: | :--- |',
    ]
    for c in candidates:
        review = reviews.get(str(c['number']), {})
        confidence_value = review.get('confidence', c['confidence'])
        evidence = '; '.join(sorted({f'{h.label}: {h.matcher} `{h.snippet.strip()[:40]}`'
                                     for h in c['evidence'] if h.label == TEST_FAILURE_LABEL}))
        title = c['title'].replace('|', '\\|')
        lines.append(f"| [#{c['number']}]({c['url']}) | {title} | {', '.join(c['current']) or '-'} | "
                     f"{', '.join(c['add']) or '-'} | {evidence.replace('|', '\\|')} | {confidence_value} | "
                     f"{review.get('note', '').replace('|', '\\|')} |")
    lines.append('')
    return '\n'.join(lines)


def apply_labels(repo, candidates, only, repo_labels):
    """
    Add the proposed labels with `gh issue edit --add-label`. Adding an existing label is a no-op.
    Candidates that already carry a NON_FAILURE_LABELS label are never modified.
    """
    failures = 0
    for c in candidates:
        if only and c['number'] not in only:
            continue
        flagged = [label for label in c['current'] if label in NON_FAILURE_LABELS]
        if flagged:
            print(f"#{c['number']}: skipped, tagged {', '.join(flagged)}")
            continue
        add = [label for label in c['add'] if label in repo_labels]
        skipped = [label for label in c['add'] if label not in repo_labels]
        if skipped:
            print(f"#{c['number']}: skipping labels that do not exist in {repo}: {', '.join(skipped)}",
                  file=sys.stderr)
        if not add:
            print(f"#{c['number']}: nothing to add")
            continue
        try:
            run_gh(['issue', 'edit', str(c['number']), '--repo', repo, '--add-label', ','.join(add)])
            print(f"#{c['number']}: added {', '.join(add)}")
        except GhError as e:
            failures += 1
            print(f"#{c['number']}: {e}", file=sys.stderr)
    return failures


def parse_issue_numbers(text):
    try:
        return {int(part) for part in re.split(r'[,\s]+', text.strip().lstrip('#')) if part}
    except ValueError as e:
        raise argparse.ArgumentTypeError(f'not a list of issue numbers: {text!r}') from e


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--summary', action='store_true', help='dry-run: candidate counts and breakdown')
    mode.add_argument('--detail', action='store_true', help='dry-run: per-issue label diff and evidence')
    mode.add_argument('--report', metavar='FILE', help='write a Markdown verification report to FILE')
    mode.add_argument('--apply', action='store_true', help='add the proposed labels (changes GitHub issues)')
    mode.add_argument('--event', metavar='FILE', help='evaluate a single GitHub issue event from FILE and apply labels')
    parser.add_argument('--repo', default=DEFAULT_REPO, help=f'default: {DEFAULT_REPO}')
    parser.add_argument('--config', default=DEFAULT_CONFIG, help=f'default: {DEFAULT_CONFIG}')
    parser.add_argument('--issues-file', help='read issues from a `gh issue list --json` file instead of GitHub')
    parser.add_argument('--only', type=parse_issue_numbers, default=set(),
                        help='restrict --detail/--apply to these issue numbers (comma separated)')
    parser.add_argument('--reviews', help='JSON file {"<issue>": {"confidence": ..., "note": ...}} used by --report')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    rules = load_config(args.config)

    if args.event:
        with open(args.event, encoding='utf-8') as f:
            event = json.load(f)
        event_issue = event.get('issue')
        if not event_issue:
            return 0
        try:
            # The payload is a snapshot from when the event fired. A run that waited in the concurrency queue
            # would see stale text and labels, so evaluate the issue as it is now.
            issue = fetch_issue(args.repo, event_issue['number'])
            proposal = classify(rules, issue)
            if not proposal:
                return 0
            repo_labels = fetch_repo_labels(args.repo)
        except GhError as e:
            print(f'::error::{e}')
            return 1
        return 1 if apply_labels(args.repo, [proposal], args.only, repo_labels) else 0

    issues = fetch_issues(args.repo, args.issues_file)
    candidates = classify_all(rules, issues)

    repo_labels = None
    if not args.issues_file:
        repo_labels = fetch_repo_labels(args.repo)

    if args.summary:
        print(summary_text(issues, candidates, repo_labels))
    elif args.detail:
        print(detail_text([c for c in candidates if not args.only or c['number'] in args.only]))
    elif args.report:
        reviews = {}
        if args.reviews:
            with open(args.reviews, encoding='utf-8') as f:
                reviews = json.load(f)
        with open(args.report, 'w', encoding='utf-8') as f:
            f.write(report_markdown(args.repo, issues, candidates, reviews))
        print(f'wrote {args.report} ({len(candidates)} candidates)')
    elif args.apply:
        if repo_labels is None:
            print('--apply needs live repository labels; do not combine it with --issues-file', file=sys.stderr)
            return 2
        return 1 if apply_labels(args.repo, candidates, args.only, repo_labels) else 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
