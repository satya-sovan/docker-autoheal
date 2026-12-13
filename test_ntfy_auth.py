"""Unit tests for ntfy notification configuration and access token authentication."""

import base64
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))

# Allow unit tests to run in environments where aiohttp is not installed.
if "aiohttp" not in sys.modules:
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        aiohttp_stub = types.ModuleType("aiohttp")
        aiohttp_stub.ClientSession = MagicMock
        aiohttp_stub.ClientTimeout = MagicMock
        sys.modules["aiohttp"] = aiohttp_stub

from app.config.config_manager import AutoHealEvent, NotificationService
from app.notifications.notification_manager import NotificationManager, NotificationPriority


class _FakeResponse:
    def __init__(self, status: int = 200):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, status: int = 200):
        self.status = status
        self.calls = []

    def post(self, url, data=None, headers=None):
        self.calls.append({"url": url, "data": data, "headers": dict(headers or {})})
        return _FakeResponse(status=self.status)


def _run_coro(coro):
    """Drive an async coroutine that completes synchronously without an OS event-loop socketpair."""
    try:
        while True:
            coro.send(None)
    except StopIteration as exc:
        return exc.value


def _make_event() -> AutoHealEvent:
    return AutoHealEvent(
        timestamp=datetime.now(timezone.utc),
        container_id="container-123",
        container_name="web-app",
        event_type="restart",
        restart_count=1,
        status="success",
        message="Restarted container",
    )


def test_notification_service_legacy_and_access_token():
    legacy = NotificationService(
        name="ntfy-legacy",
        type="ntfy",
        topic="autoheal",
        username="alice",
        password="secret",
    )
    assert legacy.access_token is None

    with_token = NotificationService(
        name="ntfy-token",
        type="ntfy",
        topic="autoheal",
        access_token="tk_secret123",
    )
    assert with_token.access_token == "tk_secret123"


def test_send_ntfy_bearer_token_header():
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-token",
        type="ntfy",
        topic="alerts",
        access_token="tk_test_token_123",
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.HIGH
        )
    )

    assert len(session.calls) == 1
    assert session.calls[0]["url"] == "https://ntfy.sh/alerts"
    assert session.calls[0]["headers"]["Authorization"] == "Bearer tk_test_token_123"


def test_send_ntfy_access_token_takes_precedence_over_basic_auth():
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-both",
        type="ntfy",
        topic="alerts",
        access_token="tk_priority_token",
        username="alice",
        password="alice-password",
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.NORMAL
        )
    )

    assert len(session.calls) == 1
    assert session.calls[0]["headers"]["Authorization"] == "Bearer tk_priority_token"


@pytest.mark.parametrize(
    "raw_token,expected",
    [
        ("  tk_trimmed  ", "Bearer tk_trimmed"),
        ("Bearer tk_prefixed", "Bearer tk_prefixed"),
        ("  bearer   tk_lowercase  ", "Bearer tk_lowercase"),
    ],
)
def test_send_ntfy_normalizes_bearer_prefix_and_whitespace(raw_token, expected):
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-norm",
        type="ntfy",
        topic="alerts",
        access_token=raw_token,
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.LOW
        )
    )

    assert session.calls[0]["headers"]["Authorization"] == expected


@pytest.mark.parametrize("blank_token", ["", "   ", "Bearer   "])
def test_send_ntfy_blank_token_falls_back_to_basic_auth(blank_token):
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-fallback",
        type="ntfy",
        topic="alerts",
        access_token=blank_token,
        username="alice",
        password="secret",
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.NORMAL
        )
    )

    expected_b64 = base64.b64encode(b"alice:secret").decode()
    assert session.calls[0]["headers"]["Authorization"] == f"Basic {expected_b64}"


def test_send_ntfy_unauthenticated_omits_authorization():
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-open",
        type="ntfy",
        topic="alerts",
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.NORMAL
        )
    )

    assert "Authorization" not in session.calls[0]["headers"]


def test_send_ntfy_normalizes_trailing_slash_server_url():
    manager = NotificationManager()
    session = _FakeSession()
    manager._session = session

    service = NotificationService(
        name="ntfy-selfhosted",
        type="ntfy",
        server_url="https://ntfy.example.com/",
        topic="/docker-alerts",
        access_token="tk_selfhosted",
    )

    _run_coro(
        manager._send_ntfy(
            service, "Title", "Body", _make_event(), NotificationPriority.CRITICAL
        )
    )

    assert session.calls[0]["url"] == "https://ntfy.example.com/docker-alerts"


def test_send_ntfy_does_not_log_credentials_on_http_error(caplog):
    manager = NotificationManager()
    session = _FakeSession(status=401)
    manager._session = session

    secret_token = "tk_super_secret_do_not_log"
    service = NotificationService(
        name="ntfy-error",
        type="ntfy",
        topic="alerts",
        access_token=secret_token,
    )

    with caplog.at_level(logging.ERROR):
        _run_coro(
            manager._send_ntfy(
                service, "Title", "Body", _make_event(), NotificationPriority.NORMAL
            )
        )

    assert "401" in caplog.text
    assert secret_token not in caplog.text
    assert "Authorization" not in caplog.text
