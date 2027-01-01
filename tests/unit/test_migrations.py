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

import json
import pathlib

import alembic.command as command
import alembic.config
import alembic.operations as operations
import alembic.runtime.migration as migration
import pytest
import sqlalchemy
import sqlmodel

import atr.config as config
import tests.unit.pgp_fixtures as pgp_fixtures

_PARAMETERS = {
    "armor": pgp_fixtures.EXPIRED_SUBKEY_PUBLIC_KEY_ASC,
    "fingerprint": pgp_fixtures.EXPIRED_SUBKEY_PRIMARY_FINGERPRINT,
}

_ROWS = {
    "0001": (
        "INSERT INTO committee (name, is_podling) VALUES ('p', 0)",
        "INSERT INTO publicsigningkey (fingerprint, algorithm, length, apache_uid, ascii_armored_key)"
        " VALUES (:fingerprint, 1, 2048, 'u', :armor)",
        "INSERT INTO releasepolicy"
        " (id, manual_vote, min_hours, release_checklist, pause_for_rm, start_vote_template, announce_release_template)"
        " VALUES (1, 1, 72, '', 0, '[PROJECT] [VERSION]', '')",
        "INSERT INTO sshkey (fingerprint, key, asf_uid) VALUES ('ssh', 'key', 'u')",
        "INSERT INTO textvalue (ns, key, value) VALUES ('test', 'key', 'value')",
        "INSERT INTO keylink (committee_name, key_fingerprint) VALUES ('p', :fingerprint)",
        "INSERT INTO project (name, is_podling, is_retired, committee_name, release_policy_id)"
        " VALUES ('p', 0, 0, 'p', 1)",
        "INSERT INTO release (name, stage, phase, project_name, version)"
        " VALUES ('p-1', 'RELEASE_CANDIDATE', 'RELEASE_CANDIDATE', 'p', '1')",
        "INSERT INTO checkresult (release_name, checker, status, message) VALUES ('p-1', 'test', 'FAILURE', 'test')",
        "INSERT INTO revision (name, release_name, seq, number, asfuid, phase)"
        " VALUES ('p-1 00001', 'p-1', 1, '00001', 'u', 'RELEASE_CANDIDATE')",
        "INSERT INTO task (id, status, task_type) VALUES (1, 'COMPLETED', 'HASHING_CHECK')",
    ),
    "0015": ("INSERT INTO personalaccesstoken (asfuid, token_hash) VALUES ('u', 'hash')",),
    "0017": ("INSERT INTO checkresultignore (asf_uid, committee_name, status) VALUES ('u', 'p', 'WARNING')",),
    "0018": (
        "INSERT INTO distribution (release_name, platform, package, version, api_url)"
        " VALUES ('p-1', 'DOCKER', 'p', '1', 'https://example.invalid')",
    ),
    "0024": (
        "INSERT INTO workflowsshkey (fingerprint, key, project_name, expires) VALUES ('workflow', 'key', 'p', 0)",
    ),
    "0037": (
        "INSERT INTO workflowstatus (workflow_id, run_id, project_name, task_id, status)"
        " VALUES ('workflow', 1, 'p', 1, 'completed')",
    ),
    "0053": (
        "INSERT INTO quarantined (release_name, asf_uid, status, token, created)"
        " VALUES ('p-1', 'u', 'FAILED', 'token', '2026-01-01 00:00:00')",
    ),
    "0059": (
        "INSERT INTO releasefilestate (release_name, path, since_revision_seq, present) VALUES ('p-1', 'file', 1, 0)",
    ),
    "0064": ("INSERT INTO user (asfuid, preferences) VALUES ('u', '{}')",),
    "0065": (
        "INSERT INTO usersession (sid_hash, uid, is_member, is_chair, is_root, committees, projects,"
        " mfa, is_role, downgrade_admin_to_user, cts, uts) VALUES ('session', 'u', 0, 0, 0, '[]', '[]', 0, 0, 0, 0, 0)",
    ),
    "0066": ("INSERT INTO sessionformerror (sid_hash, path, payload, cts) VALUES ('session', '/', '{}', 0)",),
    "0072": (
        "INSERT INTO votecounter (release_key) VALUES ('p-1')",
        "INSERT INTO ballotpaper (release_key, vote_seq, voter_asf_uid, voter_fullname, choice,"
        " is_binding_at_cast, revision_number_at_cast, receipt_message_id, created)"
        " VALUES ('p-1', 1, 'u', 'Test User', 'YES', 0, '00001', 'receipt', '2026-01-01 00:00:00')",
    ),
    "0076": (
        "INSERT INTO lifecycleevent (project_key, cycle_key, version_key, event, effective, published, reference_urls)"
        " VALUES ('p', 'p-default', 'p-1', 'RELEASE', '2026-01-01 00:00:00', '2026-01-01 00:00:00', '[]')",
    ),
    "0083": (
        "INSERT INTO artifact (project_key, version, artifact_path, release_key, key_fingerprint)"
        " VALUES ('p', '1', 'file', 'p-1', :fingerprint)",
    ),
    "0085": (
        "INSERT INTO notification (asf_uid, created, level, message)"
        " VALUES ('u', '2026-01-01 00:00:00', 'INFO', 'test')",
    ),
    "0102": (
        "INSERT INTO approvalrequest (project_key, committee_key, action, cap_question_id, status,"
        " requested_by, requested_at, closes_at)"
        " VALUES ('p', 'p', 'ARCHIVE', 1, 'COMPLETED', 'u', '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
    ),
    "0104": ("INSERT INTO signaturehint (hint) VALUES ('hint')",),
    "0105": ("INSERT INTO workflowjti (jti, expires, consumed) VALUES ('jti', 0, 0)",),
    "0106": ("INSERT INTO banner (markdown, asf_uid, set_at) VALUES ('test', 'u', '2026-01-01 00:00:00')",),
    "0115": ("INSERT INTO pubsubfailure (created, detail, payload) VALUES ('2026-01-01 00:00:00', 'test', '{}')",),
    "0121": (
        "INSERT INTO keyattestable (fingerprint, seq, operation, source, updated, actor, role)"
        " VALUES (:fingerprint, 1, 'revise', 'test', '2026-01-01 00:00:00', 'u', 'user')",
    ),
    "0138": (
        "INSERT INTO gaterequest (repository_id, run_id, run_attempt, head_sha, ref, actor, status, decisions)"
        " VALUES (1, 1, 1, 'sha', 'v1', 'u', 'PENDING', '{}')",
    ),
    "0139": (
        "INSERT INTO gateconfig (repository_id, repository, committee_key, environment, workflow, event,"
        " ref_type, ref_pattern, status, decisions)"
        " VALUES (1, 'o/r', 'c', 'e', 'w', 'push', 'tag', 'v*', 'PENDING', '{}')",
    ),
    "0144": (
        "INSERT INTO workflowjwt (jti, project_key, asf_uid, github_uid, github_nid, github_payload,"
        " declare_sources, expires, revoked)"
        " VALUES ('jti', 'p', 'u', 'g', 1, '{}', 1, 0, 0)",
    ),
    "0145": (
        "INSERT INTO voteinterpretation (release_key, asf_eid, choice, asf_uid, created)"
        " VALUES ('p-1', 'eid', 'YES', 'u', '2026-01-01 00:00:00')",
    ),
    "0149": (
        "INSERT INTO expecteddistribution (project_key, platform, owner_namespace, package, version_pattern)"
        " VALUES ('p', 'MAVEN', 'org.example', 'example', '{{VERSION}}')",
    ),
    "0151": (
        "INSERT INTO projectsecurityoptions (project_key, github_upload_workflow_paths, github_upload_ref_type,"
        " github_upload_ref_patterns) VALUES ('p', '[]', '', '[]')",
    ),
    "0153": (
        "INSERT INTO cycleoverrides (project_key, cycle, settings, update_type) VALUES ('p', '1', '{}', 'MANUAL')",
    ),
    "0154": ("INSERT INTO mailinglist (domain, label) VALUES ('p.apache.org', 'dev')",),
    "0156": (
        "INSERT INTO distheldrelease (area, subproject, version, files, released, created)"
        " VALUES ('p', 'tools', '1.0.0', '[\"p/tools-1.0.0/tools-1.0.0-src.zip\"]',"
        " '2026-12-01 00:00:00.000000', '2026-12-01 00:00:00.000000')",
    ),
    "0160": (
        "INSERT INTO voteidentification (release_key, asf_eid, voter_asf_uid, asf_uid, created)"
        " VALUES ('p-1', 'eid', 'v', 'u', '2026-01-01 00:00:00')",
    ),
    "0165": (
        "INSERT INTO banner (markdown, asf_uid, set_at, level) VALUES ('test', 'u', '2026-01-01 00:00:00', 'SUCCESS')",
    ),
    "0167": (
        "INSERT INTO clientlogin (code_hash, asf_uid, challenge, created, expires) VALUES ('hash', 'u', 'c', 0, 0)",
    ),
}

_INSERT_COMMITTEE = (
    "INSERT INTO committee (key, is_podling, committee_members, committers, release_managers, keys_mode)"
    " VALUES ('{key}', 0, '[\"member\"]', '[]', '[]', 'AUTOMATIC')"
)
_INSERT_POLICY = (
    "INSERT INTO releasepolicy (id, vote_mode, release_checklist, start_vote_template, announce_release_template,"
    " binary_artifact_paths, source_artifact_paths, github_compose_workflow_path, github_vote_workflow_path,"
    " github_finish_workflow_path) VALUES ({id}, '{mode}', '', '', '', '[]', '[]', '[]', '[]', '[]')"
)
_INSERT_PROJECT = (
    "INSERT INTO project (key, committee_key, status, created) VALUES ('{key}', '{committee}', '{status}', 0)"
)
_AUTOMATIC_RESOLUTION_ROWS = tuple(
    "INSERT INTO committee"
    " (key, is_podling, committee_members, committers, release_managers, keys_mode, vote_mode, github_oidc_enabled)"
    f" VALUES ('{key}', 0, '[]', '[]', '[]', 'AUTOMATIC', {mode}, 0)"
    for key, mode in (("default", "NULL"), ("email", "'EMAIL'"), ("trusted", "'TRUSTED'"))
)
_FULL_SYNC_ROWS = (
    _INSERT_COMMITTEE.format(key="committee"),
    *[_INSERT_PROJECT.format(key=key, committee="committee", status="ACTIVE") for key in ("full", "manual", "merge")],
    *[_INSERT_POLICY.format(id=policy_id, mode="TRUSTED") for policy_id in (1, 2, 3)],
    "UPDATE project SET release_policy_id = 1, update_type = 'ASFYAML_FULL' WHERE key = 'full'",
    "UPDATE project SET release_policy_id = 2, update_type = 'MANUAL' WHERE key = 'manual'",
    "UPDATE project SET release_policy_id = 3, update_type = 'ASFYAML' WHERE key = 'merge'",
)
_DISTRIBUTION_STATUS_ROWS = (
    _INSERT_COMMITTEE.format(key="committee"),
    _INSERT_PROJECT.format(key="example", committee="committee", status="ACTIVE"),
    "INSERT INTO release (key, project_key, version, phase, created, package_managers, sboms, cycle_key, activity_at)"
    " VALUES ('example-1.0', 'example', '1.0', 'RELEASE_PREVIEW', 0, '[]', '[]', 'example-default', 0)",
    *[
        "INSERT INTO distribution (release_key, platform, owner_namespace, package, version, staging, pending,"
        f" retries) VALUES ('example-1.0', 'PYPI', '', '{package}', '1.0', 0, {pending}, 0)"
        for package, pending in (("confirmed", 0), ("waiting", 1))
    ],
)
_LICENSE_CHECK_MODE_ROWS = (
    _AUTOMATIC_RESOLUTION_ROWS[0],
    _INSERT_PROJECT.format(key="example", committee="default", status="ACTIVE"),
    *[
        "INSERT INTO releasepolicy (id, license_check_mode, release_checklist, start_vote_template,"
        " announce_release_template, binary_artifact_paths, source_artifact_paths, github_vote_workflow_path,"
        f" github_finish_workflow_path) VALUES ({policy_id}, '{mode}', '', '', '', '[]', '[]', '[]', '[]')"
        for policy_id, mode in ((1, "BOTH"), (2, "LIGHTWEIGHT"), (3, "RAT"))
    ],
    *[
        "INSERT INTO cycleoverrides (project_key, cycle, settings, update_type)"
        f" VALUES ('example', '{cycle}', '{settings}', 'MANUAL')"
        for cycle, settings in (
            ("1", '{"license_check_mode": "Both", "min_hours": 72}'),
            ("2", '{"license_check_mode": "Lightweight"}'),
            ("3", '{"min_hours": 72}'),
        )
    ],
)
_SECURITY_OPTIONS_ROWS = (
    "INSERT INTO committee (key, is_podling, committee_members, committers, release_managers, keys_mode)"
    " VALUES ('committee', 0, '[]', '[]', '[]', 'AUTOMATIC')",
    *[_INSERT_PROJECT.format(key=key, committee="committee", status="ACTIVE") for key in ("bare", "plain", "upload")],
    *[_INSERT_POLICY.format(id=policy_id, mode="TRUSTED") for policy_id in (1, 2)],
    "UPDATE project SET release_policy_id = 1 WHERE key = 'plain'",
    "UPDATE project SET release_policy_id = 2 WHERE key = 'upload'",
    "UPDATE releasepolicy SET github_repository_branch = 'main', github_repository_name = 'example',"
    " github_compose_workflow_path = '[\".github/workflows/release.yml\"]',"
    " github_vote_workflow_path = '[\".github/workflows/vote.yml\"]' WHERE id = 2",
)
_TRUSTED_DEFAULT_ROWS = (
    *[_INSERT_COMMITTEE.format(key=key) for key in ("edited", "moved", "polaris", "saved", "started", "trusted")],
    *[
        _INSERT_PROJECT.format(key=key, committee=committee, status=status)
        for key, committee, status in (
            ("edited", "edited", "ACTIVE"),
            ("moved", "moved", "ACTIVE"),
            ("moved-archived", "moved", "RETIRED"),
            ("polaris", "polaris", "ACTIVE"),
            ("saved", "saved", "ACTIVE"),
            ("saved-sibling", "saved", "ACTIVE"),
            ("started", "started", "ACTIVE"),
            ("started-archived", "started", "RETIRED"),
            ("started-sibling", "started", "ACTIVE"),
            ("trusted", "trusted", "ACTIVE"),
            ("trusted-sibling", "trusted", "ACTIVE"),
        )
    ],
    _INSERT_POLICY.format(id=1, mode="EMAIL"),
    _INSERT_POLICY.format(id=2, mode="TRUSTED"),
    "UPDATE project SET release_policy_id = 1 WHERE key = 'saved'",
    "UPDATE project SET release_policy_id = 2 WHERE key = 'trusted'",
    "UPDATE project SET updated_by = 'member' WHERE key = 'edited'",
    "UPDATE project SET updated_by = 'outsider' WHERE key = 'moved'",
    "INSERT INTO revisioncounter (release_key, last_allocated_number) VALUES ('started-1.0', 1)",
    "INSERT INTO votecounter (release_key, last_allocated_number) VALUES ('moved-archived-1.0', 1)",
    "INSERT INTO votecounter (release_key, last_allocated_number) VALUES ('trusted-1.0', 1)",
    "INSERT INTO release (key, project_key, version, phase, created, package_managers, sboms, cycle_key, activity_at)"
    " VALUES ('moved-1.0', 'moved', '1.0', 'RELEASE', 0, '[]', '[]', 'moved-1', 0)",
)

_VOTE_MODE_ROWS = (
    *[_INSERT_COMMITTEE.format(key=key) for key in ("email", "empty", "mixed", "podling", "trusted")],
    "UPDATE committee SET is_podling = 1 WHERE key = 'podling'",
    *[
        _INSERT_PROJECT.format(key=key, committee=committee, status="ACTIVE")
        for key, committee in (
            ("email", "email"),
            ("mixed", "mixed"),
            ("mixed-email", "mixed"),
            ("mixed-unset", "mixed"),
            ("podling", "podling"),
            ("trusted", "trusted"),
        )
    ],
    _INSERT_POLICY.format(id=1, mode="EMAIL"),
    _INSERT_POLICY.format(id=2, mode="TRUSTED"),
    _INSERT_POLICY.format(id=3, mode="TRUSTED"),
    _INSERT_POLICY.format(id=4, mode="EMAIL"),
    _INSERT_POLICY.format(id=5, mode="TRUSTED"),
    "UPDATE project SET release_policy_id = 1 WHERE key = 'email'",
    "UPDATE project SET release_policy_id = 2 WHERE key = 'mixed'",
    "UPDATE project SET release_policy_id = 3 WHERE key = 'trusted'",
    "UPDATE project SET release_policy_id = 4 WHERE key = 'mixed-email'",
    "UPDATE project SET release_policy_id = 5 WHERE key = 'podling'",
)


def test_automatic_vote_resolution_stays_on_for_streamlined_committees(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0156_2026.12.07_5c2d7b91")
    with engine.begin() as connection:
        for statement in _AUTOMATIC_RESOLUTION_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0157_2026.12.10_9e3f47ee")

    with engine.begin() as connection:
        committees = connection.exec_driver_sql("SELECT key, automatic_vote_resolution FROM committee").all()
        connection.exec_driver_sql("UPDATE committee SET automatic_vote_resolution = 0 WHERE key = 'trusted'")
    assert dict(tuple(row) for row in committees) == {"default": None, "email": 0, "trusted": 1}
    with pytest.raises(RuntimeError, match="without automatic resolution"):
        command.downgrade(alembic_config, "0156_2026.12.07_5c2d7b91")


def test_distribution_status_follows_pending(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0148_2026.11.13_6136641d")
    with engine.begin() as connection:
        for statement in _DISTRIBUTION_STATUS_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0149_2026.11.19_bc613d78")

    with engine.connect() as connection:
        statuses = connection.exec_driver_sql("SELECT package, status FROM distribution").all()
    assert dict(tuple(row) for row in statuses) == {"confirmed": "FOUND", "waiting": "CHECKING"}

    command.downgrade(alembic_config, "0148_2026.11.13_6136641d")

    with engine.connect() as connection:
        pending = connection.exec_driver_sql("SELECT package, pending FROM distribution").all()
    assert dict(tuple(row) for row in pending) == {"confirmed": 0, "waiting": 1}


def test_existing_ballots_become_streamlined_ballots(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0151_2026.11.24_81cdbaf9")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO ballotpaper (release_key, vote_seq, voter_asf_uid, voter_fullname, choice, comment,"
            " is_binding_at_cast, revision_number_at_cast, receipt_message_id, created)"
            " VALUES ('project-1.0.0', 1, 'alice', 'Alice', 'YES', '', 1, '00001', 'receipt', '2026-01-01 00:00:00')"
        )

    command.upgrade(alembic_config, "0152_2026.11.26_6770c14a")

    with engine.connect() as connection:
        modes = connection.exec_driver_sql("SELECT vote_mode FROM ballotpaper").scalars().all()
    assert modes == ["TRUSTED"]


def test_full_sync_projects_return_to_email_votes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0147_2026.11.13_bb0b30bf")
    with engine.begin() as connection:
        for statement in _FULL_SYNC_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0148_2026.11.13_6136641d")

    with engine.connect() as connection:
        policies = connection.exec_driver_sql(
            "SELECT p.key, rp.vote_mode FROM project AS p JOIN releasepolicy AS rp ON rp.id = p.release_policy_id"
        ).all()
    assert dict(tuple(row) for row in policies) == {"full": "EMAIL", "manual": "TRUSTED", "merge": "TRUSTED"}


def test_license_check_mode_both_becomes_rat(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0165_2026.12.20_7babc859")
    with engine.begin() as connection:
        for statement in _LICENSE_CHECK_MODE_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "head")

    with engine.connect() as connection:
        modes = connection.exec_driver_sql("SELECT id, license_check_mode FROM releasepolicy").all()
        settings = connection.exec_driver_sql("SELECT cycle, settings FROM cycleoverrides").all()
        columns = {row[1]: row[4] for row in connection.exec_driver_sql("PRAGMA table_info(releasepolicy)")}
    assert dict(tuple(row) for row in modes) == {1: "RAT", 2: "LIGHTWEIGHT", 3: "RAT"}
    assert {cycle: json.loads(value) for cycle, value in settings} == {
        "1": {"license_check_mode": "RAT", "min_hours": 72},
        "2": {"license_check_mode": "Lightweight"},
        "3": {"min_hours": 72},
    }
    assert columns["license_check_mode"] == "'RAT'"


def test_security_options_take_the_compose_workflow_paths(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0149_2026.11.19_bc613d78")
    with engine.begin() as connection:
        for statement in _SECURITY_OPTIONS_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0151_2026.11.24_81cdbaf9")

    with engine.connect() as connection:
        options = connection.exec_driver_sql("SELECT * FROM projectsecurityoptions").all()
        kept = connection.exec_driver_sql(
            "SELECT github_repository_name, github_vote_workflow_path FROM releasepolicy WHERE id = 2"
        ).one()
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(releasepolicy)")}
    # Only the project whose policy has paths gets a row, and the branch goes nowhere
    assert [tuple(row) for row in options] == [("upload", '[".github/workflows/release.yml"]', "", "[]")]
    assert tuple(kept) == ("example", '[".github/workflows/vote.yml"]')
    assert not ({"github_compose_workflow_path", "github_repository_branch"} & columns)

    command.downgrade(alembic_config, "0150_2026.11.24_386450a3")

    with engine.connect() as connection:
        policies = connection.exec_driver_sql(
            "SELECT id, github_compose_workflow_path, github_repository_branch FROM releasepolicy ORDER BY id"
        ).all()
    assert [tuple(row) for row in policies] == [(1, "[]", ""), (2, '[".github/workflows/release.yml"]', "")]


def test_trusted_default_keeps_committees_with_activity_on_email(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0142_2026.11.05_6213b479")
    with engine.begin() as connection:
        for statement in _TRUSTED_DEFAULT_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0143_2026.11.05_71710c28")

    with engine.connect() as connection:
        policies = connection.exec_driver_sql(
            "SELECT p.key, rp.vote_mode FROM project AS p JOIN releasepolicy AS rp ON rp.id = p.release_policy_id"
        ).all()
    assert dict(tuple(row) for row in policies) == {
        "edited": "EMAIL",
        "polaris": "EMAIL",
        "saved": "EMAIL",
        "saved-sibling": "EMAIL",
        "started": "EMAIL",
        "started-archived": "EMAIL",
        "started-sibling": "EMAIL",
        "trusted": "TRUSTED",
    }


def test_upgrade_populated_database(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0001")
    with engine.begin() as connection:
        context = migration.MigrationContext.configure(connection)
        with operations.Operations(context).batch_alter_table("task") as batch_op:
            batch_op.drop_constraint("ck_task_valid_task_status_transitions", type_="check")
    defaults: dict[tuple[str, str], bool] = {}
    for revision, statements in [*_ROWS.items(), ("head", ())]:
        command.upgrade(alembic_config, revision)
        with engine.begin() as connection:
            current = {
                (table, column): default is not None
                for table, column, default in connection.exec_driver_sql(
                    "SELECT m.name, p.name, p.dflt_value FROM sqlite_schema AS m, pragma_table_info(m.name) AS p"
                    " WHERE m.type = 'table'"
                )
            }
            lost = [key for key in defaults.keys() & current.keys() if defaults[key] and (not current[key])]
            assert not lost, f"{revision} removed defaults from {lost}"
            defaults = current
            for statement in statements:
                connection.exec_driver_sql(statement, _PARAMETERS)
    command.check(alembic_config)
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        definitions = dict(connection.exec_driver_sql("SELECT name, sql FROM sqlite_schema WHERE type = 'table'").all())
        for table in sqlmodel.SQLModel.metadata.sorted_tables:
            assert connection.execute(sqlalchemy.select(table)).all(), f"Seed {table.name} at its creation revision"
            for constraint in table.constraints:
                if isinstance(constraint, sqlalchemy.CheckConstraint):
                    assert f"CONSTRAINT {constraint.name} CHECK" in definitions[table.name], constraint.name


def test_vote_mode_moves_to_non_podling_committees_with_a_trusted_project(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alembic_config, engine = _alembic_setup(tmp_path, monkeypatch)
    command.upgrade(alembic_config, "0149_2026.11.19_bc613d78")
    with engine.begin() as connection:
        for statement in _VOTE_MODE_ROWS:
            connection.exec_driver_sql(statement)

    command.upgrade(alembic_config, "0150_2026.11.24_386450a3")

    with engine.connect() as connection:
        committees = connection.exec_driver_sql("SELECT key, vote_mode FROM committee").all()
    assert dict(tuple(row) for row in committees) == {
        "email": None,
        "empty": None,
        "mixed": "TRUSTED",
        "podling": None,
        "trusted": "TRUSTED",
    }


def _alembic_setup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[alembic.config.Config, sqlalchemy.Engine]:
    root = pathlib.Path(__file__).resolve().parents[2]
    database = tmp_path / "database" / "atr.db"
    database.parent.mkdir()
    monkeypatch.setattr(config.get(), "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(config.get(), "SQLITE_DB_PATH", "database/atr.db")
    alembic_config = alembic.config.Config(str(root / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(root / "migrations"))
    return alembic_config, sqlalchemy.create_engine(f"sqlite:///{database}", poolclass=sqlalchemy.pool.NullPool)
