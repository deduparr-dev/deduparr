"""
Tests for the email service
"""

import asyncio
import smtplib
import threading
from html import escape
from unittest.mock import DEFAULT, MagicMock, patch

import pytest
from jellyfin_apiclient_python.connection_manager import CONNECTION_STATE
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Config
from app.services.deletion.scheduled import ScheduledDeletionService
from app.services.media_server import MediaServerType, save_selected_libraries
from app.services.notifications.email import send_scan_complete_email
from app.services.notifications.service import EmailService
from app.services.scan.runner import ScanTotals
from app.services.scheduler import ScanScheduler
from tests.conftest import encrypt_test_password

SKIPPED = (
    "could not read everything. "
    "Skipped: • Jellyfin: No Jellyfin server answered at http://jellyfin."
)


@pytest.fixture
def email_service():
    """Create email service instance for testing"""
    return EmailService(
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="test@example.com",
        smtp_password="test_password",
        from_email="noreply@deduparr.com",
    )


def test_email_service_initialization():
    """Test email service initializes with correct config"""
    service = EmailService(
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_user="user@gmail.com",
        smtp_password="secret",
    )

    assert service.smtp_host == "smtp.gmail.com"
    assert service.smtp_port == 587
    assert service.smtp_user == "user@gmail.com"
    assert service.smtp_password == "secret"
    assert service.from_email == "user@gmail.com"  # Defaults to smtp_user


def test_email_service_custom_from_email():
    """Test email service with custom from_email"""
    service = EmailService(
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="user@example.com",
        smtp_password="secret",
        from_email="custom@example.com",
    )

    assert service.from_email == "custom@example.com"


def test_get_email_template_basic(email_service):
    """Test basic email template generation"""
    html = email_service._get_email_template(
        title="Test Email", content="<p>This is a test</p>"
    )

    assert "Test Email" in html
    assert "This is a test" in html
    assert "deduparr" in html
    assert "<!DOCTYPE html>" in html


def test_get_email_template_with_action_button(email_service):
    """Test email template with action button"""
    html = email_service._get_email_template(
        title="Action Required",
        content="<p>Please click the button below</p>",
        action_url="https://deduparr.com/dashboard",
        action_text="View Dashboard",
    )

    assert "Action Required" in html
    assert "https://deduparr.com/dashboard" in html
    assert "View Dashboard" in html
    assert 'href="https://deduparr.com/dashboard"' in html


def test_get_email_template_without_action_button(email_service):
    """Test email template without action button"""
    html = email_service._get_email_template(
        title="Simple Email", content="<p>No action needed</p>"
    )

    # Should not contain action button HTML
    assert 'style="background-color: #276f6d' not in html or "href=" not in html


def test_build_email_template(email_service):
    """Test public template builder method"""
    html = email_service.build_email_template(
        title="Public Test",
        content="<p>Testing public method</p>",
        action_url="https://example.com",
        action_text="Click Here",
    )

    assert "Public Test" in html
    assert "Testing public method" in html
    assert "https://example.com" in html


@patch("smtplib.SMTP")
def test_send_email_success(mock_smtp, email_service):
    """Test successful email sending"""
    # Mock SMTP server
    mock_server = MagicMock()
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send email
    success, error = email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>Test content</p>",
        plain_content="Test content",
    )

    # Verify
    assert success is True
    assert error is None

    # Verify SMTP calls
    mock_smtp.assert_called_once_with("smtp.example.com", 587, timeout=30)
    mock_server.starttls.assert_called_once()
    mock_server.login.assert_called_once_with("test@example.com", "test_password")
    mock_server.send_message.assert_called_once()


@patch("smtplib.SMTP")
def test_send_email_auto_generates_plain_text(mock_smtp, email_service):
    """Test that plain text is auto-generated if not provided"""
    mock_server = MagicMock()
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send email without plain_content
    success, error = email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>HTML content</p><br>New line</p>",
    )

    assert success is True
    # Plain text should be auto-generated (HTML stripped)


@patch("smtplib.SMTP")
def test_send_email_authentication_error(mock_smtp, email_service):
    """Test email sending with authentication error"""
    mock_server = MagicMock()
    mock_server.login.side_effect = smtplib.SMTPAuthenticationError(
        535, b"Authentication failed"
    )
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send email
    success, error = email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>Test</p>",
    )

    # Verify
    assert success is False
    assert error is not None
    assert "Authentication failed" in error or "authentication" in error.lower()


@patch("smtplib.SMTP")
def test_send_email_smtp_exception(mock_smtp, email_service):
    """Test email sending with SMTP exception"""
    mock_server = MagicMock()
    mock_server.send_message.side_effect = smtplib.SMTPException("Server error")
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send email
    success, error = email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>Test</p>",
    )

    # Verify
    assert success is False
    assert error is not None
    assert "SMTP error" in error


@patch("smtplib.SMTP")
def test_send_email_generic_exception(mock_smtp, email_service):
    """Test email sending with generic exception"""
    mock_smtp.side_effect = Exception("Network error")

    # Send email
    success, error = email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>Test</p>",
    )

    # Verify
    assert success is False
    assert error is not None
    assert "Failed to send email" in error


@patch("smtplib.SMTP")
def test_send_test_email(mock_smtp, email_service):
    """Test sending test email"""
    mock_server = MagicMock()
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send test email
    success, error = email_service.send_test_email("test@example.com")

    # Verify
    assert success is True
    assert error is None

    # Verify email was sent
    mock_server.send_message.assert_called_once()

    # Verify email contains SMTP config details
    # The message should contain SMTP configuration info


@patch("smtplib.SMTP")
def test_email_headers_correct(mock_smtp, email_service):
    """Test that email headers are set correctly"""
    mock_server = MagicMock()
    mock_smtp.return_value.__enter__.return_value = mock_server

    # Send email
    email_service.send_email(
        to_email="recipient@example.com",
        subject="Test Subject",
        html_content="<p>Test</p>",
    )

    # Get the message that was sent
    call_args = mock_server.send_message.call_args
    message = call_args[0][0] if call_args else None

    assert message is not None
    assert message["Subject"] == "Test Subject"
    assert message["From"] == "noreply@deduparr.com"
    assert message["To"] == "recipient@example.com"


def test_email_template_contains_branding(email_service):
    """Test that email template includes proper branding"""
    html = email_service.build_email_template(
        title="Branding Test", content="<p>Test content</p>"
    )

    # Check for Deduparr branding elements
    assert "deduparr" in html.lower()
    assert (
        "duplicate media management" in html.lower() or "arr ecosystem" in html.lower()
    )
    assert "#276f6d" in html  # Brand color


def test_email_template_responsive_styles(email_service):
    """Test that email template includes responsive styles"""
    html = email_service.build_email_template(
        title="Responsive Test", content="<p>Test content</p>"
    )

    # Check for responsive meta tag
    assert 'name="viewport"' in html
    assert "width=device-width" in html


async def save(test_db: AsyncSession, config: dict[str, str]) -> None:
    test_db.add_all([Config(key=key, value=value) for key, value in config.items()])
    await test_db.commit()


@pytest.fixture
async def smtp(test_db):
    """The connection to the mail server saved in Settings"""
    config = {
        "email_notifications_enabled": "true",
        "smtp_host": "smtp.example.com",
        "smtp_port": "587",
        "smtp_user": "user@example.com",
        "smtp_password": encrypt_test_password("app-pass"),
        "enable_scheduled_deletion": "true",
    }
    await save(test_db, config)
    with patch("smtplib.SMTP") as smtp:
        yield smtp


def mail_sent(smtp) -> tuple[str, str, str]:
    """The one mail that was sent: its subject, its plain text and its HTML"""
    send = smtp.return_value.__enter__.return_value.send_message
    send.assert_called_once()
    mail = send.call_args.args[0]
    texts = [part.get_payload(decode=True).decode() for part in mail.get_payload()]
    return mail["Subject"], *(" ".join(text.split()) for text in texts)


PLEX = {
    "plex_auth_token": "token",
    "plex_server_name": "Server",
    "plex_libraries": "Movies <4K>",
}
JELLYFIN = {
    "jellyfin_url": "http://jellyfin",
    "jellyfin_api_key": "key",
    "jellyfin_libraries": "Shows",
}


async def scheduled_scan(test_db: AsyncSession) -> bool:
    """Run one that can read Plex but not Jellyfin, and say if a deletion follows"""
    scheduler = ScanScheduler()
    with (
        patch(
            "app.services.scheduler.AsyncSessionLocal",
            async_sessionmaker(test_db.bind, expire_on_commit=False),
        ),
        patch("app.services.media_server.plex_service.MyPlexAccount") as plex,
        patch("app.services.media_server.jellyfin_adapter.JellyfinClient") as client,
    ):
        library = plex().resource().connect().library
        library.sections.return_value = [MagicMock(title="Movies <4K>", type="movie")]
        library.section().all.return_value = library.section().search.return_value = []
        client().authenticate.return_value = {"State": CONNECTION_STATE.Unavailable}
        client().get_credentials.return_value = {}
        await scheduler._run_scheduled_scan()
    return scheduler.scheduler.get_job("scheduled_deletion") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config, state, text",
    [
        (PLEX, "Complete", 'has completed successfully. Libraries Scanned: "Movies'),
        (PLEX | JELLYFIN, "Incomplete", f'{SKIPPED} Libraries Scanned: "Movies <4K>"'),
    ],
    ids=["all read", "partly read"],
)
async def test_a_scheduled_scan_is_mailed_as_it_went(
    config, state, text, smtp, test_db
):
    """One that missed a server is no success, and no deletion follows it"""
    await save(test_db, config)

    deletion_follows = await scheduled_scan(test_db)

    subject, plain, html = mail_sent(smtp)
    assert subject == f"Deduparr - Scan {state}"
    assert text in plain
    assert "href" not in html
    assert deletion_follows == (state == "Complete")


@pytest.mark.asyncio
async def test_a_scheduled_scan_that_read_nothing_is_mailed_if_it_had_to(smtp, test_db):
    """Not when no library is selected, but when the server of one is not there"""
    await save(test_db, JELLYFIN | {"jellyfin_libraries": ""})
    assert not await scheduled_scan(test_db)
    smtp.assert_not_called()

    await save_selected_libraries(test_db, {MediaServerType.JELLYFIN: ["Shows"]})
    await test_db.commit()
    assert not await scheduled_scan(test_db)
    subject, plain, _ = mail_sent(smtp)
    assert subject == "Deduparr - Scan Incomplete"
    assert f"{SKIPPED} Libraries Scanned: None" in plain


@pytest.mark.asyncio
async def test_scan_mail_counts_what_the_scan_did(smtp, test_db):
    await send_scan_complete_email(
        test_db,
        ScanTotals(duplicates_found=9, sets_created=2, sets_updated=1, sets_removed=3),
    )

    assert (
        "Duplicate Files Found: 9 New Duplicate Sets: 2 Updated Sets: 1 Removed Sets: 3"
        in mail_sent(smtp)[1]
    )


@pytest.mark.asyncio
async def test_deletion_mail_shows_errors_and_notes_as_they_are(smtp, test_db):
    """They hold file paths and the texts of exceptions, with any character in them"""
    error, note = "Movie <4K> & more.mkv: refused", "Radarr <v6>: not told"

    await ScheduledDeletionService(test_db)._send_deletion_email(
        {"sets_processed": 1, "files_deleted": 2, "errors": [error], "warnings": [note]}
    )

    _, plain, html = mail_sent(smtp)
    assert f"• {error}" in plain and f"• {note}" in plain
    assert escape(error) in html and escape(note) in html
    assert "href" not in html


@pytest.mark.asyncio
async def test_the_test_mail_shows_the_settings_as_they_are(smtp):
    EmailService("mail&copy", 587, "ops&copy", "app-pass").send_test_email("to")

    _, plain, html = mail_sent(smtp)
    assert "Server: mail&copy:587 Username: ops&copy" in plain
    assert escape("mail&copy") in html and escape("ops&copy") in html


@pytest.mark.asyncio
async def test_no_mail_once_switched_off(smtp, test_db):
    """Settings keeps the mail server when mails are switched off"""
    await test_db.execute(
        update(Config)
        .where(Config.key == "email_notifications_enabled")
        .values(value="false")
    )

    await send_scan_complete_email(test_db, ScanTotals())

    smtp.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", ["test mail", "scan mail"])
async def test_a_silent_mail_server_holds_up_nothing_else(
    sender, smtp, client, test_db
):
    """Everything else is answered while the mail server is waited for"""
    loop = asyncio.get_running_loop()
    answered = threading.Event()

    def connect(*args, **kwargs):
        loop.call_soon_threadsafe(answered.set)
        assert answered.wait(5)
        return DEFAULT

    smtp.side_effect = connect
    if sender == "scan mail":
        await send_scan_complete_email(test_db, ScanTotals())
    else:
        await client.post(
            "/api/setup/test/email",
            json={
                "smtp_host": "smtp.example.com",
                "smtp_port": 587,
                "smtp_user": "user@example.com",
                "smtp_password": "app-pass",
                "notification_email": "user@example.com",
            },
        )

    mail_sent(smtp)
