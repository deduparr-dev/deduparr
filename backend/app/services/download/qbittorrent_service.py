"""
qBittorrent service for media library management

qbittorrentapi is synchronous, and finding a file asks for the files of every
torrent, so each call is dispatched to a worker thread and never blocks the
event loop.
"""

import asyncio
import logging
import os
import re
from contextlib import suppress
from typing import Dict, NamedTuple, Optional

from qbittorrentapi import APIConnectionError, Client, LoginFailed, TorrentFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.media_server.file_probe import is_sample_file, is_video_file
from app.services.shared.base_service import BaseExternalService

logger = logging.getLogger(__name__)


class TorrentMatch(NamedTuple):
    """The first torrent holding a file, and how many torrents hold it."""

    hash: str
    count: int
    # Another feature-length video is in the same torrent, as in a season pack
    holds_other_videos: bool
    # The path and size of every file in the torrent
    files: tuple[tuple[str, int], ...] = ()


def _normalized_name(path: str) -> str:
    return os.path.basename(path).lower().replace(" ", ".")


def _is_sample(file: TorrentFile, video: TorrentFile, is_episode: bool) -> bool:
    """
    Whether a torrent's file is a sample or an extra of a video beside it.

    Its name says so, but an episode's title can have such a word too, or the
    series: another episode has other numbers, or about the same size.
    """
    # The name of a folder they share says nothing about it
    own = file.name[len(os.path.commonpath([file.name, video.name])) :]
    numbers = re.findall(r"\d+", own)
    video_numbers = re.findall(r"\d+", os.path.basename(video.name))
    return (
        is_sample_file(own)
        and file.size < video.size * 2 / 3
        and (not is_episode or numbers == video_numbers[: len(numbers)])
    )


class QBittorrentService(BaseExternalService):
    """Service for interacting with qBittorrent"""

    def __init__(self, db: AsyncSession):
        super().__init__(db)

    async def _get_client(self) -> Client:
        """Get qBittorrent client instance (no caching - always fresh connection)"""

        config = await self._get_encrypted_config(
            service_name="qBittorrent",
            config_keys={
                "url": "qbittorrent_url",
                "username": "qbittorrent_username",
                "password": "qbittorrent_password",
            },
        )

        try:
            client = Client(
                host=config["url"],
                username=config["username"],
                password=config["password"],
            )
            await asyncio.to_thread(client.auth_log_in)
            return client
        except LoginFailed:
            # qbittorrent-api raises it without a message
            raise ValueError("qBittorrent rejected the username or password")
        except APIConnectionError as e:
            raise ValueError(f"qBittorrent connection failed: {e}")

    async def find_item_by_file_path(
        self, file_path: str, file_size: int, is_episode: bool = False
    ) -> Optional[TorrentMatch]:
        """
        Find the torrent holding a file.

        qBittorrent often sees the file under another mount, so a torrent file
        matches on its full path, or on its name together with its size. The
        name alone is not enough: unrelated releases share names like
        S01E01.mkv.

        Args:
            file_path: Path to the file, as the media server or this container sees it
            file_size: Its size in bytes
            is_episode: Whether the torrent can be a season pack
        """
        client = await self._get_client()
        wanted_name = _normalized_name(file_path)

        try:
            holders = []
            for torrent in await asyncio.to_thread(client.torrents_info):
                files = await asyncio.to_thread(
                    client.torrents_files, torrent_hash=torrent.hash
                )
                found = next(
                    (
                        f
                        for f in files
                        if os.path.join(torrent.save_path, f.name) == file_path
                        or (
                            f.size == file_size
                            and _normalized_name(f.name) == wanted_name
                        )
                    ),
                    None,
                )
                if found is not None:
                    holders.append((torrent, files, found))

            if not holders:
                logger.info(f"No torrent holds {file_path}")
                return None

            torrent, files, found = holders[0]
            logger.info(
                f"Torrent {torrent.hash} holds {file_path} "
                f"({len(holders)} torrent(s) in total)"
            )
            return TorrentMatch(
                hash=torrent.hash,
                count=len(holders),
                holds_other_videos=any(
                    f is not found
                    and is_video_file(f.name)
                    and not _is_sample(f, found, is_episode)
                    for f in files
                ),
                files=tuple(
                    (os.path.join(torrent.save_path, f.name), f.size) for f in files
                ),
            )
        except Exception as e:
            logger.error(f"Error finding torrent for {file_path}: {e}")
            raise

    async def remove_item(self, item_hash: str, delete_files: bool = True) -> bool:
        """
        Remove item from qBittorrent library

        Args:
            item_hash: Hash of the item to remove
            delete_files: Whether to delete files from disk

        Returns:
            True if successful, False otherwise
        """
        client = await self._get_client()

        def remove() -> None:
            try:
                client.torrents_delete(
                    delete_files=delete_files, torrent_hashes=item_hash
                )
            except Exception as e:
                logger.error(f"Error removing item {item_hash}: {e}")
                raise
            logger.info(f"Removed item {item_hash} (delete_files={delete_files})")

        removal = asyncio.create_task(asyncio.to_thread(remove))
        try:
            await asyncio.shield(removal)
        finally:
            # A cancelled deletion keeps its lock until qBittorrent is done
            while not removal.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.wait([removal])
            removal.exception()  # Logged by remove(), asyncio need not report it
        return True

    async def test_connection(self) -> Dict[str, str | bool]:
        """
        Test connection to qBittorrent

        Returns:
            Dictionary with connection test results
            Keys: success (bool), version (str) if success, error (str) if failed
        """
        try:
            client = await self._get_client()
            version = await asyncio.to_thread(client.app_version)
            return {"success": True, "version": version}
        except Exception as e:
            logger.error(f"qBittorrent connection test failed: {e}")
            return {"success": False, "error": str(e)}
