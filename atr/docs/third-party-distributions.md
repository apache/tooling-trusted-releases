# 5.4. Third-party distributions

**Up**: `5.` [Making releases](making-releases)

**Prev**: `5.3.1.` [Promoting to release](promoting-to-release)

**Next**: `5.5.` [Archiving and lifecycle](archiving-and-lifecycle)

**Sections**:

* [Overview](#overview)
* [Telling ATR what you publish](#telling-atr-what-you-publish)
* [How ATR checks for a package](#how-atr-checks-for-a-package)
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
  settings. ATR adds it to each release's distribution list when the vote passes, so there is
  nothing to record by hand.
* Record it on a single release, as described [below](#recording-a-distribution). This suits a
  package that is not part of every release.

## How ATR checks for a package

During compose, select ***Verify a third-party distribution*** on the draft's page to record a
staged package. ATR checks for it on the platform's staging site, and if the package is not there,
nothing is recorded. The form only offers the platforms with a staging site that ATR checks. A
package on npm or Docker Hub can still be recorded during compose through the API, as described in
their sections.

Once the vote has passed, the release's distribution list, reached from ***Review distributions*** on
its finish page, shows each package as found, not found or ignored. ATR keeps checking for a package
that is not found, every two minutes at first and then hourly, and ***Check all now*** makes it
re-check straight away. Under ***Change*** you can correct the version ATR checks for, or ignore the
package for this release by providing a reason.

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
compares it with the checksum the platform publishes for the version, and the release can't be
announced until they match. Write it as the algorithm, a colon and the hex digest, such as
`sha256:9f86d081...`.

A checksum recorded during compose carries over to the release's distribution list, so ATR checks
that what was published after the vote is what you staged.

ATR does not compare checksums on Maven Central or PyPI, and the checksum field is hidden on the
form for those platforms.

## Maven Central

### Maven Central: before the vote

Stage the release on repository.apache.org, for example with `mvn deploy` and the Apache parent POM,
then close the staging repository. Closing it fixes its contents and runs the Nexus rules for
signatures, POMs and so on, so do it before the vote email goes out.

Then open the draft's distribution list and select ***Record from a staging repository***. Enter the
address of the repository, such as `https://repository.apache.org/content/repositories/maven-1234`,
and ATR shows the packages it holds for you to confirm. If the release is staged in more than one
repository, enter each on its own line. ATR records every package as a staged distribution, so you
don't need to record them one at a time or add them to the expected distributions list.

When you start the vote, ATR reads the repository again and refuses to start if it has been dropped,
released, or no longer holds what was recorded. A vote email template can include the addresses with
the `{{STAGING_REPOSITORIES}}` variable, so voters can find the staged artifacts. It is one of the
[variables that need a value](project-configuration#vote), so record the repository before you start
the vote.

### Maven Central: after the vote

As soon as the vote passes, ATR starts looking for the version in each package's
`maven-metadata.xml` on Maven Central. The packages show as not found until you publish them, and
you can announce once they have all been found.

To publish, release the staging repository in Nexus. Maven Central does not list a version straight
away, often taking anything from a few minutes to a couple of hours, so the packages can still show
as not found for a while after you release it. ATR keeps checking until they become available.

### Maven Central: if the vote fails

Drop the staging repository, stage the new candidate, close it, and record its repository in the
same way. Recording again replaces the packages recorded from the earlier repositories. Packages you
recorded one at a time are kept.

## PyPI

PyPI's staging site is TestPyPI, a separate instance with its own accounts and API tokens. ATR
checks that the version is there, but it doesn't run any checks on the files.

### PyPI: before the vote

Build the wheels and source distribution you are voting on, and upload them to TestPyPI, for example
with `twine upload --repository testpypi dist/*`. Then select
***Verify a third-party distribution*** and specify the package name and the version you uploaded.

PyPI and TestPyPI never accept the same file name twice, even after the file is deleted. So you
might prefer to upload the candidate to TestPyPI under a version of its own, such as `1.0.0rc1`,
leaving `1.0.0` free for a later candidate if this vote fails. The trade-off is that the files on
TestPyPI are then not the ones you publish, as the version is part of the package metadata.

### PyPI: after the vote

As soon as the vote passes, ATR starts looking on PyPI for the version you recorded on TestPyPI. The
package shows as not found until you publish it.

To publish, upload the release to PyPI. If you staged under a version of its own, such as
`1.0.0rc1`, ATR will look for that version on PyPI and won't find it. Select ***Change*** for the
package on the release's distribution list and enter the version you published, such as `1.0.0`.

### PyPI: if the vote fails

TestPyPI can't take the same file again, so give the next candidate a new version, such as
`1.0.0rc2`, and record that one.

## npm

npm has staged publishing. `npm stage publish` puts a version in a staging area on the npm registry
rather than publishing it. Nobody can install it until a maintainer approves it, and approving needs
2FA. Staging doesn't, so a workflow can stage the package while only a person can make it public.
For a package that has never been published, npm also publishes a placeholder version,
`0.0.0-stage`, which is public, but the staged version itself is not.

ATR can't see staged packages on npm, as they are only available to accounts with access to the
package, so it doesn't check for the package before the vote. Recording it during compose with a
checksum still lets ATR compare the published package against it once the vote has passed.

Staged publishing needs npm CLI 11.15.0 or later, Node 22.14.0 or later, and 2FA enabled on the
npm account. The [npm documentation](https://docs.npmjs.com/staged-publishing) has the full details.

### npm: before the vote

Stage the package with `npm stage publish`, from the same checkout and build that produced the
files you are voting on. A workflow can do this with
[trusted publishing](https://docs.npmjs.com/trusted-publishers), when the trust relationship allows
staging (`npm trust` with `--allow-stage-publish`), or with a granular access token created as
**Read and write (stage only)**. Neither can approve the staged package, nor publish directly.

Then record the package in ATR, with the staged tarball's checksum. The web form doesn't offer npm
during compose, so record it through
[`/api/distribution/stage`](github-actions-uploads#recording-a-staging-distribution), from the
workflow or with your own [JWT](release-manager-setup#exchanging-a-pat-for-a-jwt). Either of these
checksums works:

* `sha512:` and the hex digest of the tarball, from `sha512sum example-1.0.0.tgz`.
* `sha1:` and the SHASUM that npmjs.com lists for the staged version.

Recording again for the same package and version replaces the checksum. The record doesn't hold up
the draft or the vote.

Mention in the vote email that the package is staged. Anyone with access to the package can fetch
the staged tarball with `npm stage download <stage-id>` and compare it with the release, and
`npm stage list` shows the stage IDs.

### npm: after the vote

As soon as the vote passes, ATR starts looking for the version in the npm registry. It shows as not
found until you publish it. If a checksum was recorded, ATR compares it with the registry's
`integrity` or `shasum` for that version, and the release can't be announced until it matches.

To publish, approve the staged package with `npm stage approve <stage-id>`, or on npmjs.com, where
several staged packages can be approved together with one 2FA prompt.

If you don't use staged publishing, run `npm publish` after the vote as before.

If the package isn't in the release's distribution list, record it there once it is published.
Take the checksum from the tarball that was voted on, so that ATR confirms the published package
matches it.

### npm: if the vote fails

Reject the staged package with `npm stage reject <stage-id>`, which needs 2FA. Staged and published
versions share one version list on npm, so the next candidate is likely to need a version that
hasn't been staged before. Stage it, and record it in ATR with its new version and checksum.

## Docker Hub

Docker Hub has no staging site, so ATR can't check for an image before the vote. As with npm, you
can still record the image during compose with its digest, and ATR compares the tag against that
digest once the vote has passed.

### Docker Hub: before the vote

If you want voters to be able to pull the candidate, push it under a tag that is clearly not a
release, such as `1.0.0-rc1`, and give that tag in the vote email.

Record the image through
[`/api/distribution/stage`](github-actions-uploads#recording-a-staging-distribution), from a
workflow or with your own [JWT](release-manager-setup#exchanging-a-pat-for-a-jwt), using the release
tag as the version and the image's digest as the checksum. `docker buildx imagetools inspect` shows
the digest as `sha256:<hex>`, and it can be the digest of the multi-architecture index or of any one
of its images. The web form doesn't offer Docker Hub during compose, and the record doesn't hold up
the draft or the vote.

### Docker Hub: after the vote

As soon as the vote passes, ATR starts looking for the release tag in the repository. It shows as
not found until you push the tag. If a digest was recorded, ATR compares it with the image the tag
points at, and the release can't be announced until it matches. A tag can be moved to another image
later, and the recorded digest confirms that it pointed at the voted image when ATR checked it.

To publish, push the release tag. If the candidate was pushed under its own tag, the simplest way to
make sure the release is the image that was voted on is to point the release tag at it, rather than
building again:

```shell
docker buildx imagetools create --tag apache/example:1.0.0 apache/example:1.0.0-rc1
```

If the image is not in the release's distribution list, record it there.

### Docker Hub: if the vote fails

Push the next candidate under its own tag, and record it again with the new digest. Recording again
for the same tag replaces the digest.

## Artifact Hub

ATR checks for Helm charts only.

### Artifact Hub: before the vote

Publish the candidate chart to a repository listed on staging.artifacthub.io. Once Artifact Hub has
indexed it, select ***Verify a third-party distribution*** and specify the repository and the chart.
Artifact Hub indexes repositories periodically, so the chart might not show up straight away.

You can add the chart's checksum, the `sha256` digest of the chart archive, from
`sha256sum example-1.0.0.tgz`.

### Artifact Hub: after the vote

As soon as the vote passes, ATR starts looking for the version of the chart on Artifact Hub. It
shows as not found until you publish it. If a checksum was recorded, ATR compares it with Artifact
Hub's digest for the chart, and the release can't be announced until it matches.

To publish, add the chart to the repository listed on Artifact Hub. Artifact Hub indexes
repositories periodically, so the chart can still show as not found for a while after you publish
it.

### Artifact Hub: if the vote fails

Publish the next candidate to the staging repository, and record it in the same way.
