# 7.2. System dashboard

**Up**: `7.` [Admin dashboards](admin-dashboards)

**Prev**: `7.1.` [Users dashboard](admin-users)

**Next**: `7.3.` [Catalog dashboard](admin-catalog)

**Sections**:

* [Introduction](#introduction)
* [Site banner](#site-banner)
* [Configuration](#configuration)
* [Test message](#test-message)
* [Performance](#performance)
* [Quotas](#quotas)
* [Distribution import](#distribution-import)
* [Recent tasks](#recent-tasks)

## Introduction

The System dashboard covers the running server and site-wide settings: the banner, configuration, outbound mail, performance, storage quotas, Maven distribution imports and background tasks. Open it from **Admin > System**. Changes to the banner, quotas, expected distributions and the presentations setting are recorded in the audit log.

## Site banner

Sets the banner shown at the top of every page. The content is in Markdown, up to 4,096 characters, and raw HTML is stripped. Saving an empty banner removes the current one.

The level says what kind of message it is, and sets the colour:

| Level | Colour | Use it for |
| --- | --- | --- |
| `info` | Blue | General information. This is the default. |
| `neutral` | Grey | Notices that should not look like a status alert. |
| `success` | Green | Good news, such as a completed migration. |
| `warning` | Amber | Something to be aware of, such as planned downtime. |
| `danger` | Red | Something that needs attention now, such as an outage. |

The colour blindness modes in user preferences change the `success` and `danger` colours.

Previous banners are listed under History, with when they were set and by whom. **Restore** puts an old one back.

## Configuration

Shows the settings the server is running with. Anything with `_PASSWORD`, `_KEY`, `_TOKEN` or `_SECRET` in its name shows as redacted.

### Presentations vote shortcuts

A setting below the configuration list. When it's on, release managers can resolve votes for tooling-presentations early, or without enough ATR ballots. It resets to off whenever the web application restarts or reloads.

## Test message

Sends a test email from your `@apache.org` address to `dev@tooling.apache.org` to check that outbound mail works. If sending fails, the error appears at the top of the page. On a development instance, the message is written to `sent-email-dev.log` and not sent.

## Performance

Shows which routes are slow, from the performance log, slowest on average first. Each route's card breaks its timings down into total, sync and async time, and is red when the route averages over 100 ms and green when it is under 20 ms.

## Quotas

The top of the tab shows how much storage the server is using and how much is free. ATR refuses new files once free space drops below the minimum shown.

The table lists projects with a release in progress or quotas of their own, sorted by quota utilisation, highest first. Each row shows the project's use against each limit: size in progress, releases in progress, largest release and most files in a release. **Overridden** marks a project with quotas of its own.

To change a project's quotas, pick it from the list and choose **Edit quotas**, or use the button on its row. The defaults are 25 GiB in progress for a project, 10 releases in progress, 10 GiB for a release and 5,000 files in a release. If a default changes, a limit left at the default changes to match the new setting.

## Distribution import

Adds a project's Maven artifacts from `repository.apache.org` to its expected distributions. Choose the project, then enter a groupId and a version that's already been published, usually the latest release. End the groupId with `*` to include subgroups, for example `org.apache.tomcat*`.

**Search** lists what it found. Packages the project already expects are listed separately, as are any with names ATR can't record. Choose the packages the project publishes, then **Add packages**, and ATR takes you to the project's third-party distributions tab.

## Recent tasks

Shows what ATR has been doing in the background, so you can check whether a task ran and why one failed. The tab covers the most recent hour by default, and the links at the top switch the range to 5 minutes, 6 hours or 24 hours. Running tasks always show.

Scheduled tasks, further down, lists tasks queued to run later, and when they're due.
