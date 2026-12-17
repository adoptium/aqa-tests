---
# Feel free to add content and custom Front Matter to this file.
# To modify the layout, see https://jekyllrb.com/docs/themes/#overriding-theme-defaults

layout: default
---

# How to contribute your first test suite to the aqa-tests repository

This is a quick guide on how to add a test suite to Adoptium AQAvit. It focuses on contributions into the functional test group. Some of the other test groups might have different prerequisites.

## Requirements:

An actual OpenJDK-compatible test suite that you want to contribute.

## Actual steps:

1. First, **create an [issue](https://github.com/adoptium/aqa-tests/issues)** describing your proposed contribution to aqa-tests.  Here you can talk to AQAvit committers about where to situate your test suite. Make sure to include a summary of your test suite's purpose, as well as identifying the aspects of OpenJDK that it tests. Also, you should describe any special requirements that your test needs to work (containers, sudo access, graphical display, etc).

2. **Fork the aqa-tests repository**. We will be executing your test suite from this fork later.

3. Once you have chosen a test group to add your test suite to, there are at least two types of file you need to prepare:

    - The first one is **build.xml**. These files prepare your test environment, clone your test material (if it's in a separate repository), and build the test material. A good approach is to look for examples of build.xml files within other test suite folders, such as [functional/testHeadlessComponents/build.xml](https://github.com/adoptium/aqa-tests/blob/master/functional/testHeadlessComponents/build.xml).

    - The second file type is **playlist.xml**. These define the execution of the test suite, as well as the platforms it will be run on. As with the build.xml files, it is advisable to consult existing playlists for examples. Another useful resource is the [playlist.xsd](https://github.com/adoptium/TKG/blob/master/resources/playlist.xsd) file, which tells you about the different playlist.xml elements.

    - Note: Commands used to run the test suit should be place within a `<command>` element inside each `<test>` target definition in the playlist.xml file. All command elements ***must*** be followed by a **$(TEST_STATUS)** statement. This ensures that the test result is reported correctly.

4. Once you have prepared the build.xml and playlist.xml files, you can **test your integration** locally or with a [Grinder Job](https://ci.adoptium.net/view/Test_grinder/job/Grinder/) on Jenkins if you have been given access.
  - How to run a grinder:
    - Go to https://ci.adoptium.net/view/Test_grinder/job/Grinder/
    - Click the **"Build with Parameters" button** in the left panel (if there is no such option, make sure you are logged in, and have appropriate permissions set for your account).
    - Confirm that you can see various text boxes you can use to configure your run.
    - Ensure that these parameters are configured correctly, and trigger the job via the "Build" button:

    | Parameter | Description |
    | --------- | ----------- |
    | ADOPTOPENJDK_REPO | the URL of your forked aqa-tests repository |
    | ADOPTOPENJDK_BRANCH | the branch your contribution is on |
    | BUILD_LIST | the relative path to the folder containing your build.xml and playlist.xml files |
    | TARGET | the name you specified in the "testCaseName" section in your playlist.xml file |
    | KEEP_WORKSPACE | this controls whether the workspace is kept after testing is finished |
    | ARCHIVE_TEST_RESULTS | tick this box to prevent passing test results from being discarded |

    - Note: It is advised to check KEEP_WORKSPACE and ARCHIVE_TEST_RESULTS checkboxes for debugging purposes. In some cases tests can report as successful despite not being executed, so it is good practice to check that the test both passed **and** were run at all.
    - For a more detailed description of Grinder parameters, please refer to the ["How to Run a Grinder Build on Jenkins" wiki](https://github.com/adoptium/aqa-tests/wiki/How-to-Run-a-Grinder-Build-on-Jenkins).


5. The final step is creating a ***pull request*** for your hard work into main branch. Don't forget to ***link the original issue*** and a ***passing grinder run*** as well.

***Happy Hacking! :-)***
