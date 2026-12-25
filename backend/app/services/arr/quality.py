"""
Rank duplicate files the way Radarr/Sonarr would, using the item's quality profile.

Mirrors the *arr upgrade logic (QualityModelComparer + custom format score):
1. Position of the quality in the profile (a quality group counts as one rank)
2. Revision (version, then real) - propers and repacks
3. Custom format score
"""

import logging
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Config
from app.models.duplicate import MediaType
from app.services.arr.client import (
    ArrClientError,
    ArrFile,
    MediaItem,
    QualityModel,
    QualityProfile,
    QualityRef,
    RadarrClient,
    Revision,
    SonarrClient,
)
from app.services.arr.radarr_service import RadarrService
from app.services.scan.scoring_engine import MediaMetadata
from app.services.arr.sonarr_service import SonarrService

logger = logging.getLogger(__name__)

PREFER_ARR_QUALITY_PROFILE_KEY = "prefer_arr_quality_profile"
# The width or height from which Radarr and Sonarr import a file as each resolution
IMPORT_RESOLUTIONS = ((2160, 3200, 2100), (1080, 1800, 1000), (720, 1200, 700))
# The profile that ranks the titles Radarr or Sonarr does not track
REFERENCE_PROFILE_KEYS = {
    MediaType.MOVIE: "radarr_reference_quality_profile",
    MediaType.EPISODE: "sonarr_reference_quality_profile",
}

RankedFile = Tuple[MediaMetadata, int, bool]


class ArrQualityUnavailable(Exception):
    """Raised when a duplicate set cannot be ranked by Radarr/Sonarr"""

    pass


@dataclass(frozen=True)
class ArrQuality:
    """How Radarr/Sonarr rates one file against the item's quality profile"""

    quality_name: str
    quality_rank: int
    revision: Tuple[int, int]
    custom_format_score: int
    # Only of a file not imported yet, whose quality /parse read from its name
    parsed_resolution: Optional[int] = None

    @property
    def sort_key(self) -> Tuple[int, Tuple[int, int], int]:
        return (self.quality_rank, self.revision, self.custom_format_score)


def get_quality_rank(profile: QualityProfile, quality_id: int) -> int:
    """
    Get the rank of a quality in a quality profile (higher is better).

    Profile items are ordered from lowest to highest. Qualities inside a group
    share the group's rank, like QualityModelComparer without group order.
    Returns -1 if the quality is not part of the profile.
    """
    for index, item in enumerate(profile.get("items") or []):
        quality = item.get("quality")
        if quality and quality.get("id") == quality_id:
            return index
        for group_item in item.get("items") or []:
            group_quality = group_item.get("quality")
            if group_quality and group_quality.get("id") == quality_id:
                return index
    return -1


def build_arr_quality(
    resource: ArrFile, profile: QualityProfile
) -> Optional[ArrQuality]:
    """
    Build an ArrQuality from a moviefile or episodefile resource, or a parsed file.

    Returns None if the *arr could not determine the file's quality.
    """
    quality_model = resource.get("quality") or QualityModel()
    quality = quality_model.get("quality") or QualityRef()
    quality_id = quality.get("id")
    # Quality id 0 is "Unknown": the *arr could not parse the file
    if not quality_id:
        return None

    revision = quality_model.get("revision") or Revision()

    score = resource.get("customFormatScore")
    if score is None:
        format_ids = {cf.get("id") for cf in resource.get("customFormats") or []}
        score = sum(
            item.get("score", 0)
            for item in profile.get("formatItems") or []
            if item.get("format") in format_ids
        )

    return ArrQuality(
        quality_name=quality.get("name", str(quality_id)),
        quality_rank=get_quality_rank(profile, quality_id),
        revision=(revision.get("version", 1), revision.get("real", 0)),
        custom_format_score=score,
        # Every file the *arr holds has an id
        parsed_resolution=None if "id" in resource else quality.get("resolution"),
    )


def _get_resolution(width: int, height: int) -> int:
    """2160, 1080, 720 or, for anything smaller, 0"""
    return next(
        (r for r, w, h in IMPORT_RESOLUTIONS if width >= w or height >= h),
        0,
    )


def rank_by_arr_quality(
    ranked_files: List[RankedFile], arr_qualities: Dict[str, ArrQuality]
) -> List[RankedFile]:
    """
    Re-rank files by *arr quality, keeping Deduparr's score as tie-breaker.

    Args:
        ranked_files: Output of ScoringEngine.rank_duplicates
        arr_qualities: ArrQuality for every file path in ranked_files

    Returns:
        List of tuples (metadata, score, keep) with only the best file kept

    Raises:
        ArrQualityUnavailable: If a name gives another resolution than the file has.
            /parse guesses one for a name without: 720p for "Film (2020).mkv"
    """
    for metadata, _, _ in ranked_files:
        parsed = arr_qualities[metadata.file_path].parsed_resolution
        width, height = metadata.width or 0, metadata.height or 0
        if (
            parsed
            and (width or height)
            and _get_resolution(0, parsed) != _get_resolution(width, height)
        ):
            raise ArrQualityUnavailable(
                f"{metadata.file_path} reads as {parsed}p by its name "
                f"and is {width}x{height}"
            )

    ordered = sorted(
        ranked_files,
        key=lambda x: (
            arr_qualities[x[0].file_path].sort_key,
            x[1],
            x[0].file_size,
        ),
        reverse=True,
    )
    return [(metadata, score, i == 0) for i, (metadata, score, _) in enumerate(ordered)]


def _is_in_folder(file_path: str, folder: Optional[str]) -> bool:
    if not folder:
        return False
    return file_path.startswith(folder.rstrip("/") + "/")


class ArrQualityRanker:
    """Evaluates duplicate files through Radarr/Sonarr, caching lookups per scan"""

    def __init__(self, db: AsyncSession):
        self.radarr_service = RadarrService(db)
        self.sonarr_service = SonarrService(db)
        self._media_items: Dict[MediaType, List[MediaItem]] = {}
        self._profiles: Dict[Tuple[MediaType, int], QualityProfile] = {}
        self._profiles_by_name: Dict[MediaType, Dict[str, QualityProfile]] = {}

    @classmethod
    async def from_config(cls, db: AsyncSession) -> Optional["ArrQualityRanker"]:
        """Create a ranker if 'Prefer *arr quality profile' is enabled"""
        result = await db.execute(
            select(Config).where(Config.key == PREFER_ARR_QUALITY_PROFILE_KEY)
        )
        config = result.scalar_one_or_none()
        if not config or config.value != "true":
            return None
        return cls(db)

    async def _get_client(self, media_type: MediaType) -> RadarrClient | SonarrClient:
        service = (
            self.radarr_service
            if media_type == MediaType.MOVIE
            else self.sonarr_service
        )
        try:
            return await service._get_client()
        except ValueError as e:
            raise ArrQualityUnavailable(str(e))

    async def get_quality_profile_names(self, media_type: MediaType) -> List[str]:
        """
        The names of the quality profiles of Radarr (movies) or Sonarr (episodes).

        Raises:
            ArrQualityUnavailable: If the *arr is not configured
            ArrClientError: If the *arr request failed
        """
        client = await self._get_client(media_type)
        try:
            return [profile["name"] for profile in await client.get_quality_profiles()]
        finally:
            await client.close()

    async def _get_media_items(
        self, client: RadarrClient | SonarrClient, media_type: MediaType
    ) -> List[MediaItem]:
        if media_type not in self._media_items:
            self._media_items[media_type] = await (
                client.get_movie()
                if isinstance(client, RadarrClient)
                else client.get_series()
            )
        return self._media_items[media_type]

    async def _get_profile(
        self,
        client: RadarrClient | SonarrClient,
        media_type: MediaType,
        profile_id: int,
    ) -> QualityProfile:
        key = (media_type, profile_id)
        if key not in self._profiles:
            self._profiles[key] = await client.get_quality_profile(profile_id)
        return self._profiles[key]

    async def _get_reference_profile(
        self, client: RadarrClient | SonarrClient, media_type: MediaType, arr_name: str
    ) -> QualityProfile:
        """The profile chosen in Settings for the titles the *arr does not track"""
        name = await self.radarr_service._get_optional_config(
            REFERENCE_PROFILE_KEYS[media_type]
        )
        if not name:
            raise ArrQualityUnavailable(f"no matching item in {arr_name}")
        if media_type not in self._profiles_by_name:
            self._profiles_by_name[media_type] = {
                p["name"]: p for p in await client.get_quality_profiles()
            }
        profile = self._profiles_by_name[media_type].get(name)
        if not profile:
            raise ArrQualityUnavailable(f"no profile '{name}' in {arr_name}")
        return profile

    def _find_media_item(
        self, media_items: List[MediaItem], file_paths: List[str]
    ) -> Optional[MediaItem]:
        paths = set(file_paths)
        for item in media_items:
            movie_file = item.get("movieFile") or ArrFile()
            if movie_file.get("path") in paths:
                return item
        for item in media_items:
            if any(_is_in_folder(path, item.get("path")) for path in file_paths):
                return item
        return None

    async def evaluate(
        self, media_type: MediaType, file_paths: List[str]
    ) -> Dict[str, ArrQuality]:
        """
        Evaluate every file of a duplicate set with Radarr (movies) or Sonarr (episodes).

        Against the quality profile of the item that holds the files or, when no
        item does, the reference profile chosen in Settings.

        Raises:
            ArrQualityUnavailable: If any file cannot be evaluated
        """
        arr_name = "Radarr" if media_type == MediaType.MOVIE else "Sonarr"
        client = await self._get_client(media_type)

        try:
            media_items = await self._get_media_items(client, media_type)
            media_item = self._find_media_item(media_items, file_paths)
            tracked_files: List[ArrFile] = []
            if media_item:
                media_id = media_item["id"]
                profile = await self._get_profile(
                    client, media_type, media_item["qualityProfileId"]
                )
                tracked_files = await (
                    client.get_movie_files(media_id)
                    if isinstance(client, RadarrClient)
                    else client.get_episode_files_by_series_id(media_id)
                )
            else:
                profile = await self._get_reference_profile(
                    client, media_type, arr_name
                )
            resources = {f.get("path"): f for f in tracked_files}

            qualities: Dict[str, ArrQuality] = {}
            for path in file_paths:
                resource = resources.get(path) or await client.parse_file(path)
                if not media_item:
                    # The score is that of an item the name matches, or 0
                    resource.pop("customFormatScore", None)
                quality = build_arr_quality(resource, profile)
                if quality is None:
                    raise ArrQualityUnavailable(
                        f"{arr_name} could not parse the quality of {path}"
                    )
                qualities[path] = quality
        except ArrClientError as e:
            raise ArrQualityUnavailable(f"{arr_name} request failed: {e}")
        except (KeyError, TypeError, AttributeError) as e:
            # A field missing or null where the *arr API normally has one
            raise ArrQualityUnavailable(f"{arr_name} gave an unexpected answer: {e!r}")
        finally:
            await client.close()

        return qualities
