"""Tests for the app's own database connections"""

import os
import subprocess
import sys
from pathlib import Path

TWO_CONNECTIONS = """
import asyncio
from sqlalchemy.ext.asyncio import AsyncConnection
from app.core.database import engine, init_db

SETTINGS = ("synchronous", "cache_size", "temp_store", "mmap_size")

async def settings_of(connection: AsyncConnection) -> list[int]:
    return [
        (await connection.exec_driver_sql(f"PRAGMA {name}")).scalar()
        for name in SETTINGS
    ]

async def main() -> None:
    await init_db()
    async with engine.connect() as first, engine.connect() as second:
        found = await settings_of(first), await settings_of(second)
    print(*found)  # Last, as LOG_LEVEL=DEBUG prints every statement

asyncio.run(main())
"""


def test_every_connection_gets_the_sqlite_settings(tmp_path: Path) -> None:
    """
    Only the first one did. A commit on another waited for the disk, and every
    other write waited for that commit.
    """
    result = subprocess.run(
        [sys.executable, "-c", TWO_CONNECTIONS],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path}/deduparr.db"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    tuned = [1, -64000, 2, 268435456]
    assert result.stdout.splitlines()[-1] == f"{tuned} {tuned}"
