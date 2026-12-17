# 7.1. Users dashboard

**Up**: `7.` [Admin dashboards](admin-dashboards)

**Prev**: `7.` [Admin dashboards](admin-dashboards)

**Next**: `7.2.` [System dashboard](admin-system)

**Sections**:

* [Introduction](#introduction)
* [Browse as user](#browse-as-user)
* [LDAP lookup](#ldap-lookup)
* [Sessions](#sessions)
* [Revoke tokens](#revoke-tokens)
* [Revoke all user PATs](#revoke-all-user-pats)
* [Revoke SSH keys](#revoke-ssh-keys)
* [System tokens](#system-tokens)
* [Rotate JWT key](#rotate-jwt-key)
* [Embargo denials](#embargo-denials)

## Introduction

The Users dashboard lets you look up people and their sessions, and manage credentials: PATs, SSH keys, system tokens and the JWT signing key. Open it from **Admin > Users**. Every change you make here, including browsing as another user, is recorded in the audit log.

## Browse as user

Browse as user lets you see ATR the way someone else sees it, for example to work out why a release manager can't see or do something. Enter their ASF UID, and ATR switches your session to that user, with their committee memberships. The UID has to exist in LDAP.

While you're browsing as someone, any form you submit is recorded as being submitted by them. ATR still records you as the admin, and your UID shows in the Admin column on the [Sessions](#sessions) and [Embargo denials](#embargo-denials) tabs. To get back to your own account, log out and log back in.

## LDAP lookup

Search ASF LDAP by ASF UID or email address to see what LDAP holds for someone. Entering `*` as the ASF UID returns everyone' records. If the lookup fails, the page shows which server ATR tried and the error it got back.

## Sessions

Shows who has been using ATR, when, and from which IP address, most recently active first. The Admin column is filled in when an administrator is browsing as that user.

## Revoke tokens

Revokes every PAT linked to one ASF UID. The table below the form shows how many PATs each user owns and how many system tokens they created.

**This also revokes any system tokens the user created** on the [System tokens](#system-tokens) tab. The services using those tokens will stop working until someone gives them a new one. Check the System PATs Owned column before you go ahead, and if you only want to stop one service, revoke its token on the System tokens tab instead. Type `REVOKE USER TOKENS INCLUDING SYSTEM PATS` to confirm.

ATR emails the user to say their tokens were revoked. The count in that email, and in the message you see afterwards, includes any system tokens. Web sessions and SSH keys aren't affected.

If you're shutting an account down, use [Revoke SSH keys](#revoke-ssh-keys) as well.

## Revoke all user PATs

Use this if you think PATs have been compromised. Revoking deletes every user's PATs at once, and also revokes the JWTs issued to GitHub Actions workflows. Any JWT issued from a revoked PAT stops working immediately, and users will need to create new PATs. System tokens, web sessions and SSH keys are left alone. Type `REVOKE ALL USER PATS` to confirm.

Afterwards ATR asks how you want to let people know. You can email every affected user (the email goes to you, with them in BCC), [change the site banner](admin-system#site-banner), or do nothing. Email delivery shows under [Recent tasks](admin-system#recent-tasks) on the System dashboard.

## Revoke SSH keys

Revokes all of one user's SSH keys: the persistent keys they've added themselves, and any workflow keys from GitHub Actions that are still active. The tables below the form list who has each kind. Unlike token revocation, the user isn't emailed. Type `REVOKE` to confirm.

## System tokens

System tokens are PATs for trusted services rather than people, such as the `.asf.yaml` processor. Give each one a label you'll recognise, and if you know where the service runs, the IP addresses or CIDRs the token may be used from, separated by commas. Leave that blank for no restriction. The token is shown once when you create it, so copy it straight away. It's valid for 180 days.

Each token in the list has these actions:

* **Edit IPs** - change the IP restriction. This applies immediately, including to JWTs already issued from the token.
* **Rotate** - issue a new secret with the same label and IP restriction. The old secret, and any JWTs issued from it, stop working immediately.
* **Revoke** - remove the token. Any JWTs issued from it stop working immediately.

## Rotate JWT key

Replaces the key ATR signs JWTs with, so every JWT currently in use stops working, including those held by services and GitHub Actions workflows. Use this tab if you think the key has leaked. PATs and web sessions still work, so API clients only need to get a new JWT. Type `ROTATE EVERY JWT KEY` to confirm.

## Embargo denials

Shows requests ATR refused for embargoed releases over the last 30 days, up to 250, so you can follow one up: who made it, from where, and the request ID for finding it in the logs. An expedited security release is embargoed until it's published.
