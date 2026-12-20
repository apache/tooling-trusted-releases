# 1. Scope

**Up**: [Documentation](.)

**Prev**: (none)

**Next**: `2.` [Getting started](getting-started)

**Sections**:

* [What is ATR?](#what-is-atr)
* [Who are ATR users?](#who-are-atr-users)
* [What is ATR like to use?](#what-is-atr-like-to-use)
* [Who develops ATR?](#who-develops-atr)

## What is ATR?

ATR is the Apache Trusted Releases platform, which helps [Apache Software Foundation](https://www.apache.org/) (ASF) projects with their software releases. These official ASF releases are endorsed as an
"[act of the Foundation](https://www.apache.org/legal/release-policy.html#release-definition)". It
is important that the foundation - its board, members, committees, and contributors - and the
general public have confidence in these software releases.

What sort of confidence in releases is required? All parties need to be certain that the software
available for download is exactly what the project and the foundation intended to publish.
This may seem trivial, but software distribution platforms such as ATR now operate in extremely
adversarial environments. In the years before ATR was launched,
[supply chain attacks](https://en.wikipedia.org/wiki/Supply_chain_attack) on open source software
became
[far more frequent and more sophisticated](https://www.sonatype.com/state-of-the-software-supply-chain/2024/scale).

The goal of supply chain attacks is almost always to cause harm to users. Harms are wide-ranging
and can include inserting unwanted features, extracting money from the user, surveillance and
exfiltration of data, and material damage. The exact methods of supply chain attacks vary, but the
general principle is to modify some legitimate software between the time that it was written and the
time that the end user receives it, without the modification being noticed. If end users get the software through a distribution platform, and the distribution platform has
security weaknesses, exploiting those security weaknesses is attractive to attackers.

**One goal of ATR is to deter and minimize the risk of a supply chain attack.** ATR does not ensure
the quality of software received legitimately from PMCs. The foundation as a whole, of course, has
the goal of establishing the highest quality of software to be produced, but that is not the
responsibility of ATR as a platform. The responsibility of ATR is to ensure that the software it
distributes to end users is the legitimate submission of each of our constituent PMCs. For end users
of ASF software, the goal is that you receive software that was not modified by an attacker with the
intent to cause you harm.

**Another is to help assure that
[release artifacts follow licensing policy.](https://www.apache.org/legal/release-policy.html#artifacts)**
To help PMCs follow licensing rules and avoid end user surprises ATR provides several checks. When a
Software Bill of Materials (SBOM) is provided dependency risks are also assessed.

## Who are ATR users?

There are two kinds of ATR user: participants in our PMCs who use ATR to publish software, and
end users who use ATR to obtain that software. This guide is primarily written for those who are publishing their software. Skilled end users may be interested in
reading this guide to learn the purported security claims that we make, review
the implementation strategies that we picked to achieve them, and ascertain the likelihood we achieved those claims.

In this guide, we document how ATR is situated in this complex security landscape. But we also
document the day-to-day operation of ATR: which forms to use, which buttons to press, how to make
the release process simple, convenient, and well understood, but always with the goal of producing
software as it was intended to be.

For our end users ATR maintains a
[catalog of all current and archived release artifacts](https://release-catalog.apache.org/).

## What is ATR like to use?

Security of ASF release processes is the primary goal of ATR, but outstanding usability is necessary to achieve this goal. The ASF was organized as a Foundation in 1999, and has needed
release procedures from the very start. ATR is the next step in the evolution of those procedures,
but the release managers (RMs) responsible for releasing ASF software are accustomed to the existing
procedures. Convenience is a visceral property with a disproportionate effect. If ATR were secure
but less convenient, there would be less conspicuous motivation for RMs to migrate to the new
platform. If ATR is both more
secure and more convenient than the old way of doing things, RMs are likely to migrate even if the
one-time cost is relatively high. We aim to make ATR secure and convenient, and also to lower the
cost of migration as much as possible.

ATR users have a choice of interfaces: a web-based interface, a JSON API,
a command-line interface (CLI), GitHub actions, and a Maven plugin. We try to make functionality as
available as possible across the first three interfaces. Users can choose the ones which are most convenient for them at each step.

We have kept the steps as simple as
possible fur ATR users:

1. The project's participants compose a candidate release from existing files.
2. Following ASF policy, the PMC votes on that candidate release.
3. If the vote passes, the PMC officially publishes and announces the erstwhile candidate release as a finished, official release.

That's the whole process for the majority of PMCs; but of course there are many details and
considerations along the way, and some edge cases and alternatives.

## Who develops ATR?

ATR is developed by the ASF Tooling Initiative. Launched in late 2024, Tooling is responsible for
streamlining development, automating repetitive tasks, reducing technical debt, and enhancing
collaboration throughout the ASF. 

The source code of ATR is developed in public as open source code,
and ASF Tooling welcomes high-quality contributions to the codebase from existing ASF contributors and members of the public. Because of the stringent security
and usability requirements, Tooling carefully
reviews all submitted code. Contributors must be well-versed in the workings of
ATR, so this manual contains an extensive developer section to facilitate understanding.

This manual is an integral part of ATR, and we treat contributions to it like
any code submission. We welcome all types of contribution, from writing entire
pages to correcting typographical errors. 

The easiest way to contribute is to
[create a pull request](https://github.com/apache/tooling-trusted-releases/compare) on
[our GitHub repository](https://github.com/apache/tooling-trusted-releases). Read our
[contribution guide](how-to-contribute) and [developer guide](developer-guide) for more details.
