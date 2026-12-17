"""Exercise HEMS refresh-token storage without requiring a system keyring."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from aioresponses import aioresponses

sys.path.insert(0, str(Path(__file__).parents[2] / "examples" / "HEMS"))

from utils.auth_utils import (  # noqa: E402
    configure_refresh_token_storage,
    credentials_from_environment,
)

from flexmeasures_client import FlexMeasuresClient  # noqa: E402
from flexmeasures_client.exceptions import RefreshTokenCallbackError  # noqa: E402


def mock_terminal(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "user@example.com")
    monkeypatch.setattr("getpass.getpass", lambda prompt: "password")


@pytest.mark.asyncio
async def test_missing_keyring_explains_benefit_before_login(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "keyring", None)
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        notice = capsys.readouterr().out
        assert "--with keyring" in notice
        assert f'"{sys.executable}" -m pip install keyring' in notice
        assert f'uv pip install --python "{sys.executable}" keyring' in notice
        assert "If using uv run" in notice
        assert "password" in notice
        assert client.email is None
        assert client.refresh_token is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_keyring_persists_and_rotates_between_runs(monkeypatch):
    store = {}
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, email: store.get((service, email)),
        get_credential=lambda service, email: None,
        set_password=lambda service, email, token: store.__setitem__(
            (service, email), token
        ),
        errors=SimpleNamespace(KeyringError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    mock_terminal(monkeypatch)
    service = "flexmeasures-hems:http://localhost:5000"
    with aioresponses() as mock:
        mock.post(
            "http://localhost:5000/api/requestAuthToken",
            payload={"auth_token": "access1", "refresh-token": "token1"},
        )
        mock.post(
            "http://localhost:5000/api/refreshAuthToken",
            payload={"auth_token": "access2", "refresh-token": "token2"},
        )
        first = FlexMeasuresClient()
        try:
            await configure_refresh_token_storage(first)
            assert await first.get_access_token() == "access1"
            assert store[(service, "user@example.com")] == "token1"
        finally:
            await first.close()
        second = FlexMeasuresClient()
        try:
            monkeypatch.setattr(
                "builtins.input", lambda prompt: pytest.fail("Unexpected email prompt")
            )
            await configure_refresh_token_storage(second)
            assert await second.get_access_token() == "access2"
            assert store[(service, "user@example.com")] == "token2"
            assert second.password is None
        finally:
            await second.close()


@pytest.mark.asyncio
async def test_existing_token_can_be_discovered_without_an_email_prompt(monkeypatch):
    stored = {}
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, email: stored.get((service, email)),
        get_credential=lambda service, email: SimpleNamespace(
            username="user@example.com", password="original"
        ),
        set_password=lambda service, email, token: stored.__setitem__(
            (service, email), token
        ),
        errors=SimpleNamespace(KeyringError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("Unexpected prompt")
    )
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        assert client.email == "user@example.com"
        assert client.refresh_token == "original"
        assert client.refresh_token_callback is not None
        client.refresh_token_callback("rotated")
        assert (
            stored[("flexmeasures-hems:http://localhost:5000:account", "default")]
            == "user@example.com"
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_email_override_selects_a_different_account(monkeypatch):
    service = "flexmeasures-hems:http://localhost:5000"
    stored = {(service, "other@example.com"): "other-token"}
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, email: stored.get((service, email)),
        get_credential=lambda service, email: pytest.fail(
            "Unexpected account discovery"
        ),
        set_password=lambda service, email, token: stored.__setitem__(
            (service, email), token
        ),
        errors=SimpleNamespace(KeyringError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setenv("FLEXMEASURES_HEMS_EMAIL", "other@example.com")
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        assert client.email == "other@example.com"
        assert client.refresh_token == "other-token"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_unavailable_backend_falls_back_to_interactive_login(monkeypatch, capsys):
    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=0),
        errors=SimpleNamespace(KeyringError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    mock_terminal(monkeypatch)
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        assert client.email is None
        assert client.refresh_token_callback is None
        assert "login will not be saved" in capsys.readouterr().out
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_keyring_write_failure_reports_that_token_may_have_rotated(monkeypatch):
    def fail_to_save(service, email, token):
        raise RuntimeError("keyring locked")

    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, email: (
            "user@example.com" if email == "default" else "previous-token"
        ),
        set_password=fail_to_save,
        errors=SimpleNamespace(KeyringError=RuntimeError),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    mock_terminal(monkeypatch)
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        with aioresponses() as mock:
            mock.post(
                "http://localhost:5000/api/refreshAuthToken",
                payload={"auth_token": "access", "refresh-token": "rotated-token"},
            )
            with pytest.raises(RefreshTokenCallbackError) as raised:
                await client.get_access_token()
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert "previous token may no longer be valid" in str(raised.value.__cause__)
        assert client.refresh_token == "rotated-token"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_rejected_saved_token_is_removed_from_the_keyring(monkeypatch):
    service = "flexmeasures-hems:http://localhost:5000"
    store = {
        (f"{service}:account", "default"): "user@example.com",
        (service, "user@example.com"): "revoked-token",
    }

    class PasswordDeleteError(RuntimeError):
        pass

    def delete_password(service, email):
        if store.pop((service, email), None) is None:
            raise PasswordDeleteError("not found")

    keyring = SimpleNamespace(
        get_keyring=lambda: SimpleNamespace(priority=1),
        get_password=lambda service, email: store.get((service, email)),
        get_credential=lambda service, email: None,
        set_password=lambda service, email, token: store.__setitem__(
            (service, email), token
        ),
        delete_password=delete_password,
        errors=SimpleNamespace(
            KeyringError=RuntimeError, PasswordDeleteError=PasswordDeleteError
        ),
    )
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    # Without a terminal, the client cannot log in again, so the rejected token is only removed.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    client = FlexMeasuresClient()
    try:
        await configure_refresh_token_storage(client)
        with aioresponses() as mock:
            mock.post(
                "http://localhost:5000/api/refreshAuthToken", status=401, payload={}
            )
            with pytest.raises(RuntimeError, match="no interactive terminal"):
                await client.get_access_token()
        assert (service, "user@example.com") not in store
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_environment_credentials_log_in_without_a_terminal(monkeypatch):
    """A CI workflow has no terminal and no keyring, so it passes both credentials in the environment."""
    monkeypatch.setenv("FLEXMEASURES_HEMS_EMAIL", "admin@example.com")
    monkeypatch.setenv("FLEXMEASURES_HEMS_PASSWORD", "admin-password")
    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    client = FlexMeasuresClient(**credentials_from_environment())
    try:
        await configure_refresh_token_storage(client)
        with aioresponses() as mock:
            mock.post(
                "http://localhost:5000/api/requestAuthToken",
                payload={"auth_token": "access1"},
            )
            assert await client.get_access_token() == "access1"
            [login] = mock.requests[
                ("POST", client.build_url("requestAuthToken", path="/api/"))
            ]
        assert login.kwargs["json"]["email"] == "admin@example.com"
        assert login.kwargs["json"]["password"] == "admin-password"
    finally:
        await client.close()


def test_empty_environment_credentials_count_as_not_set(monkeypatch):
    monkeypatch.setenv("FLEXMEASURES_HEMS_EMAIL", "admin@example.com")
    monkeypatch.setenv("FLEXMEASURES_HEMS_PASSWORD", "")
    assert credentials_from_environment() == {"email": "admin@example.com"}
    monkeypatch.delenv("FLEXMEASURES_HEMS_EMAIL")
    monkeypatch.delenv("FLEXMEASURES_HEMS_PASSWORD")
    assert credentials_from_environment() == {}
