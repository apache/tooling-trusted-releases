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
from typing import Literal

import htpy
import sqlmodel

import atr.blueprints.get as get
import atr.constants as constants
import atr.db as db
import atr.db.interaction as interaction
import atr.errors as errors
import atr.form as form
import atr.htm as htm
import atr.models.safe as safe
import atr.models.sql as sql
import atr.post as post
import atr.render as render
import atr.shared as shared
import atr.shared.uncatalogued as uncatalogued
import atr.strings as strings
import atr.template as template
import atr.util as util
import atr.web as web


@get.typed
async def directory(_session: web.Committer, _committees: Literal["committees"]) -> str:
    """
    URL: /committees
    Main committee directory page.
    """
    async with db.session() as data:
        committees = await data.committee(_projects=True).order_by(sql.Committee.key).all()
        latest_releases = await interaction.project_latest_releases(data)
        projects_by_committee = {
            committee.key: sorted(
                committee.projects,
                key=lambda p: interaction.project_order_key(p, latest_releases.get(str(p.key))),
            )
            for committee in committees
        }
        return await template.render(
            "committee-directory.html",
            committees=committees,
            projects_by_committee=projects_by_committee,
            committee_is_standing=util.committee_is_standing,
            plural_fn=util.plural,
        )


@get.typed
async def view(session: web.Committer, _committees: Literal["committees"], name: safe.CommitteeKey) -> str:
    """
    URL: GET /committees/<name>
    """
    async with db.session() as data:
        committee = await data.committee(
            key=str(name),
            _projects=True,
            _signing_certificates=True,
            _signing_keys=True,
        ).demand(errors.ASFQuartException(f"Committee {name!s} not found", errorcode=404))

        roster = sorted(set(committee.committee_members + committee.committers))
        user_rows = await data.execute(
            sqlmodel.select(sql.User).where(sql.validate_instrumented_attribute(sql.User.asfuid).in_(roster))
        )
        names: dict[str, str | None] = {u.asfuid: u.name for u in user_rows.scalars().all()}

        fingerprints = [k.fingerprint for k in committee.signing_certificates]
        artifact_counts = await interaction.certificate_artifact_counts(data, fingerprints)

        # Certificates a reflect sync kept despite SVN dropping them, because they'd signed artifacts here
        via = sql.validate_instrumented_attribute
        flagged_rows = await data.execute(
            sqlmodel.select(via(sql.KeyLink.key_fingerprint)).where(
                sql.KeyLink.committee_key == committee.key,
                via(sql.KeyLink.svn_removed_flagged).is_not(None),
            )
        )
        flagged_keys = set(flagged_rows.scalars().all())

        ci_builds_enabled = await interaction.ci_builds_enabled(committee.key, data)
        signing_key_held = await interaction.automated_release_signing_key_held(committee.key, data)
        vote_mode_error = await interaction.committee_vote_mode_request_error(committee, data)

        latest_releases = await interaction.project_latest_releases(
            data, project_keys=[str(p.key) for p in committee.projects]
        )

    project_list = list(committee.projects)
    for project in project_list:
        db.set_committed_value(project, "committee", committee)
    project_list.sort(key=lambda p: interaction.project_order_key(p, latest_releases.get(str(p.key))))
    signing_keys = sorted(
        committee.signing_certificates,
        key=lambda k: (k.apache_uid or "", k.fingerprint[-16:]),
    )
    key_lists = _committee_key_lists(signing_keys)
    revoked_certificates = {c.fingerprint for c in signing_keys if shared.keys.certificate_all_revoked(c)}
    committee_member = False
    if isinstance(session, web.Committer):
        committee_member = await session.prevent_confusing_ui_display_committee(name, False)

    is_standing = util.committee_is_standing(committee.key)
    release_managers = sorted(committee.release_managers)
    roster_action_forms: dict[str, htm.Element] = {}
    vote_mode_form: htm.Element | None = None
    if committee_member and (not is_standing):
        action = util.as_url(post.committees.view, name=committee.key)
        vote_mode_form = await _vote_mode_form(committee, action, vote_mode_error)
        for uid in roster:
            if uid in committee.committee_members:
                # PMC members are release managers implicitly, so there is no action
                continue
            if uid in committee.release_managers:
                model_cls: type[form.Form] = shared.committees.RemoveReleaseManagerForm
                submit_label = "Remove"
                submit_classes = "btn-outline-danger btn-sm"
            elif uid in committee.committers:
                model_cls = shared.committees.AddReleaseManagerForm
                submit_label = "Designate"
                submit_classes = "btn-outline-primary btn-sm"
            else:
                continue
            roster_action_forms[uid] = await form.render(
                model_cls=model_cls,
                action=action,
                form_classes=".d-inline-block.m-0",
                submit_classes=submit_classes,
                submit_label=submit_label,
                empty=True,
                defaults={"committee_key": committee.key, "asf_uid": uid},
            )

    github_uploads_form = None
    # A committee with no key can turn the setting off but not on
    if committee_member and (signing_key_held or committee.github_oidc_enabled):
        github_uploads_form = await form.render(
            model_cls=shared.committees.SetGithubUploadsForm,
            action=util.as_url(post.committees.view, name=committee.key),
            submit_label="Save",
            defaults={"committee_key": committee.key, "enabled": committee.github_oidc_enabled},
        )

    uncatalogued_table = await _uncatalogued_table(committee.key) if committee_member else None

    keys_mode = committee.keys_mode
    keys_mode_form = await form.render(
        model_cls=shared.keys.SetKeysModeForm,
        action=util.as_url(post.keys.keys),
        submit_label="Save",
        defaults={"committee_key": committee.key},
        pre_submit=_keys_processing_radios(keys_mode),
        skip=["mode"],
        empty=True,
    )

    return await template.render(
        "committee-view.html",
        keys_mode_form=keys_mode_form,
        flagged_keys=flagged_keys,
        committee=committee,
        projects=project_list,
        roster=roster,
        names=names,
        signing_keys=signing_keys,
        key_lists=key_lists,
        revoked_certificates=revoked_certificates,
        artifact_counts=artifact_counts,
        ci_builds_enabled=ci_builds_enabled,
        github_uploads_form=github_uploads_form,
        signing_key_held=signing_key_held,
        automated_release_signing_url=constants.AUTOMATED_RELEASE_SIGNING_URL,
        ci_builds_test_committees=interaction.CI_BUILDS_TEST_COMMITTEES,
        algorithms=shared.algorithms,
        now=datetime.datetime.now(datetime.UTC),
        email_from_key=util.email_from_uid,
        is_committee_member=committee_member,
        release_managers=release_managers,
        roster_action_forms=roster_action_forms,
        update_committee_keys_form=await form.render(
            model_cls=shared.keys.UpdateCommitteeKeysForm,
            action=util.as_url(post.keys.keys),
            # Inline block so the button sits beside the Upload link, not on its own row
            form_classes=".d-inline-block.m-0",
            submit_label=strings.REGENERATE_KEYS_BUTTON,
            defaults={"committee_key": committee.key},
            empty=True,
        ),
        is_standing=is_standing,
        vote_mode_error=vote_mode_error,
        vote_mode_form=vote_mode_form,
        cap_link=render.cap_link(),
        uncatalogued_table=uncatalogued_table,
    )


def _committee_key_lists(certificates: list[sql.SigningCertificate]) -> dict[str, htm.Element]:
    key_lists: dict[str, htm.Element] = {}
    for certificate in certificates:
        keys_list = shared.keys.signing_keys_list(certificate.signing_keys)
        if keys_list is not None:
            key_lists[certificate.fingerprint] = keys_list
    return key_lists


def _keys_processing_radios(current: sql.KeysMode) -> htm.Element:
    checks: list[htm.Element] = []
    for mode, text in shared.keys.KEYS_MODE_LABELS.items():
        radio_id = f"keys_processing_{mode.value}"
        attrs: dict[str, str] = {
            "type": "radio",
            "name": "mode",
            "id": radio_id,
            "value": mode.value,
            "class_": "form-check-input",
        }
        if mode is current:
            attrs["checked"] = ""
        checks.append(
            htm.div(".form-check")[
                htpy.input(**attrs),
                htpy.label(for_=radio_id, class_="form-check-label")[text],
            ]
        )
    return htm.div(".mb-3")[*checks]


async def _uncatalogued_table(committee_key: str) -> htm.Element | None:
    # The table of names with releases waiting on this committee, or None when there are none
    waiting = await uncatalogued.groups(committee_key)
    if not waiting:
        return None
    action = util.as_url(post.committees.view, name=committee_key)
    not_ours: dict[uncatalogued.GroupKey, htm.Element] = {}
    for group in waiting:
        not_ours[group.key] = await form.render(
            model_cls=shared.committees.DisownUncataloguedForm,
            action=action,
            form_classes=".mb-0.d-inline.ms-1",
            submit_classes="btn-sm btn-outline-secondary",
            submit_label="Not ours",
            defaults={"committee_key": committee_key, "area": group.area, "subproject": group.subproject or ""},
            empty=True,
            confirm=f"Mark the releases of {group.label} as not yours? ATR will re-review them.",
        )
    hidden = {"variant": "file_uncatalogued", "committee_key": committee_key}
    return uncatalogued.table(waiting, action, hidden, not_ours)


async def _vote_mode_form(committee: sql.Committee, action: str, vote_mode_error: str | None) -> htm.Element | None:
    if vote_mode_error is not None:
        return None
    targets = [
        (target.value, util.cap_vote_mode_change(target).capitalize())
        for target in interaction.committee_vote_mode_targets(committee)
    ]
    return await form.render(
        model_cls=shared.committees.RequestVoteModeForm,
        action=action,
        submit_label="Ask the PMC to approve the change",
        defaults={
            "committee_key": committee.key,
            "current": interaction.committee_vote_mode_action(committee),
            "target": targets,
        },
    )
