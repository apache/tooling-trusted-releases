# 5.2. Vote phase

**Up**: `5.` [Making releases](making-releases)

**Prev**: `5.1.4.` [SBOM workflows](sbom-workflows)

**Next**: `5.2.1.` [Staging and voting](staging-and-voting)

**Pages**:

* `5.2.1.` [Staging and voting](staging-and-voting)
* `5.2.2.` [File manifest](file-manifest)

**Sections**:

* [Overview](#overview)
* [Responsibilities](#responsibilities)
* [Casting and resolving the vote](#casting-and-resolving-the-vote)

## Overview

The ***vote*** phase is where the PMC decides, as an act of the Foundation, whether the ***Release
Candidate*** should become a release. Once the Release Manager is satisfied with the composed
candidate they start a vote, and the PMC votes to approve it or not. The artifacts being voted on
stay in ATR for the duration of the vote, so the vote email can link to them directly and every
voter reviews the same thing. A vote may be canceled and restarted if a problem comes to light. Once
a vote passes, the candidate is ready to publish in the [finish phase](finish-phase).

For a step by step walkthrough of this phase with screenshots, see the
[Vote section of the tutorial](/tutorial#vote). The tutorial follows a release by a top level
project, with the vote held on a mailing list. A podling release is voted on twice, as described in
[Podling releases](podling-releases#the-two-rounds-of-voting).

## Responsibilities

Both the Release Manager and the wider PMC have a part to play in this phase:

* The ***Release Manager*** starts the vote, links to the artifacts under vote, and, when the vote
  is over, tallies the result and resolves it.
* PMC members review the candidate and cast their votes, on the vote page in ATR or on the vote
  thread according to the project's [vote mode](project-configuration#vote). Whose votes are binding
  is a matter of [ASF policy](https://www.apache.org/legal/release-policy.html#release-approval).

## Casting and resolving the vote

ATR keeps the candidate and its artifacts staged for the whole of the vote. With streamlined voting,
binding votes must be cast in ATR, which records each vote itself and does not count replies to the vote thread. With email voting,
ATR tallies the votes from the vote thread on the mailing list. It also counts votes sent to the same list outside that thread, if they have the same subject and were sent during the voting period, and marks them in the tally for the Release Manager to check. A vote cast on the vote page is sent as a reply to that thread, and the page then shows your latest such vote; voting again sends another reply, and your latest reply is the one that counts. ATR keeps this record only to show you what you sent, apart from streamlined votes, and never counts it in place of the thread. That tally is there to help, but the
Release Manager must check it against the thread before relying on it. When the vote is complete the
Release Manager resolves it: a passing vote moves the candidate on to the finish phase, and a failed
or canceled vote returns it to compose so that it can be revised. When starting an email vote, the
Release Manager can also ask ATR to publish the release automatically once the vote resolves
successfully, as described in [Promoting to release](promoting-to-release). With streamlined voting and
automatic resolution, ATR resolves the vote and publishes the release itself if the vote passed and every
vote is +1, and leaves both to the Release Manager if anyone voted 0 or -1. With streamlined voting alone,
ATR emails the Release Manager when the vote ends and leaves both to them. See
[Staging and voting](staging-and-voting) for how staging, vote emails, and resolution work in ATR.

If a vote is already passing before its voting period ends, a binding voter can complete it early as passed by giving a reason, which ATR adds to the result email. Release votes should normally remain open for at least 72 hours, so do this only in [exceptional circumstances](https://www.apache.org/legal/release-policy.html#expedited-releases).
