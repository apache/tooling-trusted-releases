# 2. Getting started

**Up**: [Documentation](.)

**Prev**: `1.` [Scope](scope)

**Next**: `2.1.` [Moving to ATR](moving-to-atr)

**Pages**:

* `2.1.` [Moving to ATR](moving-to-atr)

**Sections**:

* [Getting started with ATR](#getting-started-with-atr)
* [Getting help](#getting-help)

## Getting started with ATR

There are some steps to take before you start your first ATR release as a Release
Manager. If your PMC is new to using ATR, you will want to make sure that the project you are
releasing a new version for is properly configured. Traditionally you would commit your release
candidate's artifacts to `svn:dist:dev`, whereas in ATR you move them into the system using one or
more of several methods.

1. ATR uses the ASF's multi-factor authentication (MFA) at [mfa.apache.org](https://mfa.apache.org/). Make
   sure that you are registered there.
2. If you are a Release Manager who is not a PMC member, you will need a PMC member to
   "designate" you as one on the Committee page. This is a change from legacy policy.
3. Make sure that ATR has your [OpenPGP public key](/keys) linked to your PMC. If your key is
   already in your project's `KEYS` file on `svn:dist:release`, you are ready. If not, ATR
   allows you to manage your [OpenPGP public keys](/keys).
4. Depending on how you choose to upload your release candidate artifacts, you may need to create a
   [Personal Access Token](/tokens) or upload a [public `SSH` key](/keys). The command line client
   gets a Personal Access Token for you when you run `atr login`.
5. Check your PMC's [release catalog](https://release-catalog.apache.org) to make sure that the list
   of projects is correct. Reach out to the Tooling team to work on any corrections.
6. When you log in to ATR your [home page](/) shows an index of your projects. Scroll down to a
   project to:
   * Check the project's configuration through the "About this project" link.
   * See any release candidates that are in progress.
   * Start a new release candidate.
   * See any finished releases, current and archived, whether made through ATR or found on
     https://downloads.apache.org/ and https://archive.apache.org/

If your PMC is coming from the `svn:dist:dev` process, also read [Moving to ATR](moving-to-atr),
which covers what changes and what to check before your first release.

If your project is a podling, also read [Podling releases](podling-releases), which covers what
differs for a project in the Incubator.

## Getting help

The [tutorial](/tutorial) walks through the compose, vote, and finish phases of a release. If you
get stuck, or something in ATR looks wrong, you can reach the Tooling team in any of these ways:

* Open an issue at
  [apache/tooling-trusted-releases](https://github.com/apache/tooling-trusted-releases/issues).
* Write to [dev@tooling.apache.org](https://lists.apache.org/list.html?dev@tooling.apache.org).
* Ask in [#apache-trusted-releases](https://the-asf.slack.com/archives/C049WADAAQG) on the ASF space on
  Slack.

If you decide not to carry on with a release in ATR, please tell us why.
