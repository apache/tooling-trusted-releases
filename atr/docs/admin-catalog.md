# 7.3. Catalog dashboard

**Up**: `7.` [Admin dashboards](admin-dashboards)

**Prev**: `7.2.` [System dashboard](admin-system)

**Next**: `7.4.` [Database dashboard](admin-database)

**Sections**:

* [Introduction](#introduction)
* [Update](#update)
* [Committee changes](#committee-changes)
* [Current releases](#current-releases)
* [Catalog admin](#catalog-admin)
* [Dist watcher rules](#dist-watcher-rules)
* [Uncatalogued releases](#uncatalogued-releases)
* [Reproducible builds](#reproducible-builds)
* [Rebuild catalog](#rebuild-catalog)

## Introduction

The Catalog dashboard lets you keep committee data up to date, correct the [release catalog](release-catalog), file releases the dist watcher couldn't place, and rebuild the catalogue site. Open it from **Admin > Catalog**.

## Update

ATR refreshes PMC and podling information from Whimsy and LDAP once a day: member lists, release manager assignments, podling status, retirements and mailing list addresses. **Update committees** queues a refresh straight away, for when a change such as a new release manager needs to show up sooner. Existing projects aren't touched, except that a podling's projects move with it when it's renamed or joins another PMC.

## Committee changes

Lists the podlings and PMCs that were established, graduated, renamed, retired or restored in the last 365 days, newest first. It's read from the audit log, so each time is when ATR recorded the change, which can be days after the change was made.

**Change** says what the committee was beforehand, and what happened to it. A podling either graduates as a PMC of its own, or graduates and joins a PMC that already exists. One that's renamed as it graduates usually has a row for each change. **By** is `system` when the change came from an update, or the admin who retired or restored the committee.

ATR can't tell when a PMC has been renamed. The new key is listed as a newly established PMC, and the old one as retired once the ASF retirement records include it or an admin retires it.

## Current releases

Shows the releases going through ATR's workflow, so you can spot any that have stalled. You can filter the list by release name.

**Delete** removes a release and its files permanently. Type `DELETE RELEASE PERMANENTLY` to confirm.

## Catalog admin

Choose a committee to review and correct its part of the published catalogue. **Dump full catalog contents** at the bottom downloads every active committee and its projects as YAML.

### A committee's projects

Here you can fix a committee's projects: their names, which committee they belong to, and whether they're active. A project that's active though its committee is retired is flagged with a red badge. Each project has these actions:

* **Releases** - open [the project's releases](#a-projects-releases).
* **Rename** - change the project's key, and optionally its display name. Every release, artifact and lifecycle event moves with it.
* **Move** - move the project to another committee. Moving across a podling boundary changes the incubating badge.
* **Archive** - mark an active project dormant, so its PMC can unarchive it. If the project is retired, in the Attic or a retired podling, it is marked retired instead.
* **Restore** - make an archived project active again.
* **Delete or merge** - delete the project with its releases and artifacts, or merge them into another project. A merge stops if any release version or artifact already exists in the target. Type `DELETE PROJECT` or `MERGE PROJECT` to confirm.

Below the projects, **Mark as reviewed** records that the PMC has reviewed and approved the catalogue ATR set up for them. Until then, the catalogue tells readers that this project's information is unreviewed. This can't be undone.

**Retire committee** marks the committee retired, with a retirement date if you know it. The daily update sets retirement from the ASF retirement records and clears it for any committee still listed in a current ASF source, so retiring a committee here is only for committees those records miss. **Restore committee** reverses a retirement.

### A project's releases

Use this page to fix information about a project's releases: their dates, which project they belong to, and whether they're current. Each release has these actions:

* **Artifacts** - open [the release's artifacts](#a-releases-artifacts).
* **Set date** - correct the release date, with the time expressed as UTC. Only available once a release has finished. A historical release is dated from when its files reached the archive, which can be days after the vote to approve its release.
* **Move** - move the release to another project, in any committee. Releases managed by ATR can't be moved.
* **Archive** - archive the release and remove its files from dist. Type `ARCHIVE RELEASE` to confirm.
* **Restore** - bring an archived release back to current, without touching its files. This isn't available once the files have left dist, as the release then needs republishing.

### A release's artifacts

Shows where each of a release's files is recorded, so you can correct a file's recorded location or the project it's filed under. **Check locations** shows whether each recorded location answers. Each artifact has these actions:

* **Move** - file the artifact under the same version of another project. Only the catalogue entry moves, and the file stays where it is on dist. A new release will be created in the destination project if needed, and the release in the source project will be removed if it is left empty. Artifacts managed by ATR can't be moved.
* **Relocate** - point the artifact at the directory its files are in. The new location is checked before saving, and **Save anyway** saves it even if nothing answers at the new location.
* **Remove** - take the artifact out of the catalogue, for example a duplicate filed under the wrong project.

**Move on dist** moves the release's files to another directory on dist, in one commit made as you, and updates the catalogue to match. It's only available between publishing and the announcement, as the announcement links to wherever the files are. **Whole directory** moves everything in the directory, and the new directory mustn't exist yet. **Recorded files** moves only the release's own files, into a directory that can already exist, and removes the old directory if that leaves it empty.

### Importing CSVs

**Import CSVs** on a committee's page updates its catalogue from projects, releases and artifacts CSV files. Each file is optional. The page has downloads of the committee's current entries in the same format, so you can edit those and upload them again. Nothing is written until you confirm the preview.

By default, rows are matched against what's already catalogued. A row that matches nothing is added, a row naming a different project moves the entry to that project, and nothing is deleted. With **Overwrite everything for this PMC** selected, the files become the committee's whole catalogue, so anything they don't list is deleted. Type `OVERWRITE PMC CATALOG DATA` to confirm an overwrite.

## Dist watcher rules

The rules the dist watcher uses to work out the project and version of a path on dist. **Disable** turns a rule off and keeps its note, and **Enable** turns it back on. **Delete** removes it for good.

**What the rule kinds mean**, above the form for adding a rule, describes each kind. **Continue** lists the paths a new rule would change before it's added.

## Uncatalogued releases

Lists releases published to dist that the dist watcher couldn't match to a project. You can file each name under an existing project of the same committee, or under a new project with the suggested key. **With the admins** marks names that have no committee.

## Reproducible builds

Signing keys used for automated release signing, grouped by committee, newest first, with when each primary key was created.

## Rebuild catalog

Queues a rebuild of the catalogue site, either the whole site or one PMC and its projects. The status at the top shows any rebuild that's queued or running, and who requested it. Catalogue changes refresh the affected pages on their own, so a full rebuild is only needed for a fresh deployment, or to tidy up after projects have been renamed, moved or deleted.
