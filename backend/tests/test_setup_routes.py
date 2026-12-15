"""
Tests for setup API routes
"""

import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from unittest.mock import MagicMock, patch

from app.main import app
from app.models import DuplicateSet
from app.models.config import Config
from app.models.duplicate import DuplicateStatus, MediaType
from tests.conftest import encrypt_test_password


@pytest.mark.asyncio
async def test_get_setup_status_incomplete(test_db):
    """Test getting setup status when setup is incomplete"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/setup/status")
        assert response.status_code == 200
        data = response.json()
        assert data["is_complete"] is False
        assert len(data["missing_required"]) > 0


@pytest.mark.asyncio
async def test_get_setup_status_complete(test_db):
    """Test getting setup status when setup is complete"""
    configs = [
        Config(key="setup_completed", value="true"),
        Config(key="plex_auth_token", value="test_token"),
        Config(key="plex_server_name", value="test_server"),
        Config(key="qbittorrent_url", value="http://qbittorrent:8080"),
        Config(key="qbittorrent_username", value="admin"),
        Config(key="qbittorrent_password", value=encrypt_test_password("password")),
        Config(key="radarr_url", value="http://radarr:7878"),
        Config(key="radarr_api_key", value="test_api_key"),
    ]
    for config in configs:
        test_db.add(config)
    await test_db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/setup/status")
        assert response.status_code == 200
        data = response.json()
        assert data["is_complete"] is True
        assert len(data["missing_required"]) == 0


@pytest.mark.asyncio
async def test_initiate_plex_auth(test_db):
    """Test initiating Plex OAuth authentication"""
    with patch("app.api.routes.setup.PlexAuthService.initiate_auth") as mock_initiate:
        mock_initiate.return_value = {
            "auth_url": "https://plex.tv/auth",
            "pin_id": "12345",
            "code": "ABCD",
            "expires_in": 600,
        }

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/setup/plex/auth/initiate")
            assert response.status_code == 200
            data = response.json()
            assert data["auth_url"] == "https://plex.tv/auth"
            assert data["pin_id"] == "12345"
            assert data["code"] == "ABCD"


@pytest.mark.asyncio
async def test_check_plex_auth_complete(test_db):
    """Test checking Plex auth when complete"""
    with patch("app.api.routes.setup.PlexAuthService.check_auth") as mock_check:
        mock_check.return_value = "test_auth_token"

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/setup/plex/auth/check/12345")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["encrypted_token"] == "test_auth_token"


@pytest.mark.asyncio
async def test_check_plex_auth_pending(test_db):
    """Test checking Plex auth when still pending"""
    with patch("app.api.routes.setup.PlexAuthService.check_auth") as mock_check:
        mock_check.return_value = None

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/api/setup/plex/auth/check/12345")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is False
            assert data["encrypted_token"] is None


@pytest.mark.asyncio
async def test_get_plex_servers(test_db):
    """Test getting available Plex servers"""
    with patch("app.api.routes.setup.PlexAuthService.get_servers") as mock_get_servers:
        mock_get_servers.return_value = [
            {"name": "Server1", "owned": True},
            {"name": "Server2", "owned": False},
        ]

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/setup/plex/servers", json={"auth_token": "test_token"}
            )
            assert response.status_code == 200
            data = response.json()
            assert len(data["servers"]) == 2
            assert data["servers"][0]["name"] == "Server1"


async def _log_out_of_plex(sign_out_failure=None):
    """Log out through the route, with plex.tv out of the way."""
    with patch("app.services.setup_service.PlexService") as plex:
        plex.return_value.sign_out.side_effect = sign_out_failure
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post("/api/setup/plex/logout"), plex


@pytest.mark.asyncio
async def test_plex_logout_forgets_plex_and_nothing_else(test_db):
    """The sign-in and Plex's open sets go; other servers and history stay."""
    test_db.add_all(
        [
            Config(key="plex_auth_token", value="token"),
            Config(key="plex_server_name", value="server"),
            Config(key="plex_server_url", value="http://plex:32400"),
            Config(key="jellyfin_url", value="http://jellyfin:8096"),
            Config(key="jellyfin_api_key", value="key"),
        ]
    )
    for server, item_id, status in (
        ("plex", "open", DuplicateStatus.PENDING),
        ("plex", "history", DuplicateStatus.PROCESSED),
        ("jellyfin", "other", DuplicateStatus.PENDING),
    ):
        test_db.add(
            DuplicateSet(
                media_server=server,
                item_id=item_id,
                title="A Movie",
                media_type=MediaType.MOVIE,
                status=status,
            )
        )
    await test_db.commit()

    response, plex = await _log_out_of_plex()

    assert response.status_code == 200
    plex.assert_called_once_with(encrypted_token="token")
    plex.return_value.sign_out.assert_called_once_with()
    test_db.expire_all()
    keys = (await test_db.execute(select(Config.key))).scalars().all()
    assert sorted(keys) == ["jellyfin_api_key", "jellyfin_url"]
    items = (await test_db.execute(select(DuplicateSet.item_id))).scalars().all()
    assert sorted(items) == ["history", "other"]


@pytest.mark.asyncio
async def test_plex_logout_finishes_when_plex_tv_does_not_revoke(test_db):
    """plex.tv refuses a token already revoked, and can be out of reach."""
    test_db.add(Config(key="plex_auth_token", value="token"))
    await test_db.commit()

    response, _ = await _log_out_of_plex(ValueError("Invalid or expired token"))

    assert response.status_code == 200
    test_db.expire_all()
    assert not (await test_db.execute(select(Config.key))).scalars().all()


@pytest.mark.asyncio
async def test_plex_logout_with_no_sign_in_asks_plex_tv_for_nothing(test_db):
    response, plex = await _log_out_of_plex()

    assert response.status_code == 200
    plex.assert_not_called()


@pytest.mark.asyncio
async def test_test_plex_connection_success(test_db):
    """Test Plex connection test endpoint - success"""
    with patch(
        "app.services.setup_service.PlexAuthService.get_servers"
    ) as mock_get_servers:
        mock_get_servers.return_value = [{"name": "test_server"}]

        with patch("app.services.setup_service.PlexService") as mock_plex_service:
            mock_plex_instance = MagicMock()
            mock_plex_instance.test_connection.return_value = {
                "success": True,
                "username": "testuser",
                "email": "test@example.com",
                "server_name": "test_server",
                "version": "1.32.5",
                "platform": "Linux",
                "platform_version": "5.15.0",
            }
            mock_plex_service.return_value = mock_plex_instance

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/setup/test/plex",
                    json={"auth_token": "test_token", "server_name": "test_server"},
                )
                assert response.status_code == 200
                data = response.json()
                assert data["success"] is True
                assert data["version"] == "1.32.5"


@pytest.mark.asyncio
async def test_test_plex_connection_failure(test_db):
    """Test Plex connection test endpoint - failure"""
    with patch(
        "app.services.setup_service.PlexAuthService.get_servers"
    ) as mock_get_servers:
        mock_get_servers.return_value = []

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/setup/test/plex",
                json={"auth_token": "test_token", "server_name": "test_server"},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is False
            assert "error" in data


@pytest.mark.asyncio
async def test_get_plex_libraries_success(test_db):
    """Test getting Plex libraries - success"""
    mock_library1 = MagicMock()
    mock_library1.key = "1"
    mock_library1.title = "Movies"
    mock_library1.type = "movie"
    mock_library1.agent = "com.plexapp.agents.imdb"

    mock_server = MagicMock()
    mock_server.library.sections.return_value = [mock_library1]

    with patch("app.services.setup_service.PlexService") as mock_plex_service:
        mock_plex_instance = MagicMock()
        mock_plex_instance._get_server.return_value = mock_server
        mock_plex_service.return_value = mock_plex_instance

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/setup/plex/libraries",
                json={"auth_token": "test_token", "server_name": "test_server"},
            )
            assert response.status_code == 200
            data = response.json()
            assert len(data) == 1
            assert data[0]["title"] == "Movies"
            assert data[0]["type"] == "movie"


@pytest.mark.asyncio
async def test_get_plex_libraries_failure(test_db):
    """Test getting Plex libraries - failure"""
    with patch("app.services.setup_service.PlexService") as mock_plex_service:
        mock_plex_instance = MagicMock()
        mock_plex_instance._get_server.side_effect = Exception("Auth failed")
        mock_plex_service.return_value = mock_plex_instance

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/setup/plex/libraries",
                json={"auth_token": "test_token", "server_name": "test_server"},
            )
            assert response.status_code == 400


@pytest.mark.asyncio
async def test_save_configuration(test_db):
    """Test saving configuration"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/save",
            json={
                "config": {
                    "plex_auth_token": "test_token",
                    "plex_server_name": "test_server",
                }
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"


@pytest.mark.asyncio
async def test_mark_setup_complete_success(test_db):
    """Test marking setup as complete when all required config present"""
    configs = [
        Config(key="plex_auth_token", value="test_token"),
        Config(key="plex_server_name", value="test_server"),
        Config(key="qbittorrent_url", value="http://qbittorrent:8080"),
        Config(key="qbittorrent_username", value="admin"),
        Config(key="qbittorrent_password", value=encrypt_test_password("password")),
        Config(key="radarr_url", value="http://radarr:7878"),
        Config(key="radarr_api_key", value="test_api_key"),
    ]
    for config in configs:
        test_db.add(config)
    await test_db.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/setup/complete")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "success"


@pytest.mark.asyncio
async def test_mark_setup_complete_missing_config(test_db):
    """Test marking setup as complete when missing required config"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/setup/complete")
        assert response.status_code == 400
        data = response.json()
        assert "Missing required configuration" in data["detail"]


@pytest.mark.asyncio
@patch("app.services.notifications.service.EmailService")
async def test_test_email_connection_success(mock_email_service, test_db):
    """Test successful email connection test"""
    # Mock email service
    mock_service_instance = MagicMock()
    mock_service_instance.send_test_email.return_value = (True, None)
    mock_email_service.return_value = mock_service_instance

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/test/email",
            json={
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_user": "user@gmail.com",
                "smtp_password": "password123",
                "notification_email": "test@example.com",
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "sent successfully" in data["message"]


@pytest.mark.asyncio
@patch("app.services.notifications.service.EmailService")
async def test_test_email_connection_failure(mock_email_service, test_db):
    """Test failed email connection test"""
    # Mock email service to fail
    mock_service_instance = MagicMock()
    mock_service_instance.send_test_email.return_value = (
        False,
        "Authentication failed",
    )
    mock_email_service.return_value = mock_service_instance

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/test/email",
            json={
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_user": "user@gmail.com",
                "smtp_password": "wrong_password",
                "notification_email": "test@example.com",
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Authentication failed" in data["error"]


@pytest.mark.asyncio
@patch("app.services.notifications.service.EmailService")
async def test_test_email_connection_exception(mock_email_service, test_db):
    """Test email connection test with exception"""
    # Mock email service to raise exception
    mock_email_service.side_effect = Exception("Network error")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/test/email",
            json={
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_user": "user@gmail.com",
                "smtp_password": "password123",
                "notification_email": "test@example.com",
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is False
        assert "Network error" in data["error"]


@pytest.mark.asyncio
@patch("app.services.notifications.service.EmailService")
async def test_test_email_connection_with_the_saved_password(
    mock_email_service, test_db
):
    """A blank password field tests with the saved password, decrypted"""
    test_db.add_all(
        [
            Config(key="smtp_host", value="smtp.gmail.com"),
            Config(key="smtp_password", value=encrypt_test_password("app-pass")),
        ]
    )
    await test_db.commit()
    mock_email_service.return_value.send_test_email.return_value = (True, None)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/setup/test/email",
            json={
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "smtp_user": "user@gmail.com",
                "smtp_password": "",
                "notification_email": "test@example.com",
            },
        )

    assert response.json()["success"] is True
    assert mock_email_service.call_args.kwargs["smtp_password"] == "app-pass"
