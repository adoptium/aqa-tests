## Triage checklist

You are investigating a test failure.

### What tools and information is available to you?
#### From the Jenkins test job:
- Build description - Contains the Grinder rerun links (`Rerun in Grinder`, `Rerun in Grinder with failed test targets`, and for openjdk/JCK failures `Rerun failed <x> test cases in Grinder with <x>_custom target`). See [Jenkins Features Reference](./JenkinFeatures.md) for what each Grinder parameter means.
- Console output - To retrieve the grinder rerun link (it is echoed as `Rerun in Grinder: ...`) and the link to SDK under test (from artifactory, Jenkins, custom or API link)
- Test artifacts - To retrieve the test output files and any trace/dmp/core files if the test crashes.

#### From TRSS ([trss.adoptium.net](https://trss.adoptium.net)):
- Test-level results and history of a test across builds, platforms, versions and implementations.

### What actions to best triage the failure?

- Check for any obvious or known explanation of the problem.  This is easier the more 'in tune' you are with issues lists at various repos.

If there is no obvious cause, you next need to find out if the failure happens on different:
- implementations (does it fail against both hotspot and openj9?)
- versions (does it fail across versions, jdk8 and jdk11?  not all tests are common across versions, but if they are this is useful)
- platforms (does it fail on a single platform, or across many? all?)
- machines (does it fail only on certain machines of a same platform, can you narrow the failure down to a particular set of machines?)



- grab links and artifacts from build

### Record what you find

Add the findings to the triage issue (for release triage, the `Triage Automated Tests for <month> <year> <jdkversion> - <platform>` issue): job links and results, the Grinder rerun link (not a link to the transient Grinder run), links to any existing or new defect issues, and any exclusion made. Check the issue first so that work already recorded by someone else is not repeated. Close the issue once every job is either passing or accounted for by a defect or exclusion.

For release triage, the [release triage agent](https://github.com/adoptium/aqa-tests/blob/master/.github/workflows/release-triage-agent.md) automates some of these steps (linking jobs, recording SUCCESS results, proposing rerun links) and does not replace the judgement needed to categorise a failure.
