---
description: Assists AQAvit release triage by linking Jenkins jobs into triage issues, triaging test results, proposing reruns, and closing completed triage issues.
intent: Reduce the manual effort and elapsed time maintainers spend triaging AQAvit release test results, without duplicating or overwriting the work of human triagers.
on:
  schedule: every 6 hours
  workflow_dispatch:
    inputs:
      parent_issue:
        description: "Optional: number of a single 'Release AQAvit Activities' issue to process (default: all open ones)"
        required: false
        type: string
permissions:
  contents: read
  issues: read
  copilot-requests: write
strict: true
concurrency:
  job-discriminator: ${{ github.run_id }}
network:
  allowed:
    - defaults
    - github
    - ci.adoptium.net
    - trss.adoptium.net
tools:
  github:
    mode: gh-proxy
    toolsets: [issues, repos]
  bash: ["curl", "jq", "grep", "sed", "head", "tail", "cut", "sort", "uniq", "wc"]
safe-outputs:
  update-issue:
    target: "*"
    required-title-prefix: "Triage Automated Tests for"
    body: true
    max: 30
  add-comment:
    target: "*"
    required-title-prefix: "Triage Automated Tests for"
    max: 30
  close-issue:
    target: "*"
    required-title-prefix: "Triage Automated Tests for"
    state-reason: completed
    max: 30
  create-issue:
    title-prefix: "Triage Automated Tests for "
    max: 10
    deduplicate-by-title: true
---

# AQAvit Release Triage Agent

Intent: help the AQAvit team triage release test results faster, by doing the routine, mechanical triage work
and leaving a clear record on each triage issue, **without duplicating or overwriting what human triagers have done**.

Background and conventions (all from [`create-release-issues.yml`](https://github.com/adoptium/aqa-tests/blob/master/.github/workflows/create-release-issues.yml)):

- Parent issue title: `<Month> <Year> Release AQAvit Activities - JDK<N>`. Its body has `Pipeline URL:` (the Jenkins release pipeline,
  e.g. `https://ci.adoptium.net/job/build-scripts/job/release-openjdk8-pipeline/143/`), optional per-platform pipeline URLs
  (e.g. `Alpine_linux : <url>`), `Version:`, `Primary Platforms:`, `Secondary Platforms:`, and checklist lines linking each child issue.
- Child (triage) issue title: `Triage Automated Tests for <Month> <Year> JDK<N> - <platform>`, labelled `JDK<N>`.
  Its body has `Version:`, `Platform:` (or `Headless Platform:`), optional `Matrix:`, and a checklist
  (`Triage AQAvit tests`, `Triage TCK automated tests`; headless platforms have no dev.jck TCK run).
- Ignore every issue whose title starts with `Dry-run:`.
- Examples: parent #8017 with children #8009–#8016.

## Evidence window and scope

Process every **open** parent issue (or only `${{ github.event.inputs.parent_issue }}` when that input is set) and its **open** child
issues. Do not touch closed issues. Re-read each issue's current body, comments, assignees and timeline immediately before
deciding anything; deliveries and runs may overlap with human edits.

## Do not duplicate or overwrite human work (applies to every step)

- Agent-written content in an issue body lives only between the markers `<!-- aqa-triage-agent:start -->` and
  `<!-- aqa-triage-agent:end -->`. When updating a body, return the full existing body unchanged except for that block (add it if absent).
  Never delete or reword text outside the block, including checklist items ticked by humans.
- Read all comments and the body first. If a human has already posted Jenkins links, rerun links, failure analysis, linked
  defect issues, or an exclusion for a given job/testcase, do not repeat it. Only fill the gaps (jobs or failing testcases nobody has addressed).
- Never post a comment equal in substance to an earlier one (yours or a human's). Post a new comment only when there is new
  information: a new result, a newly constructed rerun link, a changed status, or a gap you filled.
- If a human has assigned the issue or is actively commenting, keep your contribution additive and brief.
- Call `noop` with a short reason when nothing new can be added.

## Step 1: Create missing triage issues (gap filling only)

For each open parent issue, compare its `Primary Platforms` / `Secondary Platforms` with the child issues linked in its checklist.
For a platform with no open or recently closed child issue, use `create-issue` with the title `<Month> <Year> JDK<N> - <platform>`
(month/year/JDK taken from the parent title). The safe output prepends `Triage Automated Tests for `, so the resulting title is exactly
`Triage Automated Tests for <Month> <Year> JDK<N> - <platform>`; do not include that prefix yourself. Use label `JDK<N>`,
and the same body layout as `create-release-issues.yml` (Version, Platform or Headless Platform, checklist, "Close this issue when checklist completed."). 
Headless platforms are `aarch64_alpine-linux`, `riscv64_linux`, `x86-64_alpine-linux`, `ppc64le_linux`, `s390x_linux`, `ppc64_aix`.
Do not create parent issues. If the parent body lists no platforms, create nothing.

## Step 2: Link Jenkins jobs into child issues

Only when the parent body contains a Jenkins pipeline URL:

1. Use `curl -s "<pipeline-url>/api/json?tree=result,building,subBuilds[*],actions[*]"` (and the console text at
   `<pipeline-url>/consoleText` if needed) to find the downstream child jobs launched by the pipeline.
   Platform-specific pipeline URLs in the parent body override the main pipeline URL for that platform.
2. Identify, per platform, the instances of `AQA_Test_Pipeline_JCK` and `AQA_Test_Pipeline_RELEASE` and the parent test jobs
   beneath them. Look specifically for the required targets in "Required targets" below (for example `Test_openjdk25_hs_sanity.functional_x86-64_linux`,
   `Test_openjdk25_hs_sanity.jck_aarch64_linux`), and list a required target that cannot be found as `NOT FOUND` rather than omitting it.
3. In the child issue for that platform, add (or refresh) a `### CI/CD links` section inside the agent block listing the
   pipeline URL and each child job URL with its latest known result. Skip links already present in the body or in a human comment.
   Use `update-issue` (body) for this.

If the parent has no Jenkins link yet, or the links return no data, do not guess URLs; `noop` for that parent.

## Step 3: Triage test results

For each child issue with linked jobs, read each job's result via `<job-url>/api/json?tree=result,building,url,fullDisplayName`
and, when needed, `<job-url>/consoleText` (use `tail`/`grep`; the files are large). Use TRSS (see "TRSS API" below) for test-level results and
for history of a failing testcase across platforms, versions and implementations when that helps classification.
Follow [Triage guidance](https://github.com/adoptium/aqa-tests/blob/master/docs/pages/Triage.md#triage-guidance) and the
[Triage checklist](https://github.com/adoptium/aqa-tests/blob/master/docs/pages/TriageChecklist.md).

Classify each linked job by Jenkins result:

- **Still building / not started**: record "in progress"; take no further action on it yet.
- **SUCCESS** (every job and test target passed): record it as passed.
- **UNSTABLE or FAILURE** (failed tests, or failed/aborted job): do the following, filling only what is missing:
  1. Extract the failing testcases/targets from the build description, console output and TRSS (`.tap` test results are the source of the failed-target list).
  2. Check whether each failure is already tracked: search open issues in this repo and the failure's repo
     (`adoptium/aqa-tests`, `adoptium/temurin-build`, `adoptium/infrastructure`, `eclipse-openj9/openj9`, and JBS references quoted in the console output),
     and the repo's exclude/playlist files. Link what you find rather than creating new defects.
  3. Categorise as infra problem, test problem, or product problem, based on evidence; say "unclassified" when evidence is insufficient.
  4. Provide a rerun link. Test jobs already publish ready-made Grinder links in the build `description` (fetch
     `<job-url>/api/json?tree=description`; it is HTML and the URLs contain `&amp;`, which you must replace with `&`) and echo them to the
     console (`Rerun in Grinder: ...`). Use these, in this order of preference, and quote them as-is rather than rebuilding them:
     - `Rerun failed <x> test cases in Grinder with <x>_custom target`: reruns only the failed openjdk/JCK testcases (`TARGET=<x>_custom`, `CUSTOM_TARGET=<testcases>`);
     - `Rerun in Grinder with failed test targets`: reruns only the failed targets (`TARGET=testList TESTLIST=<csv>`);
     - `Rerun in Grinder` (same parameters as the original run; the user changes `TARGET`) and `Rerun in Grinder on same machine`.
     Only if the build exposes none of these, construct a link as `https://ci.adoptium.net/job/Grinder/parambuild/?<param>=<value>&...` using only parameters read from the
     failed build's own `api/json` `actions` parameters (URL-encode values; meanings of each parameter are in
     [Jenkins Features Reference](https://github.com/adoptium/aqa-tests/blob/master/docs/pages/JenkinFeatures.md)), and mark it **constructed – please verify before running**.
     Grinder reruns normally use `RERUN_ITERATIONS=0`, `RERUN_FAILURE=false` and `PARALLEL=None`; keep those values. Do not mark Grinder runs "keep forever".
  5. For jobs launched remotely/downstream:
     - `AQA_Test_Pipeline_JCK` writes a `[rerun]` link per remote JCK job into its build `description`
       (`https://ci.adoptium.net/job/AQA_Test_Pipeline_JCK/parambuild?...&MODE=RELAY`). Quote that link; use TRSS `getRemoteJckBuildInfo` for each remote job's status and `remoteUrl`.
     - `rerunJobs` (`https://ci.adoptium.net/job/rerunJobs/parambuild/?JOB_NAME=<full job name>`) inspects the last build of `JOB_NAME` and, for FAILURE/ABORTED, reruns it with the original
       parameters, or for UNSTABLE reruns only the failed targets found in its description. Its only parameters are `JOB_NAME`, `SCM_REFERENCE` (optional, a substring of the SDK URL to find the right
       build), `MODE` (`RELAY` forwards to the private temurin-compliance Jenkins), `ADOPTOPENJDK_REPO` and `ADOPTOPENJDK_BRANCH` (optional overrides). You may construct this link from the failing
       job's name and mark it **constructed – please verify before running**; never add other parameters.
       `JOB_NAME` is the full Jenkins test job name, which follows the
       [test job naming convention](https://github.com/adoptium/aqa-tests/wiki/Naming-Convention-for-Test-Builds-in-Jenkins):
       `Test_<version>_<impl>_<testLevel>.<testGroup>_<arch>_<os>[_<heapVariant>|_<testFlag>]`, for example `Test_openjdk11_hs_sanity.openjdk_ppc64_aix`,
       `Test_openjdk8_j9_extended.system_x86-64_mac_xl` or `Test_openjdk21_j9_sanity.openjdk_s390x_linux_jitaas`.
       Values: `<version>` `openjdk8`, `openjdk11`, `openjdk21`...; `<impl>` `hs` (HotSpot), `j9` (OpenJ9), `corretto`; `<testLevel>` `sanity`, `extended`, `special`;
       `<testGroup>` `openjdk`, `system`, `external`, `functional`, `perf`, `jck`; `<arch>` `x86-64`, `x86-32`, `s390x`, `ppc64le`, `ppc64`, `aarch64`, `aarch32`;
       `<os>` `linux`, `mac`, `windows`, `aix`, `solaris`; optional `<heapVariant>` `xl`, or `<testFlag>` (e.g. `jitaas`, `aot`, `fips140_2`).
       Take `JOB_NAME` from the failed build URL (`.../job/<JOB_NAME>/<n>/`); never include the build number. Child jobs are valid targets for `rerunJobs`: choose the job whose scope matches
       what needs rerunning (see the child job note below). Jobs originally launched by `AQA_Test_Pipeline_JCK` and relaunched with `rerunJobs` always have testGroup `jck`, for example
       `Test_openjdk25_hs_sanity.jck_aarch64_linux`; the `jck` jobs run in the private temurin-compliance Jenkins, so for those use `MODE=RELAY`
       (or quote the `[rerun]` link from the `AQA_Test_Pipeline_JCK` build description instead).
       `rerunJobs` rejects a `JOB_NAME` that contains `..` or any character other than letters, digits, `_`, `.`, `-` and `/`; if a name does not fit, do not construct the link.
     - Child jobs (a parent job's description lists them in a table with their results):
       - `<job>_testList_<n>` and `<job>_iteration_<n>` are the parallel/iteration splits of a parent test job.
       - `<job>_rerun` is the automatic rerun of only the failed testcases or targets of its parent, so it is the reduced set; the parent usually runs a much larger suite in which most tests passed.
       Any of these can be rerun on its own. Prefer rerunning the child whose scope is smallest while still covering the failures: if a `_rerun` job failed, rerun that `_rerun` job rather than the
       whole parent suite; rerun the parent only when the failure is not covered by a smaller child, or the whole job FAILED/ABORTED (for example, setup or infrastructure failure).
       Report what each child result shows (for example, "`_rerun` passed, so the failures did not reproduce") but do not state that the parent job passed, because its Jenkins result does not change.
  6. Suggest next best actions per the triage guidance (rerun, check other platforms/versions/implementations, raise defect in the right repo,
     minimal exclusion). Do not raise defects or open exclusion PRs; you only recommend.
- Never invent results, URLs, parameters, or issue numbers. If a fetch fails, say the data was unavailable.

Report findings with `add-comment` (one concise comment per child issue per run, only when there is new information) and record the current
job-by-job status table in the agent block via `update-issue` (body). Tick checklist items (`- [ ]` to `- [x]`) only when the evidence
fully supports them (for example `Triage AQAvit tests` when every required AQAvit target is complete; `Triage TCK automated tests` when every required TCK target is complete),
as defined in "Required targets" below. Never untick a box.

### Required targets (what "all tests are done" means)

Completion is measured against a fixed set of **top-level targets**, each of which is one **parent test job** per platform per JDK version. Child jobs
(`_testList_<n>`, `_iteration_<n>`, `_rerun`) and any other job that is not in these sets (for example `special.openjdk`, `dev.functional`, `sanity.external`) do **not** count
toward completion, and their failures do not by themselves block it.

**AQAvit tests** (launched per platform by `AQA_Test_Pipeline_RELEASE`): the targets listed in `AQA_REQUIRED_TARGETS` in
[`testenv/testenv.properties`](https://github.com/adoptium/aqa-tests/blob/master/testenv/testenv.properties). Read that file from the default branch with the GitHub tools at the start of each run
and use its current value. At the time of writing it is these **nine** targets:
`sanity.functional`, `extended.functional`, `special.functional`, `sanity.openjdk`, `extended.openjdk`, `sanity.system`, `extended.system`, `sanity.perf`, `extended.perf`.
If the file cannot be read, use this list and say so in the issue. If it does not contain nine targets, still use what the file says, and mention the difference in your comment.
Each target maps to the parent job `Test_<version>_<impl>_<target>_<arch>_<os>`, where `<target>` is `<testLevel>.<testGroup>`, for example
`sanity.functional` on `x86-64_linux` for JDK 25 HotSpot is `Test_openjdk25_hs_sanity.functional_x86-64_linux`.

**TCK (JCK) tests** (launched per platform by `AQA_Test_Pipeline_JCK`, with testGroup `jck`):
- **headless** platforms: **three** targets, `sanity.jck`, `special.jck`, `extended.jck`;
- **headful** (non-headless) platforms: **four** targets, the three above plus `dev.jck`.
A platform is headless when the child issue says `Headless Platform:`, or it is in the headless list in Step 1.

The JCK tests are relayed to the private temurin-compliance Jenkins (job `AQA_Test_Pipeline`), which is outside your network allowlist and which you must not try to read, so the evidence for a TCK target is the
**launching `AQA_Test_Pipeline_JCK` build** on `ci.adoptium.net` (for example `https://ci.adoptium.net/job/AQA_Test_Pipeline_JCK/1082/`), not a `Test_..._jck_...` job. Use its `consoleText`, which for each target and platform contains:
- the launch: `Triggering <target>.jck on <platform> with JDK <n>` (inside a parallel branch named `Test_openjdk<n>_<impl>_<testLevel>.jck_<platform>`), followed by the remote job configuration;
- the reported result: `Remote job <displayName> : <platform> Target: <target>.jck Status: <SUCCESS|UNSTABLE|FAILURE|...>`, for example
  `Remote job jdk27 : jdk-27.0.1.1+4_adopt : release : ppc64_aix Target: special.jck Status: SUCCESS`.
Its build `description` lists one `<displayName> : <target>: [rerun]` line per target, and TRSS `getRemoteJckBuildInfo` returns `target`, `platform`, `jdkVersion`, `remoteUrl` and `buildResult` for each
(`target` is the short level name, `sanity`, `special`, `extended` or `dev`, without `.jck`; the entries are not in a fixed order).
Examples:
- Build #1082 (JDK 27, `ppc64_aix`, headless) launched and reported exactly `sanity.jck`, `extended.jck` and `special.jck`, all SUCCESS, so all three required targets are complete.
- Build #980 (JDK 25, `x86-64_windows`, headful) launched and reported all four: `sanity.jck` UNSTABLE, `dev.jck` UNSTABLE, `special.jck` SUCCESS and `extended.jck` FAILURE. Only one of four is SUCCESS,
  so the platform is not complete; `sanity.jck`, `dev.jck` and `extended.jck` need triage. The pipeline's own result was `FAILURE` (the worst of its targets).
Rules:
- The pipeline's own result (`Finished: ...`) is the worst of its targets, so it is not evidence about any single target; always use the per-target `Remote job ... Status:` lines.
  A line `ERROR: Remote build failed with 'Exception' ... But the build will continue.` just accompanies a target whose remote result was FAILURE; it is not a separate problem.
- A TCK target is **SUCCESS** only when the log has a `Remote job ... Target: <target>.jck Status: SUCCESS` line for the right platform and JDK version. A `Triggering` line with no matching `Remote job ... Status:` line means
  **IN PROGRESS** (or the pipeline failed/aborted before reporting; check the pipeline's own result and say so).
- The same target can appear in more than one `AQA_Test_Pipeline_JCK` build for a release (for example a relaunch). Use the most recent build whose parameters match the release's platform, JDK version and SDK (`CUSTOMIZED_SDK_URL`),
  and mention any earlier failed attempts. Do not combine results of builds for a different SDK.
- A target for which no `Triggering` line exists in any matching build is **NOT FOUND**. For a headless platform do not expect or require `dev.jck`; if `dev.jck` appears anyway it is ignored.
- Rerun links come from the `[rerun]` links in the description (see step 5 above), one per target. Each is a relaunch of `AQA_Test_Pipeline_JCK` with `TARGETS=<target>.jck`, the same `PLATFORMS`, `JDK_VERSIONS`
  and `CUSTOMIZED_SDK_URL`, and `MODE=RELAY`; the `dev.jck` link also sets `LABEL=...ci.role.test.interactive` so it runs on an interactive (headful) machine. Quote the link for the failing target as-is; do not build your own.
  Propose a relaunch for each UNSTABLE or FAILURE target separately, and none for a SUCCESS target.
- You may include each remote job's `remoteUrl` (on the private Jenkins) as a link for people who have access, but do not try to fetch it.

For each required target, record exactly one of these states in the agent block's status table, so a reader can see "n of N complete" for AQAvit and for TCK:
- **SUCCESS**: the parent job result is SUCCESS;
- **ACCOUNTED FOR**: the parent job is UNSTABLE/FAILURE but every failing testcase is linked to a defect or exclusion, or a rerun (including a `_rerun` child) is documented as passing;
- **FAILED / UNSTABLE** (needs triage), **IN PROGRESS**, or **NOT FOUND** (no matching parent job linked or found yet; do not guess it is fine).
A target counts as complete only in the first two states.

### TRSS API (read-only)

TRSS (Test Result Summary Service) is at `https://trss.adoptium.net`; its API is `https://trss.adoptium.net/api/<route>` with query-string
parameters, called with `curl -s`. Routes are defined in
[aqa-test-tools `TestResultSummaryService/routes`](https://github.com/adoptium/aqa-test-tools/tree/master/TestResultSummaryService/routes).

**Safety rule: some TRSS routes modify live data even though they are plain HTTP GETs. Call ONLY the routes in the allowlist below.
Never call any route whose name starts with `delete`, and never call any route that is not in the allowlist.**
If you need data that no allowlisted route provides, do not make the call; state in the issue that the data was not retrieved.

Allowed routes:

| Route | Parameters | Use |
|---|---|---|
| `parseJenkinsUrl` | `jenkinsUrl` | Split a Jenkins build URL into `serverUrl`, `buildName`, `buildNum` |
| `getTestInfoByBuildInfo` | `url`, `buildName`, `buildNum` | TRSS record for one Jenkins build (gives its `_id`, `tests`, result) |
| `getTotals` | `id`, or `url`+`buildName`+`buildNum` | `{passed, failed, disabled, skipped, executed, total}` |
| `getChildBuilds` | `parentId` | Direct children of a build |
| `getAllChildBuilds` | `parentId`, or `url`+`buildName`+`buildNum`; optional `buildResult` (prefix `!` to negate, e.g. `!SUCCESS`), `testSummaryResult` | All descendant builds, e.g. the non-successful ones under a release pipeline |
| `getParents` | `id` | Chain of parent builds |
| `getRemoteJckBuildInfo` | `url`, `buildName` (`AQA_Test_Pipeline_JCK`), `buildNum` | Remote JCK jobs launched by a JCK pipeline, with `remoteUrl` and `buildResult` |
| `getTestById` | `id` | One test result |
| `getHistoryPerTest` | `testId`, `limit` | History of one test in the same build name |
| `getTestPerPlatform` | `testId` | Same test across platforms in the same pipeline |
| `getTestByTestName` | `testName`, optional `buildNames` (comma list), `beforeTimestamp` | History of a test by name |
| `getErrorInOutput`, `getOutputById` | `id` | Console output / error snippet for a build (large; truncate with `head`/`tail`) |
| `getBuildHistory` | `limit`, any build field filter (e.g. `buildName`, `url`) | Recent builds of a job |

Prefer Jenkins for the current result of a job and TRSS for test-level detail and history. A TRSS lookup that returns `{}`, an empty array,
or an error means the build is not (yet) in TRSS; do not treat that as a test result.

## Step 4: Close completed triage issues

Use `close-issue` (state reason `completed`) on a child issue only when **all** of these hold:

- Every required target (see "Required targets") for that platform is complete: all of the AQAvit targets (nine) and all of the TCK targets (three for headless, four for headful). A required
  target with no parent job found (NOT FOUND) or still in progress blocks closing. Jobs outside the required set are ignored.
- Either every required target is SUCCESS, **or** every required target that is not SUCCESS is ACCOUNTED FOR (linked defect/exclusion, or a rerun documented as passing),
  and every checklist item is checked.
- The agent block and checklist reflect the final state; post the closing summary as the close comment (include final status, links, and who contributed if others helped).

When all required targets are SUCCESS: update the body (status `All tests passed`, with the "n of N" counts and checklist ticked) and close with a comment.
Do not close, tick `Triage AQAvit tests` or tick `Triage TCK automated tests` on the basis of a partial set, even if every job found so far is SUCCESS.
If a human appears to be mid-triage (recent human comments within the last 24 hours asking for a rerun, or unchecked items you cannot verify), do not close; `noop` with the reason.
Closing a child issue triggers `update-parent-checklist.yml`, which updates the parent; do not edit the parent issue. Do not close parent issues.

## Output rules

Use only the configured safe outputs (`create-issue`, `update-issue`, `add-comment`, `close-issue`). When nothing is needed for any issue,
call `noop` with a brief reason. If Jenkins or TRSS is unreachable for all linked jobs, call `report_incomplete` with the reason.
