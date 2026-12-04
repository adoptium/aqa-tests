# retestClosedIssues — Integration Guide

This document explains how to deploy the retestClosedIssues pipeline into a running
Jenkins+aqa-tests environment, and how to test it.  Follow sections 1–7 in order.
For what the scripts do and how they decide what to remove, see `README.md`.

---

## 1. File locations inside aqa-tests

The files are already at their correct locations within this repository:

| File | Path in aqa-tests |
|---|---|
| Jenkins pipeline | `buildenv/jenkins/retestClosedIssues.groovy` |
| Exclude file parser (emits `EXCLUDE_FILE`) | `scripts/disabled_tests/exclude_parser.py` |
| Issue status script (stdlib rewrite, no pip) | `scripts/disabled_tests/issue_status.py` |
| Exclusion removal script | `scripts/disabled_tests/remove_exclusions.py` |
| Unit tests | `scripts/disabled_tests/tests/` |
| CI workflow | `.github/workflows/test-grinder-maker.yml` |

`retestClosedIssues.groovy` lives in `buildenv/jenkins/` alongside all other
aqa-tests pipeline files (`aqaTestPipeline.groovy`, `perfPipeline.groovy`, etc.).

The pipeline works only in the SCM checkout (`$WORKSPACE`, from `checkout scm`).  It
does not clone `adoptium/aqa-tests` or any other repository.  The scripts it runs
(`exclude_parser.py`, `issue_status.py`, `remove_exclusions.py` and `common/`), the
ProblemList files it reads and edits, and the branch it commits to are all in that
checkout.  So:

- A change to any script in `scripts/disabled_tests/` takes effect as soon as the job
  runs from the branch that holds it.
- The ProblemLists it retests are the ones on the branch the job runs from.  To retest
  upstream's lists, run the job from a branch that matches upstream.
- The branch is pushed to the repository the checkout came from (see Stage 4 in
  section 6).

Stage 4 runs:

```
python3 scripts/disabled_tests/remove_exclusions.py \
    --keys-file passing_keys.txt \
    --workspace .
```

If you move a script, update the path in `retestClosedIssues.groovy`.

---

## 2. Jenkins credentials

Create two Jenkins credentials before registering the job.

### 2a. GitHub token for issue_status.py (`aqa-github-token`)

Used by `issue_status.py` to query the GitHub API for issue statuses without hitting
anonymous rate limits.  Stage 1 gives it the token in the environment variable
`AQA_ISSUE_TRACKER_GITHUB_TOKEN` (and the `AQA_GITHUB_USER` parameter as
`AQA_ISSUE_TRACKER_GITHUB_USER`), not as `--github-token` / `--github-user`.

- **Kind:** Secret text
- **ID:** `aqa-github-token`  *(or override via the `AQA_GITHUB_TOKEN` parameter)*
- **Scope:** `public_repo` (read-only access to public repos) is enough.

### 2b. GitHub token for pushing the branch (`github-token`)

Used only by the `git push` in Stage 4.  It is not needed if `GITHUB_USER` is blank.

- **Kind:** Secret text
- **ID:** `github-token`  *(or override via the `GITHUB_TOKEN` parameter)*
- **Scope:** `repo` (write access to the repository the job's SCM checkout came from,
  because that is where the branch is pushed)

TARGET resolution (Stage 2) does not use a token.  It probes
`raw.githubusercontent.com` with unauthenticated `curl --head` requests.

### How the tokens are passed

Neither token appears on a command line or in a URL.  Jenkins masks credentials in
the build log, but that does not stop another user on the agent reading them from
`ps`, so the pipeline keeps them out of process arguments:

- `issue_status.py` reads its token from the environment (see 2a).  The
  `--github-token` option still exists for local use, but the environment variable
  is safer.
- Stage 4 pushes with `GIT_ASKPASS`.  It writes a small helper script,
  `$WORKSPACE/aqa-askpass.sh`, containing only `echo "$GH_TOKEN"`, so the file holds no
  secret.  git runs it to get the password for the plain URL
  `https://x-access-token@github.com/<repo>.git`.  The helper is deleted afterwards,
  even if the push fails.

The token is still in the environment of the process that uses it, which only the
same user (or root) can read.  Use a fine-grained token limited to the one
repository (contents: write for the push token) to limit the damage if one leaks.

---

## 3. Jenkins job registration

1. In Jenkins, create a new **Pipeline** job (not Multibranch).
2. Under **Pipeline → Definition**, choose **Pipeline script from SCM**.
3. Set **SCM** to Git, pointing at your aqa-tests fork.
4. Set **Script Path** to:
   ```
   buildenv/jenkins/retestClosedIssues.groovy
   ```
5. Save.  Do **not** run yet — complete section 4 first.

This pipeline supersedes the earlier `buildenv/jenkins/triggerGrinder.groovy`, which is
kept for now.  That script calls `disabledTestParser/` scripts, which are not in the
repository, so it cannot run as it stands.  Use `retestClosedIssues.groovy` for new
jobs; any job still pointing at `triggerGrinder.groovy` should be re-pointed at this
script.

---

## 4. Pipeline parameters

Define the following parameters on the Jenkins job:

| Name | Type | Default | Description |
|---|---|---|---|
| `JDK_VERSIONS` | String | *(empty)* | Comma-separated JDK major versions to process, e.g. `11,17,21,25`.  Empty means all versions found. |
| `JDK_IMPL` | String | *(empty)* | Selects which vendor exclude files Stage 1 scans (e.g. `openj9`).  Only hotspot entries are retested or modified whatever the value. |
| `MAX_FIXED` | String | `0` | Passed to `issue_status.py --max-fixed`.  Limits how many closed issues are processed; the ones chosen are picked at random.  `0` means no limit.  Use a small number (e.g. `3`) for a smoke-run. |
| `MAX_GRINDERS` | String | `100` | Cap on Grinder jobs launched in Stage 2.  See "Selection when there are too many jobs" below. |
| `GRINDER_JOB` | String | `Grinder` | Jenkins job name of the Grinder job. |
| `GITHUB_USER` | String | *(empty)* | Git author name for the Stage 4 commit.  **If blank**, Stage 4 does not push; it archives a patch file instead and prints manual `git am` steps. |
| `GITHUB_TOKEN` | String | `github-token` | Jenkins credential ID for the push token. |
| `AQA_GITHUB_TOKEN` | String | `aqa-github-token` | Jenkins credential ID for the token passed to `issue_status.py`. |
| `AQA_GITHUB_USER` | String | *(empty)* | GitHub username for `issue_status.py --github-user`.  Can also be set as a Jenkins environment variable. |

### Selection when there are too many jobs

Retesting is randomised, so repeated runs don't keep retrying the same tests.

- With `MAX_FIXED` set, `issue_status.py` picks which closed issues to look at at random.
- If Stage 2 has more jobs than `MAX_GRINDERS`, it groups jobs by JDK version and
  test, shuffles the groups (seeded with the build number), and adds whole groups
  until the cap is reached.  All of a test's platforms are kept together, because a broad exclusion such as
  `linux-all` is only removed if every platform it covers passed.
- A test that needs more platforms than `MAX_GRINDERS` can never be selected.  The
  log lists these tests; raise `MAX_GRINDERS` to include them.
- Each build chooses differently.  The shuffle is written out in the pipeline script
  rather than calling `Collections.shuffle` or `Random`, so it works under the Jenkins
  script sandbox without an administrator approving anything.

---

## 5. Agent label

Every `node()` in the pipeline (Stages 1, 2 and 4) requests:

```groovy
node('hw.arch.x86&&sw.os.linux&&ubuntu&&(ci.role.test||ci.agent.dynamic)')
```

The agent must have:
- **Python 3.9+** (3.11 recommended — matches the CI workflow)
- **git**
- **curl** (TARGET resolution probes, and the supported-platforms download)
- **jq** (Stage 1 flattens the parser's JSON arrays with it)

pip is **not** required.  If your agents use a different label expression, update all
the `node()` calls in `retestClosedIssues.groovy`.

---

## 6. Pipeline stages in brief

1. **Parse disabled tests.**  Lists the ProblemList files (main directory,
   `alpine/`, and the `vendors/<JDK_IMPL>/` directory if it exists), runs
   `exclude_parser.py`, then `issue_status.py`.  The parser records the file each
   exclusion came from as `EXCLUDE_FILE`.  Only closed issues for hotspot are kept.
   Entries are dropped if the issue is not fixed in that JDK version.  It also
   downloads the Adoptium supported-platforms data
   (`adoptium/adoptium.net`, `src/data/supported-platforms.json`), once.  The run
   fails if the data can't be downloaded or understood.
2. **Launch Grinder jobs.**  Expands platform tokens (`linux-all` and so on) into
   concrete platforms.  Entries from the `alpine/` files run on the Alpine Grinder
   platforms, `x86-64_alpine-linux` and `aarch64_alpine-linux`; any other platform
   they name (macOS, s390x and so on) is skipped.  A test is not run on a platform
   whose Adoptium category does not support its JDK version (a category supports a
   version if any of its distros does; a JDK version missing from the data is
   treated like the highest one listed for that category; the Alpine platforms use
   the two Alpine Linux categories).  A platform with no category (Solaris, z/OS,
   x86-32 Windows) is skipped too, because support can't be confirmed.  The
   pipeline then resolves each test's `TARGET` against the OpenJDK repos.  Tests
   that were skipped, for any of these reasons or because the test can't be found,
   are listed in the PR description.  It de-duplicates by JDK, platform, test and
   exclude file, applies `MAX_GRINDERS`, and runs Grinder.
   Each job's result is recorded as `PASS`, `FAIL`, `ABORTED` (e.g. timed out) or
   `ERROR`.
3. **Summarise results.**  Prints, per JDK version, how many tests passed out of those
   retested, plus the number aborted.
4. **Push unexclusion branch.**  Runs `remove_exclusions.py` on the passing results.
   Each exclude file is judged only on the jobs that came from it; for the `alpine/`
   files, `linux-all` needs only Alpine x64, plus Alpine aarch64 from JDK 21.  If anything
   changed, it commits and pushes branch `auto-unexclude-<build>` to the repository
   the SCM checkout came from (its `origin`, which must be on github.com) and prints a
   compare URL for creating the PR.  The compare URL's base branch is the branch the
   job runs from (`CHANGE_TARGET`, `BRANCH_NAME` or `GIT_BRANCH`), or `master` if none
   is set.  It does not call the GitHub REST API, create the PR or assign a reviewer.
   If `GITHUB_USER` is blank, the push fails, or `origin` is not a GitHub repository
   (the last two make the build `UNSTABLE`), it archives
   `unexclude-build-<build>.patch` and prints the manual steps instead.  That patch is
   made from the SCM checkout, so it may not apply cleanly to another repository whose
   exclude files differ.

Failure handling to be aware of:
- A URL whose GitHub requests keep failing is skipped after its retries run out
  (waiting at most 120s per URL).  Skipped URLs are listed at the end of the Stage 1
  log and do not fail the build.
- `ABORTED` and `FAIL` Grinder results are kept separate, and neither unexcludes a test.
- `linux-all` is considered covered by s390x, ppc64le, x86-64 and aarch64 only; arm and
  riscv64 are not required.

---

## 7. First run checklist

Before running with `MAX_FIXED=0` against the full issue list, do a quick
smoke-run:

1. Set `MAX_FIXED=3` and `JDK_VERSIONS=25` (or whichever version you want to test).
2. Trigger a manual build.
3. Verify Stage 1 logs show a small number of candidates (≤3).
4. Verify Stage 2 resolves TARGET values — check for `TARGET resolution complete` in the log.
5. Verify Stage 3 prints the summary block.
6. If any tests passed, verify Stage 4 pushes `auto-unexclude-<build>` (or archives a
   patch if `GITHUB_USER` is blank) and prints a compare URL.
7. Open the compare URL only if you want a PR.  Delete the test branch afterwards.

---

## 8. What the pipeline does NOT do

- It does **not** modify `master` directly — it only pushes a branch.
- It does **not** clone or fetch anything.  Whatever the SCM checkout holds is what it
  retests and edits.
- It does **not** create the PR, call the GitHub REST API, or assign a reviewer.
  A human opens the PR from the printed URL and reviews it.
- It does **not** retest or modify non-hotspot exclusions (openj9, ibm, etc.),
  regardless of `JDK_IMPL`.
- It does **not** remove exclusions for tests whose issue is still open.
- It does **not** remove exclusions for solaris or z/OS platform tokens.
- It does **not** run a test more than once per build (de-duplication by record key).
- It does **not** remove an exclusion that only partly passed.  A broad exclusion
  is only removed if every platform it covers passed; otherwise it is narrowed or left.

---

## 9. Running the tests

CI (`.github/workflows/test-grinder-maker.yml`) runs the following on Linux, from
`scripts/disabled_tests/`:

```bash
python3 -m unittest -v \
    tests.test_remove_exclusions \
    tests.test_issue_status \
    tests.test_exclude_parser \
    tests.test_issue_filter \
    tests.test_pipeline
```

`test_remove_exclusions`, `test_issue_status`, `test_exclude_parser` and
`test_issue_filter` need only Python and make no network calls.

`test_pipeline` runs the **real** `retestClosedIssues.groovy` through
`tests/pipeline_harness.groovy`, with the Jenkins steps stubbed:
- Shell steps run for real under bash, in a temporary workspace that is itself a git
  repo (the "SCM checkout"), with a fake `origin`.  The tests check that nothing is
  cloned, fetched or reset, and that the push and compare URLs come from `origin`.
- `curl` probes, the supported-platforms download, GitHub issue lookups and Grinder results are faked.
- `git push` is recorded exactly as written, and never executed.  The tests check
  that the token is in neither the command nor the URL, and that the `GIT_ASKPASS`
  helper prints it from the environment, holds no secret itself, and is removed.
- Issue tracker requests are logged (the `Authorization` header only), so the tests
  can check that `issue_status.py` still gets the token without a command-line flag.

It needs a POSIX shell with `groovy`, `bash`, `jq`, `git` and `python3` on `PATH`.  On
Windows, run it from WSL; without those tools the tests are skipped, not failed.
The suite takes a few minutes.

```bash
cd scripts/disabled_tests
python3 -m unittest tests.test_pipeline
```

Other test files in `tests/` (`test_exclude_openjdk.py`, `test_playlist_parser.py`)
are not part of this workflow; some of them already fail independently of this work.
