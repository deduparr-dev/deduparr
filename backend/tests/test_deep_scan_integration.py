"""Integration tests for deep scan feature."""

import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Config
from app.services.scan.orchestrator import ScanOrchestrator


@pytest.mark.asyncio
async def test_deep_scan_default_disabled(test_db: AsyncSession):
    """Deep scan should be disabled by default."""
    result = await test_db.execute(
        select(Config).where(Config.key == "enable_deep_scan")
    )
    config = result.scalar_one_or_none()

    # Should not exist or be "false"
    if config:
        assert config.value == "false"


@pytest.mark.asyncio
async def test_enable_deep_scan(test_db: AsyncSession):
    """Test enabling deep scan."""
    config = Config(key="enable_deep_scan", value="true")
    test_db.add(config)
    await test_db.commit()

    result = await test_db.execute(
        select(Config).where(Config.key == "enable_deep_scan")
    )
    saved = result.scalar_one()
    assert saved.value == "true"


@pytest.mark.asyncio
async def test_disable_deep_scan(test_db: AsyncSession):
    """Test disabling deep scan."""
    config = Config(key="enable_deep_scan", value="false")
    test_db.add(config)
    await test_db.commit()

    result = await test_db.execute(
        select(Config).where(Config.key == "enable_deep_scan")
    )
    saved = result.scalar_one()
    assert saved.value == "false"


@pytest.mark.asyncio
async def test_deep_scan_toggle(test_db: AsyncSession):
    """Test toggling deep scan on and off."""
    # Enable
    config = Config(key="enable_deep_scan", value="true")
    test_db.add(config)
    await test_db.commit()

    result = await test_db.execute(
        select(Config).where(Config.key == "enable_deep_scan")
    )
    saved = result.scalar_one()
    assert saved.value == "true"

    # Disable
    saved.value = "false"
    await test_db.commit()

    result = await test_db.execute(
        select(Config).where(Config.key == "enable_deep_scan")
    )
    saved = result.scalar_one()
    assert saved.value == "false"


@pytest.mark.asyncio
async def test_a_deep_scan_never_holds_up_the_api(
    test_db: AsyncSession, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It looks at every file of a library, and no other request was answered."""
    for quality in ("1080p", "720p"):
        (tmp_path / f"Invented Film (2001) {quality}.mkv").write_bytes(b"x")
    test_db.add(Config(key="enable_deep_scan", value="true"))
    await test_db.commit()
    server = MagicMock(
        find_duplicate_movies=AsyncMock(return_value=[]),
        get_library_paths=AsyncMock(return_value=[str(tmp_path)]),
    )
    threads = []
    walk = os.walk

    def walked(*args: object, **kwargs: object) -> object:
        threads.append(threading.current_thread())
        return walk(*args, **kwargs)

    with patch("os.walk", walked), caplog.at_level("INFO"):
        await ScanOrchestrator(server, test_db).scan_movies("Movies")

    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert "Deep scan found 2 duplicate file(s)" in caplog.text
