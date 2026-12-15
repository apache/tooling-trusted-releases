# Apache Trusted Releases (ATR) documentation

Welcome to the documentation for the **ATR** platform.

This documentation is for people who release with ATR. If you work on ATR's own code, see the
[developer guide](developer-guide).

## Table of contents

* `1.` [Scope](scope)
* `2.` [Getting started](getting-started)
  * `2.1.` [Moving to ATR](moving-to-atr)
* `3.` [Projects](projects)
  * `3.1.` [Project configuration](project-configuration)
* `4.` [Release manager setup](release-manager-setup)
  * `4.1.` [Signing artifacts](signing-artifacts)
  * `4.2.` [Uploads from GitHub Actions](github-actions-uploads)
* `5.` [Making releases](making-releases)
  * `5.1.` [Compose phase](compose-phase)
    * `5.1.1.` [Uploading files](uploading-files)
    * `5.1.2.` [Checks](checks)
    * `5.1.3.` [License checks](license-checks)
    * `5.1.4.` [SBOM workflows](sbom-workflows)
  * `5.2.` [Vote phase](vote-phase)
    * `5.2.1.` [Staging and voting](staging-and-voting)
    * `5.2.2.` [File manifest](file-manifest)
  * `5.3.` [Finish phase](finish-phase)
    * `5.3.1.` [Promoting to release](promoting-to-release)
  * `5.4.` [Third-party distributions](third-party-distributions)
  * `5.5.` [Archiving and lifecycle](archiving-and-lifecycle)
  * `5.6.` [Podling releases](podling-releases)
  * `5.7.` [Making a release with the client](client-guide)
  * `5.8.` [Troubleshooting](troubleshooting)
* `6.` [Release catalog](release-catalog)
* `7.` [Admin dashboards](admin-dashboards)
  * `7.1.` [Users dashboard](admin-users)
  * `7.2.` [System dashboard](admin-system)
  * `7.3.` [Catalog dashboard](admin-catalog)
  * `7.4.` [Database dashboard](admin-database)
* `8.` [Glossary](glossary)
