"""Provider adaptation, durable rotation, and session lifetime during cancellation."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from test_onecta import config, gateway
from ucapi_framework import (
    BaseConfigManager,
    OAuthReauthorizationRequired,
    OAuthTokenManager,
    OAuthTokenPersistenceError,
    OAuthTokenRefreshError,
)

from const import DeviceConfig
from oauth import exchange_code, refresh_token
from onecta import CloudDevice


def response(payload):
    result = MagicMock()
    result.status = 200
    result.__aenter__ = AsyncMock(return_value=result)
    result.__aexit__ = AsyncMock(return_value=False)
    result.json = AsyncMock(return_value=payload)
    return result


def provider_client(session, token_provider):
    client = MagicMock()

    async def gateways():
        await token_provider()
        return [gateway()]

    client.get_gateway_devices = AsyncMock(side_effect=gateways)
    return client


def test_unsaved_rotation_survives_failed_startup_and_reconnect(tmp_path):
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        manager = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
        manager.add_or_update(cfg)
        device = CloudDevice(cfg, config_manager=manager)
        reply = response({"access_token": "new", "refresh_token": "rotated", "expires_in": 3600})
        with (
            patch.object(aiohttp.ClientSession, "_request", new_callable=AsyncMock, return_value=reply) as post,
            patch("onecta.OnectaClient", side_effect=provider_client),
        ):
            with patch.object(manager, "_store_snapshot", return_value=False):
                with pytest.raises(OAuthTokenPersistenceError):
                    await device.create_client()
                assert device._session is None
                assert device._tokens.pending_persistence
                assert manager.get(cfg.identifier).token["refresh_token"] == "refresh"
                assert cfg.token["refresh_token"] == "refresh"
                assert (
                    BaseConfigManager(str(tmp_path), config_class=DeviceConfig).get(cfg.identifier).token == cfg.token
                )
            # Save the retained candidate before any new refresh uses the old token.
            await device.create_client()
            assert not device._tokens.pending_persistence
            assert device.device_config.token["refresh_token"] == "rotated"
            post.assert_awaited_once()
            assert (
                BaseConfigManager(str(tmp_path), config_class=DeviceConfig).get(cfg.identifier).token
                == device.device_config.token
            )
            await device.cleanup_resources()

    asyncio.run(scenario())


def test_cancelled_startup_drains_refresh_before_closing_session(tmp_path):
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        manager = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
        manager.add_or_update(cfg)
        device = CloudDevice(cfg, config_manager=manager)
        entered, release = asyncio.Event(), asyncio.Event()
        reply = response({})

        async def payload():
            entered.set()
            await release.wait()
            return {"access_token": "new", "refresh_token": "rotated", "expires_in": 3600}

        reply.json.side_effect = payload
        with (
            patch.object(aiohttp.ClientSession, "_request", new_callable=AsyncMock, return_value=reply),
            patch("onecta.OnectaClient", side_effect=provider_client),
        ):
            startup = asyncio.create_task(device.create_client())
            await asyncio.wait_for(entered.wait(), 1)
            session = device._session
            startup.cancel()
            # Allow cancellation to enter cleanup, which must wait for rotation.
            await asyncio.sleep(0)
            assert not session.closed
            assert not startup.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(startup, 1)
            assert session.closed
            assert manager.get(cfg.identifier).token["refresh_token"] == "rotated"
            assert not device._tokens.pending_persistence

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error", "expected"),
    [("invalid_grant", OAuthReauthorizationRequired), ("temporarily_unavailable", OAuthTokenRefreshError)],
)
def test_provider_error_classification_and_redaction(error, expected):
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        reply = response({"error": error, "error_description": "secret-provider-details"})
        reply.raise_for_status.side_effect = ValueError("secret-provider-details")
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=reply)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)
        tokens = OAuthTokenManager(
            initial_token=cfg.token,
            refresh=lambda current: refresh_token(cfg, session, current),
            persist=lambda token: True,
        )
        with pytest.raises(expected) as caught:
            await tokens.access_token()
        assert "secret-provider-details" not in str(caught.value)
        assert cfg.token["refresh_token"] == "refresh"
        await tokens.close()

    asyncio.run(scenario())


def test_missing_provider_expiry_does_not_invent_a_lifetime():
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        reply = response({"access_token": "new"})
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=reply)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)
        tokens = OAuthTokenManager(
            initial_token=cfg.token,
            refresh=lambda current: refresh_token(cfg, session, current),
            persist=lambda token: True,
        )
        assert await tokens.access_token() == "new"
        assert "expires_at" not in tokens.token
        assert tokens.token["refresh_token"] == "refresh"
        assert await tokens.access_token() == "new"
        assert session.post.call_count == 2
        await tokens.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "payload",
    [
        {"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600},
        {"access_token": "new"},
        {"access_token": " ", "refresh_token": "new-refresh"},
        {"access_token": "new", "refresh_token": 123},
    ],
)
def test_setup_exchange_validates_without_publishing_credentials(payload):
    async def scenario():
        cfg = config()
        cfg.redirect_uri = "https://connect.unfurled.link/oauth/callback"
        original = cfg.token.copy()
        reply = response(payload)
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=reply)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)
        if payload.get("expires_in"):
            token = await exchange_code(cfg, session, "code")
            assert token["access_token"] == "new"
            assert token["refresh_token"] == "new-refresh"
            assert token["expires_at"] > original["expires_at"] - 1
        else:
            with pytest.raises((OAuthReauthorizationRequired, ValueError)):
                await exchange_code(cfg, session, "code")
        assert cfg.token == original
        posted = session.post.call_args.kwargs["data"]
        assert posted["grant_type"] == "authorization_code"
        assert posted["redirect_uri"] == cfg.redirect_uri
        assert posted["code"] == "code"

    asyncio.run(scenario())
