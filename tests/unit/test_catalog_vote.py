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
from collections.abc import AsyncIterator

import pytest
import sqlalchemy
import sqlalchemy.ext.asyncio
import sqlmodel

import atr.catalog_site as catalog_site
import atr.db as db
import atr.db.interaction as interaction
import atr.models.api as api
import atr.models.safe as safe
import atr.models.sql as sql
import atr.shared.catalog as catalog

_NOW = datetime.datetime(2026, 12, 3, 12, 0, 0, tzinfo=datetime.UTC)
_THREAD = "https://lists.apache.org/thread/abc"


@pytest.fixture
async def data() -> AsyncIterator[db.Session]:
    engine = sqlalchemy.ext.asyncio.create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=sqlalchemy.pool.StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(sqlmodel.SQLModel.metadata.create_all)
    maker = sqlalchemy.ext.asyncio.async_sessionmaker(bind=engine, class_=db.Session, expire_on_commit=False)
    async with maker() as session:
        session.add(sql.Committee(key="alpha", name="Alpha"))
        session.add(sql.Project(key="alpha", name="Apache Alpha", committee_key="alpha"))
        await session.commit()
        yield session
    await engine.dispose()


def _ballot(
    voter: str,
    choice: sql.VoteChoice,
    *,
    binding: bool = True,
    vote_seq: int = 2,
    minute: int = 0,
    vote_mode: sql.VoteMode = sql.VoteMode.TRUSTED,
) -> sql.BallotPaper:
    return sql.BallotPaper(
        release_key="alpha-1.0.0",
        vote_seq=vote_seq,
        vote_round=None,
        vote_mode=vote_mode,
        voter_asf_uid=voter,
        voter_fullname=voter.capitalize(),
        choice=choice,
        is_binding_at_cast=binding,
        revision_number_at_cast="00003",
        receipt_message_id=f"{voter}-{vote_seq}-{minute}",
        created=_NOW + datetime.timedelta(minutes=minute),
    )


def _release(
    *,
    vote_mode: sql.VoteMode | None = sql.VoteMode.TRUSTED,
    phase: sql.ReleasePhase = sql.ReleasePhase.RELEASE,
    expedited: bool = False,
) -> sql.Release:
    return sql.Release(
        key="alpha-1.0.0",
        project_key="alpha",
        version="1.0.0",
        phase=phase,
        created=_NOW,
        released=_NOW,
        vote_mode=vote_mode,
        current_vote_seq=2,
        voted_revision_number="00003",
        vote_started=_NOW,
        vote_resolved=_NOW + datetime.timedelta(days=3),
        expedited=expedited,
    )


async def test_published_ballots_are_each_voters_last_in_the_vote_that_passed(data) -> None:
    release = _release()
    data.add(release)
    await data.flush()
    # A ballot in an earlier, cancelled vote, one that was changed, and one cast by email
    data.add(_ballot("alice", sql.VoteChoice.NO, vote_seq=1))
    data.add(_ballot("alice", sql.VoteChoice.NO, minute=1))
    data.add(_ballot("alice", sql.VoteChoice.YES, minute=5))
    data.add(_ballot("bob", sql.VoteChoice.YES, minute=2))
    data.add(_ballot("carol", sql.VoteChoice.YES, minute=3, vote_mode=sql.VoteMode.EMAIL))
    await data.commit()

    ballots = await interaction.published_ballots(data, [release])

    assert [(ballot.voter_asf_uid, ballot.choice) for ballot in ballots["alpha-1.0.0"]] == [
        ("bob", sql.VoteChoice.YES),
        ("alice", sql.VoteChoice.YES),
    ]


def test_vote_record_counts_ballots_by_whether_they_were_binding_when_cast() -> None:
    ballots = [
        _ballot("alice", sql.VoteChoice.YES),
        _ballot("bob", sql.VoteChoice.YES),
        _ballot("carol", sql.VoteChoice.ABSTAIN),
        _ballot("dave", sql.VoteChoice.YES, binding=False),
        _ballot("erin", sql.VoteChoice.NO, binding=False),
    ]

    record = catalog.vote_record(_release(), ballots)

    assert record is not None
    assert record.binding == api.CatalogVoteCount(yes=2, no=0, abstain=1)
    assert record.non_binding == api.CatalogVoteCount(yes=1, no=1, abstain=0)
    assert record.revision == "00003"
    assert [ballot.choice for ballot in record.ballots] == ["+1", "+1", "0", "+1", "-1"]


@pytest.mark.parametrize(
    "release",
    [
        _release(vote_mode=sql.VoteMode.EMAIL),
        _release(vote_mode=None),
        _release(phase=sql.ReleasePhase.RELEASE_PREVIEW),
        _release(expedited=True),
    ],
    ids=["email vote", "no vote in ATR", "not yet published", "expedited"],
)
def test_vote_record_is_only_for_a_published_release_passed_by_an_open_streamlined_vote(release) -> None:
    assert catalog.vote_record(release, [_ballot("alice", sql.VoteChoice.YES)]) is None


def test_vote_record_survives_the_json_round_trip() -> None:
    record = catalog.vote_record(_release(), [_ballot("alice", sql.VoteChoice.YES)])
    assert record is not None
    assert api.CatalogVote.model_validate_json(record.model_dump_json()) == record


async def test_release_with_a_vote_record_links_to_its_vote_page_in_atr(tmp_path) -> None:
    record = catalog.vote_record(_release(), [_ballot("alice", sql.VoteChoice.YES)])

    await _write_release(tmp_path, record)

    page = (tmp_path / "1.0.0/index.html").read_text()
    assert 'catalog/alpha/1.0.0/vote"' in page
    assert f'href="{_THREAD}"' not in page


async def test_release_without_a_vote_record_links_straight_to_the_thread(tmp_path) -> None:
    await _write_release(tmp_path, None)

    assert f'href="{_THREAD}"' in (tmp_path / "1.0.0/index.html").read_text()


async def _write_release(tmp_path, vote: api.CatalogVote | None) -> None:
    version = api.CatalogVersion(
        version=safe.VersionKey("1.0.0"),
        purl="pkg:software-id/apache.org/alpha@1.0.0",
        status="released",
        released=_NOW,
        svn_revision=None,
        managed=True,
        cycle=None,
        vote_thread_url=_THREAD,
        vote=vote,
        artifacts=[],
    )
    await catalog_site._write_release(
        safe.StatePath(tmp_path),
        committee=sql.Committee(key="alpha", name="Alpha"),
        project=sql.Project(key="alpha", name="Apache Alpha"),
        version=version,
        root="../../",
        cle_document=None,
    )
