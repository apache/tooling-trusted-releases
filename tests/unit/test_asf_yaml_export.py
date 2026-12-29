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

import strictyaml

import atr.get.projects as projects
import atr.models.sql as sql


class _FakeProject:
    def __init__(self, recipients=None, **fields):
        defaults = {
            "key": None,
            "committee_key": None,
            "name": None,
            "description": None,
            "short_description": None,
            "homepage": None,
            "lifecycle_page": None,
            "download_page": None,
            "bug_database": None,
            "mailing_lists": None,
            "security_contact": None,
            "threat_model_link": None,
            "threat_model_src_link": None,
            "repositories": [],
            "standards": [],
            "categories": None,
            "programming_languages": None,
            "version_method": sql.VersionMethod.SIMPLE,
            "version_pattern": None,
            "cycle_match": None,
            "calver_format": None,
            "branch_template": None,
            "release_policy": None,
            "update_type": sql.UpdateType.MANUAL,
        }
        defaults.update(fields)
        for key, value in defaults.items():
            setattr(self, key, value)
        self._recipients = recipients or {}

    def policy_recipients(self, action):
        entry = self._recipients.get(action, {})
        return entry.get("to", ""), list(entry.get("cc", [])), list(entry.get("bcc", []))


class _FakePolicy:
    def __init__(self, **fields):
        defaults = {
            "license_check_mode": sql.LicenseCheckMode.RAT,
            "binary_artifact_paths": [],
            "source_artifact_paths": [],
            "source_excludes_lightweight": [],
            "source_excludes_rat": [],
            "file_tag_mappings": {},
            "min_hours": None,
            "release_checklist": "",
            "vote_comment_template": "",
            "start_vote_subject": "",
            "start_vote_template": "",
            "finish_vote_subject": "",
            "finish_vote_template": "",
            "announce_release_subject": "",
            "announce_release_template": "",
            "github_repository_name": "",
            "github_vote_workflow_path": [],
            "github_finish_workflow_path": [],
            "download_path_suffix": "",
            "rat_excludes_url": "",
            "announce_release_template_url": "",
            "start_vote_template_url": "",
            "finish_vote_template_url": "",
            "vote_comment_template_url": "",
            "require_version_in_filenames": False,
            "auto_archive_prior_release": False,
        }
        defaults.update(fields)
        for key, value in defaults.items():
            setattr(self, key, value)


def test_export_includes_auto_archive_prior_release_only_when_set() -> None:
    enabled = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(auto_archive_prior_release=True, download_path_suffix="example"),
    )
    disabled = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(download_path_suffix="example"),
    )

    enabled_policy = strictyaml.load(projects._asf_yaml_export(enabled)).data["project"]["policy"]
    disabled_policy = strictyaml.load(projects._asf_yaml_export(disabled)).data["project"]["policy"]

    assert enabled_policy["auto_archive_prior_release"] == "true"
    assert "auto_archive_prior_release" not in disabled_policy


def test_export_gives_each_cycle_the_settings_it_has_of_its_own() -> None:
    project = _FakeProject(key="example", committee_key="tooling", name="Apache Example")
    overrides = [
        sql.CycleOverrides(project_key="example", cycle="9.0", settings={"auto_archive_prior_release": False}),
        sql.CycleOverrides(
            project_key="example",
            cycle="10.1",
            settings={
                "min_hours": 120,
                "source_excludes_rat": ["docs/**"],
                "recipient_defaults": {
                    "vote": {"to": "dev@tooling.apache.org", "cc": [], "bcc": []},
                    "vote_result": {"to": "", "cc": ["users@tooling.apache.org"], "bcc": []},
                },
            },
        ),
    ]

    cycles = strictyaml.load(projects._asf_yaml_export(project, overrides=overrides)).data["project"]["cycles"]

    assert cycles == {
        "10.1": {
            "min_hours": "120",
            "source_excludes_rat": ["docs/**"],
            "vote_recipients": {"to": "dev@tooling.apache.org"},
            "vote_result_recipients": {"cc": ["users@tooling.apache.org"]},
        },
        "9.0": {"auto_archive_prior_release": "false"},
    }


def test_export_writes_a_blank_cycle_setting_so_that_it_reads_back_blank() -> None:
    project = _FakeProject(key="example", committee_key="tooling", name="Apache Example", policy_default_min_hours=72)
    overrides = [
        sql.CycleOverrides(
            project_key="example",
            cycle="10.1",
            settings={
                "min_hours": None,
                "source_excludes_rat": [],
                "start_vote_template": "",
                "recipient_defaults": {"vote": {"to": "", "cc": [], "bcc": []}},
            },
        ),
    ]

    exported = projects._asf_yaml_export(project, overrides=overrides)

    # Read as the .asf.yaml processor reads it, with flow style allowed for the empty list and mapping
    cycle = strictyaml.dirty_load(exported, allow_flow_style=True).data["project"]["cycles"]["10.1"]
    assert cycle == {"min_hours": "72", "source_excludes_rat": [], "start_vote_template": "", "vote_recipients": {}}


def test_export_includes_download_path_suffix_when_set() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(download_path_suffix="{{PROJECT_KEY}}-{{VERSION}}"),
    )

    policy = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["policy"]

    assert policy["download_path_suffix"] == "{{PROJECT_KEY}}-{{VERSION}}"


def test_export_includes_rat_excludes_url_when_set() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(rat_excludes_url="https://apache.org/.rat-excludes"),
    )

    policy = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["policy"]

    assert policy["rat_excludes_url"] == "https://apache.org/.rat-excludes"


def test_export_includes_require_version_in_filenames_only_when_set() -> None:
    enabled = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(require_version_in_filenames=True, download_path_suffix="example"),
    )
    disabled = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(download_path_suffix="example"),
    )

    enabled_policy = strictyaml.load(projects._asf_yaml_export(enabled)).data["project"]["policy"]
    disabled_policy = strictyaml.load(projects._asf_yaml_export(disabled)).data["project"]["policy"]

    # strictyaml reads the bool back as text
    assert enabled_policy["require_version_in_filenames"] == "true"
    assert "require_version_in_filenames" not in disabled_policy


def test_export_includes_only_recipient_keys_that_are_set() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        recipients={sql.RecipientAction.VOTE: {"to": "private@example.apache.org"}},
        release_policy=_FakePolicy(),
    )

    policy = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["policy"]

    assert policy == {"vote_recipients": {"to": "private@example.apache.org"}}


def test_export_includes_set_policy_fields() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        recipients={
            sql.RecipientAction.VOTE: {"to": "private@example.apache.org"},
            sql.RecipientAction.ANNOUNCE: {"to": "announce@example.apache.org"},
        },
        release_policy=_FakePolicy(
            license_check_mode=sql.LicenseCheckMode.PRE_CHECKED,
            source_excludes_rat=["*.md"],
            file_tag_mappings={"docs": ["*.md"]},
            min_hours=48,
            start_vote_subject="[VOTE] Custom {{VERSION}}",
            announce_release_subject="[ANNOUNCE] Custom {{VERSION}}",
        ),
    )

    policy = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["policy"]

    # strictyaml reads scalars back as strings, so ints and bools round-trip as text
    assert policy == {
        "license_check_mode": "Pre-checked",
        "source_excludes_rat": ["*.md"],
        "file_tag_mappings": {"docs": ["*.md"]},
        "vote_recipients": {"to": "private@example.apache.org"},
        "min_hours": "48",
        "start_vote_subject": "[VOTE] Custom {{VERSION}}",
        "announce_recipients": {"to": "announce@example.apache.org"},
        "announce_release_subject": "[ANNOUNCE] Custom {{VERSION}}",
    }


def test_export_omits_trusted_publishing_settings() -> None:
    # .asf.yaml can't set these, so exporting them would hand back a file that
    # the processor strips on the next push
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(
            github_repository_name="example",
            github_vote_workflow_path=[".github/workflows/vote.yml"],
            github_finish_workflow_path=[".github/workflows/finish.yml"],
        ),
    )

    loaded = strictyaml.load(projects._asf_yaml_export(project)).data["project"]

    assert "policy" not in loaded


def test_export_includes_the_date_format_a_calver_project_authors() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        version_method=sql.VersionMethod.CALVER,
        calver_format="(YY.MM).N",
        cycle_match="^(\\d{2}\\.\\d{2})(?:\\.\\d+)?$",
    )

    metadata = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["metadata"]

    # cycle_match is compiled from the date format on import, so exporting it too
    # would offer two sources for one setting
    assert metadata["calver_format"] == "(YY.MM).N"
    assert "cycle_match" not in metadata


def test_export_groups_expected_distributions() -> None:
    project = _FakeProject(key="trusted-releases", committee_key="tooling", name="Apache Trusted Releases")
    expected = [
        _expected(sql.DistributionPlatform.MAVEN, "org.apache.tooling", "core"),
        _expected(sql.DistributionPlatform.MAVEN, "org.apache.tooling", "api"),
        _expected(sql.DistributionPlatform.DOCKER_HUB, "apache", "tooling", "{{VERSION}}-jdk17"),
        _expected(sql.DistributionPlatform.PYPI, "", "tooling"),
    ]

    loaded = strictyaml.load(projects._asf_yaml_export(project, expected)).data["project"]

    assert loaded["distributions"] == [
        {
            "platform": "docker_hub",
            "owner_namespace": "apache",
            "packages": ["tooling"],
            "version": "{{VERSION}}-jdk17",
        },
        {"platform": "maven", "owner_namespace": "org.apache.tooling", "packages": ["api", "core"]},
        {"platform": "pypi", "packages": ["tooling"]},
    ]


def test_export_minimal_project_omits_empty_blocks() -> None:
    project = _FakeProject(key="trusted-releases", committee_key="tooling", name="Apache Trusted Releases")

    loaded = strictyaml.load(projects._asf_yaml_export(project)).data

    assert loaded == {
        "project": {
            "metadata": {"key": "trusted-releases", "committee": "tooling", "name": "Apache Trusted Releases"},
            "features": {"atr_sync": "true"},
        }
    }


def test_export_omits_default_policy_fields() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        release_policy=_FakePolicy(),
    )

    loaded = strictyaml.load(projects._asf_yaml_export(project)).data["project"]

    # A policy row with nothing set away from defaults shouldn't add a policy block
    assert "policy" not in loaded


def test_export_reproduces_every_field() -> None:
    project = _FakeProject(
        key="trusted-releases",
        committee_key="tooling",
        name="Apache Trusted Releases",
        short_description="A platform for making official ASF software releases.",
        homepage="https://tooling.apache.org/trusted-releases.html",
        lifecycle_page="https://tooling.apache.org/trusted-releases.html",
        download_page="https://github.com/apache/tooling-trusted-releases",
        bug_database="https://github.com/apache/tooling-trusted-releases/issues",
        mailing_lists="https://tooling.apache.org/volunteer.html",
        security_contact="security@tooling.apache.org",
        threat_model_link="https://tooling.apache.org/security/threat-model",
        threat_model_src_link="https://tooling.apache.org/security/threat-model.md",
        repositories=["git+ssh://git@github.com:apache/tooling-trusted-releases.git"],
        standards=["https://owasp.org/www-project-application-security-verification-standard/"],
        categories="build-management",
        programming_languages="python",
        version_method=sql.VersionMethod.SEMVER,
        version_pattern=r"^\d+\.\d+\.\d+$",
        cycle_match=r"^(\d+)\.\d+\.\d+$",
        branch_template="release-{cycle}",
        recipients={
            sql.RecipientAction.VOTE: {"to": "private@tooling.apache.org", "cc": ["dev@tooling.apache.org"]},
            sql.RecipientAction.ANNOUNCE: {"to": "announce@apache.org"},
            sql.RecipientAction.VOTE_RESULT: {"bcc": ["private@tooling.apache.org"]},
        },
        release_policy=_FakePolicy(),
    )

    loaded = strictyaml.load(projects._asf_yaml_export(project)).data

    assert loaded == {
        "project": {
            "metadata": {
                "key": "trusted-releases",
                "committee": "tooling",
                "name": "Apache Trusted Releases",
                "short_description": "A platform for making official ASF software releases.",
                "homepage": "https://tooling.apache.org/trusted-releases.html",
                "lifecycle_page": "https://tooling.apache.org/trusted-releases.html",
                "download_page": "https://github.com/apache/tooling-trusted-releases",
                "bug_database": "https://github.com/apache/tooling-trusted-releases/issues",
                "mailing_lists": "https://tooling.apache.org/volunteer.html",
                "security_contact": "security@tooling.apache.org",
                "threat_model_link": "https://tooling.apache.org/security/threat-model",
                "threat_model_src_link": "https://tooling.apache.org/security/threat-model.md",
                "repositories": ["git+ssh://git@github.com:apache/tooling-trusted-releases.git"],
                "standards": ["https://owasp.org/www-project-application-security-verification-standard/"],
                "categories": ["build-management"],
                "programming_languages": ["python"],
                "version_method": "semver",
                "version_pattern": r"^\d+\.\d+\.\d+$",
                "cycle_match": r"^(\d+)\.\d+\.\d+$",
                "branch_template": "release-{cycle}",
            },
            "policy": {
                "vote_recipients": {"to": "private@tooling.apache.org", "cc": ["dev@tooling.apache.org"]},
                "announce_recipients": {"to": "announce@apache.org"},
                "vote_result_recipients": {"bcc": ["private@tooling.apache.org"]},
            },
            "features": {"atr_sync": "true"},
        }
    }


def test_export_splits_comma_joined_columns_into_sequences() -> None:
    project = _FakeProject(
        key="example",
        committee_key="tooling",
        name="Apache Example",
        categories="data, storage",
        programming_languages="c,python",
    )

    metadata = strictyaml.load(projects._asf_yaml_export(project)).data["project"]["metadata"]

    assert metadata["categories"] == ["data", "storage"]
    assert metadata["programming_languages"] == ["c", "python"]


def test_export_emits_full_sync_mode_on_request() -> None:
    project = sql.Project(key="example", name="Apache Example", committee_key="tooling")

    exported = strictyaml.load(projects._asf_yaml_export(project, full=True)).data

    assert exported["project"]["features"] == {"atr_sync": "true", "atr_sync_mode": "full"}


def _expected(
    platform: sql.DistributionPlatform, owner_namespace: str, package: str, version_pattern: str = "{{VERSION}}"
) -> sql.ExpectedDistribution:
    return sql.ExpectedDistribution(
        project_key="trusted-releases",
        platform=platform,
        owner_namespace=owner_namespace,
        package=package,
        version_pattern=version_pattern,
    )
