# 7.4. Database dashboard

**Up**: `7.` [Admin dashboards](admin-dashboards)

**Prev**: `7.3.` [Catalog dashboard](admin-catalog)

**Next**: `8.` [Glossary](glossary)

**Sections**:

* [Introduction](#introduction)
* [Data browser](#data-browser)
* [Consistency](#consistency)
* [Validation](#validation)
* [Keys check](#keys-check)
* [Update keys](#update-keys)

## Introduction

The Database dashboard shows what ATR has stored and checks that the data holds together: the raw tables, release directories and signing keys. Open it from **Admin > Database**.

## Data browser

Lets you browse any table, to see stored data the rest of the UI doesn't display. Searching matches any part of any column, and `column:value` matches one column exactly. Deleted rows are included, and token and session hashes are hidden.

## Consistency

Compares the release directories recorded in the database with those on disk. Anything under DATABASE ONLY or FILESYSTEM ONLY needs looking into and fixing by hand. Matched pairs are listed separately, and a dash means none.

## Validation

Checks stored data, such as committees, projects and releases, against ATR's rules, and lists each problem with the value expected and the value found.

## Keys check

Compares the stored OpenPGP keys with what ATR records about them, in two parts:

* **Key owners** - keys whose user IDs point to a different ASF account from their owner in ATR, or to none. Not every key listed needs action, and the tab says what to do for each kind of finding.
* **Certificate blocks** - keys whose stored text holds more than one certificate, can't be read, or doesn't match the user ID, self-signature date or signing keys recorded for the key.

## Update keys

Re-imports every committee's keys from their KEYS files. The tab shows the output of the last run.

This isn't available in production, as re-importing would overwrite every committee's published KEYS file.
