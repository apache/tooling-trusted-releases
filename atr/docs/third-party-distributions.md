# 5.4. Third-party distributions

**Up**: `5.` [Making releases](making-releases)

**Prev**: `5.3.1.` [Promoting to release](promoting-to-release)

**Next**: `5.5.` [Archiving and lifecycle](archiving-and-lifecycle)

**Sections**:

* [Overview](#overview)
* [Telling ATR what you publish](#telling-atr-what-you-publish)
* [Before the vote](#before-the-vote)
* [After the vote](#after-the-vote)
* [Recording a distribution](#recording-a-distribution)
* [Checksums](#checksums)
* [Maven Central](#maven-central)
* [PyPI](#pypi)
* [npm](#npm)
* [Docker Hub](#docker-hub)
* [Artifact Hub](#artifact-hub)

## Overview

A third-party distribution is a package your project publishes outside the ASF distribution area.
ATR can check for packages on Maven Central, PyPI, npm, Docker Hub and Artifact Hub. It does not
push your artifacts to these platforms: you publish them as you do now, and ATR checks for each
package.

* During the [compose phase](compose-phase) you can record a package you have staged.
* Once the vote has passed, ATR checks for every package of the release on its platform, and the
  release cannot be announced until each one has been found or explicitly ignored.

ATR marks a package as found when the platform lists its version. It does not download the package
or compare it with the files in the release. On some platforms you can provide a
[checksum](#checksums) for ATR to compare as well.

| Platform | Staging ATR checks | Checksum compared |
| --- | --- | --- |
| [Maven Central](#maven-central) | repository.apache.org | No |
| [PyPI](#pypi) | TestPyPI | No |
| [npm](#npm) | None | `sha512` or `sha1` |
| [Docker Hub](#docker-hub) | None | `sha256` |
| [Artifact Hub](#artifact-hub) | staging.artifacthub.io | `sha256` |

## Telling ATR what you publish

There are two ways to tell ATR about a package:

* Add it once to the **Expected distributions** list, on the
  [Third-party distribution](project-configuration#third-party-distribution) tab of your project's
  settings. ATR then checks for it on every release, with nothing to manually record each time.
* Record it on a single release, as described below. This suits a package that is not part of every
  release.

## Before the vote

During compose, select ***Verify a third-party distribution*** on the draft's page to record a
staged package. ATR checks for it on the platform's staging site. If the package is not there,
nothing is recorded, so the package must be staged before it's recorded in ATR.

The form only offers the platforms with a staging site that ATR checks. The section for each
platform below describes what to stage and when to record it.

## After the vote

Publish each package on its platform. The release's distribution list, reached from
***Review distributions*** on its finish page, shows each package as found, not found or ignored.
ATR keeps checking for a package that is not found, every two minutes at first and then hourly, and
***Check all now*** makes it re-check straight away. Under ***Change*** you can correct the version
ATR checks for, or ignore the package for this release by providing a reason.

To record a package that is not already in the list, select ***Record another distribution*** there,
or ***Verify a third-party distribution*** if the list is empty.

For an expedited security release, ATR does not check for packages, or let you review or record
them, until the release is published, as described under [the finish phase](finish-phase).

## Recording a distribution

Choose the platform, then fill in the required package details. The form lists the fields available
for each platform:

| Platform | Owner or namespace | Package |
| --- | --- | --- |
| Maven Central | The `groupId`, such as `org.apache.example` | The `artifactId`, such as `example-core` |
| PyPI | Not used | The package name, such as `apache-example` |
| npm | Not used | The package name |
| npm (scoped) | The scope, without the `@` | The package name within the scope |
| Docker Hub | The namespace, which defaults to `library` | The repository name |
| Artifact Hub | The repository name | The chart name |

Package names may contain letters, digits, hyphens, full stops, and underscores, such as
`log4j-1.2-api`.

ATR checks for the package before it records it. If the package is not on the platform yet, for
example because Maven Central has not finished syncing, nothing is recorded, so wait and try again.
This is the same for the form, the API and the client.

You don't have to manually record a package that is on the expected distributions list. ATR adds it
to the release's distribution list when the vote passes.

### With the API

Scripts can record a distribution through the API with a
[JWT](release-manager-setup#exchanging-a-pat-for-a-jwt). Use the platform names `MAVEN`, `PYPI`,
`NPM`, `NPM_SCOPED`, `DOCKER_HUB` or `ARTIFACT_HUB`. For example, with the address of the ATR server
in `ATR`, to record version 1.2.0 of `org.apache.example:example-core` on Maven Central:

```shell
curl -sSf -X POST "${ATR}/api/distribution/record" \
  -H "Authorization: Bearer ${JWT}" \
  -H "Content-Type: application/json" \
  -d '{
    "project": "example",
    "version": "1.2.0",
    "platform": "MAVEN",
    "distribution_owner_namespace": "org.apache.example",
    "distribution_package": "example-core",
    "distribution_version": "1.2.0",
    "staging": false,
    "details": false
  }'
```

Set `distribution_owner_namespace` to `null` for a platform that does not use it. To provide a
checksum, add `distribution_checksum`. Set `staging` to `true` to record a staged distribution
during the compose phase. You can check what has been recorded with
`GET /api/distribution/list/example/1.2.0`, which does not require authentication.

A GitHub Actions workflow can record a staged distribution without a PAT, as described under
[Recording a staging distribution](github-actions-uploads#recording-a-staging-distribution). Don't
put a PAT in your repository's secrets; see [After the vote](github-actions-uploads#after-the-vote)
for details.

### With the client

The [client](client-guide) records a distribution with `atr distribution record`, and lists what
has been recorded with `atr distribution list`.

## Checksums

For npm, Docker Hub and Artifact Hub you can provide the package's checksum when you record it. ATR
then marks the package as found only if the platform publishes that checksum for the version. Write
it as the algorithm, a colon and the hex digest, such as `sha256:9f86d081...`.

ATR does not compare checksums on Maven Central or PyPI, and the checksum field is hidden on the
form for those platforms.

## Maven Central

**During compose.** Stage the release on repository.apache.org and close the staging repository.
Then open the draft's distribution list and select ***Record from a staging repository***, as
described below. To record one package instead, select ***Verify a third-party distribution*** and
specify its `groupId` and `artifactId`.

**After the vote.** Release the staging repository. ATR checks for the version in each package's
`maven-metadata.xml` on Maven Central. Maven Central does not list a version straight away, so the
packages can show as not found for a while, but ATR keeps checking until the package becomes
available.

**If the vote fails.** Drop the staging repository, stage the new candidate, and record its
repository in the same way.

### Recording a staging repository

If your release is staged in a staging repository on repository.apache.org, you don't need to record
its packages one at a time, or to add them to the expected distributions list. During the compose
phase, open the draft's distribution list and select ***Record from a staging repository***. Enter
the address of the repository, such as
`https://repository.apache.org/content/repositories/maven-1234`,
and ATR shows the packages it holds for you to confirm. If the release is staged in more than one
repository, enter each on its own line.

The repository has to be closed, as that is what fixes its contents. ATR records every package in it
as a staged distribution, and after the vote it checks for each of them on Maven Central before the
release can be announced. This suits a project whose packages change between releases or release
lines.

Recording again replaces the packages recorded from the earlier repositories, for when a vote fails
and you stage a new candidate. Packages you recorded one at a time are kept.

When you start the vote, ATR reads the repository again and refuses to start if it has been dropped,
released, or no longer holds what was recorded. A vote email template can include the addresses with
the `{{STAGING_REPOSITORIES}}` variable. It is one of the
[variables that need a value](project-configuration#vote), so record the repository before you start
the vote.

## PyPI

**During compose.** Upload the candidate to TestPyPI, then select
***Verify a third-party distribution*** and specify the package name and the version you uploaded.

**After the vote.** Upload the release to PyPI. ATR checks for the version there.

A candidate on TestPyPI often has a version of its own, such as `1.0.0rc1`. The staged package is
carried into the release's distribution list under that version, so use ***Change*** there to
provide the version you published on PyPI.

## npm

**During compose.** A package staged on npm is only available to logged-in users, so ATR cannot
check for it and the web form does not offer the npm option. You don't have to manually record
anything. If a workflow builds the tarball being voted on, you may choose to record the package
through the API along with the tarball's checksum. ATR will not be able to validate that it has been
staged on npm, but a checksum recorded at this stage is used to make sure that the final package
published to npm matches (see below).

**After the vote.** Publish the staged package through npm. ATR checks for the version in the npm
registry. If a checksum was recorded, it will be validated against the package published. If the
package is not in the release's distribution list, record it there.

Choose **npm (scoped)** for a package such as `@apache/example`.

The checksum is the tarball's `sha512` or `sha1`, which npm publishes as `integrity` and `shasum`.

## Docker Hub

**During compose.** Docker Hub has no staging site, so the web form does not offer the Docker Hub
option and you don't have to manually record anything. If a workflow builds the image being voted
on, you may choose to record the image through the API along with its digest. ATR cannot check for
the image on Docker Hub at this stage, but a digest recorded at this stage is used to make sure that
the final image pushed to Docker Hub matches (see below).

**After the vote.** Push the image to Docker Hub. ATR checks for the tag in the repository. If a
digest was recorded, it will be validated against the image the tag points at. If the image is not
in the release's distribution list, record it there.

The version you record is the tag. A tag can be moved to another image, and a recorded digest
confirms that it still points at the image that was voted on.

The checksum is the `sha256` digest of the tag, or of any of its images.

## Artifact Hub

**During compose.** If the chart is on staging.artifacthub.io, select
***Verify a third-party distribution*** and specify the repository and the chart.

**After the vote.** Publish the chart. ATR checks for the version of the chart on Artifact Hub.

ATR checks for Helm charts only. The checksum is the `sha256` digest of the chart.
