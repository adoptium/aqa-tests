// pipeline_harness.groovy <config.json> <result.json>
//
// Runs the REAL buildenv/jenkins/retestClosedIssues.groovy outside Jenkins.
//
// Jenkins pipeline steps (stage, node, build, parallel, withCredentials, ...)
// are replaced with small stubs.  Everything else is real:
//   - the Groovy logic of every stage (filtering, platform expansion, target
//     resolution, deduplication, job selection, result classification, summary)
//   - every shell step, which runs under bash in the test workspace
//     (Stage 1 runs the real exclude_parser.py; Stage 4 runs the real
//     remove_exclusions.py and real git commands, except git push, which is
//     only recorded)
//
// Only the network is faked: curl probes are answered from the config, the
// Adoptium supported-platforms download is answered with a file named in the
// config, Grinder jobs return the results given in the config, and issue and bug
// tracker requests made by issue_status.py are answered by a fake urlopen.
//
// Compatible with Groovy 2.4 and later.

import groovy.json.JsonOutput
import groovy.json.JsonSlurperClassic

class FakeBuildResult {
    String result
    String getResult() { return result }
}

def cfg = new JsonSlurperClassic().parseText(new File(args[0]).getText('UTF-8'))
String workspace = cfg.workspace.toString()

def existing = cfg.existingContains

List echoes     = []
List launched   = []
List probes     = []
List archived   = []
List shellLog   = []
List platformFetches = []
List pushes     = []
List pushEnv    = []
Map  env        = new LinkedHashMap()
Map  currentBuild = [description: '', result: null]
env.WORKSPACE    = workspace
env.BUILD_NUMBER = '42'
(cfg.env ?: [:]).each { k, v -> env.put(k.toString(), v.toString()) }

def runBash = { String script ->
    def pb = new ProcessBuilder('bash', '-c', script)
    pb.directory(new File(workspace))
    def penv = pb.environment()
    env.each { k, v -> if (v != null) { penv.put(k.toString(), v.toString()) } }
    penv.put('GIT_TERMINAL_PROMPT', '0')
    def proc = pb.start()
    def out = new StringBuffer()
    def err = new StringBuffer()
    proc.waitForProcessOutput(out, err)
    return [rc: proc.exitValue(), out: out.toString(), err: err.toString()]
}

def stubs = [:]

stubs.scm    = [:]
stubs.params = cfg.params ?: [:]
stubs.env    = env
stubs.currentBuild = currentBuild

stubs.echo = { Object m -> echoes << m.toString() }
// Like Jenkins' error step: stops the build with the message.
stubs.error = { Object m -> throw new RuntimeException(m.toString()) }
stubs.stage = { Object name, Closure body -> return body() }
stubs.node  = { Object label, Closure body -> return body() }
stubs.checkout = { Object a -> null }
stubs.parallel = { Map m -> m.each { k, c -> c() } }

stubs.string       = { Map m -> [kind: 'string'] + m }
stubs.booleanParam = { Map m -> [kind: 'boolean'] + m }

// Like Jenkins, the credential is only in the environment inside the block.
stubs.withCredentials = { List creds, Closure body ->
    List vars = []
    creds.each { c ->
        if (c.variable) {
            vars << c.variable.toString()
            env.put(c.variable.toString(), 'test-token')
        }
    }
    try {
        return body()
    } finally {
        vars.each { env.remove(it) }
    }
}

stubs.withEnv = { List kv, Closure body ->
    Map saved = [:]
    kv.each { item ->
        String s = item.toString()
        int i = s.indexOf('=')
        String k = s.substring(0, i)
        saved[k] = env.get(k)
        env.put(k, s.substring(i + 1))
    }
    try {
        return body()
    } finally {
        saved.each { k, v -> if (v == null) { env.remove(k) } else { env.put(k, v) } }
    }
}

stubs.readJSON = { Map a ->
    String text = a.containsKey('text') ? a.text.toString() : new File(a.file.toString()).getText('UTF-8')
    return new JsonSlurperClassic().parseText(text)
}
stubs.writeFile = { Map a ->
    new File(a.file.toString()).setText(a.text.toString(), 'UTF-8')
}
stubs.fileExists = { Object p -> new File(p.toString()).exists() }
stubs.archiveArtifacts = { Map a -> archived << a.artifacts.toString() }

// sh: curl probes are answered from the config; everything else really runs.
stubs.sh = { Object arg ->
    Map opts = (arg instanceof Map) ? arg : [script: arg.toString()]
    String script = opts.script.toString()

    // The Adoptium supported-platforms download: answered from cfg.supportedPlatformsFile
    // (cfg.supportedPlatformsFail makes it fail, like curl -f on an HTTP error).
    if (script.contains('curl ') && env.get('SPF_URL')) {
        platformFetches << env.get('SPF_URL').toString()
        if (cfg.supportedPlatformsFail) {
            throw new RuntimeException('simulated failure fetching the supported platforms')
        }
        return new File(cfg.supportedPlatformsFile.toString()).getText('UTF-8')
    }

    if (script.contains('curl ') && env.get('GFE_URL')) {
        String url = env.get('GFE_URL').toString()
        probes << url
        // cfg.existingContains: null = every probed URL exists; otherwise a URL
        // exists if it contains any of the listed substrings.
        return (existing == null || existing.any { url.contains(it.toString()) }) ? 'YES' : 'NO'
    }

    // git push is recorded exactly as written (so a test can see whether a token
    // is in the command), never executed.  The credentials git would be given
    // are recorded too: the GIT_ASKPASS helper must exist, be executable, hold no
    // secret itself, and print the token from its environment.
    if (script.contains(' push ')) {
        pushes << script
        Map seen = [askpass: env.get('GIT_ASKPASS'), tokenInEnv: env.get('GH_TOKEN') != null]
        if (seen.askpass) {
            File helper = new File(seen.askpass.toString())
            seen.exists        = helper.exists()
            seen.executable    = helper.canExecute()
            seen.helperHasToken = helper.exists() && helper.getText('UTF-8').contains('test-token')
            seen.output        = runBash('"$GIT_ASKPASS"').out.trim()
        }
        pushEnv << seen
        if (cfg.pushFails) {
            throw new RuntimeException('simulated git push failure')
        }
        return opts.returnStatus ? 0 : null
    }

    def r = runBash(script)
    shellLog << [script: script, rc: r.rc, out: r.out, err: r.err]
    if (opts.returnStatus) {
        return r.rc
    }
    if (r.rc != 0) {
        throw new RuntimeException("sh failed (exit ${r.rc}): ${script}\n${r.err}")
    }
    return opts.returnStdout ? r.out : null
}

// build: stands in for the Grinder job.  Result comes from cfg.jobResults,
// keyed "jdk<VER>|<PLATFORM>|<TEST PATH>"; anything else gets cfg.defaultJobResult.
stubs.build = { Map a ->
    Map pm = [:]
    a.parameters.each { p -> pm[p.name.toString()] = p.value.toString() }
    launched << [job: a.job.toString(), params: pm]
    String key = "jdk${pm.JDK_VERSION}|${pm.PLATFORM}|${pm.CUSTOM_TARGET}".toString()
    String outcome = (cfg.jobResults ?: [:]).get(key) ?: (cfg.defaultJobResult ?: 'SUCCESS')
    if (outcome == 'THROW') {
        throw new RuntimeException('simulated failure launching Grinder')
    }
    return new FakeBuildResult(result: outcome)
}

def scriptText = new File(cfg.script.toString()).getText('UTF-8')
def pipeline   = new GroovyShell(new Binding(stubs)).parse(scriptText, 'retestClosedIssues.groovy')

// "call" mode: invoke individual functions of the pipeline script (stripTestSuffix,
// resolveTarget, selectJobGroups, ...) without running the stages.  Defining the
// functions is all that parse() does; the stages only run on pipeline.run().
//   cfg.calls = [[method: 'name', args: [...], existingContains: [...]], ...]
if (cfg.calls != null) {
    List callResults = []
    cfg.calls.each { c ->
        if (c.containsKey('existingContains')) {
            existing = c.existingContains
        }
        probes.clear()
        def value = pipeline.invokeMethod(c.method.toString(), (c.args ?: []) as Object[])
        callResults << [value: value, probes: new ArrayList(probes)]
    }
    new File(args[1]).setText(JsonOutput.toJson([calls: callResults]), 'UTF-8')
    System.exit(0)
}

String failure = null
try {
    pipeline.run()
} catch (Throwable t) {
    failure = t.toString()
}

def result = [
    echoes  : echoes,
    launched: launched,
    probes  : probes,
    platformFetches: platformFetches,
    archived: archived,
    pushes  : pushes,
    pushEnv : pushEnv,
    shell   : shellLog,
    env     : env.collectEntries { k, v -> [(k.toString()): v?.toString()] },
    build   : [description: currentBuild.description?.toString(), result: currentBuild.result?.toString()],
    failure : failure,
]
new File(args[1]).setText(JsonOutput.toJson(result), 'UTF-8')
if (failure != null) {
    System.err.println('PIPELINE FAILED: ' + failure)
    System.exit(3)
}
