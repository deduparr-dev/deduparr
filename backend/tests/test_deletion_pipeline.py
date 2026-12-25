"""
Tests for deletion pipeline
"""

import errno
import os
import shutil
from itertools import zip_longest
from pathlib import Path

import httpx
import pytest
from unittest.mock import MagicMock, AsyncMock, call, patch

from app.core.config import settings
from app.services.deletion.pipeline import DeletionPipeline
from app.services.download.qbittorrent_service import TorrentMatch
from jellyfin_apiclient_python.connection_manager import CONNECTION_STATE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.models import DuplicateSet, DuplicateFile, DeletionHistory
from app.models.duplicate import MediaType, DuplicateStatus
from app.models.config import Config
from app.services.arr.client import ArrConnectionError
from app.services.media_server import MediaServerError, MediaServerType
from tests.conftest import encrypt_test_password


@pytest.fixture
async def deletion_pipeline(test_db, setup_configs):
    """Create deletion pipeline instance with configs already set up"""
    return DeletionPipeline(test_db, dry_run=False)


@pytest.fixture
async def setup_configs(test_db):
    """Setup required configuration"""
    configs = [
        Config(key="qbittorrent_url", value="http://localhost:8080"),
        Config(key="qbittorrent_username", value="admin"),
        Config(key="qbittorrent_password", value=encrypt_test_password("adminpass")),
        Config(key="radarr_url", value="http://localhost:7878"),
        Config(key="radarr_api_key", value="radarr_key"),
        Config(key="sonarr_url", value="http://localhost:8989"),
        Config(key="sonarr_api_key", value="sonarr_key"),
        Config(key="plex_auth_token", value=encrypt_test_password("test_plex_token")),
        Config(key="plex_server_name", value="Test Server"),
        Config(key="plex_library_name", value="Movies"),
    ]
    test_db.add_all(configs)
    await test_db.commit()


@pytest.fixture
async def movie_duplicate_file(test_db):
    """Create a movie duplicate file for testing"""
    dup_set = DuplicateSet(
        item_id="movie123",
        title="Test Movie",
        media_type=MediaType.MOVIE,
        status=DuplicateStatus.APPROVED,
    )
    test_db.add(dup_set)
    await test_db.flush()

    # Create a kept file (better quality)
    kept_file = DuplicateFile(
        set_id=dup_set.id,
        file_path="/media/movies/Test Movie 1080p.mkv",
        file_size=2000000000,
        score=100,
        keep=True,
    )
    test_db.add(kept_file)

    # Create the file to delete (lower quality)
    dup_file = DuplicateFile(
        set_id=dup_set.id,
        file_path="/media/movies/Test Movie.mkv",
        file_size=1000000000,
        score=50,
        keep=False,
    )
    test_db.add(dup_file)
    await test_db.commit()
    return dup_file


@pytest.fixture
async def episode_duplicate_file(test_db):
    """Create an episode duplicate file for testing"""
    dup_set = DuplicateSet(
        item_id="episode123",
        title="Test Episode",
        media_type=MediaType.EPISODE,
        status=DuplicateStatus.APPROVED,
    )
    test_db.add(dup_set)
    await test_db.flush()

    # Create a kept file (better quality)
    kept_file = DuplicateFile(
        set_id=dup_set.id,
        file_path="/media/tv/Test Series/S01E01 1080p.mkv",
        file_size=1000000000,
        score=100,
        keep=True,
    )
    test_db.add(kept_file)

    # Create the file to delete (lower quality)
    dup_file = DuplicateFile(
        set_id=dup_set.id,
        file_path="/media/tv/Test Series/S01E01.mkv",
        file_size=500000000,
        score=30,
        keep=False,
    )
    test_db.add(dup_file)
    await test_db.commit()
    return dup_file


@pytest.mark.asyncio
async def test_delete_file_not_found(deletion_pipeline, test_db, setup_configs):
    """Test deletion when file doesn't exist"""
    with pytest.raises(ValueError, match="DuplicateFile .* not found"):
        await deletion_pipeline.delete_file(99999)


@pytest.mark.asyncio
async def test_delete_file_already_deleted(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """A file an earlier deletion removed is not deleted twice"""
    history = DeletionHistory(
        duplicate_file_id=movie_duplicate_file.id, deleted_from_disk=True
    )
    test_db.add(history)
    await test_db.commit()

    with pytest.raises(ValueError, match="Deletion already in progress"):
        await deletion_pipeline.delete_file(movie_duplicate_file.id)


@pytest.mark.asyncio
async def test_delete_movie_full_pipeline_success(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """Test successful full deletion pipeline for movie"""
    file_path = movie_duplicate_file.file_path

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch("app.services.arr.radarr_service.RadarrClient") as mock_radarr,
        patch(
            "app.services.arr.radarr_service.RadarrService.rescan_movie",
            new_callable=AsyncMock,
        ) as mock_rescan_movie,
        patch(
            "app.services.deletion.pipeline.get_media_server",
            new_callable=AsyncMock,
        ) as mock_plex_class,
        patch("os.path.exists") as mock_exists,
        patch("os.remove") as mock_remove,
        patch("os.listdir") as mock_listdir,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance

        # Mock TWO torrents (safety check requires >1 torrent)
        mock_item = MagicMock()
        mock_item.hash = "abc123"
        mock_item.name = "Test Movie"
        mock_item.save_path = "/media/movies"
        mock_file = MagicMock()
        mock_file.name = "Test Movie.mkv"

        # Second torrent (the one we're keeping)
        mock_item2 = MagicMock()
        mock_item2.hash = "def456"
        mock_item2.name = "Test Movie"
        mock_item2.save_path = "/media/movies"
        mock_file2 = MagicMock()
        mock_file2.name = "Test Movie.mkv"

        mock_qbit_instance.torrents_info.return_value = [mock_item, mock_item2]
        # Need 4 calls: 2 for checking deleted file (one per torrent) + 2 for checking kept file (one per torrent)
        mock_qbit_instance.torrents_files.side_effect = [
            [mock_file],  # First torrent, checking deleted file
            [mock_file2],  # Second torrent, checking deleted file
            [],  # First torrent, checking kept file (no match)
            [
                mock_file2
            ],  # Second torrent, checking kept file (match - this is the one we're keeping)
        ]

        mock_radarr_instance = AsyncMock()
        mock_radarr.return_value = mock_radarr_instance
        mock_radarr_instance.get_movie = AsyncMock(
            return_value=[
                {
                    "id": 1,
                    "title": "Test Movie",
                    "movieFile": {"id": 10, "path": file_path},
                }
            ]
        )
        mock_radarr_instance.delete_movie_file = AsyncMock()
        mock_radarr_instance.post_command = AsyncMock(
            return_value={"id": 1, "status": "queued"}
        )
        # rescan_movie is patched directly on RadarrService class
        mock_rescan_movie.return_value = True

        # qBittorrent deleted the file along with its data, so the path is
        # gone. Returning True here would describe a file that was deleted and
        # is still present, which is what the fallback stage exists to clean up.
        mock_exists.side_effect = lambda path: "Test Movie.mkv" not in str(path)
        mock_listdir.return_value = []  # No associated files

        mock_plex_instance = AsyncMock()
        mock_plex_class.return_value = mock_plex_instance
        # New behavior: refresh_item targets the specific Plex item, fallback to refresh_library if it fails
        mock_plex_instance.refresh_item.return_value = True

        history = await deletion_pipeline.delete_file(movie_duplicate_file.id)

        assert history.deleted_from_qbit is True
        assert history.deleted_from_arr is True
        assert history.deleted_from_disk is True
        assert history.media_server_refreshed is True
        assert history.error is None
        assert history.is_complete is True
        assert history.arr_type == "radarr"
        assert history.qbit_torrent_hash == "abc123"

        # Verify deletion pipeline stages executed in correct order
        # Stage 1: *arr deletion (deletes file from disk)
        mock_radarr_instance.delete_movie_file.assert_called_once_with(10)

        # Stage 2: qBittorrent removal (deletes any remaining files)
        mock_qbit_instance.torrents_delete.assert_called_once_with(
            delete_files=True, torrent_hashes="abc123"
        )

        # Stage 3, the *arr rescan, runs once per set in delete_set
        mock_rescan_movie.assert_not_called()

        # Stage 4: Disk cleanup is skipped when qBit already deleted files
        # (os.remove should NOT be called)
        mock_remove.assert_not_called()

        # Stage 5: Targeted Plex refresh
        mock_plex_instance.refresh_item.assert_called_once()


@pytest.mark.asyncio
async def test_delete_episode_full_pipeline_success(
    deletion_pipeline, test_db, setup_configs, episode_duplicate_file
):
    """Test successful full deletion pipeline for episode"""
    file_path = episode_duplicate_file.file_path

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch(
            "app.services.arr.sonarr_service.SonarrService.find_episode_by_file_path",
            new_callable=AsyncMock,
        ) as mock_find_episode,
        patch(
            "app.services.arr.sonarr_service.SonarrService.delete_episode_file",
            new_callable=AsyncMock,
        ) as mock_delete_episode_file,
        patch(
            "app.services.arr.sonarr_service.SonarrService.rescan_series",
            new_callable=AsyncMock,
        ) as mock_rescan_series,
        patch(
            "app.services.deletion.pipeline.get_media_server",
            new_callable=AsyncMock,
        ) as mock_plex_class,
        patch("os.path.exists") as mock_exists,
        patch("os.remove") as mock_remove,
        patch("os.listdir") as mock_listdir,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.return_value = []

        # Mock find_episode to return episode data with episodeFile
        mock_find_episode.return_value = {
            "id": 10,
            "title": "Test Episode",
            "seriesId": 1,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "episodeFile": {"id": 100, "path": file_path},
        }
        # Mock the deletion method
        mock_delete_episode_file.return_value = None
        # Mock rescan
        mock_rescan_series.return_value = True

        # As above: qBittorrent removed the file with its data
        mock_exists.side_effect = lambda path: "S01E01.mkv" not in str(path)
        mock_listdir.return_value = []  # No associated files

        mock_plex_instance = AsyncMock()
        mock_plex_class.return_value = mock_plex_instance
        mock_plex_instance.refresh_library.return_value = True

        history = await deletion_pipeline.delete_file(episode_duplicate_file.id)

        assert history.deleted_from_qbit is True
        assert history.deleted_from_arr is True
        assert history.deleted_from_disk is True
        assert history.media_server_refreshed is True
        assert history.error is None
        assert history.is_complete is True
        assert history.arr_type == "sonarr"

        # Verify deletion pipeline stages executed in correct order
        # Stage 1: *arr deletion (deletes file from disk)
        mock_delete_episode_file.assert_called_once_with(1, 100)

        # Stage 2: qBittorrent removal would be here but torrents_info returned []
        # so qBit stage is skipped

        # Stage 3, the *arr rescan, runs once per set in delete_set
        mock_rescan_series.assert_not_called()

        # Stage 4: Disk cleanup - file already deleted by *arr
        mock_remove.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_not_on_disk(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """Test deletion when file doesn't exist on disk"""
    file_path = movie_duplicate_file.file_path

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch("app.services.arr.radarr_service.RadarrClient") as mock_radarr,
        patch(
            "app.services.deletion.pipeline.get_media_server",
            new_callable=AsyncMock,
        ) as mock_plex_class,
        patch("os.path.exists") as mock_exists,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.return_value = []

        mock_radarr_instance = AsyncMock()
        mock_radarr.return_value = mock_radarr_instance
        mock_radarr_instance.get_movie = AsyncMock(
            return_value=[
                {
                    "id": 1,
                    "title": "Test Movie",
                    "movieFile": {"id": 10, "path": file_path},
                }
            ]
        )
        mock_radarr_instance.delete_movie_file = AsyncMock()

        mock_exists.return_value = False

        mock_plex_instance = AsyncMock()
        mock_plex_class.return_value = mock_plex_instance
        mock_plex_instance.refresh_library.return_value = True

        history = await deletion_pipeline.delete_file(movie_duplicate_file.id)

        assert history.deleted_from_disk is True
        assert history.is_complete is True


@pytest.mark.asyncio
async def test_delete_file_qbit_failure(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """Test rollback when qBittorrent deletion fails - history should be cleaned up"""
    file_id = movie_duplicate_file.id

    with (
        patch(
            "app.services.arr.radarr_service.RadarrService.find_movie_by_file_path",
            new_callable=AsyncMock,
        ) as mock_find,
        patch(
            "app.services.arr.radarr_service.RadarrService.delete_movie_file",
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            "app.services.arr.radarr_service.RadarrService.rescan_movie",
            new_callable=AsyncMock,
        ),
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
    ):
        # Setup Radarr service mocks to allow pipeline to reach qBit stage
        mock_find.return_value = (1, 10)  # (movie_id, file_id)
        mock_delete.return_value = True

        # Setup qBit to fail
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.side_effect = Exception(
            "qBit connection failed"
        )

        with pytest.raises(Exception, match="qBit connection failed"):
            await deletion_pipeline.delete_file(file_id)

        from sqlalchemy import select

        # History should be deleted during rollback since no destructive operations occurred
        result = await test_db.execute(
            select(DeletionHistory).where(DeletionHistory.duplicate_file_id == file_id)
        )
        history = result.scalar_one_or_none()
        assert history is None  # Should be cleaned up


@pytest.mark.asyncio
async def test_delete_file_arr_failure(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """Test rollback when Radarr deletion fails - history cleaned up when no item found"""
    file_id = movie_duplicate_file.id

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch("app.services.arr.radarr_service.RadarrClient") as mock_radarr,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.return_value = []  # No item found

        mock_radarr_instance = AsyncMock()
        mock_radarr.return_value = mock_radarr_instance
        mock_radarr_instance.get_movie = AsyncMock(
            side_effect=Exception("Radarr connection failed")
        )

        with pytest.raises(Exception, match="Radarr connection failed"):
            await deletion_pipeline.delete_file(file_id)

        from sqlalchemy import select

        # History should be deleted during rollback since:
        # - qBit found no item (item_hash=None, so no actual removal occurred)
        # - Radarr failed before removal
        # - No destructive operations occurred
        result = await test_db.execute(
            select(DeletionHistory).where(DeletionHistory.duplicate_file_id == file_id)
        )
        history = result.scalar_one_or_none()
        assert history is None  # Should be cleaned up


@pytest.mark.asyncio
async def test_delete_file_disk_failure(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """Test rollback when disk deletion fails"""
    file_id = movie_duplicate_file.id
    file_path = movie_duplicate_file.file_path

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch("app.services.arr.radarr_service.RadarrClient") as mock_radarr,
        patch(
            "app.services.deletion.pipeline.get_media_server",
            new_callable=AsyncMock,
        ) as mock_plex_class,
        patch("os.path.exists") as mock_exists,
        patch("os.remove") as mock_remove,
        patch("os.listdir") as mock_listdir,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.return_value = []

        mock_radarr_instance = AsyncMock()
        mock_radarr.return_value = mock_radarr_instance
        mock_radarr_instance.get_movie = AsyncMock(
            return_value=[
                {
                    "id": 1,
                    "title": "Test Movie",
                    "movieFile": {"id": 10, "path": file_path},
                }
            ]
        )
        mock_radarr_instance.delete_movie_file = AsyncMock()

        mock_plex_instance = AsyncMock()
        mock_plex_class.return_value = mock_plex_instance
        mock_plex_instance.refresh_item.return_value = True

        mock_exists.return_value = True
        mock_listdir.return_value = []  # No associated files
        mock_remove.side_effect = PermissionError("Permission denied")

        # New behavior: PermissionError on disk deletion is handled gracefully
        # (readonly filesystems are OK since Radarr/Sonarr handle deletion)
        history = await deletion_pipeline.delete_file(file_id)

        # Verify deletion marked as successful despite readonly filesystem
        assert history.deleted_from_qbit is True
        assert history.deleted_from_arr is True
        assert history.deleted_from_disk is True  # Marked as success
        assert history.error is None  # No error recorded
        assert history.is_complete is True


@pytest.mark.asyncio
async def test_delete_file_plex_failure(
    deletion_pipeline, test_db, setup_configs, movie_duplicate_file
):
    """A refresh failure after the file is gone is recorded, not raised"""
    file_id = movie_duplicate_file.id
    file_path = movie_duplicate_file.file_path

    with (
        patch("app.services.download.qbittorrent_service.Client") as mock_qbit,
        patch("app.services.arr.radarr_service.RadarrClient") as mock_radarr,
        patch(
            "app.services.deletion.pipeline.get_media_server",
            new_callable=AsyncMock,
        ) as mock_plex_class,
        patch("os.path.exists") as mock_exists,
        patch("os.remove"),
        patch("os.listdir") as mock_listdir,
    ):
        mock_qbit_instance = MagicMock()
        mock_qbit.return_value = mock_qbit_instance
        mock_qbit_instance.torrents_info.return_value = []

        mock_radarr_instance = AsyncMock()
        mock_radarr.return_value = mock_radarr_instance
        mock_radarr_instance.get_movie = AsyncMock(
            return_value=[
                {
                    "id": 1,
                    "title": "Test Movie",
                    "movieFile": {"id": 10, "path": file_path},
                }
            ]
        )
        mock_radarr_instance.delete_movie_file = AsyncMock()

        mock_exists.return_value = True
        mock_listdir.return_value = []  # No associated files

        mock_plex_instance = AsyncMock()
        mock_plex_class.return_value = mock_plex_instance
        # Both targeted and library refresh fail by raising exception
        mock_plex_instance.refresh_item.side_effect = Exception(
            "Plex connection failed"
        )

        history = await deletion_pipeline.delete_file(file_id)

        assert "Plex connection failed" in history.error
        assert history.deleted_from_qbit is True
        assert history.deleted_from_arr is True
        assert history.deleted_from_disk is True
        assert history.media_server_refreshed is False


@pytest.mark.asyncio
async def test_protected_files_not_deleted(deletion_pipeline, test_db, setup_configs):
    """
    Test that files marked keep=True are NOT deleted during cleanup

    Regression test for bug where deletion pipeline would search for
    files with the same name and delete ALL of them, including the
    file we wanted to keep.
    """
    import tempfile
    from pathlib import Path

    # Create a duplicate set with real temp files
    dup_set = DuplicateSet(
        item_id="movie999",
        title="Sonic the Hedgehog 2",
        media_type=MediaType.MOVIE,
        status=DuplicateStatus.APPROVED,
    )
    test_db.add(dup_set)
    await test_db.flush()

    # Create temp directories to simulate the structure
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create the "keep" file in organized folder
        keep_dir = Path(tmpdir) / "Sonic the Hedgehog 2 (2022)"
        keep_dir.mkdir()
        keep_file_path = keep_dir / "Sonic.the.Hedgehog.2.2022.mkv"
        keep_file_path.write_text("keep this file")

        # Create the "delete" file in release folder
        delete_dir = Path(tmpdir) / "Sonic.the.Hedgehog.2.2022.Release"
        delete_dir.mkdir()
        delete_file_path = delete_dir / "Sonic.the.Hedgehog.2.2022.mkv"
        delete_file_path.write_text("delete this file")

        # Create kept file record
        kept_file = DuplicateFile(
            set_id=dup_set.id,
            file_path=str(keep_file_path),
            file_size=14,
            score=100,
            keep=True,
        )
        test_db.add(kept_file)

        # Create the file to delete
        dup_file = DuplicateFile(
            set_id=dup_set.id,
            file_path=str(delete_file_path),
            file_size=16,
            score=50,
            keep=False,
        )
        test_db.add(dup_file)
        await test_db.commit()

        # Mock services to simulate orphaned file case (not found in qBit/Radarr)
        # Also mock Plex service creation
        mock_plex = AsyncMock()
        mock_plex.refresh_item.return_value = True

        with (
            patch.object(
                deletion_pipeline.qbit_service,
                "find_item_by_file_path",
                return_value=None,
            ),
            patch.object(
                deletion_pipeline.radarr_service,
                "find_movie_by_file_path",
                return_value=None,
            ),
            patch(
                "app.services.deletion.pipeline.get_media_server",
                new_callable=AsyncMock,
                return_value=mock_plex,
            ),
        ):
            # Execute deletion
            await deletion_pipeline.delete_file(dup_file.id)

            # CRITICAL: The kept file should still exist
            assert (
                keep_file_path.exists()
            ), "PROTECTED FILE WAS DELETED! This is the bug we're testing for."
            assert keep_file_path.read_text() == "keep this file"

            # The deleted file should be gone
            assert not delete_file_path.exists(), "File to delete should be removed"


@pytest.mark.asyncio
async def test_disk_stage_removes_a_file_an_earlier_stage_only_claimed_to_delete(
    test_db, tmp_path
):
    """An earlier stage reporting the file deleted does not stop its removal."""
    leftover = tmp_path / "Still Here.mkv"
    leftover.write_bytes(b"x" * 1024)

    history = DeletionHistory(duplicate_file_id=1, deleted_from_disk=True)
    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(leftover), history, True
    )

    assert not leftover.exists()
    assert history.deleted_from_disk is True


@pytest.mark.asyncio
async def test_disk_stage_cleans_up_beside_a_file_the_arr_removed(test_db, tmp_path):
    """The *arr removes the file only: what it leaves behind goes here."""
    movie_dir = tmp_path / "media" / "Movies" / "Avatar (2009)"
    movie_dir.mkdir(parents=True)
    leftovers = [movie_dir / "Avatar.nfo", movie_dir / "Avatar.srt"]
    for path in leftovers:
        path.write_text("x")
    unrelated = movie_dir / "poster.jpg"
    unrelated.write_text("x")

    history = DeletionHistory(duplicate_file_id=1, deleted_from_arr=True)
    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(movie_dir / "Avatar.mkv"), history, True
    )

    assert not any(path.exists() for path in leftovers)
    assert unrelated.exists()
    assert history.deleted_from_disk is True


@pytest.mark.asyncio
async def test_disk_stage_never_touches_a_same_named_file_elsewhere(test_db, tmp_path):
    """Another show's S01E01.mkv is not a leftover of this one's."""
    show_a = tmp_path / "tv" / "Show A" / "Season 1"
    show_b = tmp_path / "tv" / "Show B" / "Season 1"
    show_a.mkdir(parents=True)
    show_b.mkdir(parents=True)
    other_show = show_b / "S01E01.mkv"
    other_show.write_bytes(b"x" * 1024)

    # Sonarr has already removed Show A's copy
    pipeline = DeletionPipeline(test_db, dry_run=False)
    gone = str(show_a / "S01E01.mkv")
    history = DeletionHistory(duplicate_file_id=1, deleted_from_arr=True)
    await pipeline._stage_disk_removal(gone, history, False)

    assert other_show.exists()


@pytest.mark.asyncio
async def test_disk_stage_leaves_the_kept_version_and_its_files(test_db, tmp_path):
    """
    Only files named after the deleted video go with it.

    The kept version and an extra both start with the deleted file's name,
    which used to be enough to delete them.
    """
    movie = tmp_path / "movies" / "Movie (2020)"
    movie.mkdir(parents=True)
    unwanted = movie / "Movie (2020).mkv"
    its_files = [
        movie / "Movie (2020).nfo",
        movie / "Movie (2020).en.srt",
        movie / "Movie (2020)-poster.jpg",
    ]
    others = [
        movie / "Movie (2020) - 1080p.mkv",
        movie / "Movie (2020) - 1080p.en.srt",
        movie / "Movie (2020)-trailer.mkv",
        movie / "poster.jpg",
    ]
    for path in [unwanted, *its_files, *others]:
        path.write_text("x")

    history = DeletionHistory(duplicate_file_id=1)
    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(unwanted), history, True
    )

    assert not unwanted.exists()
    assert not any(path.exists() for path in its_files)
    assert all(path.exists() for path in others)
    assert history.deleted_from_disk is True


@pytest.mark.asyncio
async def test_disk_stage_keeps_folders_another_video_still_uses(test_db, tmp_path):
    """Deleting one episode leaves the season's Subs folder to the others."""
    season = tmp_path / "tv" / "Show" / "Season 1"
    (season / "Subs").mkdir(parents=True)
    subtitles = season / "Subs" / "Show - S01E02.en.srt"
    subtitles.write_text("x")
    unwanted = season / "Show - S01E01 - 720p.mkv"
    for path in [unwanted, season / "Show - S01E01 - 1080p.mkv"]:
        path.write_text("x")

    history = DeletionHistory(duplicate_file_id=1)
    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(unwanted), history, True
    )

    assert not unwanted.exists()
    assert subtitles.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_disk_stage_removes_a_release_folder_with_its_last_video(
    test_db, tmp_path, dry_run
):
    """A release folder goes with its only video, unless this is a dry run."""
    library = tmp_path / "movies"
    release = library / "Movie.2020.720p"
    (release / "Sample").mkdir(parents=True)
    (release / "Sample" / "movie-sample.mkv").write_text("x")
    video = release / "Movie.2020.720p.mkv"
    video.write_text("x")
    (release / "Movie.2020.720p.nfo").write_text("x")
    (library / "Other (2021)").mkdir()

    history = DeletionHistory(duplicate_file_id=1)
    await DeletionPipeline(test_db, dry_run=dry_run)._stage_disk_removal(
        str(video), history, True, [str(library)]
    )

    assert release.exists() is dry_run
    assert video.exists() is dry_run
    assert (library / "Other (2021)").exists()
    assert history.deleted_from_disk is True


@pytest.mark.asyncio
async def test_disk_stage_does_not_read_a_linked_release_folder(
    test_db, tmp_path, monkeypatch
):
    """It stays, and can lead to an archive of any size."""
    video = tmp_path / "movies" / "Film" / "Film.mkv"
    archive, extras = tmp_path / "archive", video.with_name("Extras")
    for folder in (video.parent, archive):
        folder.mkdir(parents=True)
    video.touch()
    extras.symlink_to(archive)
    scandir = MagicMock(wraps=os.scandir)
    monkeypatch.setattr(os, "scandir", scandir)

    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(video), DeletionHistory(duplicate_file_id=1), True, [str(tmp_path)]
    )

    assert not video.exists()
    assert call(str(extras)) not in scandir.call_args_list


@pytest.mark.asyncio
async def test_disk_stage_reports_a_file_it_could_not_delete(
    test_db, tmp_path, monkeypatch
):
    """A read-only mount leaves the file in place, and the deletion says so."""
    video = tmp_path / "Movie.mkv"
    video.write_text("x")

    def read_only(path):
        raise OSError(errno.EROFS, "Read-only file system", path)

    monkeypatch.setattr(os, "remove", read_only)
    history = DeletionHistory(duplicate_file_id=1)
    await DeletionPipeline(test_db, dry_run=False)._stage_disk_removal(
        str(video), history, True
    )

    assert video.exists()
    assert history.deleted_from_disk is False
    assert "Read-only file system" in history.error


@pytest.mark.asyncio
async def test_qbit_stage_leaves_a_torrent_that_holds_other_videos(
    test_db, create_duplicate_set, create_duplicate_file
):
    """Removing a season pack with its data would take the other episodes too."""
    dup_set = await create_duplicate_set(media_type=MediaType.EPISODE)
    unwanted = await create_duplicate_file(dup_set.id, keep=False)
    kept = await create_duplicate_file(dup_set.id, keep=True)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.qbit_service = AsyncMock()
    pipeline.qbit_service.find_item_by_file_path.side_effect = [
        TorrentMatch(hash="pack", count=1, holds_other_videos=True),
        None,  # the kept file has no torrent of its own
    ]
    history = DeletionHistory(duplicate_file_id=unwanted.id)

    assert await pipeline._stage_qbittorrent_removal(unwanted, history, [kept]) is None
    pipeline.qbit_service.remove_item.assert_not_awaited()
    assert history.deleted_from_qbit is True


@pytest.mark.asyncio
async def test_qbit_stage_removes_the_torrent_when_the_kept_file_has_its_own(
    test_db, create_duplicate_set, create_duplicate_file
):
    """The kept file's torrent seeds on; the unwanted one's data would stay forever."""
    dup_set = await create_duplicate_set(media_type=MediaType.MOVIE)
    unwanted = await create_duplicate_file(dup_set.id, keep=False)
    kept = await create_duplicate_file(dup_set.id, keep=True)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.qbit_service = AsyncMock()
    pipeline.qbit_service.find_item_by_file_path.side_effect = [
        TorrentMatch(hash="unwanted", count=1, holds_other_videos=False),
        TorrentMatch(hash="kept", count=1, holds_other_videos=False),
    ]
    history = DeletionHistory(duplicate_file_id=unwanted.id)

    assert (
        await pipeline._stage_qbittorrent_removal(unwanted, history, [kept])
        == "unwanted"
    )
    pipeline.qbit_service.remove_item.assert_awaited_once_with(
        "unwanted", delete_files=True
    )


@pytest.mark.asyncio
async def test_qbit_stage_leaves_the_torrent_of_the_kept_file(
    test_db, create_duplicate_set, create_duplicate_file
):
    """A copy of the same name and size matches the kept file's torrent too."""
    dup_set = await create_duplicate_set(media_type=MediaType.MOVIE)
    unwanted = await create_duplicate_file(dup_set.id, keep=False)
    kept = await create_duplicate_file(dup_set.id, keep=True)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.qbit_service = AsyncMock()
    pipeline.qbit_service.find_item_by_file_path.return_value = TorrentMatch(
        hash="kept",
        count=1,
        holds_other_videos=False,
        files=((kept.file_path, kept.file_size),),
    )
    history = DeletionHistory(duplicate_file_id=unwanted.id)

    assert await pipeline._stage_qbittorrent_removal(unwanted, history, [kept]) is None
    pipeline.qbit_service.remove_item.assert_not_awaited()
    assert history.deleted_from_qbit is True


async def _with_files(test_db, set_id: int) -> DuplicateSet:
    return (
        await test_db.execute(
            select(DuplicateSet)
            .options(selectinload(DuplicateSet.files))
            .where(DuplicateSet.id == set_id)
        )
    ).scalar_one()


async def _set_on_disk(create_set, create_file, folder, **kwargs) -> DuplicateSet:
    """A set of two files that exist, one of them kept"""
    dup_set = await create_set(**kwargs)
    for name in ("keep", "drop"):
        path = folder / f"{name}-{dup_set.id}.mkv"
        path.write_bytes(b"x")
        await create_file(
            dup_set.id, file_path=str(path), file_size=1, keep=name == "keep"
        )
    return dup_set


@pytest.mark.asyncio
async def test_delete_set_deletes_nothing_once_its_kept_file_is_gone(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path
):
    """
    Plex and Jellyfin list the same files as two sets, which can keep different
    copies. Deleting through the first took the second's kept file: going on
    would delete the last copy of the title.
    """
    gone, last = tmp_path / "2160p.mkv", tmp_path / "1080p.mkv"
    last.write_bytes(b"l" * 10)

    dup_set = await create_duplicate_set(media_server="disk")
    await create_duplicate_file(
        dup_set.id, file_path=str(gone), file_size=20, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(last), file_size=10)

    dup_set = await _with_files(test_db, dup_set.id)
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert last.exists()
    assert outcome.files_deleted == 0
    assert "a file to keep is not on disk" in outcome.errors[0]
    assert dup_set.status == DuplicateStatus.PENDING


@pytest.fixture
def set_of(create_duplicate_set, create_duplicate_file):
    """A set of files that exist, each marked Keep or not"""

    async def _create(files: dict[Path, bool], sizes: tuple[int, ...] = ()) -> int:
        dup_set = await create_duplicate_set(media_server="disk")
        for (path, keep), size in zip_longest(files.items(), sizes):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size if size else os.fsencode(path))
            await create_duplicate_file(
                dup_set.id,
                file_path=str(path),
                file_size=path.stat().st_size,
                keep=keep,
            )
        return dup_set.id

    return _create


@pytest.fixture
def linked(tmp_path: Path) -> Path:
    """A library folder that is reached through a link"""
    (tmp_path / "disk").mkdir()
    (tmp_path / "library").symlink_to("disk")
    return tmp_path / "library"


@pytest.fixture
def seeding(test_db: AsyncSession, tmp_path: Path):
    """qBittorrent's client, with a torrent of these files and their sizes"""
    password = encrypt_test_password("adminpass")
    for key, value in (("url", "http://q"), ("username", "a"), ("password", password)):
        test_db.add(Config(key=f"qbittorrent_{key}", value=value))

    with patch("app.services.download.qbittorrent_service.Client") as client_class:
        client = client_class.return_value

        def _seed(files: dict[str, int]) -> MagicMock:
            seeded = [MagicMock(size=size) for size in files.values()]
            for file, name in zip(seeded, files):
                file.name = name
            client.torrents_files.return_value = seeded
            client.torrents_info.return_value = [
                MagicMock(hash="torrent", save_path=str(tmp_path / "dl"))
            ]
            return client

        yield _seed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, moved_to, link, has_subtitles",
    [
        ("Film.divx", "disk2/Film.divx", os.symlink, True),
        ("disk2/Film.divx", "Film-1", os.symlink, False),
        ("disk2/Film.divx", "Extras/link/Film.divx", os.symlink, False),
        ("Extras/link/Film.divx", "disk2/Film.divx", os.symlink, False),
        ("link/Film.divx", "disk2/Film.divx", os.symlink, False),
        # A hardlink stands for a second mount of a folder in Extras
        ("disk2/Film.divx", "Extras/Film.divx", os.link, False),
    ],
)
async def test_delete_set_leaves_a_kept_link_and_its_file(
    test_db: AsyncSession, set_of, linked: Path, path, moved_to, link, has_subtitles
) -> None:
    """Neither looks like a video to is_video_file()."""
    unwanted, kept, subtitles = (linked / n for n in ("Film.mkv", path, "Film.srt"))
    subtitles.write_text("x")
    best, moved = linked / "4K" / "Film.mkv", linked / moved_to
    for folder in ("Extras", "Show", "disk2"):
        (linked / folder).mkdir()
    (linked / "Extras" / "link").symlink_to("../Show")
    (linked / "Show" / "HD").mkdir()
    (linked / "link").symlink_to("Extras/link/HD")
    set_id = await set_of({best: True, kept: True, unwanted: False})
    kept.replace(moved)
    link(moved, kept)
    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline._library_roots["disk"] = [str(linked.parent)]

    await pipeline.delete_set(await _with_files(test_db, set_id))

    assert [p.exists() for p in (unwanted, kept, moved)] == [False, True, True]
    assert subtitles.exists() is has_subtitles


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kept_in, link_to, libraries, sample_stays",
    [
        ("Extras", None, [".."], False),
        ("link", "Extras", [".."], False),
        ("Extras/link", "../Show", [".."], False),
        ("Show", None, ["."], True),
        ("Show", None, ["..", "../disk"], True),
        ("Show", None, ["..", "../disk/Extras"], False),
        ("Show", None, ["..", "../disk/Extras/Shows"], False),
        ("Show", None, ["..", "../tv"], False),
        # A link stands for a second mount
        ("Show", None, ["..", "../lib"], False),
        ("Show", None, ["../lib"], True),
        ("Show", None, [], True),
    ],
)
async def test_delete_set_leaves_a_series_named_like_a_release_folder(
    test_db, set_of, tmp_path, linked, kept_in, link_to, libraries, sample_stays
) -> None:
    """
    Beside a loose file, "Extras" can hold the copy to keep, also when the kept
    path leads there or away from there through a link, or be another series.
    A server that does not answer lists no libraries. "Sample" is never one.
    """
    for folder in ("Extras/Shows", "Sample", "Show"):
        (linked / folder).mkdir(parents=True)
    other = linked / "Extras" / "S01E02.mkv"
    other.write_text("x")
    (tmp_path / "tv").symlink_to("disk/Extras")
    (tmp_path / "lib").mkdir()
    (linked / "Extras" / "mount").symlink_to("../../lib")
    if link_to:
        (linked / kept_in).symlink_to(link_to)
    kept = tmp_path / "disk" / kept_in / "S01E01.mkv"
    loose = linked / "S01E01.mkv"
    set_id = await set_of({kept: True, loose: False})
    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline._library_roots = {
        "disk": [os.path.normpath(linked / library) for library in libraries],
        "another server": [str(tmp_path)],
    }

    await pipeline.delete_set(await _with_files(test_db, set_id))

    assert [p.exists() for p in (loose, kept, other)] == [False, True, True]
    assert (linked / "Sample").exists() is sample_stays


@pytest.mark.asyncio
async def test_delete_set_leaves_an_emptied_folder_that_the_kept_path_runs_over(
    test_db: AsyncSession, set_of, tmp_path: Path
) -> None:
    kept, unwanted = tmp_path / "Film.mkv", tmp_path / "SD" / "Film.mkv"
    set_id = await set_of({kept: True, unwanted: False})
    kept.rename(tmp_path / "HD.mkv")
    (tmp_path / "current").symlink_to("SD")
    kept.symlink_to("current/../HD.mkv")
    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline._library_roots["disk"] = [str(tmp_path)]

    await pipeline.delete_set(await _with_files(test_db, set_id))

    assert (unwanted.exists(), kept.exists()) == (False, True)


@pytest.mark.asyncio
async def test_delete_set_leaves_an_emptied_library_that_a_link_leads_to(
    test_db: AsyncSession, set_of, tmp_path: Path, linked: Path
) -> None:
    library = tmp_path / "disk" / "Movies"
    kept, unwanted = tmp_path / "Film.mkv", linked / "Movies" / "Film" / "Film.mkv"
    set_id = await set_of({kept: True, unwanted: False})
    pipeline = DeletionPipeline(test_db, dry_run=False)
    # The server can list a folder that Deduparr does not see
    folders = (tmp_path, tmp_path / "gone", library)
    pipeline._library_roots["disk"] = [str(folder) for folder in folders]

    await pipeline.delete_set(await _with_files(test_db, set_id))

    assert library.exists() and not unwanted.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "files, torrent, removed",
    [
        # The copy has the name and size of the second kept file
        ({"2160p.mkv": 9, "1080p.mkv": 4, "disk2/1080p.mkv": 4}, {"1080p.mkv": 4}, 0),
        # The *arr renamed the kept file on import: only the copy has its old name
        ({"Film (2020).mkv": 4, "Film-GRP.mkv": 4}, {"Film-GRP.mkv": 4}, 0),
        # And in one torrent with the copy, with an extension Deduparr does not know
        ({"Film.divx": 9, "SD.mkv": 4}, {"HD.divx": 9, "SD.mkv": 4}, 0),
        # Both are the torrent's own files, and the kept one was edited since
        (
            {"Best.mkv": 10, "link/HD.divx": 9, "link/SD.mkv": 4},
            {"HD.divx": 8, "SD.mkv": 4},
            0,
        ),
        ({"2160p.mkv": 9, "720p.mkv": 4}, {"720p.mkv": 4}, 1),
    ],
)
async def test_delete_set_leaves_the_torrent_of_every_kept_file(
    test_db: AsyncSession, set_of, seeding, tmp_path: Path, files, torrent, removed
) -> None:
    client = seeding(torrent)
    (tmp_path / "dl").mkdir()
    (tmp_path / "link").symlink_to("dl")
    *kept, unwanted = [tmp_path / name for name in files]
    set_id = await set_of(
        {**dict.fromkeys(kept, True), unwanted: False}, tuple(files.values())
    )

    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, set_id)
    )

    assert client.torrents_delete.call_count == removed
    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert not unwanted.exists() and all(path.exists() for path in kept)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media_type, removed", [(MediaType.EPISODE, 0), (MediaType.MOVIE, 1)]
)
async def test_delete_set_takes_a_short_episode_for_no_extra(
    test_db: AsyncSession, set_of, seeding, tmp_path: Path, media_type, removed
) -> None:
    """The extras of a film can be numbered."""
    client = seeding({"Pair 1.mkv": 6, "Trailer 2.mkv": 1})
    files = {tmp_path / "Pair 1080p.mkv": True, tmp_path / "Pair 1.mkv": False}
    dup_set = await _with_files(test_db, await set_of(files, (9, 6)))
    dup_set.media_type = media_type

    await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert client.torrents_delete.call_count == removed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change, problem",
    [
        ("rename", "is not on disk as the scan found it"),
        ("swap", "is not on disk as the scan found it"),
        ("link the folder", "is at its path now"),
        ("link the file", "is at its path now"),
    ],
)
async def test_delete_set_leaves_a_kept_file_that_is_where_another_was(
    test_db: AsyncSession, set_of, seeding, tmp_path: Path, change: str, problem: str
) -> None:
    client = seeding({"Film.mkv": 7})
    best, good, bad = (tmp_path / name / "Film.mkv" for name in ("best", "good", "bad"))
    # Only a swap is told by the sizes
    sizes = (9, 8 if change == "swap" else 7, 7)
    set_id = await set_of({best: True, good: True, bad: False}, sizes)
    kept = good.stat().st_ino
    if change == "swap":
        bad.replace(tmp_path / "bad.mkv")
    good.replace(bad)
    if change == "swap":
        (tmp_path / "bad.mkv").replace(good)
    elif change == "link the folder":
        good.parent.rmdir()
        good.parent.symlink_to(bad.parent)
    elif change == "link the file":
        good.symlink_to(bad)

    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, set_id)
    )

    assert bad.exists() and bad.stat().st_ino == kept
    client.torrents_delete.assert_not_called()
    assert problem in outcome.errors[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_delete_set_leaves_a_file_replaced_since_the_scan(
    test_db: AsyncSession, set_of, seeding, tmp_path: Path, dry_run: bool
) -> None:
    """The new file can be better than the one to keep: only a scan can tell."""
    seeding({})
    best, worst, bad = (tmp_path / name for name in ("a.mkv", "b.mkv", "c.mkv"))
    set_id = await set_of({best: True, worst: False, bad: False}, (9, 5, 7))
    bad.write_bytes(b"x" * 11)

    dup_set = await _with_files(test_db, set_id)
    outcome = await DeletionPipeline(test_db, dry_run=dry_run).delete_set(dup_set)

    assert bad.stat().st_size == 11 and best.exists() and worst.exists()
    assert outcome.files_deleted == 0
    assert ["replaced since the scan" in error for error in outcome.errors] == [
        True
    ] * 2
    assert dup_set.status == DuplicateStatus.PENDING


def _link_twice(unwanted: Path, kept: Path) -> None:
    (kept.parent / "current.mkv").symlink_to(unwanted)
    kept.symlink_to("current.mkv")


def _link_folder(unwanted: Path, kept: Path) -> None:
    kept.parent.rmdir()
    kept.parent.symlink_to(unwanted.parent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, link, is_link, stays",
    [
        ("disk2/Film.mkv", os.symlink, False, True),
        ("disk2/Film.mkv", os.symlink, True, True),
        ("disk2/Film.mkv", _link_twice, False, True),
        ("disk2/Film.mkv", _link_folder, True, True),
        # The data stays when one of two hardlinks goes
        ("Film 1080p.mkv", os.link, False, False),
        ("disk2/Film.mkv", os.link, False, False),
    ],
)
async def test_delete_set_leaves_a_kept_file_that_is_listed_twice(
    test_db: AsyncSession, set_of, tmp_path: Path, name, link, is_link, stays
) -> None:
    unwanted, kept = tmp_path / "Film.mkv", tmp_path / name
    unwanted.touch()
    if is_link:
        unwanted.rename(tmp_path / "Film.4K.mkv")
        unwanted.symlink_to("Film.4K.mkv")
    kept.parent.mkdir(exist_ok=True)
    if not kept.exists():
        link(unwanted, kept)
    set_id = await set_of({kept: True, unwanted: False}, (7, 7))

    await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, set_id)
    )

    assert (unwanted.exists(), kept.exists()) == (stays, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", ["Caf\u00e9.mkv", "Cafe\u0301.mkv", "CAF\u00c9.mkv"])
async def test_delete_set_leaves_a_kept_file_that_is_one_entry_under_two_names(
    test_db: AsyncSession,
    set_of,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: str,
) -> None:
    """As on a mount that ignores case, or how an accent is written."""
    unwanted, kept = tmp_path / "Caf\u00e9.mkv", tmp_path / "Cafe\u0301.mkv"
    unwanted.touch()
    if not kept.exists():
        kept.hardlink_to(unwanted)
    monkeypatch.setattr(os, "listdir", lambda folder: [listed])
    set_id = await set_of({kept: True, unwanted: False}, (7, 7))

    await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, set_id)
    )

    assert unwanted.exists()


@pytest.mark.asyncio
async def test_delete_set_looks_for_the_kept_file_before_every_file(
    test_db: AsyncSession, set_of, seeding, tmp_path: Path
) -> None:
    """A set can take minutes: it is renamed while the first file is deleted."""
    client = seeding({"second.mkv": 7})
    kept, first, second = (tmp_path / f"{n}.mkv" for n in ("kept", "first", "second"))
    set_id = await set_of({kept: True, first: False, second: False}, (9, 8, 7))
    inode, torrents = kept.stat().st_ino, client.torrents_info.return_value

    def rename() -> list[MagicMock]:
        if kept.exists():
            kept.replace(second)
        return torrents

    client.torrents_info.side_effect = rename
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, set_id)
    )

    assert second.stat().st_ino == inode
    client.torrents_delete.assert_not_called()
    assert (outcome.files_deleted, len(outcome.errors)) == (1, 1)


@pytest.mark.asyncio
async def test_delete_set_does_not_take_the_kept_file_for_a_missing_one(
    test_db: AsyncSession, set_of, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The missing file's path ends in the kept one's; nothing says who removed it."""
    # The setting is gone. Deletion searched its folder for a missing file
    monkeypatch.setitem(vars(settings), "media_dir", str(tmp_path))
    kept, gone = (tmp_path / f"{d}/Film.mkv" for d in ("movies", "disk2/movies"))
    set_id = await set_of({kept: True, gone: False}, (4, 4))
    shutil.rmtree(gone.parent)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline._library_roots["disk"] = [str(kept.parent)]

    dup_set = await _with_files(test_db, set_id)
    outcome = await pipeline.delete_set(dup_set)

    assert kept.exists()
    assert "File not found for deletion" in outcome.errors[0]
    assert dup_set.status == DuplicateStatus.PENDING


@pytest.mark.asyncio
async def test_delete_set_does_not_take_the_kept_file_for_one_the_other_set_deleted(
    test_db: AsyncSession, set_of, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plex and Jellyfin list the same copies; one path ends in the other."""
    monkeypatch.setitem(vars(settings), "media_dir", str(tmp_path))
    kept, unwanted = (tmp_path / f"{d}/Film.mkv" for d in ("movies", "disk2/movies"))
    files = {kept: True, unwanted: False}
    set_ids = [await set_of(files, (4, 4)) for _ in range(2)]

    outcomes = [
        await DeletionPipeline(test_db, dry_run=False).delete_set(
            await _with_files(test_db, set_id)
        )
        for set_id in set_ids
    ]

    assert [(o.files_deleted, o.errors) for o in outcomes] == [(1, []), (0, [])]
    assert kept.exists()


@pytest.mark.asyncio
async def test_delete_set_retries_only_what_an_earlier_attempt_left(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """A file that could not be removed is an error and keeps the set pending."""
    keep, first, second = (tmp_path / f"{n}.mkv" for n in ("keep", "first", "second"))
    keep.write_bytes(b"k" * 30)
    first.write_bytes(b"f" * 10)
    second.write_bytes(b"s" * 20)

    dup_set = await create_duplicate_set(media_server="disk")
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=30, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(first), file_size=10)
    await create_duplicate_file(dup_set.id, file_path=str(second), file_size=20)

    real_remove = os.remove

    def refuse_second(path):
        if str(path) == str(second):
            raise PermissionError("refused")
        real_remove(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "remove", refuse_second)
        dup_set = await _with_files(test_db, dup_set.id)
        outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.space_reclaimed) == (1, 10)
    assert "Could not delete" in outcome.errors[0]
    assert dup_set.status == DuplicateStatus.PENDING

    dup_set = await _with_files(test_db, dup_set.id)
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert not first.exists() and not second.exists() and keep.exists()
    assert dup_set.status == DuplicateStatus.PROCESSED
    assert dup_set.space_to_reclaim == 30


@pytest.mark.asyncio
async def test_delete_set_counts_only_what_it_really_freed(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path
):
    """A file the other server's set took counts for nothing; a hardlink's data stays."""
    keep, shared, linked = (tmp_path / f"{n}.mkv" for n in ("keep", "shared", "linked"))
    keep.write_bytes(b"k" * 30)
    shared.write_bytes(b"s" * 20)
    linked.write_bytes(b"l" * 10)
    os.link(linked, tmp_path / "season pack copy.mkv")

    first = await create_duplicate_set(media_server="disk")
    second = await create_duplicate_set(media_server="disk")
    for dup_set in (first, second):
        await create_duplicate_file(
            dup_set.id, file_path=str(keep), file_size=30, keep=True
        )
        await create_duplicate_file(dup_set.id, file_path=str(shared), file_size=20)
    await create_duplicate_file(second.id, file_path=str(linked), file_size=10)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    outcome = await pipeline.delete_set(await _with_files(test_db, first.id))
    assert (outcome.files_deleted, outcome.space_reclaimed) == (1, 20)

    second = await _with_files(test_db, second.id)
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(second)

    assert (outcome.files_deleted, outcome.space_reclaimed) == (1, 0)
    assert outcome.errors == []
    assert second.status == DuplicateStatus.PROCESSED
    assert second.space_to_reclaim == 0


@pytest.mark.asyncio
async def test_delete_set_counts_a_deleted_file_when_the_refresh_fails(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """The file is gone, so the set is done; the failed refresh is a warning."""
    server = AsyncMock()
    server.refresh_item.side_effect = Exception("Plex connection failed")
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_server",
        AsyncMock(return_value=server),
    )
    keep, drop = tmp_path / "keep.mkv", tmp_path / "drop.mkv"
    keep.write_bytes(b"k" * 30)
    drop.write_bytes(b"d" * 10)

    dup_set = await create_duplicate_set()
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=30, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(drop), file_size=10)

    dup_set = await _with_files(test_db, dup_set.id)
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert any("Plex refresh failed" in warning for warning in outcome.warnings)
    assert not drop.exists()
    assert dup_set.status == DuplicateStatus.PROCESSED


@pytest.mark.asyncio
async def test_a_service_not_configured_is_a_note_and_not_an_error(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """It showed every deletion as Partial, as a refresh that failed does."""
    server = AsyncMock()
    server.refresh_item.side_effect = [True, Exception("timed out")]
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_server",
        AsyncMock(return_value=server),
    )
    dup_set = await create_duplicate_set(media_server="plex")
    for name in ("keep", "first", "second"):
        path = tmp_path / f"{name}.mkv"
        path.write_bytes(b"x")
        await create_duplicate_file(
            dup_set.id, file_path=str(path), file_size=1, keep=name == "keep"
        )

    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(
        await _with_files(test_db, dup_set.id)
    )

    errors = await test_db.scalars(
        select(DeletionHistory.error).order_by(DeletionHistory.id)
    )
    assert errors.all() == [None, "Plex refresh failed: timed out"]
    assert outcome.warnings == [
        "Radarr not configured; qBittorrent not configured",
        "Radarr not configured; qBittorrent not configured; "
        "Plex refresh failed: timed out",
    ]


@pytest.mark.asyncio
async def test_delete_set_tells_every_other_server_the_file_is_gone(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """
    Plex and Jellyfin over the same media both list the file. The owner re-reads
    its item; the other is told the path, or it keeps listing a deleted file
    until its own next scan.
    """
    plex, jellyfin = AsyncMock(), AsyncMock()
    plex.type, jellyfin.type = MediaServerType.PLEX, MediaServerType.JELLYFIN
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_server",
        AsyncMock(return_value=plex),
    )
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_servers",
        AsyncMock(return_value=[plex, jellyfin]),
    )
    keep, drop = tmp_path / "keep.mkv", tmp_path / "drop.mkv"
    keep.write_bytes(b"k" * 30)
    drop.write_bytes(b"d" * 10)

    dup_set = await create_duplicate_set(media_server="plex")
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=30, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(drop), file_size=10)

    dup_set = await _with_files(test_db, dup_set.id)
    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    plex.refresh_item.assert_awaited_once_with(dup_set.item_id)
    jellyfin.refresh_path.assert_awaited_once_with(str(drop))
    plex.refresh_path.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_media_server_is_asked_while_a_write_is_open(
    test_db,
    create_duplicate_set,
    create_duplicate_file,
    create_deletion_history,
    tmp_path,
    monkeypatch,
):
    """
    SQLite has one writer at a time, and a server can take half a minute to
    answer: another request's write failed meanwhile with "database is locked".
    """
    pooled = await (await test_db.connection()).get_raw_connection()
    sqlite = pooled.driver_connection
    write_open = []

    class Client(MagicMock):
        """A server's own client, noting at each call whether a write is open"""

        def __call__(self, *args, **kwargs):
            write_open.append(sqlite.in_transaction)
            return super().__call__(*args, **kwargs)

    plex, jellyfin = Client(), Client()
    client = jellyfin.return_value
    client.authenticate.return_value = {"State": CONNECTION_STATE.SignedIn}
    client.jellyfin.get_users.return_value = [
        {"Id": "admin", "Policy": {"IsAdministrator": True}}
    ]
    services = "app.services.media_server"
    monkeypatch.setattr(f"{services}.plex_service.MyPlexAccount", plex)
    monkeypatch.setattr(f"{services}.jellyfin_adapter.JellyfinClient", jellyfin)
    test_db.add_all(
        [
            Config(key="plex_auth_token", value=encrypt_test_password("token")),
            Config(key="plex_server_name", value="Plex"),
            Config(key="jellyfin_url", value="http://jellyfin:8096"),
            Config(key="jellyfin_api_key", value=encrypt_test_password("key")),
        ]
    )
    # An earlier attempt deleted the first set's file, so only its status is left
    first, second = [
        await _set_on_disk(
            create_duplicate_set, create_duplicate_file, tmp_path, media_server=owner
        )
        for owner in ("jellyfin", "plex")
    ]
    first = await _with_files(test_db, first.id)
    await create_deletion_history(
        next(file.id for file in first.files if not file.keep), deleted_from_disk=True
    )

    pipeline = DeletionPipeline(test_db, dry_run=False)
    await pipeline.delete_set(first)
    await pipeline.delete_set(await _with_files(test_db, second.id))

    server = plex.return_value.resource.return_value.connect.return_value
    server.fetchItem.assert_called_once()
    client.jellyfin._post.assert_called_once()
    assert not any(write_open)


@pytest.mark.asyncio
async def test_a_run_connects_to_plex_once(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """
    Reaching Plex through plex.tv can take half a minute, and a run did it again
    for every file, as the server of the set and as the other one.
    """
    account = MagicMock()
    connect = account.return_value.resource.return_value.connect
    monkeypatch.setattr("app.services.media_server.plex_service.MyPlexAccount", account)
    test_db.add_all(
        [
            Config(key="plex_auth_token", value=encrypt_test_password("token")),
            Config(key="plex_server_name", value="Plex"),
        ]
    )
    await test_db.commit()

    pipeline = DeletionPipeline(test_db, dry_run=False)
    for owner in ("jellyfin", "plex", "jellyfin", "plex"):
        dup_set = await _set_on_disk(
            create_duplicate_set, create_duplicate_file, tmp_path, media_server=owner
        )
        await pipeline.delete_set(await _with_files(test_db, dup_set.id))

    # Twice told that a file is gone, and once asked for its library folders
    assert connect.return_value.library.sections.call_count == 3
    assert connect.return_value.fetchItem.call_count == 2
    account.assert_called_once()
    connect.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tracked", [True, False])
async def test_delete_set_rescans_the_arr_once_after_every_file(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, tracked
):
    """
    Radarr rescans the movie once its unwanted files are all gone. A movie
    Radarr tracks under neither path is looked for in its whole library.
    """
    keep, first, second = (tmp_path / f"{n}.mkv" for n in ("keep", "first", "second"))
    for path in (keep, first, second):
        path.write_bytes(b"x" * 10)
    dup_set = await create_duplicate_set(media_server="disk")
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=10, keep=True
    )
    for path in (first, second):
        await create_duplicate_file(dup_set.id, file_path=str(path), file_size=10)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.radarr_service = AsyncMock()
    pipeline.radarr_service.find_movie_by_file_path.side_effect = lambda path: (
        {"id": 7, "movieFile": {"id": 70}} if tracked and path != str(keep) else None
    )
    outcome = await pipeline.delete_set(await _with_files(test_db, dup_set.id))

    assert outcome.files_deleted == 2
    pipeline.radarr_service.rescan_movie.assert_awaited_once_with(
        7 if tracked else None, str(keep)
    )


@pytest.mark.asyncio
async def test_delete_set_reports_a_rescan_radarr_never_got(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path
):
    """Radarr being down after the deletion is for the user to know, not only the log."""
    keep, drop = tmp_path / "keep.mkv", tmp_path / "drop.mkv"
    for path in (keep, drop):
        path.write_bytes(b"x" * 10)
    dup_set = await create_duplicate_set(media_server="disk")
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=10, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(drop), file_size=10)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.radarr_service = AsyncMock()
    pipeline.radarr_service.find_movie_by_file_path.return_value = None
    pipeline.radarr_service.rescan_movie.side_effect = ArrConnectionError(
        "Failed to connect to http://radarr:7878: connection refused"
    )
    outcome = await pipeline.delete_set(await _with_files(test_db, dup_set.id))

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert (
        "Radarr was not asked to rescan: Failed to connect to "
        "http://radarr:7878: connection refused"
    ) in outcome.warnings


@pytest.mark.asyncio
async def test_delete_set_reports_what_the_arr_could_not_import(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path
):
    """A kept file the *arr cannot take is in the result, not only the log."""
    keep, drop = tmp_path / "keep.mkv", tmp_path / "drop.mkv"
    keep.write_bytes(b"k" * 30)
    drop.write_bytes(b"d" * 10)
    dup_set = await create_duplicate_set(media_server="disk")
    await create_duplicate_file(
        dup_set.id, file_path=str(keep), file_size=30, keep=True
    )
    await create_duplicate_file(dup_set.id, file_path=str(drop), file_size=10)

    pipeline = DeletionPipeline(test_db, dry_run=False)
    problem = f"Radarr cannot import {keep}: it sits directly in the root folder"
    with patch.object(
        pipeline, "rescan_for_kept_file", AsyncMock(side_effect=ValueError(problem))
    ):
        outcome = await pipeline.delete_set(await _with_files(test_db, dup_set.id))

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert problem in outcome.warnings
    assert dup_set.status == DuplicateStatus.PROCESSED


async def _split_movie(test_db, create_duplicate_set, create_duplicate_file, root):
    """A movie kept in movies/ whose other copy is the only title in movies-4k/."""
    kept = root / "movies" / "Movie (2020)" / "Movie (2020) 1080p.mkv"
    dropped = root / "movies-4k" / "Movie (2020)" / "Movie (2020) 2160p.mkv"
    for path in (kept, dropped):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 10)

    dup_set = await create_duplicate_set(media_server="jellyfin")
    for path, keep in ((kept, True), (dropped, False)):
        await create_duplicate_file(
            dup_set.id, file_path=str(path), file_size=10, keep=keep
        )
    return await _with_files(test_db, dup_set.id), kept, dropped


@pytest.mark.asyncio
async def test_deleting_the_last_title_in_a_library_folder_keeps_the_folder(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """
    The copy's own folder goes, its library folder stays: Radarr, Sonarr and
    the media server still point at it.
    """
    dup_set, kept, dropped = await _split_movie(
        test_db, create_duplicate_set, create_duplicate_file, tmp_path
    )
    server = AsyncMock()
    server.get_libraries.return_value = [{"title": "Movies"}]
    server.get_library_paths.return_value = [
        str(tmp_path / folder) for folder in ("", "movies", "movies-4k")
    ]
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_server",
        AsyncMock(return_value=server),
    )

    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert not dropped.parent.exists()
    assert (tmp_path / "movies-4k").is_dir()
    assert kept.exists()


@pytest.mark.asyncio
async def test_folders_stay_when_the_library_folders_cannot_be_listed(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path, monkeypatch
):
    """Without the library folder there is no telling where removing must stop."""
    dup_set, kept, dropped = await _split_movie(
        test_db, create_duplicate_set, create_duplicate_file, tmp_path
    )
    server = AsyncMock()
    server.get_libraries.side_effect = MediaServerError("Jellyfin is unreachable")
    monkeypatch.setattr(
        "app.services.deletion.pipeline.get_media_server",
        AsyncMock(return_value=server),
    )

    outcome = await DeletionPipeline(test_db, dry_run=False).delete_set(dup_set)

    assert (outcome.files_deleted, outcome.errors) == (1, [])
    assert not dropped.exists()
    assert dropped.parent.is_dir()


@pytest.mark.asyncio
async def test_arr_stage_deletes_an_orphaned_sonarr_file(
    test_db, create_duplicate_set, create_duplicate_file
):
    """
    Sonarr can hold a file no episode points at. It has no episode number,
    which the stage used to format into its log line and crash on.
    """
    dup_set = await create_duplicate_set(media_type=MediaType.EPISODE)
    created = await create_duplicate_file(dup_set.id, file_path="/tv/Show/S01E02.mkv")
    unwanted = (
        await test_db.execute(
            select(DuplicateFile)
            .options(selectinload(DuplicateFile.duplicate_set))
            .where(DuplicateFile.id == created.id)
        )
    ).scalar_one()

    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.sonarr_service = AsyncMock()
    pipeline.sonarr_service.find_episode_by_file_path.return_value = {
        "seriesId": 7,
        "seasonNumber": 1,
        "episodeFile": {"id": 70, "path": unwanted.file_path},
        "title": "Orphaned S01 file",
    }
    history = DeletionHistory(duplicate_file_id=unwanted.id)

    assert await pipeline._stage_arr_removal(unwanted, history) == ("sonarr", 7)
    pipeline.sonarr_service.delete_episode_file.assert_awaited_once_with(7, 70)
    assert history.deleted_from_arr is True


async def _tracked_movie_with_kept_copy(
    test_db, create_duplicate_set, create_duplicate_file, kept_path, follow
):
    """A movie Radarr tracks, whose set keeps a copy at ``kept_path``."""
    if follow is not None:
        test_db.add(Config(key="arr_follow_kept_copy", value=follow))
        await test_db.commit()
    dup_set = await create_duplicate_set()
    created = await create_duplicate_file(
        dup_set.id, file_path="/movies/Film (2020)/Film.mkv"
    )
    await create_duplicate_file(dup_set.id, file_path=kept_path, keep=True)
    unwanted = (
        await test_db.execute(
            select(DuplicateFile)
            .options(
                selectinload(DuplicateFile.duplicate_set).selectinload(
                    DuplicateSet.files
                )
            )
            .where(DuplicateFile.id == created.id)
        )
    ).scalar_one()
    pipeline = DeletionPipeline(test_db, dry_run=False)
    pipeline.radarr_service = AsyncMock()
    pipeline.radarr_service.find_movie_by_file_path.return_value = {
        "id": 3,
        "title": "Film",
        "path": "/movies/Film (2020)",
        "movieFile": {"id": 30, "path": unwanted.file_path},
    }
    return pipeline, unwanted, DeletionHistory(duplicate_file_id=unwanted.id)


@pytest.mark.asyncio
async def test_arr_stage_refuses_a_tracked_file_whose_kept_copy_is_elsewhere(
    test_db, create_duplicate_set, create_duplicate_file
):
    """
    With the *arr not allowed to follow the kept copy, deleting the file it
    tracks would leave the movie without one, so nothing is deleted.
    """
    pipeline, unwanted, history = await _tracked_movie_with_kept_copy(
        test_db,
        create_duplicate_set,
        create_duplicate_file,
        "/movies/Film 2020/Film.mkv",
        follow="false",
    )

    with pytest.raises(ValueError, match="in another folder"):
        await pipeline._stage_arr_removal(unwanted, history)

    pipeline.radarr_service.delete_movie_file.assert_not_awaited()
    assert history.deleted_from_arr is not True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kept_path, follow",
    [
        ("/movies/Film (2020)/Film.mp4", "false"),
        ("/movies/Film 2020/Film.mkv", None),
        ("/movies/Film 2020/Film.mkv", "true"),
    ],
    ids=[
        "the kept copy is in the movie's folder",
        "following was never switched off",
        "following is on",
    ],
)
async def test_arr_stage_deletes_a_tracked_file_when_the_kept_copy_can_be_adopted(
    test_db, create_duplicate_set, create_duplicate_file, kept_path, follow
):
    """The refusal is for the off setting and a kept copy elsewhere only."""
    pipeline, unwanted, history = await _tracked_movie_with_kept_copy(
        test_db, create_duplicate_set, create_duplicate_file, kept_path, follow
    )

    assert await pipeline._stage_arr_removal(unwanted, history) == ("radarr", 3)

    pipeline.radarr_service.delete_movie_file.assert_awaited_once_with(3, 30)
    assert history.deleted_from_arr is True


@pytest.mark.asyncio
async def test_a_dry_run_reports_why_the_deletion_would_be_refused(
    test_db, create_duplicate_set, create_duplicate_file
):
    """It said the unsaved history "is not persisted" instead of the reason."""
    pipeline, unwanted, _ = await _tracked_movie_with_kept_copy(
        test_db,
        create_duplicate_set,
        create_duplicate_file,
        "/movies/Film 2020/Film.mkv",
        follow="false",
    )
    pipeline.dry_run = True

    with pytest.raises(ValueError, match="in another folder"):
        await pipeline.delete_file(unwanted.id)


@pytest.mark.asyncio
async def test_radarr_is_not_asked_while_a_write_is_open(
    test_db, create_duplicate_set, create_duplicate_file, tmp_path
):
    """
    SQLite has one writer at a time, and Radarr can take its time to delete a
    file: another request's write failed meanwhile with "database is locked".
    """
    keep, drop = tmp_path / "keep.mkv", tmp_path / "drop.mkv"
    dup_set = await create_duplicate_set()
    for path in (keep, drop):
        path.write_bytes(b"x")
        file = await create_duplicate_file(
            dup_set.id, file_path=str(path), file_size=1, keep=path == keep
        )
    test_db.add_all(
        [
            Config(key="radarr_url", value="http://radarr:7878"),
            Config(key="radarr_api_key", value=encrypt_test_password("key")),
        ]
    )
    await test_db.commit()
    pooled = await (await test_db.connection()).get_raw_connection()
    sqlite = pooled.driver_connection
    asked = []

    async def radarr(**request):
        asked.append((request["method"], request["url"], sqlite.in_transaction))
        if request["method"] == "DELETE":
            return httpx.Response(200)
        movie = {"id": 3, "path": str(tmp_path)}
        movie["movieFile"] = {"id": 30, "path": str(drop)}
        return httpx.Response(200, json=[movie] if request["url"] == "/movie" else {})

    with patch("httpx.AsyncClient.request", side_effect=radarr):
        await DeletionPipeline(test_db, dry_run=False).delete_file(file.id)

    assert ("DELETE", "/moviefile/30") in [call[:2] for call in asked]
    assert not any(write_open for *_, write_open in asked)
