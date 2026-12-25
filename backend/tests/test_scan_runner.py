"""Tests for the scan runner shared by the scan endpoint and the scheduler"""

import asyncio
import os
from unittest.mock import DEFAULT, AsyncMock, patch

import httpx
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Config, DuplicateFile, DuplicateSet
from app.models.duplicate import DuplicateStatus, MediaType
from app.services.media_server import (
    DuplicateGroup,
    MediaServerError,
    MediaServerType,
    save_selected_libraries,
)
from app.services.deletion import pipeline
from app.services.scan import runner
from app.services.scan.runner import ALREADY_RUNNING, run_scan
from app.services.scan.scoring_engine import MediaMetadata
from tests.conftest import WatchedLock, encrypt_test_password


def _server(server_type, libraries, movie_groups=(), episode_groups=()):
    server = AsyncMock()
    server.type = server_type
    server.get_libraries.return_value = libraries
    server.find_duplicate_movies.return_value = list(movie_groups)
    server.find_duplicate_episodes.return_value = list(episode_groups)
    server.shared_files = {}
    return server


async def _scan(test_db, servers, names):
    """Choose the same library names on every server, then scan them all."""
    await save_selected_libraries(test_db, {server.type: names for server in servers})
    with patch(
        "app.services.scan.runner.get_media_servers",
        new_callable=AsyncMock,
        return_value=servers,
    ):
        return await run_scan(test_db)


def _group(item_id, title="A Movie"):
    return DuplicateGroup(
        item_id=item_id,
        title=title,
        files=[
            MediaMetadata(
                file_path=f"/m/{item_id}-a.mkv",
                file_size=10,
                resolution="1080p",
                inode=1,
            ),
            MediaMetadata(
                file_path=f"/m/{item_id}-b.mkv", file_size=5, resolution="720p", inode=2
            ),
        ],
    )


@pytest.mark.asyncio
async def test_run_scan_covers_every_configured_server(test_db):
    """Plex and Jellyfin are both scanned, each keeping its own set."""
    plex = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("plex-1")],
    )
    jellyfin = _server(
        MediaServerType.JELLYFIN,
        [{"key": "2", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("jf-1")],
    )

    totals = await _scan(test_db, [plex, jellyfin], ["Movies"])

    assert totals.sets_created == 2
    assert totals.duplicates_found == 4

    result = await test_db.execute(select(DuplicateSet))
    assert sorted(s.media_server for s in result.scalars().all()) == [
        "jellyfin",
        "plex",
    ]


@pytest.mark.asyncio
async def test_run_scan_only_touches_requested_libraries(test_db):
    server = _server(
        MediaServerType.PLEX,
        [
            {"key": "1", "title": "Movies", "type": "movie", "count": 1},
            {"key": "2", "title": "Kids", "type": "movie", "count": 1},
        ],
        movie_groups=[_group("m1")],
    )

    await _scan(test_db, [server], ["Movies"])

    server.find_duplicate_movies.assert_awaited_once_with("Movies")


@pytest.mark.asyncio
async def test_run_scan_skips_library_types_it_cannot_handle(test_db):
    server = _server(
        MediaServerType.JELLYFIN,
        [{"key": "1", "title": "Music", "type": "music", "count": 1}],
    )

    totals = await _scan(test_db, [server], ["Music"])

    assert totals.sets_created == 0
    server.find_duplicate_movies.assert_not_awaited()
    server.find_duplicate_episodes.assert_not_awaited()


@pytest.mark.parametrize(
    "failure",
    [MediaServerError("unreachable"), ValueError("Failed to decrypt token")],
    ids=["media-server-error", "any-other-error"],
)
@pytest.mark.asyncio
async def test_run_scan_carries_on_when_one_server_fails(test_db, failure):
    """
    A broken server does not stop the others being scanned.

    The failure is not always a MediaServerError: a stale Plex token surfaces
    as a ValueError from the SDK layer, and that used to 500 the whole scan.
    """
    broken = AsyncMock()
    broken.type = MediaServerType.JELLYFIN
    broken.get_libraries.side_effect = failure

    working = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("ok-1")],
    )

    totals = await _scan(test_db, [broken, working], ["Movies"])

    assert totals.sets_created == 1
    assert totals.skipped == [f"Jellyfin: {failure}"]


@pytest.mark.asyncio
async def test_run_scan_drops_sets_the_server_no_longer_reports(test_db):
    """A set missing from a later scan of the same server is cleaned up."""
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("gone")],
    )

    await _scan(test_db, [server], ["Movies"])
    assert (await test_db.execute(select(DuplicateSet))).scalars().all()

    server.find_duplicate_movies.return_value = []
    totals = await _scan(test_db, [server], ["Movies"])

    assert not (await test_db.execute(select(DuplicateSet))).scalars().all()
    assert totals.sets_created == 0
    assert totals.sets_removed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "found",
    [{"a": 10, "b": 5, "c": 7}, {"a": 10, "b": 4}, {"a": 5, "b": 10}],
    ids=["a new copy", "a replaced copy", "copies that swapped names"],
)
async def test_run_scan_counts_the_sets_it_ranked_again(
    test_db: AsyncSession, found: dict[str, int]
) -> None:
    """It said "0 updated". The other set, in which nothing changed, does not count."""
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
    )
    for files in ({"a": 10, "b": 5}, found):
        changing = DuplicateGroup(
            item_id="changing",
            title="A Movie",
            files=[
                MediaMetadata(f"/m/{name}.mkv", size, inode=ord(name))
                for name, size in files.items()
            ],
        )
        server.find_duplicate_movies.return_value = [_group("unchanged"), changing]
        totals = await _scan(test_db, [server], ["Movies"])

    assert (totals.sets_created, totals.sets_updated) == (0, 1)


def _two_movie_libraries():
    server = _server(
        MediaServerType.JELLYFIN,
        [
            {"key": "1", "title": "Movies", "type": "movie", "count": 1},
            {"key": "2", "title": "4K", "type": "movie", "count": 1},
        ],
    )
    server.find_duplicate_movies.side_effect = lambda name: [
        _group("in-movies" if name == "Movies" else "in-4k")
    ]
    return server


@pytest.mark.asyncio
async def test_run_scan_keeps_the_sets_of_every_library_of_a_type(test_db):
    """One library's results say nothing about the sets of another of its type."""
    await _scan(test_db, [_two_movie_libraries()], ["Movies", "4K"])

    items = (await test_db.execute(select(DuplicateSet.item_id))).scalars().all()
    assert sorted(items) == ["in-4k", "in-movies"]


@pytest.mark.asyncio
async def test_run_scan_keeps_the_sets_of_a_library_it_could_not_read(test_db):
    """Going unreported is no sign of staleness when the library never answered."""
    server = _two_movie_libraries()
    await _scan(test_db, [server], ["Movies", "4K"])

    def unreadable_4k(name):
        if name == "4K":
            raise MediaServerError("unreachable")
        return [_group("in-movies")]

    server.find_duplicate_movies.side_effect = unreadable_4k
    totals = await _scan(test_db, [server], ["Movies", "4K"])

    items = (await test_db.execute(select(DuplicateSet.item_id))).scalars().all()
    assert sorted(items) == ["in-4k", "in-movies"]
    assert totals.skipped == ["Jellyfin '4K': unreachable"]


@pytest.mark.asyncio
async def test_run_scan_drops_the_pending_sets_of_a_server_no_longer_set_up(test_db):
    """Nothing can report on them again. History and disk-scan sets stay."""
    for server, status in (
        ("plex", DuplicateStatus.PENDING),
        ("plex", DuplicateStatus.PROCESSED),
        ("disk", DuplicateStatus.PENDING),
    ):
        test_db.add(
            DuplicateSet(
                media_server=server,
                item_id=f"{server}-{status.value}",
                title="Old",
                media_type=MediaType.MOVIE,
                status=status,
            )
        )
    await test_db.commit()

    jellyfin = _server(
        MediaServerType.JELLYFIN,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
    )
    totals = await _scan(test_db, [jellyfin], ["Movies"])

    items = (await test_db.execute(select(DuplicateSet.item_id))).scalars().all()
    assert sorted(items) == ["disk-pending", "plex-processed"]
    assert totals.sets_removed == 1


@pytest.mark.asyncio
async def test_run_scan_persists_what_it_found(test_db):
    """
    The runner commits, so a caller cannot report sets it never saved.

    Expiring the session proves the rows are in the database rather than just
    pending in this session's identity map.
    """
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("committed")],
    )

    await _scan(test_db, [server], ["Movies"])

    test_db.expire_all()
    result = await test_db.execute(select(DuplicateSet))
    assert [s.item_id for s in result.scalars().all()] == ["committed"]


@pytest.mark.asyncio
async def test_run_scan_uses_each_servers_own_selection(test_db):
    """Each server scans only what was chosen for it."""
    from app.models import Config

    plex = _server(
        MediaServerType.PLEX,
        [
            {"key": "1", "title": "Movies", "type": "movie", "count": 1},
            {"key": "2", "title": "Kids", "type": "movie", "count": 1},
        ],
        movie_groups=[_group("p1")],
    )
    jellyfin = _server(
        MediaServerType.JELLYFIN,
        [{"key": "3", "title": "Films", "type": "movie", "count": 1}],
        movie_groups=[_group("j1")],
    )

    test_db.add_all(
        [
            Config(key="plex_libraries", value="Movies"),
            Config(key="jellyfin_libraries", value="Films"),
        ]
    )
    await test_db.commit()

    with patch(
        "app.services.scan.runner.get_media_servers",
        new_callable=AsyncMock,
        return_value=[plex, jellyfin],
    ):
        await run_scan(test_db)

    plex.find_duplicate_movies.assert_awaited_once_with("Movies")
    jellyfin.find_duplicate_movies.assert_awaited_once_with("Films")


@pytest.mark.asyncio
async def test_run_scan_skips_a_server_with_nothing_selected(test_db):
    """A server the user chose no libraries for is left alone."""
    plex = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("p1")],
    )

    with patch(
        "app.services.scan.runner.get_media_servers",
        new_callable=AsyncMock,
        return_value=[plex],
    ):
        totals = await run_scan(test_db)

    assert totals.sets_created == 0
    plex.get_libraries.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_processed_item_duplicated_again_gets_a_new_set(test_db):
    """
    A processed set records a deletion. When the server reports the item with
    more than one file again, that is a new duplicate to review, not an update
    to the record, which no list or deletion would ever show.
    """
    from app.models import DuplicateStatus

    server = _server(
        MediaServerType.JELLYFIN,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("again")],
    )
    await _scan(test_db, [server], ["Movies"])
    first = (await test_db.execute(select(DuplicateSet))).scalar_one()
    first.status = DuplicateStatus.PROCESSED
    await test_db.commit()

    totals = await _scan(test_db, [server], ["Movies"])

    statuses = (await test_db.execute(select(DuplicateSet.status))).scalars().all()
    assert sorted(statuses) == [DuplicateStatus.PENDING, DuplicateStatus.PROCESSED]
    assert totals.sets_created == 1


@pytest.mark.asyncio
async def test_run_scan_refuses_a_second_scan_while_one_is_running(test_db):
    """
    A scan only commits its sets at the end, so a second one started meanwhile
    would create its own set for the first item it reaches. It is refused at once
    instead, with the reason, and touches nothing.
    """
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_the_first_scan(_db):
        entered.set()
        await release.wait()
        return []

    with patch(
        "app.services.scan.runner.get_media_servers", side_effect=hold_the_first_scan
    ):
        first = asyncio.create_task(run_scan(test_db))
        await entered.wait()

        second = await run_scan(test_db)

        release.set()
        await first

    assert second.skipped == [ALREADY_RUNNING]
    assert second.sets_created == 0
    assert second.libraries_scanned == []


@pytest.mark.asyncio
async def test_run_scan_accepts_a_new_scan_once_the_last_one_has_finished(test_db):
    """The refusal only lasts as long as the scan that caused it, failed or not."""
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("again")],
    )
    await _scan(test_db, [server], ["Movies"])

    with patch(
        "app.services.scan.runner.get_media_servers",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError):
            await run_scan(test_db)

    totals = await _scan(test_db, [server], ["Movies"])

    assert totals.skipped == []
    assert totals.libraries_scanned == ["Movies"]


async def _copy_of_set(test_db, original, status):
    """A second set for the item of ``original``, as an overlapping scan left it."""
    copy = DuplicateSet(
        media_server=original.media_server,
        item_id=original.item_id,
        title=original.title,
        media_type=original.media_type,
        status=status,
        space_to_reclaim=original.space_to_reclaim,
    )
    copy.files = [
        DuplicateFile(
            file_path=file.file_path,
            file_size=file.file_size,
            score=file.score,
            keep=file.keep,
        )
        for file in original.files
    ]
    test_db.add(copy)
    await test_db.commit()
    return copy


@pytest.mark.asyncio
async def test_run_scan_repairs_an_item_that_has_several_pending_sets(test_db):
    """
    Overlapping scans used to leave one pending set per scan for an item, and
    the lookup for "the" set then raised on every scan that followed. The oldest
    is kept and the others go, with their files.
    """
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("twice")],
    )
    await _scan(test_db, [server], ["Movies"])
    original = (
        await test_db.execute(
            select(DuplicateSet).options(selectinload(DuplicateSet.files))
        )
    ).scalar_one()
    await _copy_of_set(test_db, original, DuplicateStatus.PENDING)
    await _copy_of_set(test_db, original, DuplicateStatus.PENDING)

    totals = await _scan(test_db, [server], ["Movies"])

    remaining = (await test_db.execute(select(DuplicateSet.id))).scalars().all()
    assert remaining == [original.id]
    assert totals.sets_created == 0
    assert totals.sets_removed == 2
    files = (await test_db.execute(select(DuplicateFile.set_id))).scalars().all()
    assert set(files) == {original.id}


@pytest.mark.asyncio
async def test_run_scan_keeps_a_decided_set_beside_the_oldest(test_db):
    """A rejected set is a record of a decision, so the repair leaves it alone."""
    server = _server(
        MediaServerType.PLEX,
        [{"key": "1", "title": "Movies", "type": "movie", "count": 1}],
        movie_groups=[_group("decided")],
    )
    await _scan(test_db, [server], ["Movies"])
    original = (
        await test_db.execute(
            select(DuplicateSet).options(selectinload(DuplicateSet.files))
        )
    ).scalar_one()
    decided = await _copy_of_set(test_db, original, DuplicateStatus.REJECTED)

    totals = await _scan(test_db, [server], ["Movies"])

    remaining = (await test_db.execute(select(DuplicateSet.id))).scalars().all()
    assert sorted(remaining) == [original.id, decided.id]
    assert totals.sets_removed == 0


FIRST = {"E01": True, "double": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marks, others, third, kept",
    [
        # Nothing else has the second episode, in a new set and an earlier one
        ({}, [], None, ["E01", "double"]),
        ({"1": FIRST}, [], None, ["E01", "double"]),
        ({"1": FIRST}, ["E02"], None, ["E01"]),
        # What only one of the servers knows counts
        ({"1": FIRST}, ["E02"], [], ["E01", "double"]),
        ({"1": FIRST}, [], ["E02"], ["E01", "double"]),
        # The second episode has a set too, which deletes the other copy, keeps
        # both or keeps only the other copy
        ({"1": FIRST, "2": {"E02": 0, "double": 1}}, ["E02"], None, ["E01", "double"]),
        ({"1": FIRST, "2": {"E02": 1, "double": 1}}, ["E02"], None, ["E01", "double"]),
        ({"1": FIRST, "2": {"E02": 1, "double": 0}}, ["E02"], None, ["E01"]),
        # The other server has the other copy under an episode of its own
        (
            {"1": FIRST, "2": {"E02": 1, "double": 0}, "5": {"E02": 0, "a": 1}},
            ["E02"],
            None,
            ["E01", "double"],
        ),
        # The other copy is gone, empty, not a file, or a link to this one
        ({"1": FIRST}, ["gone"], None, ["E01", "double"]),
        ({"1": FIRST}, ["folder"], None, ["E01", "double"]),
        ({"1": FIRST}, ["empty"], None, ["E01", "double"]),
        ({"1": FIRST}, ["alias"], None, ["E01", "double"]),
        # Two such files have only each other: the better or larger one stays,
        # or the one a set keeps already
        ({"1": {"worse": 0, **FIRST}}, ["worse"], None, ["E01", "double"]),
        ({"1": {"smaller": 0, **FIRST}}, ["smaller"], None, ["E01", "double"]),
        (
            {"1": {"worse": 0, **FIRST}, "2": {"worse": 1, "double": 0}},
            ["worse"],
            None,
            ["E01", "worse"],
        ),
    ],
)
async def test_a_file_with_two_episodes_is_kept_for_either(
    test_db,
    create_duplicate_set,
    create_duplicate_file,
    tmp_path,
    marks,
    others,
    third,
    kept,
):
    """
    Deleting it as the worse copy of the first episode lost the second one.
    Plex lists it through a link here, and Jellyfin knows of a third or of none.
    """
    scores = {"E01": 4, "E02": 3, "double": 2, "link": 2, "smaller": 2, "worse": 1}
    sizes = {"smaller": 4, "worse": 9}
    for name in [*scores, "a", "b"]:
        if name != "link":
            (tmp_path / name).write_bytes(b"x")
    for name in ("link", "alias"):
        (tmp_path / name).symlink_to(tmp_path / "double")
    (tmp_path / "folder").mkdir()
    (tmp_path / "empty").touch()

    async def store(server, item_id, files, status=DuplicateStatus.PENDING):
        stored = await create_duplicate_set(
            media_server=server, item_id=item_id, media_type=MediaType.EPISODE
        )
        stored.status = status
        stored.space_to_reclaim = sum(
            sizes.get(name, 5) for name, keep in files.items() if not keep
        )
        for name, keep in files.items():
            await create_duplicate_file(
                stored.id,
                file_path=str(tmp_path / name),
                file_size=sizes.get(name, 5),
                score=scores.get(name, 1),
                keep=bool(keep),
            )

    def group(item_id, files):
        found = [
            MediaMetadata(
                str(tmp_path / name),
                sizes.get(name, 5),
                "1080p" if name == "E01" else "720p",
                inode=number,
            )
            for number, name in enumerate(files)
        ]
        return DuplicateGroup(item_id=item_id, title=item_id, files=found)

    def shared(names, more):
        return {
            str(tmp_path / name): [
                {str(tmp_path / copy) for copy in copies if copy != name}
                for copies in (["E01"], more)
            ]
            for name in names
            if more is not None
        }

    def through_link(files):
        return {"link" if name == "double" else name: files[name] for name in files}

    listed = {"1": FIRST, **marks}
    for item_id, files in marks.items():
        server = "jellyfin" if item_id == "5" else "plex"
        await store(server, item_id, through_link(files))
    if marks:
        await store("jellyfin", "1", marks["1"])
    # Two servers can still keep different copies of any other file
    ordinary = {"a": True, "b": False}
    await store("plex", "3", ordinary)
    await store("jellyfin", "3", {"a": False, "b": True})
    await store("plex", "4", FIRST, DuplicateStatus.PROCESSED)

    libraries = [{"key": "1", "title": "Shows", "type": "show", "count": 1}]
    plex = [group(i, through_link(listed[i])) for i in ("1", "2") if i in listed]
    jellyfin = [group(i, listed[i]) for i in ("1", "5") if i in listed]
    servers = [
        _server(server_type, libraries, episode_groups=[*groups, group("3", ordinary)])
        for server_type, groups in (
            (MediaServerType.PLEX, plex),
            (MediaServerType.JELLYFIN, jellyfin),
        )
    ]
    several = [name for name in others if name in ("worse", "smaller")]
    known = (shared(["link", *several], ["link", *others]), shared(["double"], third))
    for server, files in zip(servers, known):
        # An adapter knows them once it has read the library
        server.find_duplicate_episodes.side_effect = (
            lambda _, server=server, files=files: server.shared_files.update(files)
            or DEFAULT
        )
    for _ in range(2):
        await _scan(test_db, servers, ["Shows"])

        result = await test_db.execute(
            select(DuplicateSet).options(selectinload(DuplicateSet.files))
        )
        found = {}
        for stored in result.scalars():
            unwanted = [file.file_size for file in stored.files if not file.keep]
            assert stored.space_to_reclaim == sum(unwanted)
            found[stored.media_server, stored.item_id] = {
                os.path.basename(os.path.realpath(file.file_path))
                for file in stored.files
                if file.keep
            }
        assert found["plex", "1"] == found["jellyfin", "1"] == set(kept)
        if "2" in marks:
            assert found["plex", "2"] & {"double", "worse"} == set(kept) - {"E01"}
        assert (found["plex", "3"], found["jellyfin", "3"]) == ({"a"}, {"b"})
        assert found["plex", "4"] == {"E01"}


@pytest.mark.asyncio
async def test_run_scan_asks_nobody_while_a_write_is_open(test_db):
    """
    SQLite has one writer at a time, and a scan can take minutes: a deletion, or a
    save in Settings, failed meanwhile with "database is locked".
    """
    pooled = await (await test_db.connection()).get_raw_connection()
    sqlite = pooled.driver_connection
    write_open = []

    def asked(*args, **kwargs):
        write_open.append(sqlite.in_transaction)
        return DEFAULT

    async def radarr(**request):
        asked()
        movie = {"id": 1, "path": "/m", "qualityProfileId": 1}
        return httpx.Response(200, json=[movie] if request["url"] == "/movie" else {})

    test_db.add_all(
        [
            Config(key="prefer_arr_quality_profile", value="true"),
            Config(key="radarr_url", value="http://radarr:7878"),
            Config(key="radarr_api_key", value=encrypt_test_password("key")),
        ]
    )
    await test_db.commit()
    servers = [
        _server(
            server_type,
            # Two libraries over the same folder list the same items
            [
                {"key": title, "title": title, "type": "movie", "count": 1}
                for title in ("Movies", "4K")
            ],
            movie_groups=[_group("one"), _group("two"), _group("three")],
        )
        for server_type in MediaServerType
    ]
    for server in servers:
        server.get_libraries.side_effect = asked
        server.find_duplicate_movies.side_effect = asked

    with patch("httpx.AsyncClient.request", side_effect=radarr) as request:
        stored = await _scan(test_db, servers, ["Movies", "4K"])
        # Stored for good, all at once
        await test_db.rollback()
        rows = await test_db.execute(select(func.count(DuplicateSet.id)))
        assert rows.scalar() == stored.sets_created == 6
        for server in servers:
            groups = server.find_duplicate_movies.return_value
            groups[1].files[0].file_path += ".new"
            groups[2].files.pop()
            groups.pop(0)
        ranked = request.await_count
        changed = await _scan(test_db, servers, ["Movies", "4K"])

    assert (changed.sets_updated, changed.sets_removed) == (2, 4)
    assert request.await_count > ranked > 0
    assert not any(write_open)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["deletion_lock", "keep_lock"])
async def test_run_scan_waits_for_a_deletion_or_a_change_of_what_to_keep(
    test_db: AsyncSession, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """
    It would store what it read before, and a deleted duplicate came back as a new
    one. While it waits, the other has to be able to write.
    """
    lock = WatchedLock()
    assert getattr(runner, name) is getattr(pipeline, name)
    monkeypatch.setattr(runner, name, lock)
    pooled = await (await test_db.connection()).get_raw_connection()
    sqlite = pooled.driver_connection
    libraries = [{"key": "1", "title": "Movies", "type": "movie", "count": 1}]
    servers = [
        _server(server_type, libraries, movie_groups=[_group("one")])
        for server_type in MediaServerType
    ]
    held: list[bool] = []

    async with lock:
        scan = asyncio.create_task(_scan(test_db, servers, ["Movies"]))
        waited_for = asyncio.create_task(lock.waited_for.wait())
        await asyncio.wait({scan, waited_for}, return_when=asyncio.FIRST_COMPLETED)
        assert waited_for.done()
        assert runner.scan_lock.locked() and runner.deletion_lock.locked()
        servers[0].get_libraries.assert_not_awaited()
        assert not sqlite.in_transaction
        event.listen(
            test_db.sync_session, "after_commit", lambda _: held.append(lock.locked())
        )

    assert (await scan).sets_created == 2
    # Until all is stored
    assert held == [name == "deletion_lock"]
