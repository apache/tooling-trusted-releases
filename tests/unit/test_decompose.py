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

import dataclasses
import pathlib

import pytest

import atr.classify as classify
import atr.svn.dist as dist

_SOURCE = classify.FileType.SOURCE
_BINARY = classify.FileType.BINARY

# The decomposer's tunables live in the distrule table at runtime; here they're the subset of
# migration 0129's seed rules needed by these layout cases. Adding a case that needs a new
# bucket or remap means adding it here too
_RULES = dist.DistRules(
    project_remaps={
        ("activemq", "activemq-artemis"): "artemis",
        ("avro", "rust"): "avro-rs",
        ("apr", None): "apr-portable-runtime",
        ("httpd", None): "httpd-http-server",
        ("sis", None): "sis-spatial-information-system",
        ("trafficcontrol", None): "traffic-control",
        ("trafficserver", None): "trafficserver-traffic-server",
        ("xmlgraphics", "commons"): "xmlgraphics-xml-graphics-commons",
    },
    grouping_buckets=frozenset({"providers", "source", "sources", "binaries", "bin", "src", "releases"}),
    committee_buckets=frozenset({("maven", "plugins"), ("cordova", "platforms"), ("cordova", "tools")}),
    excluded_parts=frozenset({"repos"}),
    name_build_suffixes=frozenset({"src", "source", "sources", "bin", "binaries", "incubating", "v"}),
    airflow_provider_areas=frozenset({"providers", "backport-providers"}),
)

# Each case is a real dist layout we've had to handle, as (committee, dirs-below-committee,
# filename, expected subproject, expected version, expected classification).
_CASES: list[tuple[str, tuple[str, ...], str | None, str | None, str | None, classify.FileType | None]] = [
    # Airflow providers: providers/ is a distribution bucket, so each provider's
    # identity and version come from the filename, not the dir
    (
        "airflow",
        ("providers",),
        "apache_airflow_providers_alibaba-3.3.2.tar.gz",
        "apache_airflow_providers_alibaba",
        "3.3.2",
        _SOURCE,
    ),
    # The same provider under an airflow-version series dir still keys on the filename
    (
        "airflow",
        ("providers", "2.11"),
        "apache_airflow_providers_fab-1.5.4.tar.gz",
        "apache_airflow_providers_fab",
        "1.5.4",
        _SOURCE,
    ),
    # A wheel rides beside the source for the same provider and is a binary build
    (
        "airflow",
        ("providers",),
        "apache_airflow_providers_alibaba-3.3.2-py3-none-any.whl",
        "apache_airflow_providers_alibaba",
        "3.3.2",
        _BINARY,
    ),
    # The providers bundle is calver and has no per-provider suffix
    (
        "airflow",
        ("providers",),
        "apache_airflow_providers-2025-11-03-source.tar.gz",
        "apache_airflow_providers",
        "2025-11-03",
        _SOURCE,
    ),
    # The older flat layout (file directly under the committee) already worked
    (
        "airflow",
        (),
        "apache_airflow_providers_airbyte-5.0.2.tar.gz",
        "apache_airflow_providers_airbyte",
        "5.0.2",
        _SOURCE,
    ),
    (
        "airflow",
        (),
        "apache_airflow_providers_airbyte-5.0.2-py3-none-any.whl",
        "apache_airflow_providers_airbyte",
        "5.0.2",
        _BINARY,
    ),
    # The airflow core itself is a TLP release: the name is just the committee
    ("airflow", (), "apache-airflow-2.5.0.tar.gz", None, "2.5.0", _SOURCE),
    ("openwhisk", (), "OpenWhisk-2.0.0-sources.tar.gz", None, "2.0.0", _SOURCE),
    # AGE keeps its version in the dir and the filename name is the committee, so it
    # stays a TLP release - the dir is not echoed in the filename, so not a bucket
    ("age", ("1.0.0",), "apache-age-1.0.0-incubating-src.tar.gz", None, "1.0.0-incubating", _SOURCE),
    # Sling encodes the subproject in a flat filename under the committee
    ("sling", (), "adapter-annotations-1.0.0-source-release.zip", "adapter-annotations", "1.0.0", _SOURCE),
    # Commons names the subproject in the dir; source/ and binaries/ only split the build,
    # and the subproject resolves to commons-attributes later via missing_project_key
    ("commons", ("attributes", "source"), "commons-attributes-2.2-src.tar.gz", "attributes", "2.2", _SOURCE),
    ("commons", ("attributes", "binaries"), "commons-attributes-2.2.tar.gz", "attributes", "2.2", _BINARY),
    # A self-prefixed area (jackrabbit/jackrabbit) is the TLP's own, not a subproject
    ("jackrabbit", ("jackrabbit", "2.20.1"), "jackrabbit-2.20.1.tar.gz", None, "2.20.1", _SOURCE),
    # A combined name-version dir splits into subproject and version
    ("spark", ("spark-kubernetes-operator-0.8.0",), None, "spark-kubernetes-operator", "0.8.0", None),
    # Maven groups each major as maven-3/ and maven-4/ with the release dir below, so the
    # deeper version dir is the release and the combined dir only the series - with or
    # without a filename to pin it, since a deleted RC dir arrives with none
    (
        "maven",
        ("maven-4", "4.0.0-rc-7", "binaries"),
        "apache-maven-4.0.0-rc-7-bin.tar.gz",
        None,
        "4.0.0-rc-7",
        _BINARY,
    ),
    ("maven", ("maven-4", "4.0.0-rc-7"), None, None, "4.0.0-rc-7", None),
    ("maven", ("maven-3", "3.9.14"), None, None, "3.9.14", None),
    # A numeric build tail stays part of the version (javaee-api 8.0 build 6)
    ("tomee", ("javaee-api-8.0-6",), "javaee-api-8.0-6-source-release.zip", "javaee-api", "8.0-6", _SOURCE),
    # A flat file with a digit mid-name (sharepoint-2007-plugin) keeps it in the subproject and
    # comes apart at the trailing version, since the filename names the version directly
    (
        "manifoldcf",
        (),
        "apache-manifoldcf-sharepoint-2007-plugin-0.5-src.tar.gz",
        "apache-manifoldcf-sharepoint-2007-plugin",
        "0.5",
        _SOURCE,
    ),
    # A qualifier tail stays part of the version
    ("spark", (), "spark-4.1.0-preview1.tar.gz", None, "4.1.0-preview1", _SOURCE),
    # Kafka's binary carries the Scala version as a distractor; the dir pins the real one,
    # so the binary and the source below land on the same release. The plain .tgz binary
    # has no marker, so it falls to source, but both still attach to kafka 4.3.1
    ("kafka", ("4.3.1",), "kafka_2.13-4.3.1.tgz", None, "4.3.1", _SOURCE),
    ("kafka", ("4.3.1",), "kafka-4.3.1-src.tgz", None, "4.3.1", _SOURCE),
    # A versioned sub-component inside a release's version dir is an artifact of that release, so
    # the dir version holds and the component's own version is ignored - otherwise each binding
    # forks a spurious release (opendal ships a dozen language bindings at independent versions)
    ("opendal", ("0.45.1",), "apache-opendal-bindings-go-0.0.0-src.tar.gz", None, "0.45.1", _SOURCE),
    # A component that happens to share the release version still lands on it
    ("opendal", ("0.45.1",), "apache-opendal-core-0.45.1-src.tar.gz", None, "0.45.1", _SOURCE),
    # A sub-component versioned higher than its release (an integration at 1.0.2 under 0.51.0) still
    # collapses onto the release, so it can't mint a spurious higher release
    ("opendal", ("0.51.0",), "apache-opendal-integrations-compat-1.0.2-src.tar.gz", None, "0.51.0", _SOURCE),
    # A build variant whose version refines the dir (a hadoop1 build of the 0.98.13 release) keeps
    # the filename version, since it's the same release built differently
    ("hbase", ("0.98.13",), "hbase-0.98.13-hadoop1-bin.tar.gz", None, "0.98.13", _BINARY),
    # A sub-component published in its own name-version dir, not inside a release dir, stays a
    # distinct release
    ("hbase", ("hbase-connectors-1.0.0",), "hbase-connectors-1.0.0-src.tar.gz", "hbase-connectors", "1.0.0", _SOURCE),
    # A series dir is still less specific than the filename, which pins the point release
    ("example", ("4.5",), "example-4.5.13.tar.gz", None, "4.5.13", _SOURCE),
    # A leading source/ dir is a build bucket, so a flat TLP release reads from the filename
    ("myfaces", ("source",), "myfaces-1.0.9-src.tgz", None, "1.0.9", _SOURCE),
    ("ant", ("source",), "apache-ant-1.10.0-src.tar.bz2", None, "1.10.0", _SOURCE),
    # A named subproject still comes from the filename under the bucket (old jakarta naming)
    ("struts", ("source",), "jakarta-struts-1.2.2-src.tar.gz", "jakarta-struts", "1.2.2", _SOURCE),
    # A version dir inside source/ is ignored because the filename pins the version
    ("couchdb", ("source", "1.0.3"), "apache-couchdb-1.0.3.tar.gz", None, "1.0.3", _SOURCE),
    # A releases/ container is a bucket too
    ("cloudstack", ("releases", "4.0.2"), "apache-cloudstack-4.0.2-src.tar.bz2", None, "4.0.2", _SOURCE),
    # plugins/ is a bucket only under maven, where each plugin is its own release
    ("maven", ("plugins",), "maven-acr-plugin-1.0-source-release.zip", "maven-acr-plugin", "1.0", _SOURCE),
    # An underscore-separated version dir normalises to dots for the release key (the real
    # path keeps its underscores, so downloads still resolve)
    ("santuario", ("java-library", "1_4_7"), "xml-security-src-1_4_7.zip", "java-library", "1.4.7", _SOURCE),
    ("ws", ("axis2", "0_92"), "Axis2Ideaplugin.jar", "axis2", "0.92", _BINARY),
    # A build/status suffix that leaked into the filename name is stripped from the subproject
    ("chukwa", (), "chukwa-src-0.6.0.tar.gz", None, "0.6.0", _SOURCE),
    ("tapestry", (), "tapestry-src-5.0.10.tar.bz2", None, "5.0.10", _SOURCE),
    ("chukwa", (), "chukwa-incubating-src-0.5.0.tar.gz", None, "0.5.0", _SOURCE),
    # A v-prefixed version leaves a stray v on the name; strip it so the release merges with
    # the non-v releases (apache- prefix is stripped later, at resolution)
    (
        "cloudstack",
        ("releases", "kubernetes-provider-v1.0.0"),
        "apache-cloudstack-kubernetes-provider-v1.0.0-src.tar.bz2",
        "apache-cloudstack-kubernetes-provider",
        "1.0.0",
        _SOURCE,
    ),
    # A qualifier build number after a separator is kept, so alpha-1 and alpha-2 stay distinct
    ("accumulo", (), "accumulo-2.0.0-alpha-1.tar.gz", None, "2.0.0-alpha-1", _SOURCE),
    ("accumulo", (), "accumulo-2.0.0-alpha-2.tar.gz", None, "2.0.0-alpha-2", _SOURCE),
    ("continuum", (), "apache-continuum-1.1-beta-4.tar.gz", None, "1.1-beta-4", _SOURCE),
    # A classifier that starts with a qualifier word isn't a qualifier, so the file stays on its
    # release (#1763): tomee's microprofile build was forking off a 10.2.0-m release
    ("tomee", ("tomee-10.2.0",), "apache-tomee-10.2.0-microprofile.tar.gz", None, "10.2.0", _SOURCE),
    ("tomee", ("tomee-10.0.0-M1",), "apache-tomee-10.0.0-M1-microprofile.tar.gz", None, "10.0.0-m1", _SOURCE),
    ("karaf", ("2.1.0",), "apache-karaf-2.1.0-minimal.tar.gz", None, "2.1.0", _SOURCE),
    ("qpid", ("0.10",), "qpid-jmx-management-console-0.10-macosx.zip", None, "0.10", _SOURCE),
    ("httpd", ("mod_fcgid",), "mod_fcgid-2.3.1-beta-crlf.zip", "mod_fcgid", "2.3.1-beta", _SOURCE),
    ("skywalking", ("rust", "0.10.0"), "skywalking-0.10.0.crate", "rust", "0.10.0", _SOURCE),
    ("ranger", ("2.6.0",), "ranger-2.6.0-migration-util.tar.gz", None, "2.6.0", _SOURCE),
    # A letter after the build number doesn't drop the number, so a 1a respin stays on beta-1
    ("tapestry", (), "Tapestry-3.0-beta-1a-bin.tar.gz", None, "3.0-beta-1", _BINARY),
    # A real milestone still parses when a classifier word follows it
    ("qpid", (), "qpid-1.0-incubating-M2-management-console-unix.tar.gz", None, "1.0-incubating-m2", _SOURCE),
    # The version qualifier is lowercased so a RC1/rc1 case split merges to one release
    ("turbine", ("2.2-RC1",), None, None, "2.2-rc1", None),
    ("turbine", (), "turbine-2.2-RC2.tar.gz", None, "2.2-rc2", _SOURCE),
    # A bare-integer version parses when a release classifier follows it (commons parent POMs
    # version as plain integers, and felix's gogo parent as a single digit)
    ("commons", ("parent", "source"), "commons-parent-105-src.tar.gz", "parent", "105", _SOURCE),
    ("felix", (), "gogo-parent-5-source-release.tar.gz", "gogo-parent", "5", _SOURCE),
    # A language flavour under a <committee>-<version> release becomes its own project only when a
    # remap says so: avro/rust splits off to avro-rs, but avro/cpp stays flattened onto the TLP
    ("avro", ("avro-1.11.5", "rust"), "apache-avro.tgz", "rust", "1.11.5", _SOURCE),
    ("avro", ("avro-1.12.2", "cpp"), "avro-cpp-1.12.2.tar.gz", None, "1.12.2", _SOURCE),
    # A podling's area is read like any committee's: the watcher hands incubator/seata/... over as
    # seata/..., so a second product there is a subproject by its dir, less the podling dressing
    (
        "seata",
        ("incubator-seata-go", "v2.1.0"),
        "incubator-seata-go-v2.1.0-src.tar.gz",
        "seata-go",
        "v2.1.0",
        _SOURCE,
    ),
    (
        "seata",
        ("incubator-seata-go", "2.0.0"),
        "apache-seata-go-2.0.0-incubating-src.tar.gz",
        "seata-go",
        "2.0.0-incubating",
        _SOURCE,
    ),
    ("seata", ("2.6.0",), "apache-seata-2.6.0-incubating-src.tar.gz", None, "2.6.0-incubating", _SOURCE),
    ("wayang", ("apache-wayang-incubating-1.0.0",), None, None, "1.0.0", None),
    # The product's dir may carry the version too (#1949)
    (
        "casbin",
        ("jcasbin-2.0.0-incubating",),
        "apache-casbin-jcasbin-2.0.0-incubating-src.tar.gz",
        "jcasbin",
        "2.0.0-incubating",
        _SOURCE,
    ),
    (
        "casbin",
        ("govaluate-1.11.0-incubating",),
        "apache-casbin-govaluate-1.11.0-incubating-src.tar.gz",
        "govaluate",
        "1.11.0-incubating",
        _SOURCE,
    ),
]


@pytest.mark.parametrize(("committee", "parts", "filename", "subproject", "version", "classification"), _CASES)
def test_decompose_known_dist_layouts(
    committee: str,
    parts: tuple[str, ...],
    filename: str | None,
    subproject: str | None,
    version: str | None,
    classification: classify.FileType | None,
) -> None:
    if (filename is not None) and (classification is not None):
        full_path = pathlib.PurePosixPath(committee, *parts, filename)
        assert classify.classify_path(full_path) == classification
    result = _RULES.decompose(committee, parts, filename)
    assert result is not None
    assert result.subproject == subproject
    assert result.version == version


def test_repos_subtree_is_not_a_release() -> None:
    # A package repository under a release dir holds bundled components, not releases
    result = _RULES.decompose(
        "bigtop",
        ("bigtop-0.2.0-incubating", "repos", "centos5", "hadoop"),
        "hadoop-0.20.205.0.2-1.x86_64.rpm",
    )
    assert result is None


@pytest.mark.parametrize(
    ("committee", "parts", "filename", "version", "written_version"),
    [
        ("maven", ("plugins",), "maven-changes-plugin-3.0.0-M3-source-release.zip", "3.0.0-m3", "3.0.0-M3"),
        ("turbine", ("2.2-RC1",), None, "2.2-rc1", "2.2-RC1"),
        ("maven", ("mvnd", "1.0-m6"), "maven-mvnd-1.0-m6-src.zip", "1.0-m6", "1.0-m6"),
    ],
)
def test_decompose_keeps_the_written_version_beside_the_key(
    committee: str, parts: tuple[str, ...], filename: str | None, version: str, written_version: str
) -> None:
    # The lowercased version keys a release; the spelling is what the catalogue stores (#1812)
    result = _RULES.decompose(committee, parts, filename)
    assert result is not None
    assert result.version == version
    assert result.written_version == written_version


def test_candidate_keys_bridge_underscore_package_names() -> None:
    # An underscored dist package name bridges to the registry's hyphenated key, so candidate_keys
    # offers the hyphenated form rather than only the underscore duplicate
    assert "airflow-providers-alibaba" in dist.candidate_keys("airflow", "apache_airflow_providers_alibaba")
    assert "airflow-providers" in dist.candidate_keys("airflow", "apache_airflow_providers")
    # An apache- prefixed name still strips to the bare key, as before
    assert dist.candidate_keys("cassandra", "apache-cassandra")[0] == "cassandra"


def test_candidate_keys_are_lowercase() -> None:
    # Project keys are lowercase, so a dist dir written in capitals still finds its project
    assert dist.candidate_keys("pekko", "HTTP") == ["http", "pekko-http"]
    assert "pekko-persistence-jdbc" in dist.candidate_keys("pekko", "PERSISTENCE-JDBC")


def test_module_component_collapses_reverse_domain_modules() -> None:
    # A maven module named <committee>.<component>.<submodule> collapses to its component, so a PMC's
    # many modules key to their real subprojects; the org.apache. qualifier comes off first
    assert dist.module_component("aries", "aries.blueprint.core") == "blueprint"
    assert dist.module_component("sling", "sling.auth.form") == "auth"
    assert dist.module_component("felix", "org.apache.felix.gogo.runtime") == "gogo"
    assert dist.module_component("directory", "directory.ldapstudio.browser") == "ldapstudio"
    # A plain subproject, or a re-published spec jar outside the committee's package, is left alone
    assert dist.module_component("commons", "lang") is None
    assert dist.module_component("felix", "org.osgi.core") is None
    assert dist.module_component("aries", None) is None


def test_product_name_drops_podling_dressing() -> None:
    assert dist.product_name("seata", "incubator-seata-go") == "seata-go"
    assert dist.product_name("casbin", "jcasbin") == "jcasbin"
    assert dist.product_name("wayang", "apache-wayang-incubating") is None
    assert dist.product_name("commons", "lang") == "lang"
    assert dist.product_name("commons", None) is None


def test_a_remapped_name_keeps_its_dressing() -> None:
    # The remap is keyed on the name as dist writes it
    rules = dataclasses.replace(_RULES, project_remaps={("heron", "incubator-heron"): "incubator-heron"})
    result = rules.decompose("heron", ("incubator-heron-0.20.0",), None)
    assert (result is not None) and (result.subproject == "incubator-heron")
