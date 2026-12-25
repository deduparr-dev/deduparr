"""
Statistics service for dashboard
"""

from collections import Counter
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_serializer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    DeletionHistory,
    DuplicateFile,
    DuplicateSet,
    DuplicateStatus,
    MediaType,
)


class DashboardStats(BaseModel):
    """Dashboard statistics structure"""

    model_config = ConfigDict(from_attributes=True)

    total_duplicates: int  # Number of unique items (movies/episodes) with duplicates
    total_duplicate_files: int  # Total number of duplicate files across all sets
    pending_duplicates: int
    pending_movies: int
    pending_episodes: int
    approved_duplicates: int
    processed_duplicates: int
    space_to_reclaim: int
    total_deletions: int
    successful_deletions: int
    failed_deletions: int


class RecentActivity(BaseModel):
    """Recent activity entry structure"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    media_type: str
    status: str
    found_at: datetime
    space_to_reclaim: int

    @field_serializer("found_at")
    def serialize_found_at(self, dt: datetime) -> str:
        """Serialize datetime to ISO format with Z suffix for UTC"""
        if dt.tzinfo is None:
            # If naive, assume UTC
            from datetime import timezone

            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")


class DeletionActivity(BaseModel):
    """Recent deletion activity structure"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    file_path: str
    deleted_at: datetime
    is_complete: bool
    error: str | None

    @field_serializer("deleted_at")
    def serialize_deleted_at(self, dt: datetime) -> str:
        """Serialize datetime to ISO format with Z suffix for UTC"""
        if dt.tzinfo is None:
            # If naive, assume UTC
            from datetime import timezone

            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")


def pending_unwanted_files():
    """What deleting every pending set removes, each file once: Plex and
    Jellyfin can both list it"""
    return (
        select(DuplicateFile.file_path, DuplicateFile.file_size)
        .join(DuplicateFile.duplicate_set)
        .where(
            DuplicateSet.status == DuplicateStatus.PENDING,
            DuplicateFile.keep.is_(False),
        )
        .distinct()
        .subquery()
    )


class StatsService:
    """Service for retrieving dashboard statistics"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_dashboard_stats(self) -> DashboardStats:
        """Get comprehensive dashboard statistics"""
        total_duplicates = await self._count_duplicates()
        total_files = await self._count_duplicate_files()
        counts = await self._count_by_status()

        total_space = await self._sum_space_to_reclaim()
        deletion_counts = await self._count_deletions()

        return DashboardStats(
            total_duplicates=total_duplicates,
            total_duplicate_files=total_files,
            pending_duplicates=counts[DuplicateStatus.PENDING],
            pending_movies=counts[DuplicateStatus.PENDING, MediaType.MOVIE],
            pending_episodes=counts[DuplicateStatus.PENDING, MediaType.EPISODE],
            approved_duplicates=counts[DuplicateStatus.APPROVED],
            processed_duplicates=counts[DuplicateStatus.PROCESSED],
            space_to_reclaim=total_space,
            total_deletions=deletion_counts["total"],
            successful_deletions=deletion_counts["successful"],
            failed_deletions=deletion_counts["failed"],
        )

    async def get_recent_activity(self, limit: int = 10) -> list[RecentActivity]:
        """Get recent duplicate sets activity"""
        stmt = select(DuplicateSet).order_by(DuplicateSet.found_at.desc()).limit(limit)

        result = await self.db.execute(stmt)
        duplicate_sets = result.scalars().all()

        return [
            RecentActivity(
                id=ds.id,
                title=ds.title,
                media_type=ds.media_type.value,
                status=ds.status.value,
                found_at=ds.found_at,
                space_to_reclaim=ds.space_to_reclaim or 0,
            )
            for ds in duplicate_sets
        ]

    async def get_recent_deletions(self, limit: int = 10) -> list[DeletionActivity]:
        """Get recent deletion activity"""
        stmt = (
            select(DeletionHistory, DuplicateFile.file_path)
            .join(DuplicateFile, DeletionHistory.duplicate_file_id == DuplicateFile.id)
            .order_by(DeletionHistory.deleted_at.desc())
            .limit(limit)
        )

        result = await self.db.execute(stmt)
        rows = result.all()

        return [
            DeletionActivity(
                id=history.id,
                file_path=file_path,
                deleted_at=history.deleted_at,
                is_complete=history.is_complete,
                error=history.error,
            )
            for history, file_path in rows
        ]

    async def _count_duplicates(self) -> int:
        """Count total duplicate sets"""
        stmt = select(func.count()).select_from(DuplicateSet)
        result = await self.db.execute(stmt)
        return result.scalar() or 0

    async def _count_duplicate_files(self) -> int:
        """Count total duplicate files across all sets"""
        stmt = select(func.count()).select_from(DuplicateFile)
        result = await self.db.execute(stmt)
        return result.scalar() or 0

    async def _count_by_status(
        self,
    ) -> Counter[DuplicateStatus | tuple[DuplicateStatus, MediaType]]:
        """Count duplicate sets by status, and by status and media type"""
        stmt = select(
            DuplicateSet.status, DuplicateSet.media_type, func.count(DuplicateSet.id)
        ).group_by(DuplicateSet.status, DuplicateSet.media_type)

        result = await self.db.execute(stmt)

        counts = Counter()
        for status, media_type, count in result.all():
            counts[status] += count
            counts[status, media_type] = count
        return counts

    async def _sum_space_to_reclaim(self) -> int:
        """Sum the space that deleting every pending set reclaims"""
        stmt = select(func.sum(pending_unwanted_files().c.file_size))

        result = await self.db.execute(stmt)
        total = result.scalar()
        return total or 0

    async def _count_deletions(self) -> dict[str, int]:
        """Count total, successful, and failed deletions"""
        total_stmt = select(func.count()).select_from(DeletionHistory)
        total_result = await self.db.execute(total_stmt)
        total = total_result.scalar() or 0

        # As DeletionHistory.is_complete: the file is gone
        successful_stmt = (
            select(func.count())
            .select_from(DeletionHistory)
            .where(DeletionHistory.deleted_from_disk.is_(True))
        )
        successful_result = await self.db.execute(successful_stmt)
        successful = successful_result.scalar() or 0

        failed = total - successful

        return {"total": total, "successful": successful, "failed": failed}
