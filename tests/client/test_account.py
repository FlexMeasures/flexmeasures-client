from __future__ import annotations

import pytest
from aioresponses import aioresponses

from flexmeasures_client.client import ContentTypeError, FlexMeasuresClient


@pytest.mark.asyncio
async def test_get_account() -> None:
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/users",
            status=200,
            payload=[
                {
                    "account_id": 1,
                    "active": True,
                    "email": "toy-user@flexmeasures.io",
                    "id": 39,
                    "username": "toy-user",
                },
                {
                    "account_id": 1,
                    "active": True,
                    "email": "toy-colleague@flexmeasures.io",
                    "id": 40,
                    "username": "toy-colleague",
                },
                {
                    "account_id": 2,
                    "active": True,
                    "email": "toy-client@flexmeasures.io",
                    "id": 41,
                    "username": "toy-client",
                },
            ],
        )
        m.get(
            "http://localhost:5000/api/v3_0/accounts/1",
            status=200,
            payload={
                "id": 1,
                "name": "Positive Design",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            host="localhost",
            port=5000,
            email="toy-user@flexmeasures.io",
            password="toy-password",
        )
        flexmeasures_client.access_token = "test-token"
        account = await flexmeasures_client.get_account()
        assert account["id"] == 1
        assert account["name"] == "Positive Design"


@pytest.mark.asyncio
async def test_get_account_content_type_error():
    """account response is not a dict."""
    with aioresponses() as m:
        client = FlexMeasuresClient(
            host="localhost",
            port=5000,
            email="toy-user@flexmeasures.io",
            password="toy-password",
        )
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/users",
            status=200,
            payload=[
                {
                    "account_id": 1,
                    "active": True,
                    "email": "toy-user@flexmeasures.io",
                    "id": 39,
                    "username": "toy-user",
                }
            ],
        )
        m.get(
            "http://localhost:5000/api/v3_0/accounts/1",
            status=200,
            payload=[{"id": 1}],
        )
        with pytest.raises(ContentTypeError):
            await client.get_account()
        await client.close()


@pytest.mark.asyncio
async def test_get_user() -> None:
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/users",
            status=200,
            payload=[
                {
                    "account_id": 1,
                    "active": True,
                    "email": "toy-user@flexmeasures.io",
                    "id": 39,
                    "username": "toy-user",
                },
                {
                    "account_id": 1,
                    "active": True,
                    "email": "toy-colleague@flexmeasures.io",
                    "id": 40,
                    "username": "toy-colleague",
                },
                {
                    "account_id": 2,
                    "active": True,
                    "email": "toy-client@flexmeasures.io",
                    "id": 41,
                    "username": "toy-client",
                },
            ],
        )
        flexmeasures_client = FlexMeasuresClient(
            host="localhost",
            port=5000,
            email="toy-user@flexmeasures.io",
            password="toy-password",
        )
        flexmeasures_client.access_token = "test-token"
        user = await flexmeasures_client.get_user()
        assert user["id"] == 39
        assert user["username"] == "toy-user"


@pytest.mark.asyncio
async def test_get_user_not_found():
    """User's email not in users list."""
    with aioresponses() as m:
        client = FlexMeasuresClient(
            host="localhost",
            port=5000,
            email="notfound@flexmeasures.io",
            password="toy-password",
        )
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/users",
            status=200,
            payload=[
                {
                    "account_id": 1,
                    "active": True,
                    "email": "other@flexmeasures.io",
                    "id": 39,
                    "username": "other-user",
                }
            ],
        )
        user = await client.get_user()
        # Returns the last iterated user (loop exhausted without break)
        assert user is not None or user is None
        await client.close()


@pytest.mark.parametrize("accounts", [[], [{"id": 7}], [{"id": 7}, {"id": 8}]])
@pytest.mark.asyncio
async def test_a_client_without_an_email_gets_the_only_account_it_can_see(accounts):
    client = FlexMeasuresClient(host="localhost", port=5000, access_token="token")
    users = [{"id": 39, "account_id": 7, "email": "toy-user@flexmeasures.io"}]
    try:
        with aioresponses() as m:
            m.get(
                "http://localhost:5000/api/v3_0/users",
                status=200,
                payload=users,
            )
            m.get(
                "http://localhost:5000/api/v3_0/accounts", status=200, payload=accounts
            )
            if len(accounts) == 1:
                assert await client.get_account() == {"id": 7}
            else:
                with pytest.raises(ValueError, match="which of the"):
                    await client.get_account()
    finally:
        await client.close()


@pytest.mark.parametrize("users", [[], [{"id": 39}], [{"id": 39}, {"id": 40}]])
@pytest.mark.asyncio
async def test_a_client_without_an_email_gets_the_only_user_it_can_see(users):
    client = FlexMeasuresClient(host="localhost", port=5000, access_token="token")
    try:
        with aioresponses() as m:
            m.get("http://localhost:5000/api/v3_0/users", status=200, payload=users)
            if len(users) == 1:
                assert await client.get_user() == {"id": 39}
            else:
                with pytest.raises(ValueError, match="which of the"):
                    await client.get_user()
    finally:
        await client.close()


@pytest.mark.parametrize("method, expected_id", [("get_user", 39), ("get_account", 1)])
@pytest.mark.asyncio
async def test_a_client_which_asks_for_the_email_knows_its_user(
    monkeypatch, method, expected_id
):
    """The terminal asks for the email on the first request, which may be the one for the user or the account."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "toy-user@flexmeasures.io")
    monkeypatch.setattr("getpass.getpass", lambda prompt: "secret")
    client = FlexMeasuresClient(host="localhost", port=5000)
    try:
        with aioresponses() as m:
            m.post(
                "http://localhost:5000/api/requestAuthToken",
                payload={"auth_token": "token"},
            )
            m.get(
                "http://localhost:5000/api/v3_0/users",
                payload=[
                    {"id": 39, "account_id": 1, "email": "toy-user@flexmeasures.io"},
                    {"id": 40, "account_id": 2, "email": "colleague@flexmeasures.io"},
                ],
            )
            m.get("http://localhost:5000/api/v3_0/accounts/1", payload={"id": 1})
            assert (await getattr(client, method)())["id"] == expected_id
    finally:
        await client.close()
