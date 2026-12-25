"""Tests for the media server contract and its two adapters"""

import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from plexapi.exceptions import Unauthorized

from app.models import Config
from app.services.media_server import (
    MediaServerType,
    configured_types,
    get_media_servers,
)
from app.services.media_server.file_probe import (
    DEFAULT_SAMPLE_PATTERNS,
    SERVER_SAMPLE_PATTERNS,
    is_sample_file,
    probe_file,
)
from app.services.media_server.jellyfin_adapter import JellyfinAdapter
from app.services.media_server.plex_adapter import PlexAdapter
from app.services.media_server.plex_service import PlexAuthService
from app.services.setup_service import SetupService
from app.services.shared.security import pin_cache
from tests.conftest import encrypt_test_password


def test_server_patterns_do_not_discard_titles_containing_extra():
    """
    The disk scanner matches release extras, which a media server never lists.

    Applying the broad list to a server would throw away "Extraction" because
    the path contains "extra", so the two sets stay separate.
    """
    path = "/movies/Extraction (2020)/Extraction (2020) 1080p.mkv"

    assert is_sample_file(path, SERVER_SAMPLE_PATTERNS) is False
    assert is_sample_file(path, DEFAULT_SAMPLE_PATTERNS) is True
    assert is_sample_file("/movies/Thing/Thing-sample.mkv", SERVER_SAMPLE_PATTERNS)
    assert is_sample_file("", SERVER_SAMPLE_PATTERNS) is False


def test_probe_file_reports_what_the_filesystem_knows(tmp_path):
    real = tmp_path / "movie.mkv"
    real.write_bytes(b"x" * 2048)
    link = tmp_path / "movie.hardlink.mkv"
    os.link(real, link)

    probe = probe_file(str(real))
    assert (probe.exists, probe.size, probe.is_hardlink) == (True, 2048, True)
    assert probe.inode == os.stat(real).st_ino

    missing = probe_file(str(tmp_path / "gone.mkv"))
    assert (missing.exists, missing.size, missing.inode, missing.is_hardlink) == (
        False,
        0,
        None,
        False,
    )


@pytest.mark.asyncio
async def test_configured_types_follows_the_stored_credentials(test_db):
    """A server counts as configured once its credentials are present."""
    assert await configured_types(test_db) == []

    test_db.add(Config(key="plex_auth_token", value="token"))
    await test_db.commit()
    assert await configured_types(test_db) == [MediaServerType.PLEX]

    # A url on its own is not enough; Jellyfin also needs its key
    test_db.add(Config(key="jellyfin_url", value="http://jellyfin:8096"))
    await test_db.commit()
    assert await configured_types(test_db) == [MediaServerType.PLEX]

    test_db.add(Config(key="jellyfin_api_key", value="key"))
    await test_db.commit()
    assert set(await configured_types(test_db)) == {
        MediaServerType.PLEX,
        MediaServerType.JELLYFIN,
    }

    servers = await get_media_servers(test_db)
    assert {server.type for server in servers} == {
        MediaServerType.PLEX,
        MediaServerType.JELLYFIN,
    }


def _plex_media(path, size, resolution, codec="h264", width=1920, height=1080):
    part = MagicMock(file=path, size=size)
    return MagicMock(
        parts=[part],
        videoResolution=resolution,
        videoCodec=codec,
        audioCodec="aac",
        bitrate=5000,
        width=width,
        height=height,
    )


@pytest.mark.asyncio
async def test_plex_adapter_groups_multi_version_movies(test_db, tmp_path):
    """One Plex movie holding several files becomes one duplicate group."""
    good = tmp_path / "Movie 1080p.mkv"
    bad = tmp_path / "Movie 720p.mkv"
    good.write_bytes(b"g" * 100)
    bad.write_bytes(b"b" * 50)

    movie = MagicMock(title="A Movie", year=2024, ratingKey=77)
    movie.media = [
        _plex_media(str(good), 100, "1080p"),
        _plex_media(str(bad), 50, "720p", height=720, width=1280),
        _plex_media(str(tmp_path / "Movie-sample.mkv"), 1, "480p"),
    ]
    library = MagicMock()
    library.all.return_value = [movie]
    library.search.return_value = []

    adapter = PlexAdapter(test_db)
    with patch.object(adapter, "_library", return_value=library):
        groups = await adapter.find_duplicate_movies("Movies")

    assert len(groups) == 1
    group = groups[0]
    assert (group.item_id, group.title) == ("77", "A Movie")
    # the sample is left out, and the real files carry their inode
    assert [f.file_path for f in group.files] == [str(good), str(bad)]
    assert all(f.inode is not None for f in group.files)
    assert group.files[0].resolution == "1080p"


@pytest.mark.asyncio
async def test_plex_adapter_ignores_single_file_movies(test_db, tmp_path):
    """A movie with one playable file is not a duplicate."""
    only = tmp_path / "Solo.mkv"
    only.write_bytes(b"s")

    movie = MagicMock(title="Solo", year=2024, ratingKey=1)
    movie.media = [_plex_media(str(only), 1, "1080p")]
    library = MagicMock()
    library.all.return_value = [movie]
    library.search.return_value = []

    adapter = PlexAdapter(test_db)
    with patch.object(adapter, "_library", return_value=library):
        assert await adapter.find_duplicate_movies("Movies") == []


@pytest.mark.asyncio
async def test_plex_adapter_titles_episodes_with_season_and_number(test_db, tmp_path):
    first = tmp_path / "ep 1080p.mkv"
    second = tmp_path / "ep 720p.mkv"
    first.write_bytes(b"1")
    second.write_bytes(b"2")

    episode = MagicMock(
        title="Pilot",
        ratingKey=9,
        grandparentTitle="Example Show",
        seasonNumber=1,
        episodeNumber=2,
    )
    episode.media = [
        _plex_media(str(first), 1, "1080p"),
        _plex_media(str(second), 1, "720p"),
    ]
    library = MagicMock()
    library.search.return_value = [episode]

    adapter = PlexAdapter(test_db)
    with patch.object(adapter, "_library", return_value=library):
        groups = await adapter.find_duplicate_episodes("Shows")

    assert groups[0].title == "Example Show - S01E02 - Pilot"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second, copies", [(None, set()), ("E02", {"E02"}), ("E02-sample", set())]
)
async def test_plex_adapter_finds_the_other_episodes_of_a_file(test_db, second, copies):
    """Plex lists a file with two episodes under both, once it has read the disk."""

    def episode(number, *names):
        media = [_plex_media(name, 1, "720p") for name in names]
        item = MagicMock(ratingKey=number, seasonNumber=1, episodeNumber=number)
        item.media = media[:2]
        item.reload.side_effect = lambda **_: setattr(item, "media", media)
        return item

    library = MagicMock()
    library.search.return_value = [
        episode(1, "E01", "E01 480p", "E01-E02"),
        episode(2, "E01-E02", *([second] if second else [])),
    ]
    adapter = PlexAdapter(test_db)
    adapter._library = AsyncMock(return_value=library)

    await adapter.find_duplicate_episodes("Shows")

    assert list(adapter.shared_files) == ["E01-E02"]
    found = adapter.shared_files["E01-E02"]
    assert copies in found and {"E01", "E01 480p"} in found and len(found) == 2

    # What another library says of the same file comes on top
    library.search.return_value = [episode(3, "E01-E02"), episode(4, "E01-E02")]
    await adapter.find_duplicate_episodes("More shows")
    assert found[2:] == [set(), set()]


def _jellyfin_library(test_db, items, versions):
    """
    An adapter for a library of these items, and of these versions of them, with
    their files in the working directory
    """
    for item in items:
        for source in item.get("MediaSources", []):
            Path(source["Path"]).touch()
    adapter = JellyfinAdapter(test_db)
    adapter._libraries = [{"Name": "Library", "ItemId": "lib"}]
    adapter._api = MagicMock()

    def page(include_item_types, **_):
        found = [item for item in items if item["Type"] == include_item_types]
        return {"Items": found, "TotalRecordCount": len(found)}

    adapter._api.get_user_items.side_effect = page
    adapter._api.get_item.side_effect = versions.__getitem__
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second, copies", [(None, set()), ("E02", {"E02"}), ("E02-sample", set())]
)
async def test_jellyfin_adapter_finds_the_other_episodes_of_a_file(
    test_db, tmp_path, monkeypatch, second, copies
):
    """
    Jellyfin lists a file with several episodes as a version of the first one only,
    and says on that version's own item where it ends.
    """

    def item(item_id, number, *paths, series="show", season=1, **more):
        return {
            "Id": item_id,
            "Type": "Episode",
            "SeriesId": series,
            "ParentIndexNumber": season,
            "IndexNumber": number,
            "MediaSources": [
                {"Id": path if i else item_id, "Path": path, "Protocol": "File"}
                for i, path in enumerate(paths)
            ],
            **more,
        }

    items = [
        item("one", 1, "E01", "E01-E03"),
        item("three", 3, "E03"),
        item("special", None, "Special"),
        {"Id": "missing", "Type": "Episode", "IndexNumber": 2},
        item("other show", 2, "Other E02", series="other"),
        item("other season", 2, "S02E02", season=2),
        # Not a duplicate, and what it says counts for the other server's sets
        item("alone", 7, "E07-E08", IndexNumberEnd=8),
    ]
    items += [item("two", 2, second)] if second else []
    version = item("E01-E03", 1, "E01-E03", IndexNumberEnd=3)
    monkeypatch.chdir(tmp_path)
    adapter = _jellyfin_library(test_db, items, {"one": items[0], "E01-E03": version})

    await adapter.find_duplicate_episodes("Library")

    assert adapter.shared_files.pop("E07-E08") == [set(), set()]
    assert list(adapter.shared_files) == ["E01-E03"]
    found = adapter.shared_files["E01-E03"]
    assert copies in found and {"E01"} in found and {"E03"} in found and len(found) == 3


@pytest.mark.asyncio
async def test_jellyfin_adapter_asks_only_for_the_other_versions_of_episodes(
    test_db, tmp_path, monkeypatch
):
    """
    Each one is a request more, and a movie has no episodes. Right after a deletion
    Jellyfin still lists the file, and answers 404 for its item.
    """
    items = [
        {
            "Id": kind,
            "Type": kind,
            "MediaSources": [
                {"Id": name, "Path": name, "Protocol": "File"}
                for name in (kind, f"{kind} 720p", f"{kind} deleted")
            ],
        }
        for kind in ("Episode", "Movie")
    ]
    monkeypatch.chdir(tmp_path)
    adapter = _jellyfin_library(test_db, items, {"Episode 720p": items[0]})
    Path("Episode deleted").unlink()

    assert len(await adapter.find_duplicate_movies("Library")) == 1
    assert len(await adapter.find_duplicate_episodes("Library")) == 1

    adapter._api.get_item.assert_called_once_with("Episode 720p")


# Shaped after a live Jellyfin 12.4.0 response
JELLYFIN_MOVIE = {
    "Id": "edb393",
    "Name": "A Movie",
    "Type": "Movie",
    "MediaSources": [
        {
            "Path": "/media/Movies/A Movie/A Movie 1080p.mkv",
            "Protocol": "File",
            "Size": 580255636,
            "Bitrate": 831282,
            "MediaStreams": [
                {"Type": "Video", "Codec": "h264", "Width": 1920, "Height": 1080},
                {"Type": "Audio", "Codec": "aac"},
            ],
        },
        {
            "Path": "/media/Movies/A Movie/A Movie 480p.mkv",
            "Protocol": "File",
            "Size": 100,
            "Bitrate": 1000,
            "MediaStreams": [
                {"Type": "Video", "Codec": "mpeg4", "Width": 640, "Height": 480},
                {"Type": "Audio", "Codec": "mp3"},
            ],
        },
        {"Path": "/media/Movies/A Movie/A Movie-sample.mkv", "Protocol": "File"},
        {"Path": "http://jellyfin/stream", "Protocol": "Http"},
    ],
}


def test_jellyfin_adapter_maps_media_sources():
    """Each real file of an item becomes one MediaMetadata."""
    files = JellyfinAdapter._collect_files(JELLYFIN_MOVIE)

    assert [f.file_path.rsplit("/", 1)[-1] for f in files] == [
        "A Movie 1080p.mkv",
        "A Movie 480p.mkv",
    ]
    best = files[0]
    assert (best.file_size, best.bitrate) == (580255636, 831282)
    assert (best.video_codec, best.audio_codec) == ("h264", "aac")
    assert (best.width, best.height) == (1920, 1080)
    # Jellyfin reports no resolution label, so scoring derives it from height
    assert best.resolution is None


def test_jellyfin_adapter_titles_items():
    assert JellyfinAdapter._title(JELLYFIN_MOVIE) == "A Movie"

    episode = {
        "Id": "e1",
        "Type": "Episode",
        "Name": "Pilot",
        "SeriesName": "Example Show",
        "ParentIndexNumber": 1,
        "IndexNumber": 2,
    }
    assert JellyfinAdapter._title(episode) == "Example Show - S01E02 - Pilot"

    # A special with no numbering still gets a usable title
    assert (
        JellyfinAdapter._title({**episode, "ParentIndexNumber": None})
        == "Example Show - Pilot"
    )


@pytest.mark.asyncio
async def test_jellyfin_adapter_requires_an_admin_key(test_db):
    """A key without admin rights cannot list libraries, and says so."""
    adapter = JellyfinAdapter(test_db)
    adapter._api = MagicMock()
    adapter._api._get = MagicMock(return_value={"Error": "Forbidden"})

    from app.services.media_server.base import MediaServerError

    with pytest.raises(MediaServerError, match="administrator"):
        await adapter.get_libraries()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server, message",
    [
        ({"Id": "abc", "AccessToken": None}, "rejected the API key"),
        ({"Id": None, "AccessToken": "key"}, "No Jellyfin server answered"),
    ],
)
async def test_jellyfin_adapter_explains_a_failed_sign_in(test_db, server, message):
    """
    The SDK returns Unavailable for a bad key and a bad URL alike, and the next
    call failed with a bare KeyError('auth.server').
    """
    from jellyfin_apiclient_python.connection_manager import CONNECTION_STATE

    from app.services.media_server.base import MediaServerError

    with patch(
        "app.services.media_server.jellyfin_adapter.JellyfinClient"
    ) as client_class:
        client = client_class.return_value
        client.authenticate.return_value = {"State": CONNECTION_STATE.Unavailable}
        client.get_credentials.return_value = {"Servers": [server]}

        with pytest.raises(MediaServerError, match=message):
            JellyfinAdapter(test_db)._build_client("http://jellyfin:8096", "key")
        client.jellyfin.get_users.assert_not_called()


@pytest.mark.asyncio
async def test_jellyfin_adapter_reads_libraries_and_paths(test_db):
    adapter = JellyfinAdapter(test_db)
    adapter._libraries = [
        {
            "Name": "Movies",
            "CollectionType": "movies",
            "ItemId": "lib-1",
            "Locations": ["/media/movies"],
        },
        {"Name": "Music", "CollectionType": "music", "ItemId": "lib-2"},
    ]
    adapter._count_items = AsyncMock(return_value=11)

    libraries = await adapter.get_libraries()

    # Music is not something Deduparr deduplicates
    assert [lib["title"] for lib in libraries] == ["Movies"]
    assert libraries[0]["type"] == "movie"
    assert libraries[0]["count"] == 11
    assert await adapter.get_library_paths("Movies") == ["/media/movies"]


@pytest.mark.asyncio
async def test_selected_libraries_is_per_server(test_db):
    """
    Each server has its own selection, under its own key.

    Two servers can hold libraries of the same name, and a user running both
    may want only one of them scanned, so one shared list cannot express it.
    """
    from app.services.media_server import libraries_config_key, selected_libraries

    assert libraries_config_key(MediaServerType.PLEX) == "plex_libraries"
    assert libraries_config_key(MediaServerType.JELLYFIN) == "jellyfin_libraries"

    assert await selected_libraries(test_db, MediaServerType.PLEX) == []

    test_db.add_all(
        [
            Config(key="plex_libraries", value="Movies, TV Shows ,"),
            Config(key="jellyfin_libraries", value="Films"),
        ]
    )
    await test_db.commit()

    # Whitespace trimmed and empty entries dropped
    assert await selected_libraries(test_db, MediaServerType.PLEX) == [
        "Movies",
        "TV Shows",
    ]
    assert await selected_libraries(test_db, MediaServerType.JELLYFIN) == ["Films"]


@pytest.mark.asyncio
async def test_plex_adapter_builds_the_service_from_stored_credentials(test_db):
    """
    The adapter must pass the stored token to PlexService, not its session.

    PlexService takes (encrypted_token, server_name) positionally, so handing
    it the database session put an AsyncSession in the X-Plex-Token header and
    every real account failed to authenticate.
    """
    test_db.add_all(
        [
            Config(key="plex_auth_token", value="encrypted-token"),
            Config(key="plex_server_name", value="Living Room"),
        ]
    )
    await test_db.commit()

    adapter = PlexAdapter(test_db)
    service = await adapter._plex()

    assert service.encrypted_token == "encrypted-token"
    assert service.server_name == "Living Room"


@pytest.mark.asyncio
async def test_plex_adapter_reaches_plex_at_its_url_without_plex_tv(test_db):
    """
    A server URL is where Plex is reached: plex.tv is asked for no sign-in, no
    list of the account's servers and no relay, so a server it advertises at an
    address Deduparr cannot reach is still found on the LAN.
    """
    test_db.add_all(
        [
            Config(key="plex_auth_token", value=encrypt_test_password("plex-token")),
            Config(key="plex_server_name", value="Living Room"),
            Config(key="plex_server_url", value="http://192.168.1.10:32400"),
        ]
    )
    await test_db.commit()

    with (
        patch("app.services.media_server.plex_service.MyPlexAccount") as plex_tv,
        patch("app.services.media_server.plex_service.PlexServer") as server,
    ):
        server.return_value.fetchItem.return_value = MagicMock(locations=[])
        adapter = PlexAdapter(test_db)
        assert await adapter.refresh_item("12") is True
        assert await adapter.refresh_item("13") is True
        server.assert_called_once_with(
            baseurl="http://192.168.1.10:32400", token="plex-token", timeout=10
        )

        # Nor when nothing answers there, or it refuses the token
        for error in (ConnectionError, Unauthorized):
            server.side_effect = error
            assert await PlexAdapter(test_db).refresh_item("12") is False
    plex_tv.assert_not_called()


@pytest.mark.asyncio
async def test_plex_adapter_says_when_plex_is_not_configured(test_db):
    from app.services.media_server.base import MediaServerError

    with pytest.raises(MediaServerError, match="not configured"):
        await PlexAdapter(test_db)._plex()


class _Blocking(MagicMock):
    """A synchronous client: any call made of it on the event loop fails the test."""

    def __call__(self, *args, **kwargs):
        # A mock's __str__ and __iter__ are mocks too, and ask nothing of a server
        if threading.current_thread() is threading.main_thread() and not str(
            self._mock_name
        ).startswith("__"):
            pytest.fail("called on the event loop")
        return super().__call__(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask_plex",
    [
        lambda db: PlexAdapter(db).test_connection(),
        lambda db: PlexAdapter(db).get_libraries(),
        lambda db: PlexAdapter(db).find_duplicate_movies("Movies"),
        lambda db: PlexAdapter(db).find_duplicate_episodes("Shows"),
        lambda db: PlexAdapter(db).refresh_item("1"),
        lambda db: PlexAdapter(db).refresh_path("/media/movies/Movie/Movie.mkv"),
        lambda db: PlexAdapter(db).refresh_library("Movies"),
        lambda db: PlexAuthService.initiate_auth(),
        lambda db: PlexAuthService.check_auth("a-pin"),
        lambda db: PlexAuthService.get_servers("token"),
        lambda db: SetupService(db).test_plex_connection("token", "Plex"),
        lambda db: SetupService(db).get_plex_libraries("token", "Plex"),
    ],
)
async def test_a_slow_plex_never_holds_up_the_api(test_db, monkeypatch, ask_plex):
    """Docker killed the container when /health did not answer during a deletion."""
    module = "app.services.media_server.plex_service"
    server = MagicMock(product="Plex Media Server")
    server.name = "Plex"
    account = _Blocking()
    account.return_value.resources.return_value = [server]
    monkeypatch.setattr(f"{module}.MyPlexAccount", account)
    for method in ("get", "post"):
        monkeypatch.setattr(
            f"{module}.requests.{method}", _Blocking(return_value=MagicMock())
        )
    pin_cache.set("a-pin", {"client_id": "client"})
    test_db.add_all(
        [
            Config(key="plex_auth_token", value="token"),
            Config(key="plex_server_name", value="Plex"),
        ]
    )
    await test_db.commit()

    await ask_plex(test_db)
