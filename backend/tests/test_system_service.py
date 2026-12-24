"""Tests for the system information page's data"""

from contextlib import nullcontext

import pytest

from app.core.config import settings
from app.services.system_service import SystemService


@pytest.mark.asyncio
async def test_the_size_of_a_sqlite_database_is_reported(
    test_db, tmp_path, monkeypatch
):
    """Its path was never read out of the URL, so the System page left the size out."""
    database = tmp_path / "deduparr.db"
    database.write_bytes(b"x" * 4096)
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{database}")
    monkeypatch.setattr(
        "app.core.database.AsyncSessionLocal", lambda: nullcontext(test_db)
    )

    info = await SystemService.get_app_info()

    assert info["database"]["size_bytes"] == 4096
