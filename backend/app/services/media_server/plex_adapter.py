"""
Plex adapter.

Owns everything plexapi-shaped: finding items the server stores more than once
and turning their media parts into MediaMetadata. Connection handling,
including the relay fallback, stays in PlexService.

plexapi is synchronous, and reaching a server through plex.tv can take half a
minute, so every call is dispatched to a worker thread and never blocks the
event loop.
"""

import asyncio
import logging
from typing import Dict, List, Optional, Sequence, Set

from plexapi.library import LibrarySection
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Config

from app.services.media_server.base import (
    ConnectionInfo,
    DuplicateGroup,
    LibraryInfo,
    MediaServerError,
    MediaServerType,
    add_shared_files,
)
from app.services.media_server.file_probe import (
    SERVER_SAMPLE_PATTERNS,
    is_sample_file,
    probe_file,
)
from app.services.media_server.plex_service import PlexService
from app.services.scan.scoring_engine import MediaMetadata

logger = logging.getLogger(__name__)


class PlexAdapter:
    """Reads duplicates out of Plex Media Server."""

    type = MediaServerType.PLEX

    def __init__(self, db: AsyncSession):
        self._db = db
        self._service: Optional[PlexService] = None
        self.shared_files: Dict[str, List[Set[str]]] = {}

    async def _plex(self) -> PlexService:
        """
        PlexService built from the stored credentials.

        PlexService takes the token itself, not a session, so the credentials
        are read here once per adapter.
        """
        if self._service is None:
            result = await self._db.execute(
                select(Config).where(
                    Config.key.in_(
                        ("plex_auth_token", "plex_server_name", "plex_server_url")
                    )
                )
            )
            config = {row.key: row.value for row in result.scalars().all()}

            token = config.get("plex_auth_token")
            if not token:
                raise MediaServerError("Plex is not configured. Complete setup first.")

            self._service = PlexService(
                encrypted_token=str(token),
                server_name=(
                    str(config["plex_server_name"])
                    if config.get("plex_server_name")
                    else None
                ),
                server_url=config.get("plex_server_url") or None,
            )
        return self._service

    async def test_connection(self) -> ConnectionInfo:
        result = await asyncio.to_thread((await self._plex()).test_connection)
        if not result.get("success"):
            return {"success": False, "error": str(result.get("error", "unknown"))}
        return {
            "success": True,
            "server_name": str(result.get("server_name", "")),
            "version": str(result.get("version", "")),
        }

    async def get_libraries(
        self, library_type: Optional[str] = None
    ) -> List[LibraryInfo]:
        return await asyncio.to_thread((await self._plex()).get_libraries, library_type)

    async def find_duplicate_movies(self, library_name: str) -> List[DuplicateGroup]:
        return await asyncio.to_thread(
            self._duplicate_movies, await self._library(library_name)
        )

    async def find_duplicate_episodes(self, library_name: str) -> List[DuplicateGroup]:
        return await asyncio.to_thread(
            self._duplicate_episodes, await self._library(library_name)
        )

    def _duplicate_movies(self, library: LibrarySection) -> List[DuplicateGroup]:
        """
        Movies stored as more than one file.

        Plex expresses this two ways: one movie carrying several media versions,
        and separate entries it flags as duplicates of each other. Both land in
        the same group, keyed on title and year.
        """
        grouped: dict[str, list] = {}

        for movie in library.all():
            if len(self._playable_media(movie)) > 1:
                grouped.setdefault(self._movie_key(movie), []).append(movie)

        for movie in library.search(duplicate=True):
            # A single entry holding nothing but a sample is not a duplicate.
            if len(self._playable_media(movie)) < 2:
                continue
            group = grouped.setdefault(self._movie_key(movie), [])
            if movie not in group:
                group.append(movie)

        groups = []
        for movies in grouped.values():
            files = self._collect_files(movies, movies[0].title)
            if files:
                groups.append(
                    DuplicateGroup(
                        item_id=str(movies[0].ratingKey),
                        title=movies[0].title,
                        files=files,
                    )
                )

        logger.info(
            f"Plex library '{library.title}': {len(groups)} movie(s) with duplicates"
        )
        return groups

    def _duplicate_episodes(self, library: LibrarySection) -> List[DuplicateGroup]:
        """Episodes stored as more than one file."""
        groups = []
        # Plex lists a file with two episodes under both of them
        episodes: Dict[str, Set[int]] = {}

        for episode in library.search(libtype="episode"):
            if len(self._playable_media(episode)) > 1:
                title = self._episode_title(episode)
                files = self._collect_files([episode], title)
                if files:
                    groups.append(
                        DuplicateGroup(
                            item_id=str(episode.ratingKey), title=title, files=files
                        )
                    )
            for media in self._playable_media(episode):
                episodes.setdefault(media.parts[0].file, set()).add(episode.ratingKey)

        add_shared_files(self.shared_files, episodes)
        logger.info(
            f"Plex library '{library.title}': {len(groups)} episode(s) with duplicates"
        )
        return groups

    async def get_library_paths(self, library_name: str) -> List[str]:
        return list(getattr(await self._library(library_name), "locations", []))

    async def refresh_item(self, item_id: str) -> bool:
        return await asyncio.to_thread((await self._plex()).refresh_item, item_id)

    async def refresh_path(self, path: str) -> bool:
        return await asyncio.to_thread((await self._plex()).refresh_path, path)

    async def refresh_library(self, library_name: str) -> bool:
        return await asyncio.to_thread(
            (await self._plex()).refresh_library, library_name
        )

    async def _library(self, library_name: str) -> LibrarySection:
        try:
            return await asyncio.to_thread(
                (await self._plex()).get_library, library_name
            )
        except ValueError as e:
            raise MediaServerError(str(e))

    @staticmethod
    def _movie_key(movie) -> str:
        return f"{movie.title}|{movie.year}" if movie.year else movie.title

    @staticmethod
    def _episode_title(episode) -> str:
        show = getattr(episode, "grandparentTitle", None) or "Unknown Show"
        return (
            f"{show} - S{episode.seasonNumber:02d}E{episode.episodeNumber:02d}"
            f" - {episode.title}"
        )

    @staticmethod
    def _playable_media(item) -> list:
        """Media versions that are an actual release rather than a sample."""
        return [
            media
            for media in item.media
            if media.parts
            and media.parts[0].file
            and not is_sample_file(media.parts[0].file, SERVER_SAMPLE_PATTERNS)
        ]

    def _collect_files(self, items: Sequence, title: str) -> List[MediaMetadata]:
        """Describe every playable file of these items."""
        files: List[MediaMetadata] = []

        for item in items:
            try:
                # checkFiles makes Plex re-verify the paths it reports, which is
                # how a file moved behind its back gets noticed.
                item.reload(checkFiles=True)
            except Exception as e:
                logger.warning(f"Could not reload '{title}' from Plex: {e}")

            for media in self._playable_media(item):
                part = media.parts[0]
                probe = probe_file(part.file)
                if not probe.exists:
                    logger.warning(f"Plex reports a missing file: {part.file}")

                files.append(
                    MediaMetadata(
                        file_path=part.file,
                        file_size=part.size or probe.size,
                        resolution=media.videoResolution,
                        video_codec=media.videoCodec,
                        audio_codec=getattr(media, "audioCodec", None),
                        bitrate=media.bitrate,
                        width=media.width,
                        height=media.height,
                        inode=probe.inode,
                        is_hardlink=probe.is_hardlink,
                    )
                )

        return files
