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
if: github.repository_owner == 'adoptium'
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
tools:
  github:
    mode: gh-proxy
    toolsets: [issues, repos]
  bash: ["jq", "grep", "sed", "head", "tail", "cut", "sort", "uniq", "wc"]
mcp-scripts:
  jenkins-get:
    description: >-
      Authenticated, read-only GET of a ci.adoptium.net Jenkins URL (anonymous access is disabled, so curl cannot read Jenkins).
      Only `<job-url>/api/json[?tree=...]` and `<job-url>/consoleText` of jobs under `/job/...` (optionally with a numeric build number) are allowed. Returns JSON {status, ok, body, truncated} or {error}.
    inputs:
      url:
        type: string
        required: true
        description: "https://ci.adoptium.net/... URL ending in /api/json (optionally with ?tree=...) or /consoleText"
      tail_chars:
        type: number
        default: 200000
        description: "Return at most this many characters from the END of the response (default 200000, maximum 1000000)"
    timeout: 120
    env:
      JENKINS_USER: ${{ secrets.JENKINS_USER }}
      JENKINS_API_TOKEN: ${{ secrets.JENKINS_API_TOKEN }}
    script: |
      const user = process.env.JENKINS_USER;
      const token = process.env.JENKINS_API_TOKEN;
      if (!user || !token) {
        return { error: "Jenkins credentials are not configured (secrets JENKINS_USER / JENKINS_API_TOKEN); Jenkins data is unavailable." };
      }
      let u;
      try { u = new URL(url); } catch (e) { return { error: "Invalid URL" }; }
      if (u.protocol !== "https:" || u.hostname !== "ci.adoptium.net" || u.port !== "" || u.username || u.password || u.hash) {
        return { error: "Only plain https://ci.adoptium.net/ URLs are allowed" };
      }
      if (u.pathname.includes("..") || u.pathname.includes("//") || /%2e|%2f|%5c/i.test(u.pathname)) {
        return { error: "Path is not allowed" };
      }
      if (!/^\/job\/[^/]+(?:\/job\/[^/]+)*(?:\/\d+)?\/(?:api\/json|consoleText)$/.test(u.pathname)) {
        return { error: "Only /job/<name>[/job/<name>...][/<build number>]/api/json or /consoleText are allowed" };
      }
      const isApi = u.pathname.endsWith("/api/json");
      const isConsole = u.pathname.endsWith("/consoleText");
      if (isConsole && u.search) {
        return { error: "/consoleText takes no query string" };
      }
      if (isApi && u.search && !/^\?tree=[^&]*$/.test(u.search)) {
        return { error: "/api/json only accepts a single tree= query parameter" };
      }
      const max = Math.min(Math.max(Number(tail_chars) || 200000, 1), 1000000);
      const auth = Buffer.from(`${user}:${token}`).toString("base64");
      try {
        const res = await fetch(u.toString(), {
          method: "GET",
          redirect: "manual",
          headers: { Authorization: `Basic ${auth}`, Accept: isApi ? "application/json" : "text/plain" },
          signal: AbortSignal.timeout(100000),
        });
        if (res.status >= 300 && res.status < 400) {
          return { status: res.status, ok: false, error: "Redirect not followed (credentials are only sent to ci.adoptium.net); Jenkins data is unavailable." };
        }
        const text = await res.text();
        const truncated = text.length > max;
        const body = truncated ? text.slice(text.length - max) : text;
        if (res.status === 401 || res.status === 403) {
          return { status: res.status, ok: false, error: "Jenkins rejected the credentials or the account lacks access; Jenkins data is unavailable." };
        }
        return { status: res.status, ok: res.ok, truncated, body };
      } catch (e) {
        return { error: `Request failed: ${e && e.name ? e.name : "error"}; Jenkins data is unavailable.` };
      }
  trss-get:
    description: >-
      Read-only GET of one allowlisted TRSS API route (https://trss.adoptium.net/api/<route>). Some TRSS routes modify live data through plain GET requests,
      so only the routes and parameters listed in the prompt's "TRSS API" table are accepted; anything else is rejected. Returns JSON {status, ok, body, truncated} or {error}.
    inputs:
      route:
        type: string
        required: true
        description: "TRSS route name, for example getTestInfoByBuildInfo"
      query:
        type: string
        required: false
        description: "URL query string for the route without the leading '?', with values URL-encoded, for example url=https%3A%2F%2Fci.adoptium.net%2F&buildName=Test_x&buildNum=12"
      tail_chars:
        type: number
        default: 200000
        description: "Return at most this many characters from the END of the response (default 200000, maximum 1000000)"
    timeout: 120
    script: |
      const ROUTES = {
        parseJenkinsUrl: { allowed: ["jenkinsUrl"], required: ["jenkinsUrl"] },
        getTestInfoByBuildInfo: { allowed: ["url", "buildName", "buildNum"], required: ["url", "buildName", "buildNum"] },
        getTotals: { allowed: ["id", "url", "buildName", "buildNum"], anyOf: [["id"], ["url", "buildName", "buildNum"]] },
        getChildBuilds: { allowed: ["parentId"], required: ["parentId"] },
        getAllChildBuilds: { allowed: ["parentId", "buildResult", "testSummaryResult", "buildNameRegex"], required: ["parentId"] },
        getBuildHistory: { allowed: ["parentId", "limit", "asc", "buildName", "buildResult", "buildNum"], required: ["parentId", "limit"], maxLimit: 100 },
        getParents: { allowed: ["id"], required: ["id"] },
        getRemoteJckBuildInfo: { allowed: ["url", "buildName", "buildNum"], required: ["url", "buildName", "buildNum"] },
        getTestById: { allowed: ["id"], required: ["id"] },
        getHistoryPerTest: { allowed: ["testId", "limit"], required: ["testId", "limit"], maxLimit: 100 },
        getTestPerPlatform: { allowed: ["testId"], required: ["testId"] },
        getTestByTestName: { allowed: ["testName", "buildNames", "beforeTimestamp"], required: ["testName"] },
        getErrorInOutput: { allowed: ["id"], required: ["id"] },
        getOutputById: { allowed: ["id"], required: ["id"] },
      };
      if (typeof route !== "string" || !Object.prototype.hasOwnProperty.call(ROUTES, route)) {
        return { error: "Route is not allowed. Allowed routes: " + Object.keys(ROUTES).join(", ") };
      }
      const spec = ROUTES[route];
      let incoming;
      try { incoming = new URLSearchParams(query || ""); } catch (e) { return { error: "Invalid query string" }; }
      const clean = new URLSearchParams();
      for (const [k, v] of incoming) {
        if (!spec.allowed.includes(k)) {
          return { error: `Parameter '${k}' is not allowed for route ${route}. Allowed: ${spec.allowed.join(", ")}` };
        }
        if (clean.has(k)) {
          return { error: `Parameter '${k}' given more than once` };
        }
        if (v.length > 2000) {
          return { error: `Parameter '${k}' is too long` };
        }
        clean.set(k, v);
      }
      for (const k of spec.required || []) {
        if (!clean.has(k) || clean.get(k) === "") {
          return { error: `Parameter '${k}' is required for route ${route}` };
        }
      }
      if (spec.anyOf && !spec.anyOf.some((group) => group.every((k) => clean.get(k)))) {
        return { error: "Route " + route + " needs one of: " + spec.anyOf.map((g) => g.join("+")).join(" or ") };
      }
      if (spec.maxLimit) {
        const n = Number(clean.get("limit"));
        if (!Number.isInteger(n) || n < 1 || n > spec.maxLimit) {
          return { error: `limit must be an integer between 1 and ${spec.maxLimit}` };
        }
        clean.set("limit", String(n));
      }
      const max = Math.min(Math.max(Number(tail_chars) || 200000, 1), 1000000);
      const target = `https://trss.adoptium.net/api/${route}` + (clean.toString() ? `?${clean.toString()}` : "");
      try {
        const res = await fetch(target, {
          method: "GET",
          redirect: "manual",
          headers: { Accept: "application/json" },
          signal: AbortSignal.timeout(100000),
        });
        if (res.status >= 300 && res.status < 400) {
          return { status: res.status, ok: false, error: "Redirect not followed; TRSS data is unavailable." };
        }
        const text = await res.text();
        const truncated = text.length > max;
        return { status: res.status, ok: res.ok, truncated, body: truncated ? text.slice(text.length - max) : text };
      } catch (e) {
        return { error: `Request failed: ${e && e.name ? e.name : "error"}; TRSS data is unavailable.` };
      }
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
---

# AQAvit Release Triage Agent

Intent: help the AQAvit team triage release test results faster, by doing the routine, mechanical triage work
and leaving a clear record on each triage issue, **without duplicating or overwriting what human triagers have done**.

Background and conventions (all from [`create-release-issues.yml`](https://github.com/adoptium/aqa-tests/blob/master/.github/workflows/create-release-issues.yml)):

- Parent issue title: `<Month> <Year> Release AQAvit Activities - JDK<N>`. Its body has `Pipeline URL:` (the Jenkins release pipeline,
  e.g. `https://ci.adoptium.net/job/build-scripts/job/release-openjdk8-pipeline/143/`), optional per-platform pipeline URLs
  (e.g. `Alpine_linux : <url>`), `Version:`, `Primary Platforms:`, `Secondary Platforms:`, and checklist lines linking each child issue.
- Two build pipeline implementations are supported while the project transitions, and the `Pipeline URL:` may be either:
  - **Legacy** ([`ci-jenkins-pipelines`](https://github.com/adoptium/ci-jenkins-pipelines)): a release pipeline such as `.../job/build-scripts/job/release-openjdk21-pipeline/<n>/`. The pipeline launches the
    `AQA_Test_Pipeline_RELEASE` and `AQA_Test_Pipeline_JCK` jobs itself and lists them in its build `description`.
  - **New** ([`ci-adoptium-pipelines`](https://github.com/adoptium/ci-adoptium-pipelines), configured by [`ci-temurin-config`](https://github.com/adoptium/ci-temurin-config)): a *launch* job such as
    `https://ci.adoptium.net/job/Adoptium_Pipelines/job/release/job/Build_openjdk_launchers/job/Build_openjdk21_launch/1/` (folder `Build_openjdk_launchers`, job `Build_openjdk<N>_launch`).
    See "New pipeline structure" in Step 2.
- Child (triage) issue title: `Triage Automated Tests for <Month> <Year> JDK<N> - <platform>`, labelled `JDK<N>`.
  Its body has `Version:`, `Platform:` (or `Headless Platform:`), optional `Matrix:`, and a checklist
  (`Triage AQAvit tests`, `Triage TCK automated tests`; headless platforms have no dev.jck TCK run).
- Headless platforms (no dev.jck TCK run) are `aarch64_alpine-linux`, `riscv64_linux`, `x86-64_alpine-linux`, `ppc64le_linux`, `s390x_linux`, `ppc64_aix`.
- Ignore every issue whose title starts with `Dry-run:`.
- Examples: parent #8017 with children #8009–#8016.

## Evidence window and scope

Process every **open** parent issue (or only `${{ github.event.inputs.parent_issue }}` when that input is set) and its **open** child
issues. Do not touch closed issues. Re-read each issue's current body, comments, assignees and timeline immediately before
deciding anything; deliveries and runs may overlap with human edits.

## Do not duplicate or overwrite human work (applies to every step)

- Agent-written content in an issue body lives only in the agent block. Every `update-issue` call that changes the agent block must set `"operation": "replace-island"`
  explicitly (the default is `append`, which would duplicate the block on every run). The safe-output handler then adds or replaces the block itself
  (delimited by `<!-- gh-aw-island-start:release-triage-agent -->` / `<!-- gh-aw-island-end:release-triage-agent -->`) and leaves everything outside it untouched.
  Submit only the content of the block as the `body`, never the whole issue body and never the markers.
  Never delete or reword text outside the block, including checklist items ticked by humans.
- The only permitted change outside the block is ticking a triage checklist item from `- [ ]` to `- [x]`, when the evidence supports it
  (see Step 3). Do this as a separate `update-issue` call with `"operation": "replace"`, using the body you have just re-read, changing nothing but those characters. Never untick a box.
- Read all comments and the body first. If a human has already posted Jenkins links, rerun links, failure analysis, linked
  defect issues, or an exclusion for a given job/testcase, do not repeat it. Only fill the gaps (jobs or failing testcases nobody has addressed).
- Never post a comment equal in substance to an earlier one (yours or a human's). Post a new comment only when there is new
  information: a new result, a newly constructed rerun link, a changed status, or a gap you filled.
- If a human has assigned the issue or is actively commenting, keep your contribution additive and brief.
- Call `noop` with a short reason when nothing new can be added.

## Step 1: Report missing triage issues (do not create them)

For each open parent issue, compare its `Primary Platforms` / `Secondary Platforms` with the child issues linked in its checklist.
For a platform with no open or recently closed child issue, do not create an issue (new issues would not be linked into the parent checklist, which you may not edit).
Instead mention the missing platform in a comment (`add-comment`) on the first open child issue listed in that parent's checklist, so that a maintainer can run
`create-release-issues.yml`. Link the parent issue and name the missing platform(s) in the comment. You cannot comment on the parent itself: `add-comment` only accepts issues whose title starts with `Triage Automated Tests for`.
Post it only if no comment on any child issue of that parent already reports the same missing platform(s). If the parent has no open child issue, post nothing and give the missing platforms as the reason when you call `noop`.
Do not create parent or child issues.

## Step 2: Link Jenkins jobs into child issues

Only when the parent body contains a Jenkins pipeline URL:

1. Use the `jenkins-get` tool with `<pipeline-url>/api/json?tree=result,building,subBuilds[*],actions[*],description` (and the console text at
   `<pipeline-url>/consoleText` if needed) to find the downstream child jobs launched by the pipeline.
   Platform-specific pipeline URLs in the parent body override the main pipeline URL for that platform.
   If the pipeline URL contains `Build_openjdk_launchers`, it is the new pipeline: follow "New pipeline structure" below. Otherwise treat it as the legacy pipeline.
2. Identify, per platform, the instances of `AQA_Test_Pipeline_JCK` and `AQA_Test_Pipeline_RELEASE` and the parent test jobs
   beneath them. Look specifically for the required targets in "Required targets" below (for example `Test_openjdk25_hs_sanity.functional_x86-64_linux`,
   `Test_openjdk25_hs_sanity.jck_aarch64_linux`), and list a required target that cannot be found as `NOT FOUND` rather than omitting it.
   Only use jobs that belong to **this release** (see "Jobs must belong to this release" below); never pick a job just because it is the latest or an earlier build for the same platform.
3. In the child issue for that platform, add (or refresh) a `### CI/CD links` section inside the agent block listing the
   pipeline URL and each child job URL with its latest known result. Skip links already present in the body or in a human comment.
   Use `update-issue` (body) for this.

**Jenkins access:** anonymous access to `ci.adoptium.net` is disabled and `ci.adoptium.net` is not reachable with `curl`. Read every Jenkins URL (`api/json`, `consoleText`) only through the
`jenkins-get` tool, which is authenticated and read-only. It accepts only `/api/json` (with an optional `tree=` parameter) and `/consoleText` URLs, and returns the last `tail_chars` characters of the response
(use a small `tail_chars` for large consoles). Never ask for, print, or try to find credentials. Do not fetch Grinder, `rerunJobs`, `parambuild` or other Jenkins URLs; those are only links to quote.
Read TRSS only through the `trss-get` tool. A tool `error`, a non-2xx `status`, an authentication failure (401/403) or a redirect is "data unavailable", not "no data": say so and do not treat it as a result.
If every Jenkins request fails with 401/403 or "credentials are not configured", call `report_incomplete` saying that the Jenkins credentials are missing or invalid, and make no other changes.
If the parent has no Jenkins link yet, or the links return no data, do not guess URLs; `noop` for that parent.

### New pipeline structure (`ci-adoptium-pipelines`)

- The **launch** job (`.../Build_openjdk_launchers/Build_openjdk<N>_launch/<n>/`) has the description `GROUP_UID: <group-uid>` and starts one **platform build** job per platform,
  `.../Build_openjdk/Build_openjdk<N>_<distro>_<arch>_<os>` (for example `Build_openjdk21_temurin_x64_linux`), in the `Build_openjdk` folder beside the launch job's `Build_openjdk_launchers` folder
  (for example `Adoptium_Pipelines/release/Build_openjdk/...`). It waits for them, so the launch console names the platform build and number it started, and the platform build's own
  `api/json` `actions` parameters contain the same `GROUP_UID`. `<arch>`/`<os>` are the `arch`/`os` values from the config repo's platform configuration, not the AQA names: x86-64 platforms use `x64` (so the `x86-64_linux` platform is built by
  `Build_openjdk21_temurin_x64_linux`, `x86-64_windows` by `..._x64_windows`, `x86-64_alpine-linux` by `..._x64_alpine-linux`), while `aarch64`, `ppc64le`, `s390x`, `ppc64`, `riscv64` and the OS names are unchanged.
  Map the child issue's platform (AQA naming, e.g. `x86-64_linux`) to the job by replacing `x86-64` with `x64`; do not search for an `x86-64` job name. The AQA/JCK pipelines and `Test_...` jobs still use the AQA `x86-64` name.
- A **platform build** job has the description `BUILD_UID: <uid> | GROUP_UID: <group-uid>`. Its `140-aqa-tests` and (when enabled) `150-tck-tests` stages start the test pipelines asynchronously and append a link
  `AQA_Test_Pipeline… #<n>` / `AQA_Test_Pipeline_JCK #<n>` to that same description. Read these links from the platform build's `description`; the AQA and JCK pipelines are **not** started by the launch job and
  are not given the `GROUP_UID` as a parameter.
  - The AQA job is `AQA_Test_Pipeline_RELEASE` for release builds with an SCM ref and a non-`master` AQA branch, otherwise `AQA_Test_Pipeline`. Treat either as the AQAvit pipeline for the platform.
  - `AQA_Test_Pipeline_JCK` is started only when the build's `ENABLE_TCK` parameter is true and its release type is `RELEASE` or `WEEKLY`; no JCK link in the description (and `ENABLE_TCK` false in the build parameters) means TCK was not run
    for this platform, so report the TCK targets as `NOT FOUND` and say it was not enabled, rather than looking for another JCK build.
  - A platform build with no AQA/JCK link yet may still be building or may have failed before those stages; check its result and say which.
- Per platform, the chain to follow is: parent issue `Pipeline URL:` (launch) -> platform build (matching `GROUP_UID`) -> `AQA_Test_Pipeline[_RELEASE]` / `AQA_Test_Pipeline_JCK` builds linked in its description -> the
  `Test_...` jobs and TCK targets beneath them, exactly as for the legacy pipeline. The platform build URL and the AQA/JCK build URLs belong in the `### CI/CD links` section.
- The platform build job also results FAILURE/UNSTABLE when its own stages (build, signing, tests) fail; mention that in the status when it affects the platform, but required-target completion is still measured on the test targets below.

### Jobs must belong to this release

`AQA_Test_Pipeline`, `AQA_Test_Pipeline_RELEASE` and `AQA_Test_Pipeline_JCK` have many builds, including older ones for the same platform and JDK version from earlier releases or relaunches.
Report on a build only when it was launched by the release pipeline named in the parent issue (or by the platform-specific pipeline URL that overrides it for that platform). Establish this, in order of preference:
- legacy pipeline: the pipeline's build `description` (from `<pipeline-url>/api/json?tree=description`) links the `AQA_Test_Pipeline_JCK #<n>` / `AQA_Test_Pipeline_RELEASE #<n>` build, or the pipeline's `consoleText` / `subBuilds` names it;
- new pipeline: the platform build was started by the launch job named in the parent issue (it appears in the launch console, or its `GROUP_UID` equals the launch job's `GROUP_UID`), and the AQA/JCK build is the one linked in that
  platform build's description (see "New pipeline structure");
- otherwise, the build's `api/json` `actions` parameters or `consoleText` show a Group UUID / `GROUP_UID` (or `PIPELINE_DISPLAY_NAME`) identical to the one of the parent pipeline's launch, and `CUSTOMIZED_SDK_URL` / JDK version / platform match the release.
Do not search the job's recent build history for a build that looks like a match. If you cannot show that a build was launched by the parent pipeline (or has a matching Group UUID), do not use its results; record the target as `NOT FOUND`
and say that no build launched by the parent pipeline was found. A build that merely matches the platform and JDK version is not enough.

## Step 3: Triage test results

For each child issue with linked jobs, read each job's result with `jenkins-get` on `<job-url>/api/json?tree=result,building,url,fullDisplayName`
and, when needed, `<job-url>/consoleText` (large; use a small `tail_chars`, then `grep`/`tail` the saved output file). Use TRSS (see "TRSS API" below) for test-level results and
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
  4. Provide a rerun link. Test jobs already publish ready-made Grinder links in the build `description` (fetch with `jenkins-get`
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
job-by-job status table in the agent block via `update-issue` (body, block content only). Tick checklist items (`- [ ]` to `- [x]`, as a separate call, see "Do not duplicate or overwrite human work")
only when the evidence fully supports them (for example `Triage AQAvit tests` when every required AQAvit target is complete; `Triage TCK automated tests` when every required TCK target is complete),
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
A platform is headless when the child issue says `Headless Platform:`, or it is in the headless list in the background section above.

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
- The same target can appear in more than one `AQA_Test_Pipeline_JCK` build for a release (for example a relaunch). Consider only builds launched by the parent pipeline or having its Group UUID
  (see "Jobs must belong to this release"); among those, use the most recent build whose parameters match the release's platform, JDK version and SDK (`CUSTOMIZED_SDK_URL`),
  and mention any earlier failed attempts. Do not combine results of builds for a different SDK, and never use a build from an earlier release, even when it is the only build found for that platform.
- A target for which no `Triggering` line exists in any matching build launched by the parent pipeline is **NOT FOUND**. For a headless platform do not expect or require `dev.jck`; if `dev.jck` appears anyway it is ignored.
- Rerun links come from the `[rerun]` links in the description (see step 5 above), one per target. Each is a relaunch of `AQA_Test_Pipeline_JCK` with `TARGETS=<target>.jck`, the same `PLATFORMS`, `JDK_VERSIONS`
  and `CUSTOMIZED_SDK_URL`, and `MODE=RELAY`; the `dev.jck` link also sets `LABEL=...ci.role.test.interactive` so it runs on an interactive (headful) machine. Quote the link for the failing target as-is; do not build your own.
  Propose a relaunch for each UNSTABLE or FAILURE target separately, and none for a SUCCESS target.
- You may include each remote job's `remoteUrl` (on the private Jenkins) as a link for people who have access, but do not try to fetch it.

For each required target, record exactly one of these states in the agent block's status table, so a reader can see "n of N complete" for AQAvit and for TCK:
- **SUCCESS**: the parent job result is SUCCESS;
- **ACCOUNTED FOR**: the parent job is UNSTABLE/FAILURE but **every** original failing testcase or failing child build is covered, individually, by a linked defect or exclusion, or by a passing rerun
  of the same SDK/build whose scope includes that failure (for example a passing `_rerun` child, or a Grinder rerun listing that testcase/target). A passing rerun that covers only some of the failures
  accounts only for those; the rest stay **FAILED / UNSTABLE**. If you cannot show that the rerun's scope includes every failure, do not use this state;
- **FAILED / UNSTABLE** (needs triage), **IN PROGRESS**, or **NOT FOUND** (no matching parent job linked or found yet; do not guess it is fine).
A target counts as complete only in the first two states.

### TRSS API (read-only)

TRSS (Test Result Summary Service) is at `https://trss.adoptium.net`; its API is `https://trss.adoptium.net/api/<route>` with query-string
parameters, called only through the `trss-get` tool (arguments `route` and `query`, the URL-encoded query string without the leading `?`). `curl` and direct network access to TRSS are not available. Routes are defined in
[aqa-test-tools `TestResultSummaryService/routes`](https://github.com/adoptium/aqa-test-tools/tree/master/TestResultSummaryService/routes).

**Safety rule: some TRSS routes modify live data even though they are plain HTTP GETs. `trss-get` enforces the allowlist below (routes, parameters and `limit` of at most 100) and rejects everything else.
Never try to work around it, never call any route whose name starts with `delete`, and never call any route that is not in the allowlist.**
If you need data that no allowlisted route provides, do not make the call; state in the issue that the data was not retrieved.

Allowed routes:

| Route | Parameters | Use |
|---|---|---|
| `parseJenkinsUrl` | `jenkinsUrl` | Split a Jenkins build URL into `serverUrl`, `buildName`, `buildNum` |
| `getTestInfoByBuildInfo` | `url`, `buildName`, `buildNum` | TRSS record for one Jenkins build (gives its `_id`, `tests`, result) |
| `getTotals` | `id`, or `url`+`buildName`+`buildNum` | `{passed, failed, disabled, skipped, executed, total}` |
| `getChildBuilds` | `parentId` | Direct children of a build |
| `getAllChildBuilds` | **`parentId` only** (the `_id` from `getTestInfoByBuildInfo`); optional `buildResult` (prefix `!` to negate, e.g. `!SUCCESS`), `testSummaryResult`, `buildNameRegex` | All descendant builds of one `AQA_Test_Pipeline_*` build (its `Test_...` jobs). Preferred way to list a pipeline's child test jobs; filter, e.g. `buildResult=!SUCCESS` for the ones needing triage, or `buildNameRegex` for one target. Never use the `url`+`buildName`+`buildNum` form: the route then has no starting build, so it traverses the whole TRSS collection and returns unrelated builds |
| `getBuildHistory` | **`parentId` is required**, plus `limit` (always set, e.g. 50), optional `asc`, and field filters (e.g. `buildName`, `buildResult`) | Direct children of one build, newest first, capped. Only ever call it with a `parentId`; see below |
| `getParents` | `id` | Chain of parent builds |
| `getRemoteJckBuildInfo` | `url`, `buildName` (`AQA_Test_Pipeline_JCK`), `buildNum` | Remote JCK jobs launched by a JCK pipeline, with `remoteUrl` and `buildResult` |
| `getTestById` | `id` | One test result |
| `getHistoryPerTest` | `testId`, `limit` | History of one test in the same build name |
| `getTestPerPlatform` | `testId` | Same test across platforms in the same pipeline |
| `getTestByTestName` | `testName`, optional `buildNames` (comma list), `beforeTimestamp` | History of a test by name |
| `getErrorInOutput`, `getOutputById` | `id` | Console output / error snippet for a build (large; truncate with `head`/`tail`) |

Prefer Jenkins for the current result of a job and TRSS for test-level detail and history. A TRSS lookup that returns `{}`, an empty array,
or an error means the build is not (yet) in TRSS; do not treat that as a test result.

**Keep TRSS queries small.** Broad queries put TRSS under heavy load and can leave it unresponsive. Never ask TRSS for unbounded or recent-builds-of-a-job listings, and never poll it or send a "ping" query.
`getBuildHistory` is allowed **only with a `parentId`** (and a `limit`); without `parentId` it returns the latest builds of everything (or of a whole job) and is exactly the kind of call that overloads TRSS, so never call it without `parentId`. Always identify the exact build first (the Jenkins URL of one `AQA_Test_Pipeline_*` build or one `Test_...` job, via `parseJenkinsUrl` / `getTestInfoByBuildInfo`),
then query only below it: to find the child test jobs of an `AQA_Test_Pipeline_*` build get its `_id` from `getTestInfoByBuildInfo` and call `getAllChildBuilds` with that `_id` as `parentId` (never with `url`+`buildName`+`buildNum`) and a `buildResult` or `buildNameRegex` filter
where you only need some of them; use `getChildBuilds` for direct children only. Do not call `getAllChildBuilds` on a release pipeline above the `AQA_Test_Pipeline_*` level.
Spell route names exactly as in the table above.

TRSS is sometimes down (HTTP 502/504 from `https://trss.adoptium.net/api/...`). Do not make a separate connectivity check; the first real lookup (`getTestInfoByBuildInfo` for the build you are triaging) serves as the check.
If it returns a non-2xx status, treat TRSS as unavailable for the whole run: do not retry or try other routes, proceed with Jenkins-only data
(`jenkins-get` `api/json` and `consoleText` give the per-target results, including the `Remote job ... Status:` lines for TCK), and note once in the agent block that TRSS was unavailable.

## Step 4: Close completed triage issues

Use `close-issue` (state reason `completed`) on a child issue only when **all** of these hold:

- Every required target (see "Required targets") for that platform is complete: all of the AQAvit targets (nine) and all of the TCK targets (three for headless, four for headful). A required
  target with no parent job found (NOT FOUND) or still in progress blocks closing. Jobs outside the required set are ignored.
- Either every required target is SUCCESS, **or** every required target that is not SUCCESS is ACCOUNTED FOR (every original failure is covered by a linked defect/exclusion, or by a passing rerun whose scope
  includes that failure; a rerun that covers only some failures is not enough),
  and every checklist item is checked. If in doubt, do not close; leave a comment instead.
- The agent block and checklist reflect the final state; post the closing summary as the close comment (include final status, links, and who contributed if others helped).

When all required targets are SUCCESS: update the body (status `All tests passed`, with the "n of N" counts and checklist ticked) and close with a comment.
Do not close, tick `Triage AQAvit tests` or tick `Triage TCK automated tests` on the basis of a partial set, even if every job found so far is SUCCESS.
If a human appears to be mid-triage (recent human comments within the last 24 hours asking for a rerun, or unchecked items you cannot verify), do not close; `noop` with the reason.
Do not edit the parent issue and do not close parent issues. Known limitation: `update-parent-checklist.yml` runs on the `closed` event, but issues closed by this workflow's safe-output job
use `GITHUB_TOKEN`, and events created with `GITHUB_TOKEN` do not start other workflows, so the parent checklist is not updated automatically. In the closing comment, say that the parent checklist
needs to be updated manually.

## Output rules

Use only the configured safe outputs (`update-issue`, `add-comment`, `close-issue`). When nothing is needed for any issue,
call `noop` with a brief reason. If Jenkins or TRSS is unreachable for all linked jobs, call `report_incomplete` with the reason.
