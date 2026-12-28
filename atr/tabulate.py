# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
import datetime
import email.policy
import email.utils
import re
import time
from collections.abc import Generator
from typing import Final, Protocol

import atr.cache as cache
import atr.config as config
import atr.db as db
import atr.db.interaction as interaction
import atr.log as log
import atr.models as models
import atr.models.sql as sql
import atr.user as user
import atr.util as util

MAX_THREAD_MESSAGES = 10000

_NON_BINDING_STATUSES: Final = frozenset(
    {
        models.tabulate.VoteStatus.FRACTIONAL,
        models.tabulate.VoteStatus.COMMITTER,
        models.tabulate.VoteStatus.CONTRIBUTOR,
    }
)

# A signed decimal such as "+0.5" or "-.5", but not a version number such as "+1.86.0"
_FRACTIONAL_VOTE_RE: Final = re.compile(r"(?:^|\s)([+-]\d*\.\d+)(?!\.?\d)")

_SURROGATE_RE: Final = re.compile("[\ud800-\udfff]")

SPF_ENVELOPE_FROM_RE: Final = re.compile(
    r"(?:^|[;\s])envelope-from\s*=\s*(\"[^\"]*\"|<[^>]*>|[^;\s]+)",
    re.IGNORECASE,
)


class TrustedVoteSummaryData(Protocol):
    binding_votes_abstain: int
    binding_votes_no: int
    binding_votes_yes: int
    non_binding_votes_abstain: int
    non_binding_votes_no: int
    non_binding_votes_yes: int

    @property
    def binding_votes(self) -> int: ...

    @property
    def non_binding_votes(self) -> int: ...


def all_ballots_yes(summary: TrustedVoteSummaryData) -> bool:
    return (
        summary.binding_votes_no
        + summary.binding_votes_abstain
        + summary.non_binding_votes_no
        + summary.non_binding_votes_abstain
    ) == 0


def binding_vote_passes(binding_plus_one: int, binding_minus_one: int) -> bool:
    return (binding_plus_one >= 3) and (binding_plus_one > binding_minus_one)


def trusted_tally_block(
    summary: TrustedVoteSummaryData,
    binding_label: str = "Binding",
    non_binding_label: str = "Non-binding",
    thread_id: str | None = None,
    podling_thread_id: str | None = None,
) -> str:
    return "\n".join(_trusted_tally_block(summary, binding_label, non_binding_label, thread_id, podling_thread_id))


async def vote_committee(thread_id: str, release: sql.Release) -> sql.Committee | None:
    committee = release.project.committee
    if config.is_dev_environment():
        message_count = 0
        async for _mid, msg in util.thread_messages(thread_id, strict=True):
            message_count += 1
            if message_count > MAX_THREAD_MESSAGES:
                raise ValueError(f"Thread exceeds maximum of {MAX_THREAD_MESSAGES} messages")
            list_raw = msg.get("list_raw", "")
            committee_label = list_raw.split(".apache.org", 1)[0].split(".", 1)[-1]
            async with db.session() as data:
                committee = await data.committee(key=committee_label).get()
            break
    elif (committee is not None) and committee.is_podling and (release.podling_thread_id is not None):
        async with db.session() as data:
            committee = await data.committee(key="incubator").get()
    return committee


async def vote_details(
    committee: sql.Committee | None,
    thread_id: str,
    release: sql.Release,
    *,
    excluded_message_ids: set[str] | None = None,
    identifications: dict[str, str] | None = None,
) -> models.tabulate.VoteDetails:
    if identifications is None:
        identifications = {
            identification.asf_eid: identification.voter_asf_uid
            for identification in await interaction.vote_identifications(release.key)
        }
    interpretations = await interaction.vote_interpretations(release.key)
    start_unixtime, tabulated_votes = await votes(
        committee,
        thread_id,
        binding_voters=await user.presidents_committee_voters(release.project_key),
        excluded_message_ids=excluded_message_ids,
        identifications=identifications,
        interpretations={interpretation.asf_eid: interpretation.choice for interpretation in interpretations},
        ballot_choices=await interaction.ballot_email_choices(release.key),
        period_end=interaction.vote_period_end(await interaction.release_current_vote_task(release)),
    )
    summary = vote_summary(tabulated_votes)
    min_hours = (await interaction.release_settings(release)).policy_min_hours
    passed, outcome = vote_outcome(min_hours, start_unixtime, tabulated_votes)
    return models.tabulate.VoteDetails(
        start_unixtime=start_unixtime,
        votes=tabulated_votes,
        summary=summary,
        passed=passed,
        outcome=outcome,
    )


def vote_outcome(
    min_hours: int, start_unixtime: int | None, tabulated_votes: dict[str, models.tabulate.VoteEmail]
) -> tuple[bool, str]:
    now = int(time.time())
    duration_hours = 0
    if start_unixtime is not None:
        duration_hours = (now - start_unixtime) / 3600

    min_duration_hours = min_hours or None
    duration_hours_remaining = None
    if min_duration_hours is not None:
        duration_hours_remaining = min_duration_hours - duration_hours

    binding_plus_one = 0
    binding_minus_one = 0
    for vote_email in tabulated_votes.values():
        if vote_email.status != models.tabulate.VoteStatus.BINDING:
            continue
        if vote_email.vote == models.tabulate.Vote.YES:
            binding_plus_one += 1
        elif vote_email.vote == models.tabulate.Vote.NO:
            binding_minus_one += 1

    return _vote_outcome_format(duration_hours_remaining, binding_plus_one, binding_minus_one)


def email_tally_block(
    tabulated_votes: dict[str, models.tabulate.VoteEmail],
    summary: dict[str, int],
    thread_id: str,
    binding_label: str = "Binding",
    non_binding_label: str = "Non-binding",
    podling_thread_id: str | None = None,
    *,
    binding_member_label: str,
) -> str:
    return "\n".join(
        _email_tally_block(
            tabulated_votes,
            summary,
            thread_id,
            binding_label,
            non_binding_label,
            podling_thread_id,
            binding_member_label=binding_member_label,
        )
    )


def vote_summary(tabulated_votes: dict[str, models.tabulate.VoteEmail]) -> dict[str, int]:
    result = {
        "binding_votes": 0,
        "binding_votes_yes": 0,
        "binding_votes_no": 0,
        "binding_votes_abstain": 0,
        "non_binding_votes": 0,
        "non_binding_votes_yes": 0,
        "non_binding_votes_no": 0,
        "non_binding_votes_abstain": 0,
        "unknown_votes": 0,
        "unknown_votes_yes": 0,
        "unknown_votes_no": 0,
        "unknown_votes_abstain": 0,
    }

    for vote_email in tabulated_votes.values():
        if vote_email.status == models.tabulate.VoteStatus.BINDING:
            result["binding_votes"] += 1
            result["binding_votes_yes"] += 1 if (vote_email.vote.value == "Yes") else 0
            result["binding_votes_no"] += 1 if (vote_email.vote.value == "No") else 0
            result["binding_votes_abstain"] += 1 if (vote_email.vote.value == "-") else 0
        elif vote_email.status in _NON_BINDING_STATUSES:
            result["non_binding_votes"] += 1
            result["non_binding_votes_yes"] += 1 if (vote_email.vote.value == "Yes") else 0
            result["non_binding_votes_no"] += 1 if (vote_email.vote.value == "No") else 0
            result["non_binding_votes_abstain"] += 1 if (vote_email.vote.value == "-") else 0
        else:
            result["unknown_votes"] += 1
            result["unknown_votes_yes"] += 1 if (vote_email.vote.value == "Yes") else 0
            result["unknown_votes_no"] += 1 if (vote_email.vote.value == "No") else 0
            result["unknown_votes_abstain"] += 1 if (vote_email.vote.value == "-") else 0

    return result


async def votes(  # noqa: C901
    committee: sql.Committee | None,
    thread_id: str,
    *,
    binding_voters: frozenset[str] | None = None,
    excluded_message_ids: set[str] | None = None,
    identifications: dict[str, str] | None = None,
    interpretations: dict[str, sql.VoteChoice] | None = None,
    ballot_choices: dict[tuple[str, str], sql.VoteChoice] | None = None,
    period_end: datetime.datetime | None = None,
) -> tuple[int | None, dict[str, models.tabulate.VoteEmail]]:
    """Tabulate votes."""
    excluded_message_ids_normalized = {
        _message_id_normalize(message_id) for message_id in (excluded_message_ids or set()) if message_id
    }

    try:
        email_to_uid = await cache.email_uid_view_or_live()
    except Exception as e:
        raise ValueError(f"email-to-UID lookup unavailable for tabulation: {e}") from e
    log.info(f"Email hashes available: {len(email_to_uid)}")

    start = time.perf_counter_ns()
    tabulated_votes = {}
    start_unixtime = None
    message_count = 0
    _validate_thread_id(thread_id)
    async for _archive_doc_id, msg in util.thread_messages(thread_id, strict=True, source=True, period_end=period_end):
        message_count += 1
        if message_count > MAX_THREAD_MESSAGES:
            raise ValueError(f"Thread exceeds maximum of {MAX_THREAD_MESSAGES} messages")
        message_id = msg.get("message-id")
        if isinstance(message_id, str) and (_message_id_normalize(message_id) in excluded_message_ids_normalized):
            continue
        from_raw = msg.get("from_raw", "")
        list_raw = msg.get("list_raw", "")
        cc = msg.get("cc", "").split(",\n")
        received_spf = msg.get("received_spf", [])
        if not isinstance(received_spf, list):
            received_spf = []
        ok, name, from_email_lower, asf_uid = _vote_identity(from_raw, email_to_uid, list_raw, cc, received_spf)
        if not ok:
            continue
        if asf_uid is None:
            asf_uid = (identifications or {}).get(msg.get("mid", ""))

        if asf_uid is not None:
            asf_uid_or_email = asf_uid
            status = await _vote_status(asf_uid, list_raw, committee, binding_voters)
        else:
            asf_uid_or_email = from_email_lower
            status = models.tabulate.VoteStatus.CONTRIBUTOR

        if start_unixtime is None:
            epoch = msg.get("epoch", "")
            if epoch:
                start_unixtime = int(epoch)

        subject = msg.get("subject", "")
        if "[RESULT]" in subject:
            break

        body = msg.get("body", "")
        if not body:
            continue

        castings = _vote_castings(body)
        if not castings:
            continue

        receipt_message_id = _message_id_normalize(msg.get("message-id", ""))
        ballot_choice = (ballot_choices or {}).get((receipt_message_id, asf_uid_or_email))
        interpretation = (interpretations or {}).get(msg.get("mid", ""))
        vote_cast, fraction = _vote_reading(castings, ballot_choice, interpretation)
        if (fraction is not None) and (status == models.tabulate.VoteStatus.BINDING):
            status = models.tabulate.VoteStatus.FRACTIONAL
        quotation = " // ".join([c[1] for c in castings])
        updated = asf_uid_or_email in tabulated_votes
        if (asf_uid_or_email != from_email_lower) and (from_email_lower in tabulated_votes):
            del tabulated_votes[from_email_lower]
            updated = True

        vote_email = models.tabulate.VoteEmail(
            name=name,
            asf_uid_or_email=asf_uid_or_email,
            from_email=from_email_lower,
            status=status,
            asf_eid=msg.get("mid", ""),
            iso_datetime=msg.get("date", ""),
            vote=vote_cast,
            fraction=fraction,
            quotation=quotation,
            updated=updated,
            outside_thread=msg.get("outside_thread", False),
        )
        tabulated_votes[asf_uid_or_email] = vote_email
    end = time.perf_counter_ns()
    log.info(f"Tabulated votes: {len(tabulated_votes)}")
    log.info(f"Tabulation took {(end - start) / 1000000} ms")

    return start_unixtime, tabulated_votes


def _format_duration(duration_hours: float | int) -> str:
    hours = int(duration_hours)
    minutes = round((duration_hours - hours) * 60)
    if minutes == 60:
        # Happens when the remainder is 59.5 / 60 or more
        hours += 1
        minutes = 0

    parts: list[str] = []
    if hours > 0:
        parts.append(util.plural(hours, "hour"))
    if minutes > 0:
        parts.append(util.plural(minutes, "minute"))

    if not parts:
        return "less than 1 minute"
    return " and ".join(parts)


def _message_id_normalize(message_id: str) -> str:
    return message_id.strip().removeprefix("<").removesuffix(">")


def _received_spf_envelope_from(received_spf: list[object]) -> str | None:
    for value in received_spf:
        if not isinstance(value, str):
            continue
        match = SPF_ENVELOPE_FROM_RE.search(value)
        if match is None:
            continue
        candidate = match.group(1).strip()
        if (len(candidate) >= 2) and (candidate[0] == '"') and (candidate[-1] == '"'):
            candidate = candidate[1:-1]
        if (len(candidate) >= 2) and (candidate[0] == "<") and (candidate[-1] == ">"):
            candidate = candidate[1:-1]
        candidate = candidate.rstrip(";").strip().lower()
        if not candidate:
            continue
        if candidate == "<>":
            continue
        if "@" not in candidate:
            continue
        if any(ch.isspace() for ch in candidate):
            continue
        return candidate
    return None


def _trusted_tally_block(
    summary: TrustedVoteSummaryData,
    binding_label: str,
    non_binding_label: str,
    thread_id: str | None,
    podling_thread_id: str | None,
) -> Generator[str]:
    if podling_thread_id:
        yield "The previous round of voting is archived at the following URL:"
        yield ""
        yield f"https://lists.apache.org/thread/{podling_thread_id}"
        yield ""

    if thread_id is not None:
        yield "The vote thread is archived at the following URL:"
        yield ""
        yield f"https://lists.apache.org/thread/{thread_id}"
        yield ""

    yield f"There were {summary.binding_votes} {user.binding_label_inline(binding_label)} votes."
    yield (
        f"{binding_label} votes: +1: {summary.binding_votes_yes}, "
        f"0: {summary.binding_votes_abstain}, -1: {summary.binding_votes_no}."
    )
    yield (
        f"{non_binding_label} votes: +1: {summary.non_binding_votes_yes}, "
        f"0: {summary.non_binding_votes_abstain}, -1: {summary.non_binding_votes_no}."
    )


def _validate_thread_id(thread_id: str) -> None:
    if not thread_id or not isinstance(thread_id, str):
        raise ValueError(f"Invalid thread_id: {thread_id}")
    if not re.match(r"^[a-zA-Z0-9]{32}$", thread_id):
        raise ValueError(f"Invalid thread_id format: {thread_id}")


def _vote_break(line: str) -> bool:
    if line == "-- ":
        # Start of a signature
        return True
    if line.startswith("On ") and (line[6:8] == ", "):
        # Start of a quoted email
        return True
    if line.startswith("From: "):
        # Start of a quoted email
        return True
    if line.startswith("________"):
        # This is sometimes used as an "On " style quotation marker
        return True
    return False


def _vote_castings(body: str) -> list[tuple[models.tabulate.Vote, str]]:
    castings = []
    for line in body.split("\n"):
        if _vote_continue(line):
            continue
        if _vote_break(line):
            break

        fractional = _FRACTIONAL_VOTE_RE.search(line) is not None
        # Fractions come out first, otherwise "+1.5" also reads as "+1"
        whole = _FRACTIONAL_VOTE_RE.sub(" ", line)
        # The "/" forms catch a list of the options, such as "+1/0/-1"
        plus_one = whole.startswith("+1") or (" +1" in whole) or ("/+1" in whole)
        minus_one = whole.startswith("-1") or (" -1" in whole) or ("/-1" in whole)
        # We must be more stringent about zero votes, can't just check for "0" in line
        zero = (
            (whole in {"0", "-0", "+0"}) or whole.startswith("0 ") or whole.startswith("+0 ") or whole.startswith("-0 ")
        )
        if sum((plus_one, minus_one, zero, fractional)) > 1:
            # Confusing result
            continue
        if plus_one:
            castings.append((models.tabulate.Vote.YES, line))
        elif minus_one:
            castings.append((models.tabulate.Vote.NO, line))
        elif zero or fractional:
            # Release votes must be +1, 0 or -1 to be binding, so a fraction counts as 0
            castings.append((models.tabulate.Vote.ABSTAIN, line))
    return castings


def _vote_continue(line: str) -> bool:
    explanation_indicators = [
        "[ ] +1",
        "[ ] +0",
        "[ ] -0",
        "[ ] -1",
        "+1 votes",
        "-1 votes",
    ]
    if any((indicator in line) for indicator in explanation_indicators):
        # These indicators are used by the [VOTE] OP to indicate how to vote
        return True

    if line.startswith(">"):
        # Used to quote other emails
        return True
    return False


def _vote_fraction(line: str) -> str | None:
    match = _FRACTIONAL_VOTE_RE.search(line)
    return match.group(1) if (match is not None) else None


def _vote_identity(
    from_raw: str,
    email_to_uid: cache.EmailUidLookup,
    list_email: str,
    cc: list[str],
    received_spf: list[object],
) -> tuple[bool, str, str, str | None]:
    try:
        addresses = email.policy.default.header_factory("from", from_raw).addresses
    except Exception:
        return False, "", "", None
    mailboxes = [
        address
        for address in addresses
        if address.username and address.domain and (not _SURROGATE_RE.search(address.display_name + address.addr_spec))
    ]
    if len(mailboxes) != 1:
        return False, "", "", None
    name = mailboxes[0].display_name
    from_email_lower = mailboxes[0].addr_spec.lower().removesuffix(".invalid")
    if from_email_lower.replace("@", ".") in list_email:
        name = name.removesuffix(f" via {mailboxes[0].username}")
    asf_uid = None
    if from_email_lower.endswith("@apache.org"):
        asf_uid = from_email_lower.split("@")[0]
    else:
        if ("via" in from_raw) and (from_email_lower.replace("@", ".") in list_email):
            envelope_from = _received_spf_envelope_from(received_spf)
            if envelope_from is not None:
                from_email_lower = envelope_from
            elif cc:
                # Take the last CC, appended by ezmlm, and use that as the email. Otherwise, use their name
                from_email_lower = email.utils.parseaddr(cc[-1])[1].lower() or from_email_lower
        if from_email_lower in email_to_uid:
            asf_uid = email_to_uid[from_email_lower]

    return True, name, from_email_lower, asf_uid


def _vote_outcome_format(
    duration_hours_remaining: float | int | None, binding_plus_one: int, binding_minus_one: int
) -> tuple[bool, str]:
    outcome_passed = binding_vote_passes(binding_plus_one, binding_minus_one)
    if not outcome_passed:
        if (duration_hours_remaining is not None) and (duration_hours_remaining > 0):
            duration_str = _format_duration(duration_hours_remaining)
            msg = f"The vote is still open for {duration_str}, but it would fail if closed now."
        elif duration_hours_remaining is None:
            msg = "The vote would fail if closed now."
        else:
            msg = "The vote failed."
        return False, msg

    if (duration_hours_remaining is not None) and (duration_hours_remaining > 0):
        duration_str = _format_duration(duration_hours_remaining)
        msg = f"The vote is still open for {duration_str}, but it would pass if closed now."
    else:
        msg = "The vote passed."
    return True, msg


def _email_tally_block(
    tabulated_votes: dict[str, models.tabulate.VoteEmail],
    summary: dict[str, int],
    thread_id: str,
    binding_label: str,
    non_binding_label: str,
    podling_thread_id: str | None,
    *,
    binding_member_label: str,
) -> Generator[str]:
    if podling_thread_id:
        yield "The previous round of voting is archived at the following URL:"
        yield ""
        yield f"https://lists.apache.org/thread/{podling_thread_id}"
        yield ""
        yield "The current vote thread is archived at the following URL:"
    else:
        yield "The vote thread is archived at the following URL:"
    yield ""
    yield f"https://lists.apache.org/thread/{thread_id}"
    yield ""

    yield from _vote_resolution_body_votes(
        tabulated_votes, summary, binding_label, non_binding_label, binding_member_label=binding_member_label
    )


def _vote_reading(
    castings: list[tuple[models.tabulate.Vote, str]],
    ballot_choice: sql.VoteChoice | None,
    interpretation: sql.VoteChoice | None,
) -> tuple[models.tabulate.Vote, str | None]:
    choice = interpretation if (interpretation is not None) else ballot_choice
    if choice is not None:
        return models.tabulate.Vote[choice.name], None
    readings = {(vote, _vote_fraction(line)) for vote, line in castings}
    if len(readings) != 1:
        return models.tabulate.Vote.UNKNOWN, None
    return readings.pop()


def _vote_resolution_body_votes(
    tabulated_votes: dict[str, models.tabulate.VoteEmail],
    summary: dict[str, int],
    binding_label: str = "Binding",
    non_binding_label: str = "Non-binding",
    *,
    binding_member_label: str,
) -> Generator[str]:
    yield from _vote_resolution_votes(
        tabulated_votes,
        {models.tabulate.VoteStatus.BINDING},
        binding_label,
        non_binding_label,
        binding_member_label=binding_member_label,
    )

    binding_label_inline = user.binding_label_inline(binding_label)
    binding_total = summary["binding_votes"]
    were_word = "was" if (binding_total == 1) else "were"
    votes_word = "vote" if (binding_total == 1) else "votes"
    yield f"There {were_word} {binding_total} {binding_label_inline} {votes_word}."
    yield ""

    binding_yes = summary["binding_votes_yes"]
    binding_no = summary["binding_votes_no"]
    binding_abstain = summary["binding_votes_abstain"]
    binding_vote_counts = [
        _vote_resolution_count(binding_yes, "+1"),
        _vote_resolution_count(binding_no, "-1"),
        _vote_resolution_count(binding_abstain, "0"),
    ]
    yield f"Of these {binding_label_inline} votes, {', '.join(binding_vote_counts[:2])}, and {binding_vote_counts[2]}."
    yield ""

    yield from _vote_resolution_votes(
        tabulated_votes,
        {models.tabulate.VoteStatus.COMMITTER},
        binding_label,
        non_binding_label,
        binding_member_label=binding_member_label,
    )
    yield from _vote_resolution_votes(
        tabulated_votes,
        {
            models.tabulate.VoteStatus.CONTRIBUTOR,
            models.tabulate.VoteStatus.FRACTIONAL,
            models.tabulate.VoteStatus.UNKNOWN,
        },
        binding_label,
        non_binding_label,
        binding_member_label=binding_member_label,
    )


def _vote_resolution_count(count: int, symbol: str) -> str:
    were_word = "was" if (count == 1) else "were"
    return f"{count} {were_word} {symbol}"


def _vote_resolution_votes(  # noqa: C901
    tabulated_votes: dict[str, models.tabulate.VoteEmail],
    statuses: set[models.tabulate.VoteStatus],
    binding_label: str = "Binding",
    non_binding_label: str = "Non-binding",
    *,
    binding_member_label: str,
) -> Generator[str]:
    status_labels = []
    if models.tabulate.VoteStatus.BINDING in statuses:
        status_labels.append(user.binding_label_inline(binding_label))
    for status in (models.tabulate.VoteStatus.COMMITTER, models.tabulate.VoteStatus.CONTRIBUTOR):
        if status in statuses:
            status_labels.append(status.value.lower())
    if statuses & {models.tabulate.VoteStatus.FRACTIONAL, models.tabulate.VoteStatus.UNKNOWN}:
        status_labels.append(non_binding_label.lower())
    header: str | None = f"The {' and '.join(status_labels)} votes were cast as follows:"
    for vote_email in tabulated_votes.values():
        if vote_email.status not in statuses:
            continue
        if header is not None:
            yield header
            yield ""
            header = None
        match vote_email.vote:
            case models.tabulate.Vote.YES:
                symbol = "+1"
            case models.tabulate.Vote.NO:
                symbol = "-1"
            case models.tabulate.Vote.ABSTAIN:
                symbol = "0"
            case models.tabulate.Vote.UNKNOWN:
                symbol = "?"
        if vote_email.fraction is not None:
            # The fraction is shown as cast, the tally has it as 0
            symbol = vote_email.fraction
        user_info = vote_email.asf_uid_or_email
        status = vote_email.status.value.lower()
        if vote_email.status == models.tabulate.VoteStatus.BINDING:
            status = user.binding_label_inline(binding_label)
        elif vote_email.status == models.tabulate.VoteStatus.FRACTIONAL:
            status = f"{binding_member_label}, {non_binding_label.lower()}"
        if vote_email.updated:
            status += ", updated"
        yield f"{symbol} {user_info} ({status})"
    if header is None:
        yield ""


async def _vote_status(
    asf_uid: str, list_raw: str, committee: sql.Committee | None, binding_voters: frozenset[str] | None
) -> models.tabulate.VoteStatus:
    status = models.tabulate.VoteStatus.UNKNOWN

    if config.is_dev_environment():
        committee_label = list_raw.split(".apache.org", 1)[0].split(".", 1)[-1]
        async with db.session() as data:
            committee = await data.committee(key=committee_label).get()
    if committee is not None:
        if asf_uid in (committee.committee_members if (binding_voters is None) else binding_voters):
            status = models.tabulate.VoteStatus.BINDING
        elif asf_uid in committee.committers:
            status = models.tabulate.VoteStatus.COMMITTER
        else:
            status = models.tabulate.VoteStatus.CONTRIBUTOR
    return status
