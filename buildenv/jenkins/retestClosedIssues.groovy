#!groovy

// =============================================================================
// retestClosedIssues.groovy
//
// Re-runs excluded tests whose associated issue tracker bug is now closed.
//
// Stage 1: Parse exclude files inline (inline equivalent of parse-issues.yml).
// Stage 2: Fan out to Grinder (max 100 jobs, deduplicated by test+platform+JDK).
// Stage 3: Collect results and produce a human-readable summary.
// Stage 4: Push branch and generate URL to create a PR removing passing tests.
//
// The whole pipeline works inside the SCM checkout of this job ($WORKSPACE, from
// "checkout scm"). It does not clone any other repository: the ProblemList files
// it reads and edits, and the scripts it runs, are the ones in that checkout. The
// branch is pushed back to the repository the job was checked out from.
// =============================================================================

// ---------------------------------------------------------------------------
// Pipeline-level parameters (configure these in the Jenkins job definition)
// ---------------------------------------------------------------------------
// JDK_VERSIONS  - comma-separated, e.g. "11,17,21,25"  (default: all found)
// JDK_IMPL      - controls which vendor exclude files are scanned in Stage 1
//                 (e.g. "openj9" adds vendor-specific ProblemList files).
//                 Only hotspot entries are ever processed regardless of this value.
// MAX_FIXED     - passed to issue_status.py --max-fixed; 0 = no limit (default).
//                 Set to a small number (e.g. 3) for quick smoke-runs.
// AQA_GITHUB_USER  - GitHub username for issue_status.py API auth
// AQA_GITHUB_TOKEN - Credential ID for the GitHub token used by issue_status.py
// GITHUB_TOKEN  - Credential ID for the GitHub API token (used for git push).
//                 It needs write access to the repository this job was checked
//                 out from (the SCM repository), because that is where the
//                 branch is pushed.
// GITHUB_USER   - GitHub user; if blank, Stage 4 skips git push and only archives a patch
// GRINDER_JOB   - name of the upstream Grinder job (default: "Grinder")
// MAX_GRINDERS  - hard cap on parallel Grinder jobs (default: 100)
//
// Each Grinder also gets, when its platform has an entry in
// buildenv/jenkins/config/temurin/default.json in the checkout:
//   LABEL_ADDITION - from PLATFORM_ADDITIONAL_TEST_LABELS
//   CLOUD_PROVIDER - from PLATFORM_ADDITIONAL_TEST_PARAMS
// The run fails in Stage 1 if that file is missing or cannot be parsed.
//
// Before a Grinder is launched, the Adoptium supported-platforms data is consulted
// (fetched once, in Stage 1). A test is not run on a platform where its JDK
// version is not supported, or that the data has no category for; it is listed as
// skipped in the PR description. A JDK version that the data does not list is
// treated like the highest one it lists for that platform. The run fails in
// Stage 1 if the data cannot be fetched or understood.
//
// Entries from the openjdk/excludes/alpine ProblemList files run on the Alpine
// Grinder platforms (x86-64_alpine-linux, aarch64_alpine-linux), and are checked
// against the Alpine Linux categories of the data.
// ---------------------------------------------------------------------------

// Platform test settings (labels, cloud providers), relative to the checkout.
def PLATFORM_TEST_CONFIG = 'buildenv/jenkins/config/temurin/default.json'

// Adoptium supported platforms: the data (fetched once) and the page it is shown on.
def SUPPORTED_PLATFORMS_DATA_URL = 'https://raw.githubusercontent.com/adoptium/adoptium.net/main/src/data/supported-platforms.json'
def SUPPORTED_PLATFORMS_PAGE_URL = 'https://adoptium.net/en-GB/supported-platforms'

def GRINDER_JOB  = params.GRINDER_JOB  ?: 'Grinder'
def MAX_GRINDERS = (params.MAX_GRINDERS ?: '100').toInteger()
def GITHUB_USER  = params.GITHUB_USER  ?: ''
def JDK_IMPL_ARG = params.JDK_IMPL     ?: ''
def MAX_FIXED    = (params.MAX_FIXED   ?: '0').toInteger()

// Results accumulated across Stage 2, consumed by Stages 3 and 4.
// Key: "jdk{VER}|{PLATFORM}|{FULL_TEST_PATH}|{EXCLUDE_FILE}"  Value: 'PASS' | 'FAIL' | 'ABORTED' | 'ERROR'
Map<String, String> jobResults = [:]
// Parallel closures map for Stage 2
Map<String, Closure> parallelJobs = [:]
// Per-platform Grinder settings read from default.json in Stage 1, used in Stage 2.
// Key: platform in Grinder format, e.g. "ppc64_aix".
Map<String, String> platformLabels         = [:]   // -> LABEL_ADDITION
Map<String, String> platformCloudProviders = [:]   // -> CLOUD_PROVIDER
// Adoptium supported platforms, read once in Stage 1 and used in Stage 2.
// Key: Adoptium category, e.g. "Linux (s390x)". Value: JDK version -> supported
// (true if any distro in the category supports it). Empty if it could not be read.
Map supportedPlatforms = [:]
// Tests that were not run (not supported on the platform, or not found in the
// OpenJDK repositories), found in Stage 2; appended to the Stage 4 PR body.
List<String> skippedTests = []

// ---------------------------------------------------------------------------
// Build the Stage 1 shell script at script level (outside any node/stage/
// withCredentials block) so the CPS parser never sees shell glob patterns,
// bracket characters, or control-flow constructs inside a string literal.
//
// Rules learned from the working pipelines in this repo:
//   - Never put shell if/fi or glob patterns inside sh"" or sh'' blocks.
//   - Build script content as a Groovy string variable; pass as sh(script: var).
//   - Ternaries with GStrings are safe at script level only.
//   - '[' in any string context inside a node block confuses the CPS parser.
// ---------------------------------------------------------------------------
def globPat   = '[0-9]'   // stored as a variable so '[' never appears inline below
def flattenFn = 'flatten(1)'
def maxFixedFlag = MAX_FIXED > 0 ? "--max-fixed ${MAX_FIXED}" : ''

// The GitHub user and token reach issue_status.py through the environment
// (AQA_ISSUE_TRACKER_GITHUB_USER / AQA_ISSUE_TRACKER_GITHUB_TOKEN), never as
// command-line arguments, which any user on the agent can read with ps.
def s1Script = "set -e\n" +
    "cd \"\$WORKSPACE\"\n" +
    "find openjdk/excludes -maxdepth 1 -name 'ProblemList_openjdk${globPat}*.txt' ! -name '*-*.txt' > exclude_files.txt\n" +
    "find openjdk/excludes/alpine -name 'ProblemList_openjdk${globPat}*.txt' ! -name '*-*.txt' >> exclude_files.txt\n" +
    "if [ -n \"\$S1_JDK_IMPL\" ] && [ -d \"openjdk/excludes/vendors/\$S1_JDK_IMPL\" ]; then\n" +
    "    find \"openjdk/excludes/vendors/\$S1_JDK_IMPL\" -name 'ProblemList_openjdk${globPat}*.txt' >> exclude_files.txt\n" +
    "fi\n" +
    "if [ \"\$S1_JDK_IMPL\" = \"openj9\" ]; then\n" +
    "    find openjdk/excludes -maxdepth 1 -name 'ProblemList_openjdk${globPat}*-openj9.txt' >> exclude_files.txt\n" +
    "    find openjdk/excludes -maxdepth 1 -name 'ProblemList_openjdkvalhalla-openj9.txt' >> exclude_files.txt\n" +
    "fi\n" +
    "cat exclude_files.txt | python3 scripts/disabled_tests/exclude_parser.py > exclude.json\n" +
    "jq -s '${flattenFn}' exclude.json > all.json\n" +
    "cat all.json | python3 scripts/disabled_tests/issue_status.py \\\n" +
    "    \$S1_MAX_FIXED_ARG > output.json\n"

// ============================================================================
// STAGE 1 — Parse exclude files (inline, aqa-tests source only)
// ============================================================================
List<Map<String, Object>> candidates = []

node('hw.arch.x86&&sw.os.linux&&ubuntu&&(ci.role.test||ci.agent.dynamic)') {
    stage('Parse disabled tests') {
        checkout scm

        // Fail now, before any issue tracker calls, if the platform settings are unusable.
        def platformTestConfig = loadPlatformTestConfig("${env.WORKSPACE}/${PLATFORM_TEST_CONFIG}")
        platformLabels.putAll(platformTestConfig.labels)
        platformCloudProviders.putAll(platformTestConfig.cloudProviders)

        // Fetched once here; Stage 2 consults it for every test and platform.
        supportedPlatforms.putAll(loadSupportedPlatforms(SUPPORTED_PLATFORMS_DATA_URL))

        env.S1_MAX_FIXED_ARG     = maxFixedFlag
        def aqaUser = params.AQA_GITHUB_USER ?: env.AQA_GITHUB_USER ?: ''
        if (aqaUser) {
            env.AQA_ISSUE_TRACKER_GITHUB_USER = aqaUser
        }
        env.S1_JDK_IMPL          = JDK_IMPL_ARG

        def aqaCredId = params.AQA_GITHUB_TOKEN ?: 'aqa-github-token'
        withCredentials([string(credentialsId: aqaCredId, variable: 'AQA_ISSUE_TRACKER_GITHUB_TOKEN')]) {
            sh(script: s1Script)
        }

        def all = readJSON(file: "${env.WORKSPACE}/output.json") as List

        def jdkFilter = params.JDK_VERSIONS ? params.JDK_VERSIONS.split(',').collect { it.trim() } : []

        def exclusionKey = { entry ->
            ['EXCLUDE_FILE', 'JDK_VERSION', 'JDK_IMPL', 'TARGET', 'CUSTOM_TARGET', 'PLATFORM', 'ISSUE_TRACKER']
                .collect { field -> entry[field]?.toString() ?: '' }
        }
        def eligibleTrackerResult = { entry ->
            if (entry['ISSUE_TRACKER_STATUS'] != 'closed') return false
            if (!(entry['_complex_status'] ?: '').toString().startsWith('CLOSED: Fixed. Action: Unexclude')) return false
            if (entry['JDK_IMPL'].toString() != 'hotspot') return false
            if (jdkFilter && !jdkFilter.contains(entry['JDK_VERSION'].toString())) return false

            def fixedJdks = entry['ISSUE_TRACKED_FIXED_JDKS'] ? entry['ISSUE_TRACKED_FIXED_JDKS'].toString().trim() : ''
            if (fixedJdks) {
                def jdkVer = entry['JDK_VERSION'].toString()
                if (jdkVer.isInteger()) {
                    def ver = jdkVer.toInteger()
                    def covered = fixedJdks.split(',').any { token ->
                        token = token.trim()
                        token.endsWith('+') ? ver >= token[0..-2].toInteger() : (token.isInteger() ? ver == token.toInteger() : false)
                    }
                    if (!covered) return false
                }
            }
            return true
        }

        def trackerResultsByExclusion = [:].withDefault { [:] }
        all.each { entry ->
            def checkedUrl = entry['_checked_issue_url']?.toString()
            if (!checkedUrl) return
            trackerResultsByExclusion[exclusionKey(entry)][checkedUrl] = entry
        }

        trackerResultsByExclusion.each { key, trackerResults ->
            def entry = trackerResults.values().first()
            def expectedUrls = entry['ISSUE_TRACKER'].toString()
                .replace(',', ' ')
                .tokenize()
                .findAll { it.startsWith('http://') || it.startsWith('https://') }
                .collect { it.replaceAll(/\.+$/, '') }
                .unique()
            if (!expectedUrls || !expectedUrls.every { url ->
                def result = trackerResults[url]
                result && eligibleTrackerResult(result)
            }) return
            candidates << entry
        }

        echo "Found ${candidates.size()} closed-issue candidates after filtering."
    }
}

// ============================================================================
// Platform-specific Grinder settings
// ============================================================================

// Reads the Temurin test configuration that aqaTestPipeline.groovy also uses and
// returns the per-platform settings a Grinder needs:
//   labels          platform -> PLATFORM_ADDITIONAL_TEST_LABELS value
//   cloudProviders  platform -> CLOUD_PROVIDER from PLATFORM_ADDITIONAL_TEST_PARAMS
// Platforms are in the Grinder format used throughout this script (x86-64_linux,
// ppc64_aix, ...), which is also the format of the keys in that file.
// A missing or unparseable file is an error: without it Grinders would run on the
// wrong machines.
def loadPlatformTestConfig(String path) {
    if (!fileExists(path)) {
        error("Platform test config not found: ${path}")
    }
    def parsed = null
    String parseProblem = ''
    try {
        parsed = readJSON(file: path)
    } catch (Exception e) {
        parseProblem = e.toString()
    }
    if (parseProblem) {
        error("Cannot parse platform test config ${path}: ${parseProblem}")
    }
    if (!(parsed instanceof List) || parsed.isEmpty() || parsed.any { !(it instanceof Map) }) {
        error("Platform test config ${path} must be a non-empty JSON array of objects.")
    }

    Map labels = [:]
    Map cloudProviders = [:]
    parsed.each { item ->
        (item['PLATFORM_ADDITIONAL_TEST_LABELS'] ?: [:]).each { platform, label ->
            if (label) {
                labels[platform.toString().toLowerCase()] = label.toString()
            }
        }
        (item['PLATFORM_ADDITIONAL_TEST_PARAMS'] ?: [:]).each { platform, platformParams ->
            def provider = (platformParams instanceof Map) ? platformParams['CLOUD_PROVIDER'] : null
            if (provider) {
                cloudProviders[platform.toString().toLowerCase()] = provider.toString()
            }
        }
    }
    return [labels: labels, cloudProviders: cloudProviders]
}

// Fetches the Adoptium supported-platforms data (once) and returns
//   category -> (JDK version -> true if any distro in that category supports it).
// It is an error if the data cannot be fetched or understood: without it the
// pipeline cannot tell which tests are worth running.
def loadSupportedPlatforms(String url) {
    String text = ''
    String problem = ''
    try {
        withEnv(["SPF_URL=${url}"]) {
            text = sh(script: 'curl -sf --max-time 30 "$SPF_URL"', returnStdout: true)
        }
    } catch (Exception e) {
        problem = "cannot fetch ${url}: ${e}"
    }

    Map result = [:]
    if (!problem) {
        try {
            def parsed = readJSON(text: text)
            parsed['platforms'].each { platform ->
                Map byVersion = [:]
                (platform['distros'] ?: []).each { distro ->
                    distro['versions'].each { version, info ->
                        if (version.toString().isInteger()) {
                            int ver = version.toString().toInteger()
                            byVersion[ver] = (byVersion[ver] ?: false) || (info['supported'] == true)
                        }
                    }
                }
                result[platform['category'].toString()] = byVersion
            }
        } catch (Exception e) {
            problem = "cannot understand the data from ${url}: ${e}"
        }
    }
    if (!problem && !result) {
        problem = "no platforms in the data from ${url}"
    }
    if (problem) {
        error("Supported platforms check failed: ${problem}")
    }
    return result
}

// Says whether jdkVersion is supported on a Grinder platform (x86-64_linux, ...)
// according to supported (see loadSupportedPlatforms). Returns
//   [supported: boolean, category: Adoptium category ('' if none),
//    version: the JDK version whose entry was used,
//    listed: false if jdkVersion is not in the data,
//    reason: '' if supported or the JDK is simply not supported there;
//            'no-category' if the platform has no Adoptium category
//            (x86-32_windows, solaris, z/OS, ...); 'not-in-data' if its category
//            is not in the data].
// A JDK version the data does not list uses the highest version it does list for
// that category. The Alpine platforms use the two Alpine Linux categories.
def checkJdkSupport(Map supported, String platform, String jdkVersion) {
    Map categories = [
        'x86-64_linux'   : 'Linux (x64)',
        'aarch64_linux'  : 'Linux (ARM 64-bit)',
        'arm_linux'      : 'Linux (ARM 32-bit Hard-Float)',
        'ppc64le_linux'  : 'Linux (PowerPC 64-bit Little Endian)',
        's390x_linux'    : 'Linux (s390x)',
        'riscv64_linux'  : 'Linux (riscv64)',
        'x86-64_windows' : 'Windows (x64)',
        'aarch64_windows': 'Windows (aarch64)',
        'x86-64_mac'     : 'macOS (x64)',
        'aarch64_mac'    : 'macOS (Apple Silicon)',
        'ppc64_aix'      : 'AIX (PowerPC 64-bit)',
        'x86-64_alpine-linux' : 'Alpine Linux (x64)',
        'aarch64_alpine-linux': 'Alpine Linux (ARM 64-bit)',
    ]
    String category = categories[platform.toLowerCase()] ?: ''
    if (!category) {
        return [supported: false, category: '', version: jdkVersion, listed: false, reason: 'no-category']
    }
    Map byVersion = supported[category] ?: [:]
    if (!byVersion) {
        return [supported: false, category: category, version: jdkVersion, listed: false, reason: 'not-in-data']
    }
    if (!jdkVersion.isInteger()) {
        // Not a number (e.g. valhalla): nothing to compare; target resolution reports it.
        return [supported: true, category: category, version: jdkVersion, listed: true, reason: '']
    }

    int ver = jdkVersion.toInteger()
    boolean listed = byVersion.containsKey(ver)
    if (!listed) {
        int highest = -1
        byVersion.keySet().each { candidate ->
            if (candidate > highest) {
                highest = candidate
            }
        }
        ver = highest
    }
    return [supported: byVersion[ver] == true, category: category, version: ver.toString(), listed: listed, reason: '']
}

// ============================================================================
// Push-target helpers
// ============================================================================

// Returns "owner/repo" for a GitHub remote URL, or '' if it is not a GitHub URL.
// Handles https (with or without credentials), ssh (git@github.com:owner/repo.git)
// and ssh:// forms, with or without the .git suffix. Any credentials in the URL
// are dropped, so the result is safe to log.
def githubRepoFromUrl(String remoteUrl) {
    def u = (remoteUrl ?: '').trim()
    def host = 'github.com'
    def idx = u.indexOf(host)
    if (idx < 0) return ''
    if (idx > 0 && !(u.substring(idx - 1, idx) in ['/', '@'])) return ''
    def rest = u.substring(idx + host.length())
    if (!(rest.startsWith(':') || rest.startsWith('/'))) return ''
    rest = rest.substring(1)
    if (rest.endsWith('/')) rest = rest.substring(0, rest.length() - 1)
    if (rest.endsWith('.git')) rest = rest.substring(0, rest.length() - 4)
    def parts = rest.tokenize('/')
    return parts.size() == 2 ? parts.join('/') : ''
}

// ============================================================================
// TARGET resolution helpers
// ============================================================================

def stripTestSuffix(String path) {
    def m = path =~ /^(.*\.[a-z]+)/
    return m ? m[0][1] : path
}

def githubFileExists(String url) {
    def rawUrl = url
        .replace('https://github.com/', 'https://raw.githubusercontent.com/')
        .replace('/blob/', '/')
    withEnv(["GFE_URL=${rawUrl}"]) {
        def result = sh(
            script: '''
                curl -sf --head --max-time 10 "$GFE_URL" -o /dev/null && echo YES || echo NO
            ''',
            returnStdout: true
        ).trim()
        return result == 'YES'
    }
}

def resolveTarget(String testPath, String jdkVersion) {
    def ver = jdkVersion.isInteger() ? jdkVersion.toInteger() : -1
    if (ver == -1) return [target: null, url: null]

    def candidateList = []
    if (ver == 8) {
        def base = 'https://github.com/openjdk/jdk8u/blob/master'
        candidateList = [
            [url: "${base}/jdk/test/${testPath}",       target: 'jdk_custom'],
            [url: "${base}/hotspot/test/${testPath}",   target: 'hotspot_custom'],
            [url: "${base}/langtools/test/${testPath}", target: 'langtools_custom'],
        ]
    } else {
        ["jdk${ver}u", "jdk${ver}"].each { repo ->
            def base = "https://github.com/openjdk/${repo}/blob/master"
            candidateList << [url: "${base}/test/jdk/${testPath}",       target: 'jdk_custom']
            candidateList << [url: "${base}/test/hotspot/jtreg/${testPath}", target: 'hotspot_custom']
            candidateList << [url: "${base}/test/langtools/${testPath}", target: 'langtools_custom']
        }
    }

    def hit = candidateList.find { githubFileExists(it.url) }
    return hit ? [target: hit.target, url: hit.url] : [target: null, url: null]
}

// Returns the list in a pseudo-random order that depends only on seed (a different
// seed gives a different order). A Fisher-Yates shuffle driven by the Park-Miller
// "minimal standard" generator (state * 48271 mod 2^31-1). It is written out by
// hand, instead of calling Collections.shuffle or java.util.Random, because it then
// uses only arithmetic and list indexing, which the Jenkins script sandbox allows
// without approval; the library calls may need an administrator to whitelist them.
// Every intermediate value stays far below the range of a long.
def shuffleWithSeed(List items, long seed) {
    long modulus = 2147483647L
    // Scramble the seed (build numbers are consecutive) into 1 .. modulus-1.
    long state = (seed * 2654435761L) % (modulus - 1) + 1
    for (int warmup = 0; warmup < 10; warmup++) {
        state = (state * 48271L) % modulus
    }
    List result = items.collect { it }
    for (int i = result.size() - 1; i > 0; i--) {
        state = (state * 48271L) % modulus
        int j = (int) (state % (i + 1))
        def swap = result[i]
        result[i] = result[j]
        result[j] = swap
    }
    return result
}

// Randomly choose which jobs to run when there are more than maxJobs, without
// splitting a test's platforms. Jobs are grouped by (JDK version, test), which is
// how remove_exclusions.py builds a test's passing-platform set. A broad exclusion
// such as linux-all is only removed if every platform it covers passed, so running
// only some of a group's platforms can never lead to an unexclusion. Groups are
// shuffled and added whole; a group that does not fit in the remaining capacity is
// skipped (later, smaller groups may still fill the gap). The order depends on seed,
// which the caller sets from the build number: each build picks differently, so
// repeated runs do not keep choosing the same tests.
// Returns [selected: jobs, skipped: group keys that did not fit,
//          oversized: group keys larger than maxJobs, which can never be selected].
def selectJobGroups(List jobs, int maxJobs, long seed) {
    Map groups = [:]
    jobs.each { job ->
        String groupKey = "jdk${job['JDK_VERSION']}|${job['CUSTOM_TARGET'] ?: job['TARGET']}"
        if (!groups.containsKey(groupKey)) {
            groups[groupKey] = []
        }
        groups[groupKey] << job
    }

    List groupKeys = shuffleWithSeed(groups.keySet().toList(), seed)

    List selected  = []
    List skipped   = []
    List oversized = []
    groupKeys.each { groupKey ->
        List members = groups[groupKey]
        if (members.size() > maxJobs) {
            oversized << groupKey
        } else if (selected.size() + members.size() <= maxJobs) {
            selected.addAll(members)
        } else {
            skipped << groupKey
        }
    }
    return [selected: selected, skipped: skipped, oversized: oversized]
}

// ============================================================================
// STAGE 2 — Deduplicate and fan out to Grinder (cap at MAX_GRINDERS)
// ============================================================================
stage('Launch Grinder jobs') {
    node('hw.arch.x86&&sw.os.linux&&ubuntu&&(ci.role.test||ci.agent.dynamic)') {

        def PLATFORM_MAP = [
            's390x_linux'    : ['s390x_linux'],
            'ppc64le_linux'  : ['ppc64le_linux'],
            'x86-64_linux'   : ['x86-64_linux'],
            'aarch64_linux'  : ['aarch64_linux'],
            'arm_linux'      : ['arm_linux'],
            'riscv64_linux'  : ['riscv64_linux'],
            'x86-64_windows' : ['x86-64_windows'],
            'x86-32_windows' : ['x86-32_windows'],
            'aarch64_windows': ['aarch64_windows'],
            'x86-64_mac'     : ['x86-64_mac'],
            'aarch64_mac'    : ['aarch64_mac'],
            'ppc64_aix'      : ['ppc64_aix'],
            'sparcv9_solaris': ['sparcv9_solaris'],
            'x86-64_solaris' : ['x86-64_solaris'],
            's390x_zos'      : ['s390x_zos'],
            'all_linux'   : ['s390x_linux', 'ppc64le_linux', 'x86-64_linux', 'aarch64_linux'],
            'all_windows' : ['x86-64_windows', 'aarch64_windows'],
            'all_mac'     : ['x86-64_mac', 'aarch64_mac'],
            'all_aix'     : ['ppc64_aix'],
            'all'         : ['s390x_linux', 'ppc64le_linux', 'x86-64_linux', 'aarch64_linux',
                             'x86-64_windows', 'aarch64_windows',
                             'x86-64_mac', 'aarch64_mac',
                             'ppc64_aix'],
        ]

        // Entries from the openjdk/excludes/alpine files run on Alpine, which has its
        // own Grinder platforms (and only these two architectures).
        def ALPINE_PLATFORM_MAP = [
            'x86-64_linux'  : ['x86-64_alpine-linux'],
            'aarch64_linux' : ['aarch64_alpine-linux'],
            'all_linux'     : ['x86-64_alpine-linux', 'aarch64_alpine-linux'],
            'all'           : ['x86-64_alpine-linux', 'aarch64_alpine-linux'],
            'x86-64_alpine-linux' : ['x86-64_alpine-linux'],
            'aarch64_alpine-linux': ['aarch64_alpine-linux'],
        ]

        List expanded = []
        Set notAlpineSeen = [] as Set
        candidates.each { entry ->
            boolean alpine = (entry['EXCLUDE_FILE'] ?: '').toString().contains('/excludes/alpine/')
            def platformMap = alpine ? ALPINE_PLATFORM_MAP : PLATFORM_MAP
            List concretePlatforms = []
            entry['PLATFORM'].toString().split(',').each { rawToken ->
                def token = rawToken.trim().toLowerCase().replace(' ', '_')
                def resolved = platformMap[token]
                if (resolved) {
                    concretePlatforms.addAll(resolved)
                } else if (alpine) {
                    def alpineTest = stripTestSuffix((entry['CUSTOM_TARGET'] ?: entry['TARGET']).toString())
                    if (notAlpineSeen.add("${alpineTest}|${entry['JDK_VERSION']}|${token}")) {
                        skippedTests << "Not run: ${alpineTest} (JDK ${entry['JDK_VERSION']}) on ${token}. It is excluded in an Alpine ProblemList file, and Alpine Linux is only available on x86-64 and aarch64."
                        echo "Not an Alpine platform, skipped: ${alpineTest} (JDK ${entry['JDK_VERSION']}) on ${token}"
                    }
                } else {
                    concretePlatforms << token
                }
            }
            concretePlatforms.each { concretePlatform ->
                def record = [:] + entry
                record['PLATFORM'] = concretePlatform
                expanded << record
            }
        }

        Map targetCache = [:]
        List resolved = []

        Set notSupportedSeen = [] as Set
        expanded.each { entry ->
            def rawPath    = (entry['CUSTOM_TARGET'] ?: entry['TARGET']).toString()
            def cleanPath  = stripTestSuffix(rawPath)
            def jdkVersion = entry['JDK_VERSION'].toString()
            String cacheKey = "${cleanPath}|${jdkVersion}"

            // Do not run a Grinder where this JDK version is not supported, or where
            // the supported-platforms data cannot say.
            def support = checkJdkSupport(supportedPlatforms, entry['PLATFORM'].toString(), jdkVersion)
            if (!support.supported) {
                String notSupportedKey = "${cleanPath}|${jdkVersion}|${entry['PLATFORM']}"
                if (notSupportedSeen.add(notSupportedKey)) {
                    String why
                    if (support.reason == 'no-category') {
                        why = "${entry['PLATFORM']} has no category in the supported platforms at ${SUPPORTED_PLATFORMS_PAGE_URL}, so it cannot be confirmed that JDK ${jdkVersion} is supported there"
                    } else if (support.reason == 'not-in-data') {
                        why = "the supported platforms at ${SUPPORTED_PLATFORMS_PAGE_URL} have no JDK versions for ${support.category}, so it cannot be confirmed that JDK ${jdkVersion} is supported there"
                    } else {
                        String versionNote = support.listed ? '' : " (JDK ${jdkVersion} is not listed there, so JDK ${support.version}, the highest listed, was used)"
                        why = "JDK ${jdkVersion} is not supported on ${support.category} according to ${SUPPORTED_PLATFORMS_PAGE_URL}${versionNote}"
                    }
                    skippedTests << "Not run: ${cleanPath} (JDK ${jdkVersion}) on ${entry['PLATFORM']}. ${why}."
                    echo "Not supported, skipped: ${cleanPath} (JDK ${jdkVersion}) on ${entry['PLATFORM']}"
                }
                return
            }

            if (!targetCache.containsKey(cacheKey)) {
                targetCache[cacheKey] = resolveTarget(cleanPath, jdkVersion)
            }
            def result = targetCache[cacheKey]

            if (!result.target) {
                if (result.target == null) {
                    targetCache[cacheKey] = [target: '', url: '']
                    skippedTests << "Could not locate test file for ${cleanPath} (JDK ${jdkVersion}) in any known OpenJDK repository location. This test was not retested."
                    echo "TARGET resolution failed: ${cleanPath} (JDK ${jdkVersion})"
                }
                return
            }

            def record = [:] + entry
            record['TARGET']        = result.target
            record['CUSTOM_TARGET'] = cleanPath
            resolved << record
        }

        echo "TARGET resolution complete: ${resolved.size()} record(s) ready (${skippedTests.size()} test(s) skipped)."
        expanded = resolved

        Map dedupMap = [:]
        expanded.each { entry ->
            def fullTestPath = entry['CUSTOM_TARGET'] ?: entry['TARGET']
            def shortTest    = fullTestPath.toString().tokenize('/').last().replaceAll('\\.java.*$', '')
            def excludeFile  = entry['EXCLUDE_FILE'] ?: ''
            def jobKey       = "jdk${entry['JDK_VERSION']}-${entry['PLATFORM']}-${shortTest}"
            def recordKey    = "jdk${entry['JDK_VERSION']}|${entry['PLATFORM']}|${fullTestPath}|${excludeFile}"
            if (!dedupMap.containsKey(recordKey)) {
                dedupMap[recordKey] = entry + [_jobKey: jobKey, _recordKey: recordKey]
            }
        }

        def deduped = dedupMap.values().toList()
        echo "After deduplication: ${deduped.size()} unique jobs."

        if (deduped.size() > MAX_GRINDERS) {
            // Pick a random subset so repeated runs do not keep retesting the
            // same tests (which may all still fail) while others are never tried.
            // Each test keeps all of its platforms together; see selectJobGroups.
            def selection = selectJobGroups(deduped, MAX_GRINDERS, (env.BUILD_NUMBER ?: '0').toInteger())
            echo "WARNING: ${deduped.size()} jobs exceed MAX_GRINDERS (${MAX_GRINDERS}). " +
                 "Randomly selected ${selection.selected.size()} job(s), keeping each test's platforms together."
            if (selection.oversized) {
                echo "WARNING: these tests need more platforms than MAX_GRINDERS and can never be selected: " +
                     selection.oversized.sort().join(', ')
            }
            if (selection.skipped) {
                echo "Not selected this run (did not fit in the remaining capacity): " +
                     selection.skipped.sort().join(', ')
            }
            deduped = selection.selected
            List selectedKeys = deduped.collect { it['_jobKey'].toString() }
            echo "Selected jobs: " + selectedKeys.sort().join(', ')
        }

        Map jobKeyCount = [:]
        deduped.each { entry ->
            def jobKey = entry['_jobKey'].toString()
            jobKeyCount[jobKey] = (jobKeyCount[jobKey] ?: 0) + 1
            entry._parallelKey = jobKeyCount[jobKey] > 1 ? "${jobKey}-${jobKeyCount[jobKey]}" : jobKey
        }

        def SKIP_FIELDS = ['ISSUE_TRACKER_STATUS', 'ISSUE_TRACKER', 'ISSUE_TRACKED_FIXED_JDKS', 'EXCLUDE_FILE']

        deduped.each { entry ->
            def parallelKey = entry['_parallelKey'].toString()
            def recordKey   = entry['_recordKey'].toString()

            def childParams = []
            entry.each { k, v ->
                if (k.startsWith('_') || SKIP_FIELDS.contains(k)) return
                childParams << string(name: k.toString(), value: v.toString())
            }
            // Only platforms listed in default.json get these; others keep Grinder's defaults.
            def platformKey = entry['PLATFORM'].toString().toLowerCase()
            if (platformLabels.containsKey(platformKey)) {
                childParams << string(name: 'LABEL_ADDITION', value: platformLabels[platformKey])
            }
            if (platformCloudProviders.containsKey(platformKey)) {
                childParams << string(name: 'CLOUD_PROVIDER', value: platformCloudProviders[platformKey])
            }
            childParams += [
                string(name: 'SDK_RESOURCE',       value: 'nightly'),
                string(name: 'BUILD_LIST',          value: 'openjdk'),
                string(name: 'ADOPTOPENJDK_REPO',   value: 'https://github.com/adoptium/aqa-tests.git'),
                string(name: 'ADOPTOPENJDK_BRANCH', value: 'master'),
                string(name: 'TKG_OWNER_BRANCH',    value: 'adoptium:master'),
                string(name: 'ADOPTOPENJDK_SYSTEMTEST_OWNER_BRANCH', value: 'adoptium:master'),
                string(name: 'STF_OWNER_BRANCH',    value: 'adoptium:master'),
                string(name: 'OPENJ9_REPO',         value: 'https://github.com/eclipse-openj9/openj9.git'),
                string(name: 'OPENJ9_BRANCH',       value: 'master'),
                string(name: 'OPENJ9_SYSTEMTEST_OWNER_BRANCH', value: 'eclipse:master'),
                string(name: 'JCK_GIT_BRANCH',      value: 'master'),
                string(name: 'CUSTOMIZED_SDK_URL_CREDENTIAL_ID', value: 'eclipse_temurin_bot_email_and_token'),
                string(name: 'SLACK_CHANNEL',        value: 'aqavit-bot'),
                string(name: 'PARALLEL',             value: 'None'),
                string(name: 'ITERATIONS',           value: '1'),
                string(name: 'RERUN_ITERATIONS',     value: '0'),
                string(name: 'TIME_LIMIT',           value: '30'),
                string(name: 'ACTIVE_NODE_TIMEOUT',  value: '10'),
                booleanParam(name: 'AUTO_DETECT',          value: true),
                booleanParam(name: 'KEEP_REPORTDIR',       value: true),
                booleanParam(name: 'GENERATE_JOBS',        value: false),
                booleanParam(name: 'PERSONAL_BUILD',       value: false),
                booleanParam(name: 'DOCKER_REQUIRED',      value: false),
                booleanParam(name: 'DYNAMIC_COMPILE',      value: false),
                booleanParam(name: 'ARCHIVE_TEST_RESULTS', value: false),
                booleanParam(name: 'RERUN_FAILURE',        value: false),
                booleanParam(name: 'USE_JRE',              value: false),
                booleanParam(name: 'LIGHT_WEIGHT_CHECKOUT',value: false),
                booleanParam(name: 'USE_TESTENV_PROPERTIES', value: false),
                booleanParam(name: 'SETUP_JCK_RUN',        value: false),
                booleanParam(name: 'KEEP_WORKSPACE',       value: false),
            ]

            parallelJobs[parallelKey] = {
                try {
                    def result = build(job: GRINDER_JOB, parameters: childParams, propagate: false, wait: true)
                    def status = result.getResult()
                    jobResults[recordKey] = (status == 'SUCCESS') ? 'PASS' : (status == 'ABORTED') ? 'ABORTED' : 'FAIL'
                    echo "[${parallelKey}] Grinder result: ${status}"
                } catch (Exception e) {
                    jobResults[recordKey] = 'ERROR'
                    echo "[${parallelKey}] ERROR launching Grinder: ${e.message}"
                }
            }
        }

        parallel parallelJobs
    }
}

// ============================================================================
// STAGE 3 — Collect results and produce human-readable summary
// ============================================================================
stage('Summarise results') {
    Map passByJdk    = [:]
    Map abortedByJdk = [:]
    Map totalByJdk   = [:]
    List passingKeys = []

    jobResults.each { key, result ->
        def jdkVer = key.split('\\|')[0]
        totalByJdk[jdkVer] = (totalByJdk[jdkVer] ?: 0) + 1
        if (result == 'PASS') {
            passByJdk[jdkVer] = (passByJdk[jdkVer] ?: 0) + 1
            passingKeys << key
        } else if (result == 'ABORTED') {
            abortedByJdk[jdkVer] = (abortedByJdk[jdkVer] ?: 0) + 1
        }
    }

    def summaryLines = totalByJdk.keySet().sort().collect { jdk ->
        def line = "${jdk}: ${passByJdk[jdk] ?: 0} test(s) now passing (of ${totalByJdk[jdk]} retested)"
        if (abortedByJdk[jdk]) {
            line += ", ${abortedByJdk[jdk]} aborted (e.g. timed out)"
        }
        line
    }
    def summaryText = summaryLines ? summaryLines.join('\n') : 'No tests passed on any platform in this run.'

    echo "=== UNEXCLUSION CANDIDATE SUMMARY ===\n${summaryText}\n====================================="

    env.PASSING_KEYS = passingKeys.join('\n')
    env.SUMMARY_TEXT = summaryText
    currentBuild.description = summaryText.replaceAll('\n', '<br>')
}

// ============================================================================
// STAGE 4 — Push branch and generate PR creation URL
// ============================================================================
stage('Push unexclusion branch') {
    if (!env.PASSING_KEYS) {
        echo 'No passing tests — skipping branch push.'
        return
    }

    node('hw.arch.x86&&sw.os.linux&&ubuntu&&(ci.role.test||ci.agent.dynamic)') {
        checkout scm

        // Everything below runs in this SCM checkout. The branch is pushed to the
        // repository it was checked out from, so work out which one that is.
        def originUrl = sh(script: 'git config --get remote.origin.url || true', returnStdout: true).trim()
        def repo        = githubRepoFromUrl(originUrl)
        def baseBranch  = (env.CHANGE_TARGET ?: env.BRANCH_NAME ?: env.GIT_BRANCH ?: 'master').replaceFirst('^origin/', '')
        def branchName  = "auto-unexclude-${env.BUILD_NUMBER}"
        def summaryText = env.SUMMARY_TEXT
        def passingKeys = env.PASSING_KEYS.split('\n').toList()

        // Write passing test keys from Stage 2 for remove_exclusions.py
        writeFile(file: "${env.WORKSPACE}/passing_keys.txt", text: passingKeys.join('\n'))

        def commitMsg = "chore: remove exclusions for tests that now pass\n\nAuto-generated by retestClosedIssues (build #${env.BUILD_NUMBER}).\n${summaryText}"
        writeFile(file: "${env.WORKSPACE}/commit_message.txt", text: commitMsg)

        def skipSection = ''
        if (skippedTests) {
            skipSection = '\n\n### Tests skipped\n\n' +
                skippedTests.collect { '- ' + it }.join('\n') +
                '\n\nThese tests were not retested. Manual follow-up is recommended.'
        }
        def prBody = "This PR was auto-generated by the retestClosedIssues Jenkins job (build #${env.BUILD_NUMBER}).\n\n${summaryText}${skipSection}\n\nPlease review the diff before merging."

        env.S4_BRANCH      = branchName
        env.S4_GITHUB_USER = GITHUB_USER ?: 'jenkins-bot'
        env.S4_REPO        = repo

        sh("cd \"\$WORKSPACE\" && git config user.email 'jenkins@adoptium.net' && git config user.name \"\$S4_GITHUB_USER\" && git checkout -b \"\$S4_BRANCH\" 2>/dev/null || git checkout \"\$S4_BRANCH\"")
        sh("cd \"\$WORKSPACE\" && python3 scripts/disabled_tests/remove_exclusions.py --keys-file passing_keys.txt --workspace .")
        def hasChanges = sh(script: "cd \"\$WORKSPACE\" && git add openjdk/excludes && ! git diff --cached --quiet", returnStatus: true) == 0
        if (!hasChanges) {
            sh("rm -f \"\$WORKSPACE/commit_message.txt\"")
            echo 'No ProblemList changes were made - no patch needs to be created.'
            currentBuild.description += '<br>No changes - no patch created'
            return
        }
        sh("cd \"\$WORKSPACE\" && git commit -F commit_message.txt && rm -f commit_message.txt")

        echo "=== SUGGESTED PR DESCRIPTION ===\n${prBody}\n================================"

        // Archive the commit as a patch and tell the user how to apply it.
        def savePatch = {
            def patchFile = "unexclude-build-${env.BUILD_NUMBER}.patch"
            env.S4_PATCH_FILE = patchFile
            sh("cd \"\$WORKSPACE\" && git format-patch -1 HEAD --stdout > \"\$WORKSPACE/\$S4_PATCH_FILE\"")
            archiveArtifacts artifacts: patchFile, fingerprint: true
            def cloneUrl = repo ? "https://github.com/${repo}.git" : '<url of the repository this job was checked out from>'
            def cloneDir = repo ? repo.tokenize('/').last() : '<repository directory>'
            echo "Manual steps: download ${patchFile}, then: git clone ${cloneUrl} && cd ${cloneDir} && git checkout -b ${branchName} origin/${baseBranch} && git am < ${patchFile} && git push origin ${branchName}"
            echo "Note: the patch was made against this job's checkout. It may not apply cleanly if the exclude files on ${baseBranch} differ."
        }

        if (!GITHUB_USER) {
            echo 'GITHUB_USER is blank - skipping git push.'
            savePatch()
            currentBuild.description += '<br>No push (GITHUB_USER blank) - patch artifact available'
        } else if (!repo) {
            echo "WARNING: cannot push - the SCM checkout's origin is not a GitHub repository (origin: ${originUrl ? 'set' : 'not set'})."
            savePatch()
            currentBuild.result = 'UNSTABLE'
            currentBuild.description += '<br>No push (origin is not a GitHub repository) - patch artifact available'
        } else {
            // The token must not appear on a command line or in a URL, where other
            // users on the agent could read it with ps (and where git may copy it
            // into error messages or .git/config).  git asks GIT_ASKPASS for the
            // password instead; the helper prints $GH_TOKEN from its environment, so
            // the helper file itself holds no secret. The user name is not secret
            // and is in the URL so that git only asks for the password.
            def askpass = "${env.WORKSPACE}/aqa-askpass.sh"
            env.S4_ASKPASS = askpass
            def ghCredId4 = params.GITHUB_TOKEN ?: 'github-token'
            withCredentials([string(credentialsId: ghCredId4, variable: 'GH_TOKEN')]) {
                try {
                    writeFile(file: askpass, text: '#!/bin/sh\necho "$GH_TOKEN"\n')
                    sh("chmod 700 \"\$S4_ASKPASS\"")
                    withEnv(["GIT_ASKPASS=${askpass}"]) {
                        sh("GIT_TERMINAL_PROMPT=0 git -C \"\$WORKSPACE\" push \"https://x-access-token@github.com/\$S4_REPO.git\" HEAD:refs/heads/\"\$S4_BRANCH\"")
                    }

                    def compareUrl = "https://github.com/${repo}/compare/${baseBranch}...${branchName}?expand=1"
                    echo "Branch pushed successfully: ${branchName}"
                    echo "Create PR URL: ${compareUrl}"
                    currentBuild.description += "<br><a href='${compareUrl}'>Create PR: ${branchName}</a>"

                } catch (Exception pushErr) {
                    echo "WARNING: Push failed: ${pushErr.message}"
                    savePatch()
                    currentBuild.result = 'UNSTABLE'
                    currentBuild.description += '<br>Push failed - patch artifact available'
                } finally {
                    sh("rm -f \"\$S4_ASKPASS\"")
                }
            }
        }
    }
}
