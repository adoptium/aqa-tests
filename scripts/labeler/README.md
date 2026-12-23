<!--
Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

https://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

# Failing Test Issue Labeler

Adds the `testFailure` label, plus matching operating system, architecture and test suite type labels, to issues that report a failing test (see [#8060](https://github.com/adoptium/aqa-tests/issues/8060)). `JDK*` version labels are not added; they are reserved for release triage.

| File | Purpose |
| :--- | :--- |
| [`.github/labeler.yml`](../../.github/labeler.yml) | The regex rules that decide which labels an issue gets. |
| [`.github/workflows/labeler.yml`](../../.github/workflows/labeler.yml) | Labels issues automatically when they are opened, reopened or edited. |
| [`.github/ISSUE_TEMPLATE/bug_report.md`](../../.github/ISSUE_TEMPLATE/bug_report.md) | The "Failing test report" template, which defaults to `labels: 'testFailure'`. |
| [`backfill_test_failure_labels.py`](backfill_test_failure_labels.py) | Command line tool used by the workflow, and used by hand to preview rule changes and label existing issues. |
| [`labeler_config.py`](labeler_config.py) | Loads `.github/labeler.yml` and evaluates its rules. |
| [`tests/`](tests) | Unit tests for the rules and the command line tool. |

## How new issues are labeled

The [Labeler workflow](../../.github/workflows/labeler.yml) runs when an issue is **opened**, **reopened** or **edited**, and on no other event. It runs:

```bash
python scripts/labeler/backfill_test_failure_labels.py --event "$GITHUB_EVENT_PATH" --repo "$GITHUB_REPOSITORY"
```

The script takes only the issue number from the event payload, fetches the issue as it is now with `gh issue view`, and evaluates the rules on that. A run that waited behind another run for the same issue therefore sees the latest title, body and labels, including a non-failure label added in the meantime. Nothing happens unless the issue is classified as `testFailure`. For a failing test report, it adds `testFailure` and every context label that matches. An issue that already carries `enhancement`, `epic`, `release triage`, `discussion` or `docs` is skipped and gets no labels.

- **Labels are only added, never removed.** The labeler never removes a label, and running it again on an unchanged issue adds nothing.
- A proposed label that does not exist in the repository is skipped with a message, so renaming or deleting a label does not break the workflow.
- Issues created from the "Failing test report" template already have `testFailure` from the template. The workflow adds the context labels, and also covers issues that were written by hand.
- The workflow needs `issues: write` permission and passes `GITHUB_TOKEN` to the [GitHub CLI](https://cli.github.com/) as `GH_TOKEN`. `gh` is the only external command the script runs.

## Rules in `.github/labeler.yml`

The file uses a `version: v1` format. A rule fires when any of its matchers matches, and only the `title` and `body` matchers are used. The patterns are evaluated by [`labeler_config.py`](labeler_config.py) with Python's `re` module in ASCII mode.

### `testFailure`

An issue is a failing test report if either rule matches. Fenced code blocks (opened by three or more backticks or tildes) are removed from the body before the rules are evaluated, so text in pasted console output never counts. A fence indented four or more spaces is not a fence.

1. **Template report.** The body has a line that starts with `**Failing Test Info**`. The title and `Jenkins Test Job Name:` are not checked by this rule, so a title that merely contains `FAILED` is not enough.
2. **Free-form report.** The title contains a failure word (`fail`, `failed`, `failing`, `failure` and their upper-case forms) together with something that identifies a test, such as a `.java` or `.sh` file, a `jdk_*` or `hotspot_*` target, a `*Test` name, a Jenkins job name like `extended.openjdk_...`, or the phrase "test failure". Titles about workflows, pipelines, automation or enhancements (for example "Fail fast if ...", "Workflow build FAILED on windows") are excluded, as are titles containing `triage`, `dashboard`, `summary`, `notification`, `document`, `metrics` or `proposal` (for example "Document how to triage test failures"). The exclusions are a list of words, so other titles about handling failures can still match.

### Context labels

| Labels | Taken from |
| :--- | :--- |
| `windows`, `linux`, `mac`, `aix`, `alpine` | Operating system |
| `arch:x86-64`, `arch:s390x`, `arch:ppc64le`, `arch:armv7l` | Architecture |
| `type:openjdk`, `type:functional`, `type:system`, `type:jck`, `type:perf`, `type:external` | The `<group>.<type>` part of the Jenkins job name, such as `extended.openjdk` |

Context labels are only proposed for issues that are classified as `testFailure`, and they come only from:

- the issue **title**, and
- the first line of the body that starts with `Jenkins Test Job Name:`, comes after the `**Failing Test Info**` marker and is outside any fenced code block.

They are never taken from the rest of the body, so text in pasted console output cannot add labels. The template's own placeholder job name (`Test_openjdk8_hs_extended.openjdk_arm_linux_testList_0`, with or without the `(Example: ...)` brackets) is ignored.

Other behaviours worth knowing:

- "except windows" (or any other `except <name>`) in a title does not add that label.
- A bare "ARM" does not add `arch:armv7l`. Only 32-bit ARM spellings such as `arm32`, `armv7l` and `arm-linux` do.
- There are no `JDK*` rules. JDK version labels are reserved for release triage, so a JDK version in a title or job name adds nothing.
- There are no labels for riscv64, aarch64, arm64 or Ubuntu, so those add nothing.

### Writing patterns

Keep new patterns to syntax that Python `re` and JavaScript `RegExp` share. `labeler_config.py` rejects the Python-only constructs (inline flags such as `(?i)`, `(?P<name>...)`, `\A`, `\Z`, possessive quantifiers), and the tests fail if a pattern uses one.

- Spell out case variants instead of using inline flags, for example `[Ww]indows`.
- Do not use `\b`. It treats `_` as a word character, and Jenkins job names such as `Test_openjdk8_hs_extended.openjdk_x86-64_windows` use `_`. Use `(?<![A-Za-z0-9])` and `(?![A-Za-z0-9])` instead.
- Single-quote YAML strings so that `\n` and `\*` reach the regex unchanged.

## Previewing and labeling existing issues

Run the commands from the repository root. They read the open issues of `adoptium/aqa-tests` through `gh`, so `gh auth login` must have been run. Use `--repo OWNER/NAME` to target another repository and `--config FILE` to try a different rules file.

### Preview what the rules would do

These commands change nothing on GitHub.

```bash
# Counts: how many issues would be labeled, with a breakdown by label and confidence
python scripts/labeler/backfill_test_failure_labels.py --summary

# One entry per candidate: existing labels, labels to add, and the matcher text behind each one
python scripts/labeler/backfill_test_failure_labels.py --detail
python scripts/labeler/backfill_test_failure_labels.py --detail --only 7782,7692

# The same information as a Markdown table, written to FILE
python scripts/labeler/backfill_test_failure_labels.py --report review.md
```

- A *candidate* is an open issue that the rules classify as `testFailure`.
- Each candidate gets a confidence value: **High** for template reports, **Medium** for free-form reports, and **Low** when the issue already carries `enhancement`, `epic`, `release triage`, `discussion` or `docs`. `--apply` and `--event` skip these Low candidates.
- `--summary` also lists any proposed label that does not exist in the repository.
- `--report` only writes Markdown. The "Dry-run summary (no changes made)" heading in the report is fixed text. Pass `--reviews FILE` with `{"<issue number>": {"confidence": "...", "note": "..."}}` to replace the confidence value and add a review note per issue.

### Previewing against a saved copy of the issues

To run several previews against the same data, save the issues once and pass the file with `--issues-file`:

```bash
gh issue list --repo adoptium/aqa-tests --state open --limit 1000 \
  --json number,title,body,labels,url > issues.json

python scripts/labeler/backfill_test_failure_labels.py --summary --issues-file issues.json
```

With `--issues-file` the script does not contact GitHub, so the summary has no "Proposed labels missing from the repository" line. `--apply` refuses `--issues-file` and exits with status 2.

### Label the existing issues

Preview first, then apply. `--apply` adds the proposed labels with `gh issue edit --add-label`. It only adds labels and can be run again safely.

```bash
# Try a few issues first
python scripts/labeler/backfill_test_failure_labels.py --apply --only 7782,7692

# Then everything
python scripts/labeler/backfill_test_failure_labels.py --apply
```

Your `gh` account needs permission to edit issues in the repository. The script prints one line per issue and exits with status 1 if any issue could not be updated.

## Running the tests

The tests need at least Python 3.14 (the workflow uses 3.14) and PyYAML. They use the standard library `unittest`, so nothing else is required:

```bash
pip install --require-hashes -r scripts/labeler/requirements.txt
python -m unittest discover -s scripts/labeler/tests -t scripts/labeler
```

To run one test file, pass its module name, for example `python -m unittest tests.test_labeler_regex` from `scripts/labeler`.

#### (Optional) run with `pytest` for better error reporting

`pytest` is not in `requirements.txt`, because the workflow does not need it and the hashes in that file make `pip` reject any unpinned package in the same command. Install it separately:

```bash
pip install pytest
python -m pytest scripts/labeler -q
```

When you change `.github/labeler.yml`, add or update a case in `tests/test_labeler_regex.py`. The tests also check that every label the rules can add is in `REPO_LABELS`, a snapshot of the repository's labels at the top of that file, and that no obsolete label is ever added. Update the snapshot when labels are added to or removed from the repository.

## Troubleshooting

- **The workflow ran but added nothing.** The issue was not classified as `testFailure`, it already had every label that matched, or it carries a non-failure label such as `enhancement` or `epic` and was skipped. After an edit, the new title or body may simply not match anything new. Run `--detail --only <number>` to see which rules matched. The title and the first `Jenkins Test Job Name:` line outside a fenced code block are the only text that adds context labels.
- **A label I removed came back.** The next edit or reopen of the issue runs the rules again, and the label is added again if they still match. Add a non-failure label such as `enhancement` to stop this, or edit the text so the rules no longer match.
- **`gh` errors in the workflow log.** The script exits with status 1 if `gh issue edit` fails for the issue. If `gh issue view` or `gh label list` fails, for example because of a network problem or missing permissions, the script prints an `::error::` line with the `gh` message and exits with status 1. It does not retry.
- **A configuration error mentioning JavaScript.** A pattern uses syntax that Python and JavaScript do not share. See [Writing patterns](#writing-patterns).
