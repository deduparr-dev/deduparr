"""
Deletion pipeline for orchestrating multi-stage file deletion
"""

import asyncio
import logging
import os
import shutil
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import DeletionHistory, DuplicateFile, DuplicateSet
from app.models.duplicate import DuplicateStatus, MediaType
from app.services.arr.client import ArrClientError
from app.services.arr.helpers import follow_kept_copy_enabled, kept_file_is_in_item
from app.services.media_server import (
    MediaServer,
    MediaServerType,
    get_media_server,
    get_media_servers,
    selected_libraries,
)
from app.services.media_server.file_probe import is_video_file
from app.services.download.qbittorrent_service import QBittorrentService
from app.services.arr.radarr_service import RadarrService
from app.services.arr.sonarr_service import SonarrService

logger = logging.getLogger(__name__)

# One deletion at a time, whether a set's own, Delete All or the scheduled one.
# Two running together both work through the same set: each deletes its files
# and records them, so the history and the Dashboard count every file twice.
# A scan holds it too, as it stores what it read minutes before.
deletion_lock = asyncio.Lock()
# Held while a user changes what to keep, and while a deletion reads it. A change
# is stored before a deletion reads it, or refused as one is running.
keep_lock = asyncio.Lock()

# Folders a release ships beside its video. They go with it once no other
# video shares the directory.
RELEASE_SUBDIRS = {"sample", "subs", "proof", "extras"}


@dataclass
class SetDeletion:
    """What deleting one duplicate set did."""

    files_deleted: int = 0
    space_reclaimed: int = 0
    errors: list[str] = field(default_factory=list)
    # Deleted, but with something worth knowing, such as an unconfigured *arr
    warnings: list[str] = field(default_factory=list)


def _leads_to(path: str, others: Collection[str]) -> bool:
    """Whether a path is the same file or folder as another, by any link or mount"""
    return os.path.exists(path) and any(
        os.path.samefile(path, other) for other in others
    )


def _steps(path: str) -> list[str]:
    """Every folder and link that a path runs over, and the file it ends at"""
    steps, here, names = [], "/", path.split("/")
    while names:
        step = os.path.normpath(os.path.join(here, names.pop(0)))
        steps.append(step)
        if os.path.islink(step):
            target = os.readlink(step)
            here = "/" if target.startswith("/") else here
            names = target.split("/") + names
        else:
            here = step
    return steps


def _holds(folder: str, paths: Collection[str]) -> bool:
    """Whether one of the paths is in a folder or runs over it"""
    steps = [step for path in paths for step in _steps(path)]
    return _leads_to(folder, steps) or any(
        _leads_to(os.path.join(parent, name), steps)
        for parent, folders, files in os.walk(folder)
        for name in (*folders, *files)
    )


def _check_disk_is_as_scanned(
    file: DuplicateFile,
    kept_files: list[DuplicateFile],
    unwanted_files: list[DuplicateFile],
) -> None:
    """
    Refuse to delete a file when that could take a kept one, as the disk is now, or
    when one of the set's files to delete was replaced: the new one can be better.

    Plex and Jellyfin list the same files as two sets, which can keep different
    copies: deleting through one can take the other's kept file. Since the scan,
    files can also have been renamed or replaced, and a link or a second mount
    can lead from a kept path to the file to delete.
    """
    if not kept_files or not all(
        os.path.isfile(kept.file_path)
        and os.path.getsize(kept.file_path) == kept.file_size
        for kept in kept_files
    ):
        raise ValueError(
            "a file to keep is not on disk as the scan found it. Scan again."
        )

    if any(
        os.path.isfile(unwanted.file_path)
        and os.path.getsize(unwanted.file_path) != unwanted.file_size
        for unwanted in unwanted_files
    ):
        raise ValueError("a file to delete was replaced since the scan. Scan again.")

    folder, name = os.path.split(file.file_path)
    for step in [step for kept in kept_files for step in _steps(kept.file_path)]:
        kept_folder, kept_name = os.path.split(step)
        if (
            _leads_to(file.file_path, [step])
            and os.path.samefile(folder, kept_folder)
            # Two names are one entry on a mount that ignores case: it lists one
            and len({name, kept_name}.intersection(os.listdir(folder))) < 2
        ):
            raise ValueError("a file to keep is at its path now. Scan again.")


class DeletionPipeline:
    """Orchestrates multi-stage deletion process"""

    def __init__(self, db: AsyncSession, dry_run: bool = True):
        """
        Initialize deletion pipeline

        Args:
            db: Database session
            dry_run: If True, simulate deletions without actually executing them
        """
        # A file both servers list counts once in a run, dry or not
        self._counted_paths: set[str] = set()
        self.db = db
        self.dry_run = dry_run
        self.qbit_service = QBittorrentService(db)
        self.radarr_service = RadarrService(db)
        self.sonarr_service = SonarrService(db)
        # Library folders per media server, as the server reports them
        self._library_roots: dict[str, list[str]] = {}
        # Kept for the run with their connections: Plex's can take half a minute
        self._media_servers: dict[MediaServerType, MediaServer] = {}
        # What the current file's stages skipped: a note for the result, not an
        # error for the history
        self._not_configured: list[str] = []

    async def _media_server(self, server_type: MediaServerType) -> MediaServer:
        """The run's one adapter for a media server"""
        if server_type not in self._media_servers:
            self._media_servers[server_type] = await get_media_server(
                self.db, server_type
            )
        return self._media_servers[server_type]

    async def _find_library_roots(self, server_name: str) -> None:
        """Ask a media server for its library folders, once in a run"""
        if self.dry_run or server_name in self._library_roots:
            return
        self._library_roots[server_name] = []
        try:
            server = await self._media_server(MediaServerType(server_name))
            self._library_roots[server_name] = [
                path
                for library in await server.get_libraries()
                for path in await server.get_library_paths(library["title"])
            ]
        except Exception as e:
            logger.warning(
                f"Leaving emptied folders in place: the library folders "
                f"of '{server_name}' are unknown ({e})"
            )

    def _remove(self, path: str) -> None:
        """Delete a file or directory tree, or on a dry run say it would."""
        if self.dry_run:
            logger.info(f"[DRY-RUN] Would delete: {path}")
        elif os.path.isdir(path):
            shutil.rmtree(path)
            logger.info(f"Deleted directory: {path}")
        else:
            os.remove(path)
            logger.info(f"Deleted: {path}")

    def _discard(self, path: str) -> None:
        """Remove something a deleted video left behind, if the mount allows it."""
        try:
            self._remove(path)
        except OSError as e:
            logger.debug(f"Could not delete {path}: {e}")

    @staticmethod
    def _owner(entry: str, stems: set[str]) -> Optional[str]:
        """The video a side file is named after: the longest stem it extends."""
        return max(
            (
                stem
                for stem in stems
                if entry.startswith(stem)
                and entry[len(stem) : len(stem) + 1] in (".", "-")
            ),
            key=len,
            default=None,
        )

    def _clean_up_after(
        self,
        video_path: str,
        library_roots: Collection[str],
        kept_paths: Collection[str],
    ) -> None:
        """
        Remove what a deleted video leaves behind.

        That is its own subtitles, .nfo and artwork and, once no other video
        shares the directory, the release's Sample/Subs/Proof/Extras folders
        and the directories left empty, up to a library folder: Radarr, Sonarr
        and the media server expect that to be there. A side file belongs to
        the video with the longest name it extends, so a kept version or an
        extra named after the deleted file keeps its own files.

        A series can be called "Extras" too: no such folder goes from a library
        folder, nor one with a kept file in it.
        """
        directory, name = os.path.split(video_path)
        if not os.path.isdir(directory):
            return

        libraries = [root for root in library_roots if os.path.isdir(root)]
        # Unknown when the media server cannot list its libraries
        in_library = any(
            video_path.startswith(os.path.join(root, "")) for root in libraries
        )

        stay = [*libraries, *kept_paths]

        entries = os.listdir(directory)
        stem = os.path.splitext(name)[0]
        # A media server lists more extensions than is_video_file() knows
        videos = {
            entry
            for entry in entries
            if is_video_file(entry)
            or _leads_to(os.path.join(directory, entry), kept_paths)
        }
        other_stems = {os.path.splitext(entry)[0] for entry in videos if entry != name}

        for entry in entries:
            path = os.path.join(directory, entry)
            if os.path.isdir(path):
                if (
                    not other_stems
                    and entry.lower() in RELEASE_SUBDIRS
                    and (self.dry_run or in_library)
                    and not os.path.islink(path)
                    and not _leads_to(directory, libraries)
                    and not _holds(path, stay)
                ):
                    self._discard(path)
            elif (
                entry not in videos
                and stem not in other_stems
                and self._owner(entry, other_stems | {stem}) == stem
            ):
                self._discard(path)

        if other_stems:
            return
        if self.dry_run:
            logger.info(
                f"[DRY-RUN] Would remove {directory} and its parents once empty"
            )
            return
        if not in_library:
            return

        try:
            while not os.listdir(directory) and not _holds(directory, stay):
                os.rmdir(directory)
                logger.info(f"Removed empty directory: {directory}")
                directory = os.path.dirname(directory)
        except OSError as e:
            logger.debug(f"Stopped removing empty directories at {directory}: {e}")

    async def delete_set(self, duplicate_set: DuplicateSet) -> SetDeletion:
        """
        Delete every file of a set not marked keep, then rescan the *arr once.

        A file counts as deleted once it is gone from disk. Anything less is an
        error and leaves the set pending, so it can be retried; a retry skips
        the files an earlier attempt already deleted.
        """
        outcome = SetDeletion()
        # Before anything is looked at or removed: it can take half a minute
        await self._find_library_roots(duplicate_set.media_server)
        kept = [file for file in duplicate_set.files if file.keep]
        unwanted = [file for file in duplicate_set.files if not file.keep]

        logger.info(
            f"Processing duplicate set '{duplicate_set.title}' (ID: {duplicate_set.id})"
        )
        for file in kept:
            logger.info(f"  KEEPING (score {file.score}): {file.file_path}")
        for file in unwanted:
            logger.info(f"  DELETING (score {file.score}): {file.file_path}")

        result = await self.db.execute(
            select(DeletionHistory.duplicate_file_id).where(
                DeletionHistory.duplicate_file_id.in_([file.id for file in unwanted]),
                DeletionHistory.deleted_from_disk.is_(True),
            )
        )
        already_deleted = set(result.scalars().all())

        for file in unwanted:
            if file.id in already_deleted:
                continue
            # Gone already when both servers list it and the other's set came first
            on_disk = os.path.isfile(file.file_path)
            links = os.stat(file.file_path).st_nlink if on_disk else 0
            try:
                _check_disk_is_as_scanned(file, kept, unwanted)
                history = await self.delete_file(file.id)
            except Exception as e:
                outcome.errors.append(f"Failed to delete {file.file_path}: {e}")
                continue

            if not history.deleted_from_disk:
                outcome.errors.append(
                    f"Failed to delete {file.file_path}: "
                    f"{history.error or 'it is still on disk'}"
                )
                continue

            if on_disk and file.file_path not in self._counted_paths:
                self._counted_paths.add(file.file_path)
                outcome.files_deleted += 1
                # A hardlink's data stays until its last link goes, as in a
                # season pack that seeds on
                if links - 1 - bool(history.qbit_torrent_hash) <= 0:
                    outcome.space_reclaimed += file.file_size
            note = "; ".join(filter(None, [*self._not_configured, history.error]))
            if note:
                outcome.warnings.append(note)

        for error in outcome.errors:
            logger.error(error)

        if outcome.files_deleted and kept:
            try:
                await self.rescan_for_kept_file(
                    duplicate_set.media_type, kept[0].file_path, duplicate_set.id
                )
            except Exception as e:
                # The duplicates are gone either way; what is left is for the user
                outcome.warnings.append(str(e))

        if not self.dry_run and not outcome.errors:
            duplicate_set.status = DuplicateStatus.PROCESSED
            duplicate_set.space_to_reclaim = outcome.space_reclaimed + sum(
                file.file_size for file in unwanted if file.id in already_deleted
            )
            await self.db.commit()
        return outcome

    async def delete_file(
        self,
        duplicate_file_id: int,
    ) -> DeletionHistory:
        """
        Execute full deletion pipeline for a file

        Args:
            duplicate_file_id: ID of the DuplicateFile to delete

        Returns:
            DeletionHistory record

        Raises:
            ValueError: If file not found or already has deletion history
        """
        self._not_configured = []
        result = await self.db.execute(
            select(DuplicateFile)
            .options(
                selectinload(DuplicateFile.duplicate_set).selectinload(
                    DuplicateSet.files
                )
            )
            .where(DuplicateFile.id == duplicate_file_id)
        )
        duplicate_file = result.scalar_one_or_none()

        if not duplicate_file:
            raise ValueError(f"DuplicateFile {duplicate_file_id} not found")

        existing_history = (
            await self.db.execute(
                select(DeletionHistory).where(
                    DeletionHistory.duplicate_file_id == duplicate_file_id
                )
            )
        ).scalar_one_or_none()
        if existing_history:
            if existing_history.deleted_from_disk:
                raise ValueError(
                    f"Deletion already in progress or completed for file {duplicate_file_id}"
                )
            if not self.dry_run:
                # An earlier attempt left the file in place; this one starts over
                await self.db.delete(existing_history)
                await self.db.flush()

        file_path = duplicate_file.file_path

        if self.dry_run:
            logger.info(f"[DRY-RUN] Would delete file: {file_path}")
            logger.info("[DRY-RUN] Simulating deletion pipeline stages...")
            # Create a temporary history object for simulation (not saved to DB)
            history = DeletionHistory(
                duplicate_file_id=duplicate_file_id,
                deleted_at=datetime.now(timezone.utc),
            )
            await self._execute_deletion_stages(duplicate_file, history)
            # Don't commit in dry-run mode
            logger.info(
                f"[DRY-RUN] Deletion simulation completed for file: {file_path}"
            )
            return history
        else:
            logger.info(f"Starting deletion pipeline for file: {file_path}")
            history = DeletionHistory(
                duplicate_file_id=duplicate_file_id,
                deleted_at=datetime.now(timezone.utc),
            )
            self.db.add(history)
            # Radarr or Sonarr can take its time to delete the file, and SQLite
            # lets nobody else write while a write is open
            await self.db.commit()

        try:
            await self._execute_deletion_stages(duplicate_file, history)
            await self.db.commit()
            logger.info(f"Deletion pipeline completed for file: {file_path}")
            return history

        except Exception as e:
            logger.error(f"Deletion pipeline failed for {file_path}: {e}")

            history.error = str(e)
            await self.db.commit()
            raise

    async def _execute_deletion_stages(
        self,
        duplicate_file: DuplicateFile,
        history: DeletionHistory,
    ):
        """
        Execute all deletion stages in optimal order

        Deletion flow:
        1. Remove from *arr and DELETE FILES (Radarr/Sonarr deletes via API)
        2. Remove item from qBittorrent and delete any remaining files
        3. Delete the file if still on disk, and what it leaves behind
        4. Refresh the item on the media server that reported it
        5. *arr rescan - once per set, after all of its files (delete_set)
        """
        file_path = duplicate_file.file_path
        arr_type = None
        item_hash = None
        arr_media_id = None
        kept_files = self._kept_files(duplicate_file)
        # Asked before any stage removes the file
        was_on_disk = os.path.isfile(file_path)

        try:
            # Stage 1: Remove from *arr and delete files
            arr_type, arr_media_id = await self._stage_arr_removal(
                duplicate_file, history
            )
            await self.db.commit()

            # Stage 2: Remove item from qBittorrent (deletes any remaining files)
            item_hash = await self._stage_qbittorrent_removal(
                duplicate_file, history, kept_files
            )
            await self.db.commit()

            # Stage 3: Delete the file if it is still there, and its leftovers
            await self._stage_disk_removal(
                file_path,
                history,
                was_on_disk,
                self._library_roots.get(duplicate_file.duplicate_set.media_server, []),
                [file.file_path for file in kept_files],
            )
            await self.db.commit()

            # Stage 4: Refresh the item on the media server that reported it, and
            # tell every other server the file is gone. They can be slow to answer,
            # so nothing is left uncommitted meanwhile: that would lock SQLite
            await self._stage_media_server_refresh(history, duplicate_file)
            await self.db.commit()
            await self._tell_other_servers(duplicate_file)

            # Store metadata in history
            history.arr_type = arr_type
            history.arr_media_id = arr_media_id
            history.qbit_torrent_hash = item_hash
            await self.db.commit()

        except Exception as e:
            # A dry run removed nothing, and its history was never saved
            if not self.dry_run:
                logger.error(f"Deletion stage failed, attempting rollback: {e}")
                await self._rollback_deletion(history, item_hash, arr_type, file_path)
            raise

    @staticmethod
    def _kept_files(duplicate_file: DuplicateFile) -> list[DuplicateFile]:
        """The files kept in the set of the one being deleted"""
        return [
            file
            for file in duplicate_file.duplicate_set.files
            if file.keep and file.id != duplicate_file.id
        ]

    def _check_kept_copy_is_in_item(
        self, duplicate_file: DuplicateFile, item_path: str, arr_name: str
    ) -> None:
        """
        Refuse to delete what the *arr tracks when the kept copy is elsewhere.

        Only with the setting that lets the *arr follow a kept copy switched
        off. Following means deleting the tracked file and then pointing the
        item at the kept copy's folder, which leaves the item without a file
        when that folder cannot be imported, and moves a series away from its
        other seasons. Nothing has been removed yet when this raises.
        """
        kept_files = self._kept_files(duplicate_file)
        if kept_files and not kept_file_is_in_item(item_path, kept_files[0].file_path):
            raise ValueError(
                f"{arr_name} tracks {duplicate_file.file_path} in {item_path}, and "
                f"the kept copy {kept_files[0].file_path} is in another folder. "
                "'Let Radarr/Sonarr Follow the Kept Copy' is off in Settings, so "
                f"nothing was deleted. Point {arr_name} at the kept copy's folder "
                "and rescan it, or keep the file it tracks."
            )

    async def _stage_qbittorrent_removal(
        self,
        duplicate_file: DuplicateFile,
        history: DeletionHistory,
        kept_files: list[DuplicateFile],
    ) -> Optional[str]:
        """
        Stage 2: Remove the file's torrent from qBittorrent, with its data

        CRITICAL: This must complete BEFORE *arr rescan to ensure the deleted file
        is fully removed and won't be re-imported.

        The torrent stays, and the disk stage removes just the file, when
        removing it would take more than this file:
        - it holds a kept file, by its path or, as the *arr can rename a file on
          import, by its size
        - the torrent holds other videos too, as a season pack does
        - there is no kept file and this is the only torrent holding the file

        Returns:
            Hash of the removed torrent
        """
        file_path = duplicate_file.file_path
        try:
            match = await self.qbit_service.find_item_by_file_path(
                file_path,
                duplicate_file.file_size,
                duplicate_file.duplicate_set.media_type == MediaType.EPISODE,
            )

            if not match:
                # Not finding the item is OK - file might have been manually added
                # or acquired outside of qBittorrent. We'll clean it up in disk stage.
                history.deleted_from_qbit = True
                logger.info(
                    "Item not found in qBittorrent (file may have been added manually). "
                    "Will attempt disk cleanup in next stage."
                )
                return None

            kept_paths = [file.file_path for file in kept_files]
            kept_sizes = [file.file_size for file in kept_files]
            if any(
                size in kept_sizes or _leads_to(path, kept_paths)
                for path, size in match.files
            ):
                logger.info(
                    f"Torrent {match.hash} holds a kept file. Leaving it in "
                    "qBittorrent; the disk stage removes only this file."
                )
                history.deleted_from_qbit = True
                return None

            if not kept_files and match.count <= 1:
                # No kept file AND only 1 torrent - DANGER!
                logger.warning(
                    f"Skipping qBittorrent deletion - only 1 torrent found and no other file to keep. "
                    f"Cannot delete the last copy! File: {file_path}"
                )
                history.error = (
                    f"{history.error}; Only 1 torrent exists and no kept file - cannot delete last copy"
                    if history.error
                    else "Only 1 torrent exists and no kept file - cannot delete last copy"
                )
                history.deleted_from_qbit = False
                return None

            if match.holds_other_videos:
                logger.info(
                    f"Torrent {match.hash} holds other videos too. Leaving it in "
                    "qBittorrent; the disk stage removes only this file."
                )
                history.deleted_from_qbit = True
                return None

            if self.dry_run:
                logger.info(
                    f"[DRY-RUN] Would remove item {match.hash} from qBittorrent (with files)"
                )
            else:
                await self.qbit_service.remove_item(match.hash, delete_files=True)
                logger.info(
                    f"Removed item {match.hash} from qBittorrent and deleted files"
                )
            history.deleted_from_qbit = True
            return match.hash

        except ValueError as e:
            if "configuration not found" in str(e):
                error_msg = "qBittorrent not configured"
                logger.info(f"{error_msg}, skipping item removal for {file_path}")
                self._not_configured.append(error_msg)
                history.deleted_from_qbit = False
                return None
            logger.error(f"qBittorrent removal failed: {e}")
            raise
        except Exception as e:
            logger.error(f"qBittorrent removal failed: {e}")
            raise

    async def _stage_arr_removal(
        self, duplicate_file: DuplicateFile, history: DeletionHistory
    ) -> tuple[Optional[str], Optional[int]]:
        """
        Stage 1: Remove file from Radarr/Sonarr (deletes file from disk via API)

        Radarr/Sonarr's delete API removes the file from disk AND their database.
        Since this file is part of a duplicate set, we know there's at least one
        other version (marked keep=True), so the rescan will find and import it.

        Returns:
            Tuple of (arr_type, media_id) where:
            - arr_type: 'radarr', 'sonarr', or None
            - media_id: movie_id or series_id for rescanning
        """
        file_path = duplicate_file.file_path

        # duplicate_file.duplicate_set is already loaded via selectinload
        media_type = duplicate_file.duplicate_set.media_type

        try:
            if media_type == MediaType.MOVIE:
                movie = await self.radarr_service.find_movie_by_file_path(file_path)
                if movie and "movieFile" in movie:
                    movie_id = movie["id"]
                    if not await follow_kept_copy_enabled(self.db):
                        self._check_kept_copy_is_in_item(
                            duplicate_file, movie.get("path", ""), "Radarr"
                        )

                    logger.info(
                        f"Found movie '{movie.get('title')}' (ID: {movie_id}) in Radarr. "
                        f"Deleting this version via Radarr API (includes disk deletion)."
                    )

                    if self.dry_run:
                        logger.info(
                            f"[DRY-RUN] Would remove movie file from Radarr (and disk): {file_path}"
                        )
                        history.deleted_from_arr = True
                        history.deleted_from_disk = True
                    else:
                        # Radarr's delete API removes from database AND disk
                        await self.radarr_service.delete_movie_file(
                            movie_id, movie["movieFile"]["id"]
                        )
                        history.deleted_from_arr = True
                        history.deleted_from_disk = True
                        logger.info(
                            "Removed movie file from Radarr (file deleted from disk by Radarr API)"
                        )
                    return "radarr", movie_id
                else:
                    # Movie not tracked in Radarr (orphaned file)
                    history.deleted_from_arr = False
                    logger.info(
                        f"Movie not tracked in Radarr (orphaned/old file): {file_path}. "
                        "Will delete via qBittorrent and disk cleanup stages."
                    )
                    return "radarr", None

            elif media_type == MediaType.EPISODE:
                episode = await self.sonarr_service.find_episode_by_file_path(file_path)
                if episode and "episodeFile" in episode:
                    series_id = episode["seriesId"]
                    if not await follow_kept_copy_enabled(self.db):
                        self._check_kept_copy_is_in_item(
                            duplicate_file,
                            await self.sonarr_service.get_series_path(series_id),
                            "Sonarr",
                        )

                    logger.info(
                        f"Found {file_path} in Sonarr (series {series_id}). "
                        f"Deleting this version via Sonarr API (includes disk deletion)."
                    )

                    if self.dry_run:
                        logger.info(
                            f"[DRY-RUN] Would remove episode file from Sonarr (and disk): {file_path}"
                        )
                        history.deleted_from_arr = True
                        history.deleted_from_disk = True
                    else:
                        # Sonarr's delete API removes from database AND disk
                        await self.sonarr_service.delete_episode_file(
                            series_id, episode["episodeFile"]["id"]
                        )
                        history.deleted_from_arr = True
                        history.deleted_from_disk = True
                        logger.info(
                            "Removed episode file from Sonarr (file deleted from disk by Sonarr API)"
                        )
                    return "sonarr", series_id
                else:
                    # Episode not tracked in Sonarr (orphaned file)
                    history.deleted_from_arr = False
                    logger.info(
                        f"Episode not tracked in Sonarr (orphaned/old file): {file_path}. "
                        "Will delete via qBittorrent and disk cleanup stages."
                    )
                    return "sonarr", None

            else:
                raise ValueError(f"Unknown media type: {media_type}")

        except ValueError as e:
            if "configuration not found" in str(e):
                service_name = "Radarr" if media_type == MediaType.MOVIE else "Sonarr"
                error_msg = f"{service_name} not configured"
                logger.info(
                    f"{error_msg}, will delete via qBittorrent and disk cleanup: {file_path}"
                )
                self._not_configured.append(error_msg)
                history.deleted_from_arr = False
                return None, None
            logger.error(f"*arr removal failed: {e}")
            raise
        except Exception as e:
            logger.error(f"*arr removal failed: {e}")
            raise

    async def _stage_disk_removal(
        self,
        file_path: str,
        history: DeletionHistory,
        was_on_disk: bool,
        library_roots: Collection[str] = (),
        kept_paths: Collection[str] = (),
    ):
        """
        Stage 3: Delete the file if it is still on disk, then what it leaves behind

        An *arr or qBittorrent can report a delete and leave the file, so the
        filesystem decides. This also covers files no service knows about.

        Args:
            file_path: The file's path as the media server reports it
            history: DeletionHistory record
            was_on_disk: Whether the file was there before any stage ran
            library_roots: The library folders of the server that reported the
                file, which emptied folders are removed up to; without the
                file's own, none are
            kept_paths: The files the set keeps
        """
        if not was_on_disk:
            if (
                history.deleted_from_arr
                or history.deleted_from_qbit
                or await self._deleted_through_another_set(file_path)
            ):
                history.deleted_from_disk = True
                logger.info(f"Main file already deleted: {file_path}")
            else:
                error_msg = f"File not found for deletion: {file_path}"
                logger.error(error_msg)
                history.error = (
                    f"{history.error}; {error_msg}" if history.error else error_msg
                )
                history.deleted_from_disk = False
            return

        if os.path.isfile(file_path):
            # An *arr or qBittorrent delete can report success and leave the
            # file behind; the filesystem decides.
            if history.deleted_from_disk:
                logger.warning(
                    f"An earlier stage reported this file deleted but it is "
                    f"still on disk, removing it here: {file_path}"
                )
            try:
                self._remove(file_path)
            except OSError as e:
                error_msg = f"Could not delete {file_path}: {e.strerror or e}"
                logger.error(error_msg)
                history.error = (
                    f"{history.error}; {error_msg}" if history.error else error_msg
                )
                history.deleted_from_disk = False
                return

        try:
            self._clean_up_after(file_path, library_roots, kept_paths)
        except OSError as e:
            logger.warning(f"Could not clean up after {file_path}: {e}")
        history.deleted_from_disk = True

    async def _deleted_through_another_set(self, file_path: str) -> bool:
        """Whether the other server's set for this same file deleted it already"""
        result = await self.db.execute(
            select(DeletionHistory.id)
            .join(DuplicateFile, DeletionHistory.duplicate_file_id == DuplicateFile.id)
            .where(
                DuplicateFile.file_path == file_path,
                DeletionHistory.deleted_from_disk.is_(True),
            )
            .limit(1)
        )
        return result.first() is not None

    async def rescan_for_kept_file(
        self,
        media_type: MediaType,
        kept_file_path: str,
        duplicate_set_id: int | None = None,
    ):
        """
        Have Radarr/Sonarr re-read the set's movie or series from disk.

        The rescan imports the kept file and drops the deleted ones. The item
        comes from the deletion history, or from the kept file when the *arr
        tracks it already. When the *arr tracks neither file it can still hold
        a deleted one under a path of its own mount, so its whole library is
        rescanned.

        Args:
            media_type: MediaType.MOVIE or MediaType.EPISODE
            kept_file_path: Path to the file we kept
            duplicate_set_id: ID of the duplicate set (to query deletion history for arr_media_id)
        """
        arr_name = "Radarr" if media_type == MediaType.MOVIE else "Sonarr"
        arr_type = arr_name.lower()
        media_id = None
        if duplicate_set_id:
            media_id = await self._get_arr_media_id_from_history(
                duplicate_set_id, arr_type
            )
        if not media_id:
            media_id = await self._get_arr_media_id(
                arr_type, kept_file_path, media_type
            )

        if self.dry_run:
            target = f"item {media_id}" if media_id else "whole library"
            logger.info(f"[DRY-RUN] Would have {arr_name} rescan its {target}")
            return

        try:
            if media_type == MediaType.MOVIE:
                await self.radarr_service.rescan_movie(media_id, kept_file_path)
            else:
                await self.sonarr_service.rescan_series(media_id, kept_file_path)
        except ValueError as e:
            if "configuration not found" not in str(e):
                raise
            logger.info(f"{arr_name} not configured, skipping rescan")
            return
        except ArrClientError as e:
            raise ArrClientError(f"{arr_name} was not asked to rescan: {e}") from e

    async def _get_arr_media_id(
        self, arr_type: str, file_path: str, media_type: MediaType
    ) -> Optional[int]:
        """
        Get movie/series ID from *arr for a given file path.
        Reuses existing find_movie_by_file_path/find_episode_by_file_path methods.

        Args:
            arr_type: 'radarr' or 'sonarr'
            file_path: Path to the media file
            media_type: MediaType.MOVIE or MediaType.EPISODE

        Returns:
            movie_id or series_id if found, None otherwise
        """
        try:
            if arr_type == "radarr" and media_type == MediaType.MOVIE:
                movie = await self.radarr_service.find_movie_by_file_path(file_path)
                if movie:
                    logger.info(
                        f"Found movie '{movie.get('title')}' (ID: {movie['id']}) for file: {file_path}"
                    )
                    return movie["id"]

            elif arr_type == "sonarr" and media_type == MediaType.EPISODE:
                episode = await self.sonarr_service.find_episode_by_file_path(file_path)
                if episode:
                    logger.info(
                        f"Found series (ID: {episode['seriesId']}) for file: {file_path}"
                    )
                    return episode["seriesId"]

            logger.warning(f"Could not find media in {arr_type} for file: {file_path}")
            return None

        except ValueError as e:
            if "configuration not found" in str(e):
                logger.debug(f"{arr_type} not configured")
            else:
                logger.warning(f"Error querying {arr_type}: {e}")
            return None
        except Exception as e:
            logger.warning(f"Error querying {arr_type}: {e}")
            return None

    async def _get_arr_media_id_from_history(
        self, duplicate_set_id: int, arr_type: str
    ) -> Optional[int]:
        """
        Get arr_media_id from deletion history of deleted files in the duplicate set.

        When delete_file() runs, it saves arr_media_id in DeletionHistory.
        We query that to find the movie/series ID for targeted rescanning.

        Args:
            duplicate_set_id: ID of the duplicate set
            arr_type: 'radarr' or 'sonarr'

        Returns:
            arr_media_id if found in any deletion history, None otherwise
        """
        try:
            # Find any deletion history from this duplicate set that has arr_media_id
            stmt = (
                select(DeletionHistory.arr_media_id)
                .join(
                    DuplicateFile, DeletionHistory.duplicate_file_id == DuplicateFile.id
                )
                .where(DuplicateFile.set_id == duplicate_set_id)
                .where(DeletionHistory.arr_type == arr_type)
                .where(DeletionHistory.arr_media_id.is_not(None))
                .limit(1)
            )

            result = await self.db.execute(stmt)
            arr_media_id = result.scalar_one_or_none()

            if arr_media_id:
                logger.info(
                    f"Found {arr_type} media ID {arr_media_id} from deletion history for duplicate set {duplicate_set_id}"
                )
            else:
                logger.info(
                    f"No {arr_type} media ID found in deletion history for duplicate set {duplicate_set_id}"
                )

            return arr_media_id

        except Exception as e:
            logger.warning(f"Error querying deletion history for arr_media_id: {e}")
            return None

    async def _stage_media_server_refresh(
        self, history: DeletionHistory, duplicate_file: DuplicateFile
    ):
        """
        Stage 4: ask the media server that reported this set to re-read the item.

        It runs right after the file is deleted, so the server notices it is
        gone; the *arr rescans the set once every file is done. The other
        servers are told by ``_tell_other_servers``.
        """
        duplicate_set = duplicate_file.duplicate_set

        if self.dry_run:
            logger.info(
                f"[DRY-RUN] Would refresh {duplicate_set.media_server} item "
                f"for: {duplicate_file.file_path}"
            )
            history.media_server_refreshed = True
            return

        try:
            server_type = MediaServerType(duplicate_set.media_server)
        except ValueError:
            # Sets created by the dev disk scan belong to no server.
            logger.debug(
                f"No media server owns set {duplicate_set.id} "
                f"('{duplicate_set.media_server}') - nothing to refresh"
            )
            history.media_server_refreshed = True
            return

        try:
            server = await self._media_server(server_type)

            if await server.refresh_item(duplicate_set.item_id):
                history.media_server_refreshed = True
                logger.info(
                    f"Refreshed {server_type.value} item {duplicate_set.item_id}"
                )
                return

            # A targeted refresh can fail if the item is already gone, so fall
            # back to re-scanning the libraries the user selected.
            logger.warning("Targeted refresh failed - falling back to library scan")
            for library_name in await selected_libraries(self.db, server_type):
                await server.refresh_library(library_name)
            history.media_server_refreshed = True

        except Exception as e:
            # The file is already gone; the server catches up on its next scan.
            error_msg = f"{server_type.value.title()} refresh failed: {e}"
            logger.error(error_msg)
            history.error = (
                f"{history.error}; {error_msg}" if history.error else error_msg
            )

    async def _tell_other_servers(self, duplicate_file: DuplicateFile) -> None:
        """
        Tell every other configured media server that the file is gone.

        Plex and Jellyfin over the same media both list it, as a duplicate or as
        an item of its own, and the owning server's refresh reaches only its own
        item. They are told by the path the owning server reports. A server that
        misses it catches up on its own next scan.
        """
        path = duplicate_file.file_path
        owner = duplicate_file.duplicate_set.media_server
        for configured in await get_media_servers(self.db):
            if configured.type.value == owner:
                continue
            server = self._media_servers.setdefault(configured.type, configured)
            if self.dry_run:
                logger.info(f"[DRY-RUN] Would tell {server.type.value} {path} is gone")
            elif await server.refresh_path(path):
                logger.info(f"Told {server.type.value} {path} is gone")

    async def _rollback_deletion(
        self,
        history: DeletionHistory,
        item_hash: Optional[str],
        arr_type: Optional[str],
        file_path: str,
    ):
        """
        Attempt to rollback deletion stages

        Note: This is best-effort. Some operations (like file deletion)
        cannot be fully reversed.
        """
        logger.warning(f"Attempting rollback for {file_path}")

        rollback_needed = False

        # Check if file was actually deleted from disk (and still exists, indicating failed delete)
        if history.deleted_from_disk:
            # If file still exists, the "deletion" was actually just marking read-only filesystem as OK
            # If file doesn't exist, it was actually deleted
            if not os.path.exists(file_path):
                logger.error(
                    "Cannot restore deleted file - backup/recycle bin feature not implemented"
                )
                rollback_needed = True
            else:
                logger.debug(
                    "File still exists on disk (read-only filesystem, no actual deletion)"
                )

        # Only warn if *arr removal actually happened (item_hash or arr_type indicates actual removal)
        # If file wasn't found in *arr, deleted_from_arr=True but nothing was actually removed
        if history.deleted_from_arr and arr_type:
            logger.warning(
                f"File may have been removed from {arr_type} - check {arr_type} UI and re-import if needed"
            )
            rollback_needed = True

        if history.deleted_from_qbit and item_hash:
            logger.warning(
                f"Item {item_hash} removed from qBittorrent - manual re-add needed"
            )
            rollback_needed = True

        if rollback_needed:
            logger.error(
                "Rollback incomplete - some stages cannot be automatically reversed"
            )
        else:
            # No actual deletion occurred yet - safe to delete the history record
            # This allows the user to retry the deletion after fixing the issue
            logger.info(
                "Deletion failed before any destructive operations - removing failed history record to allow retry"
            )
            await self.db.delete(history)
            await self.db.commit()
