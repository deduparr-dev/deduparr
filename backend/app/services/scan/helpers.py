"""
Shared helper functions for duplicate scanning operations
Extracts common logic from scan routes for processing duplicate media
"""

import json
import logging
import os
from typing import Dict, List, Literal, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DuplicateFile, DuplicateSet
from app.models.duplicate import DuplicateStatus, MediaType, encode_inode
from app.services.arr.quality import (
    ArrQuality,
    ArrQualityRanker,
    ArrQualityUnavailable,
    RankedFile,
    rank_by_arr_quality,
)
from app.services.scan.scoring_engine import MediaMetadata, ScoringEngine

logger = logging.getLogger(__name__)

MediaItem = Literal["movie", "episode"]


def build_file_metadata(
    metadata: MediaMetadata, arr_quality: Optional[ArrQuality] = None
) -> str:
    """Serialize file metadata for storage on a DuplicateFile"""
    file_metadata: Dict[str, str | int | None] = {
        "resolution": metadata.resolution,
        "video_codec": metadata.video_codec,
        "audio_codec": metadata.audio_codec,
        "bitrate": metadata.bitrate,
        "width": metadata.width,
        "height": metadata.height,
    }
    if arr_quality:
        file_metadata["arr_quality"] = arr_quality.quality_name
        file_metadata["arr_custom_format_score"] = arr_quality.custom_format_score
    return json.dumps(file_metadata)


async def rank_files(
    files_metadata: List[MediaMetadata],
    media_type: MediaType,
    title: str,
    scoring_engine: ScoringEngine,
    custom_rules: List[dict],
    logger_inst: logging.Logger,
    arr_ranker: Optional[ArrQualityRanker] = None,
) -> Tuple[List[RankedFile], Dict[str, ArrQuality]]:
    """
    Rank the files of a duplicate set and mark the one to keep

    Uses Deduparr's score, or the Radarr/Sonarr quality profile when an
    ArrQualityRanker is given and every file can be evaluated by the *arr.

    Returns:
        Tuple of (ranked files, ArrQuality per file path - empty if not used)
    """
    ranked = scoring_engine.rank_duplicates(files_metadata, custom_rules)
    if arr_ranker is None:
        return ranked, {}

    try:
        arr_qualities = await arr_ranker.evaluate(
            media_type, [m.file_path for m in files_metadata]
        )
        ranked = rank_by_arr_quality(ranked, arr_qualities)
    except ArrQualityUnavailable as e:
        logger_inst.warning(
            f"'{title}': *arr quality profile unavailable ({e}), "
            f"using Deduparr score to choose the file to keep"
        )
        return ranked, {}

    for metadata, score, keep in ranked:
        quality = arr_qualities[metadata.file_path]
        logger_inst.info(
            f"'{title}': {'keep' if keep else 'delete'} {metadata.file_path} - "
            f"{quality.quality_name} (profile rank {quality.quality_rank}, "
            f"revision {quality.revision[0]}.{quality.revision[1]}, "
            f"custom format score {quality.custom_format_score}, score {score})"
        )
    return ranked, arr_qualities


def describe_file(
    file: DuplicateFile,
    metadata: MediaMetadata,
    score: int,
    keep: bool,
    arr_qualities: Dict[str, ArrQuality],
) -> DuplicateFile:
    """Store what a scan found and decided about a file"""
    file.file_size = metadata.file_size
    file.score = score
    file.keep = keep
    file.file_metadata = build_file_metadata(
        metadata, arr_qualities.get(metadata.file_path)
    )
    file.inode = encode_inode(metadata.inode)
    file.is_hardlink = metadata.is_hardlink
    return file


def has_changed(existing_set: DuplicateSet, current_files: List[MediaMetadata]) -> bool:
    """Whether a file of a set came, went or was replaced since the last scan"""
    current = {file.file_path: file.file_size for file in current_files}
    stored = {(file.file_path, file.file_size) for file in existing_set.files}
    return stored != set(current.items())


async def verify_and_update_existing_set(
    db: AsyncSession,
    existing_set: DuplicateSet,
    current_files_metadata: List[MediaMetadata],
    scoring_engine: ScoringEngine,
    custom_rules: List[dict],
    logger_inst: logging.Logger,
    arr_ranker: Optional[ArrQualityRanker] = None,
) -> Tuple[bool, int]:
    """
    Verify an existing duplicate set against current file state.
    Removes files that no longer exist on disk and updates the set.

    This handles cases where:
    - Files were deleted externally (outside Deduparr)
    - Files were deleted through Plex, Radarr/Sonarr, or manually
    - File paths changed due to library reorganization
    - A file was replaced by another one under the same name

    Args:
        db: Database session
        existing_set: The existing duplicate set to verify
        current_files_metadata: Fresh metadata from Plex scan
        scoring_engine: Scoring engine instance
        custom_rules: Custom scoring rules
        logger_inst: Logger instance to use
        arr_ranker: Rank files by *arr quality profile when set

    Returns:
        Tuple of (set_still_valid, files_removed_count)
        set_still_valid is False if the set should be deleted (< 2 files remaining)
    """
    current = {m.file_path: m for m in current_files_metadata}
    current_paths = set(current)
    db_file_paths = {f.file_path for f in existing_set.files}

    # Find files in DB that are no longer in Plex
    removed_paths = db_file_paths - current_paths
    # Find new files in Plex that aren't in DB
    new_paths = [path for path in current if path not in db_file_paths]

    if len(current_paths) < 2:
        # Not enough files remaining - delete the set
        logger_inst.info(
            f"Removing duplicate set '{existing_set.title}' - only {len(current_paths)} file(s) remaining"
        )
        await db.delete(existing_set)
        return False, len(removed_paths)

    if not has_changed(existing_set, current_files_metadata):
        return True, 0

    logger_inst.info(
        f"'{existing_set.title}': {len(removed_paths)} file(s) gone, "
        f"{len(new_paths)} new"
    )
    for file in list(existing_set.files):
        if file.file_path in removed_paths:
            existing_set.files.remove(file)

    paths = [file.file_path for file in existing_set.files] + new_paths
    ranked, arr_qualities = await rank_files(
        [current[path] for path in paths],
        existing_set.media_type,
        existing_set.title,
        scoring_engine,
        custom_rules,
        logger_inst,
        arr_ranker,
    )
    ranking = {m.file_path: (m, score, keep) for m, score, keep in ranked}
    existing_set.files.extend(DuplicateFile(file_path=path) for path in new_paths)
    for file in existing_set.files:
        describe_file(file, *ranking[file.file_path], arr_qualities)
    space_to_reclaim = sum(f.file_size for f in existing_set.files if not f.keep)
    existing_set.space_to_reclaim = space_to_reclaim

    logger_inst.info(
        f"Updated duplicate set '{existing_set.title}': "
        f"{len(existing_set.files)} files, {space_to_reclaim:,} bytes to reclaim"
    )
    return True, len(removed_paths)


def validate_duplicate_files(
    files_metadata: List[MediaMetadata], title: str, logger_inst: logging.Logger
) -> Optional[str]:
    """
    Validate that files are true duplicates (not hardlinks, all files exist, etc.)

    Args:
        files_metadata: List of file metadata
        title: Title of the media (for logging)
        logger_inst: Logger instance to use

    Returns:
        Error message if validation fails, None if valid
    """
    if len(files_metadata) < 2:
        return (
            f"Only {len(files_metadata)} non-sample file(s) remaining, need at least 2"
        )

    missing_files = [m for m in files_metadata if m.inode is None]
    if missing_files:
        logger_inst.warning(
            f"'{title}' has {len(missing_files)} missing file(s) out of {len(files_metadata)} total. "
            f"Plex may have stale references."
        )
        return "Has missing files"

    inodes = [m.inode for m in files_metadata if m.inode is not None]
    if inodes and len(set(inodes)) == 1:
        sizes = [m.file_size for m in files_metadata]
        if len(set(sizes)) == 1:
            logger_inst.info(
                f"Skipping '{title}' - all {len(files_metadata)} files are hardlinks "
                f"(same inode: {inodes[0]}, size: {sizes[0]:,} bytes), not real duplicates"
            )
            return "All files are hardlinks, not true duplicates"
        else:
            logger_inst.warning(
                f"'{title}' has files with same inode but different sizes - possible filesystem corruption"
            )

    # Check for identical files (same size and same filename - likely copies)

    sizes = [m.file_size for m in files_metadata]
    filenames = [os.path.basename(m.file_path).lower() for m in files_metadata]
    full_paths = [m.file_path for m in files_metadata]

    # Only skip if files have same size, same filename, AND same parent directory
    # (which would mean Plex has duplicate entries for the same physical file)
    if len(set(sizes)) == 1 and len(set(filenames)) == 1:
        # Check if all files are in the same directory
        parent_dirs = [os.path.dirname(path) for path in full_paths]
        if len(set(parent_dirs)) == 1:
            # All files are in same directory with same name and size - Plex duplicate entry bug
            logger_inst.info(
                f"Skipping '{title}' - all {len(files_metadata)} Plex entries point to same file "
                f"(same directory: {parent_dirs[0]}, filename: {filenames[0]}), not real duplicates"
            )
            return "All Plex entries point to same file, not true duplicates"
        else:
            # Same filename and size but different directories - these ARE real duplicates!
            logger_inst.debug(
                f"'{title}' has {len(files_metadata)} files with same name and size in different directories - "
                f"these are real duplicates to process"
            )

    return None


async def create_duplicate_set(
    db: AsyncSession,
    media_server: str,
    item_id: str,
    title: str,
    media_type: MediaType,
    files_metadata: List[MediaMetadata],
    scoring_engine: ScoringEngine,
    custom_rules: List[dict],
    logger_inst: logging.Logger,
    arr_ranker: Optional[ArrQualityRanker] = None,
) -> bool:
    """
    Create a duplicate set with ranked files

    Args:
        db: Database session
        item_id: Plex item ID
        title: Title of the media
        media_type: Type of media (MOVIE or EPISODE)
        files_metadata: List of file metadata
        scoring_engine: Scoring engine instance
        custom_rules: Custom scoring rules
        logger_inst: Logger instance to use
        arr_ranker: Rank files by *arr quality profile when set

    Returns:
        True if set was created
    """
    ranked_files, arr_qualities = await rank_files(
        files_metadata,
        media_type,
        title,
        scoring_engine,
        custom_rules,
        logger_inst,
        arr_ranker,
    )

    space_to_reclaim = sum(
        metadata.file_size for metadata, score, keep in ranked_files if not keep
    )

    db.add(
        DuplicateSet(
            media_server=media_server,
            item_id=item_id,
            title=title,
            media_type=media_type,
            status=DuplicateStatus.PENDING,
            space_to_reclaim=space_to_reclaim,
            files=[
                describe_file(
                    DuplicateFile(file_path=metadata.file_path),
                    metadata,
                    score,
                    keep,
                    arr_qualities,
                )
                for metadata, score, keep in ranked_files
            ],
        )
    )

    logger_inst.info(f"Created duplicate set for {media_type.value}: {title}")
    return True


async def cleanup_stale_set(
    db: AsyncSession, existing_set, reason: str, logger_inst: logging.Logger
) -> None:
    """
    Clean up a stale duplicate set

    Args:
        db: Database session
        existing_set: Existing duplicate set to clean up
        reason: Reason for cleanup (for logging)
        logger_inst: Logger instance to use
    """
    if existing_set:
        logger_inst.info(
            f"Cleaning up stale duplicate set for {existing_set.media_type.value}: {existing_set.title} ({reason})"
        )
        await db.delete(existing_set)
