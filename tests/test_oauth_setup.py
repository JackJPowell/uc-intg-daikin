"""Exercise Daikin's provider hooks through the framework setup dispatcher."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from daikin_onecta import OnectaRateLimitError, RateLimit
from test_onecta import config, gateway
from ucapi import AbortDriverSetup, DriverSetupRequest, RequestUserInput, SetupComplete, SetupError, UserDataResponse
from ucapi_framework import (
    BaseConfigManager,
    BaseIntegrationDriver,
    OAuthCallbackOptions,
    OAuthCallbackResult,
    OAuthCallbackSession,
)

from const import DeviceConfig
from device import create_device
from entities import create_entities
from setup import DeviceSetupFlow


def make_flow(tmp_path, entries=()):
    manager = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
    for entry in entries:
        manager.add_or_update(entry)
    driver = BaseIntegrationDriver(
        create_device, [create_entities], oauth_callbacks=OAuthCallbackOptions(integration_name="Daikin OneCTA")
    )
    driver.config_manager = manager
    discovery = MagicMock()
    discovery.discover = AsyncMock(return_value=[])
    flow = DeviceSetupFlow(manager, driver=driver, discovery=discovery)
    flow._await_setup_completion = AsyncMock()
    return flow


async def submit(flow, **values):
    return await flow.handle_driver_setup(UserDataResponse(input_values=values))


async def begin_cloud(flow, profile="conservative"):
    await flow.handle_driver_setup(DriverSetupRequest(reconfigure=False, setup_data={}))
    await submit(flow, restore=False)
    await submit(flow, connection_method="onecta")
    form = await submit(flow, client_id="client", client_secret="secret", name="Home")
    assert "cloud_polling_profile" in {s["id"] for s in form.settings}
    assert flow.oauth_session is None
    return await submit(flow, cloud_polling_profile=profile)


def receive(flow, code="code"):
    session = flow.oauth_session
    session.result = OAuthCallbackResult(state=session.state, code=code)
    session.status = "received"


@pytest.fixture
def relay():
    # Keep real framework state/routing while replacing socket and relay I/O.
    with (
        patch.object(OAuthCallbackSession, "start", new_callable=AsyncMock) as start,
        patch.object(OAuthCallbackSession, "close", new_callable=AsyncMock) as close,
    ):
        yield start, close


def provider(exchange_error=None, gateways=None, account=None):
    async def exchange(configuration, session, code):
        assert code == "code"
        if exchange_error:
            raise exchange_error
        return (account or config()).token.copy()

    api = MagicMock()
    api.get_gateway_devices = AsyncMock(return_value=[gateway()] if gateways is None else gateways)
    return patch("setup.exchange_code", autospec=True, side_effect=exchange), patch(
        "setup.OnectaClient", return_value=api
    )


def test_cloud_polling_screen_validates_choice_before_authorization(tmp_path, relay):
    async def scenario():
        flow = make_flow(tmp_path)
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=False, setup_data={}))
        await submit(flow, restore=False)
        await submit(flow, connection_method="onecta")
        form = await submit(flow, client_id="client", client_secret="secret")
        field = next(s for s in form.settings if s["id"] == "cloud_polling_profile")
        dropdown = field["field"]["dropdown"]
        assert dropdown["value"] == "conservative"
        assert [item["id"] for item in dropdown["items"]] == ["conservative", "balanced", "aggressive", "adaptive"]
        assert "8 min" in dropdown["items"][2]["label"]["en"]
        assert "20 actions/day" in dropdown["items"][2]["label"]["en"]
        assert "5 min" in dropdown["items"][3]["label"]["en"]
        assert "30 min" in dropdown["items"][3]["label"]["en"]
        form = await submit(flow, cloud_polling_profile="invalid")
        assert "cloud_polling_profile" in {s["id"] for s in form.settings}
        relay[0].assert_not_awaited()
        await submit(flow, cloud_polling_profile="aggressive")
        assert flow._cloud_config.cloud_polling_profile == "aggressive"
        relay[0].assert_awaited_once()
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())


@pytest.mark.parametrize("profile", ["conservative", "balanced", "aggressive", "adaptive"])
def test_cloud_authorization_wait_exchange_once_and_persist(tmp_path, relay, profile):
    async def scenario():
        flow = make_flow(tmp_path)
        form = await begin_cloud(flow, profile)
        assert isinstance(form, RequestUserInput)
        assert "response_url" not in {s["id"] for s in form.settings}
        query = parse_qs(urlsplit(flow.oauth_authorization_url).query)
        assert query["state"] == [flow.oauth_session.state]
        assert query["redirect_uri"] == ["https://connect.unfurled.link/oauth/callback"]
        assert query["scope"] == ["openid onecta:basic.integration offline_access"]
        assert "secret" not in flow.oauth_authorization_url
        original_url = flow.oauth_authorization_url
        await submit(flow, oauth_action="continue")
        assert flow.oauth_authorization_url == original_url
        relay[0].assert_awaited_once()
        receive(flow)
        exchange_patch, api_patch = provider()
        with exchange_patch as exchange, api_patch:
            result = await submit(flow)
            await submit(flow)
        assert isinstance(result, SetupComplete)
        exchange.assert_awaited_once()
        saved = flow.config.get("onecta_account1")
        assert saved.name == "Home"
        assert saved.poll_interval == 900
        assert saved.cloud_polling_profile == profile
        # Verify the selected policy survives loading the configuration from disk.
        restored = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
        assert restored.get(saved.identifier).cloud_polling_profile == profile
        assert create_device(restored.get(saved.identifier)).poll_interval == saved.cloud_poll_interval
        assert saved.token["refresh_token"] == "refresh"
        assert saved.redirect_uri == query["redirect_uri"][0]
        flow.discovery.discover.assert_not_awaited()
        assert flow.oauth_session is None
        assert relay[1].await_count

    asyncio.run(scenario())


def test_local_setup_bypasses_relay_and_uses_discovery(tmp_path, relay):
    async def scenario():
        flow = make_flow(tmp_path)
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=False, setup_data={}))
        await submit(flow, restore=False)
        form = await submit(flow, connection_method="local")
        assert "address" in {s["id"] for s in form.settings}
        flow.discovery.discover.assert_awaited_once()
        relay[0].assert_not_awaited()
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())


@pytest.mark.parametrize("unsupported_devices", [False, True])
def test_no_cloud_devices_explains_successful_sign_in_without_saving(tmp_path, relay, unsupported_devices, caplog):
    async def scenario():
        flow = make_flow(tmp_path)
        await begin_cloud(flow)
        receive(flow)
        unsupported = MagicMock()
        unsupported.management_points_by_type.return_value = []
        exchange_patch, api_patch = provider(gateways=[unsupported] if unsupported_devices else [])
        with exchange_patch as exchange, api_patch:
            screen = await submit(flow)
            assert isinstance(screen, RequestUserInput)
            assert screen.title == {"en": "No supported Daikin devices found"}
            settings = {setting["id"]: setting for setting in screen.settings}
            message = settings["oauth_instructions"]["field"]["label"]["value"]["en"]
            assert "Sign-in succeeded" in message
            assert "Nothing was added" in message
            assert "cancel setup" in message
            assert ("no supported air conditioners" if unsupported_devices else "no devices") in message
            assert "Could not validate" not in message
            assert "oauth_link" not in settings
            assert settings["oauth_action"]["field"]["dropdown"]["items"] == [
                {"id": "restart", "label": {"en": "Sign in again"}}
            ]
            await submit(flow, oauth_action="continue")
            exchange.assert_awaited_once()
        assert not list(flow.config.all())
        assert not list(BaseConfigManager(str(tmp_path), config_class=DeviceConfig).all())
        flow._await_setup_completion.assert_not_awaited()
        assert "OneCTA setup failed" not in caplog.text
        # A fresh sign-in clears the notice and can complete once units are available.
        screen = await submit(flow, oauth_action="restart")
        assert "Nothing was added" not in str(screen)
        receive(flow)
        exchange_patch, api_patch = provider()
        with exchange_patch, api_patch:
            assert isinstance(await submit(flow), SetupComplete)
        assert flow.config.get("onecta_account1") is not None

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["denied", "expired", "failed", "cancelled"])
def test_terminal_sessions_require_restart_and_abort_clears_credentials(tmp_path, relay, status):
    async def scenario():
        flow = make_flow(tmp_path)
        await begin_cloud(flow)
        original_state = flow.oauth_session.state
        flow.oauth_session.status = status
        with patch.object(flow, "handle_oauth_response", new_callable=AsyncMock) as exchange:
            await submit(flow)
            exchange.assert_not_awaited()
        assert not list(flow.config.all())
        await submit(flow, oauth_action="restart")
        assert flow.oauth_session.state != original_state
        assert parse_qs(urlsplit(flow.oauth_authorization_url).query)["state"] == [flow.oauth_session.state]
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))
        assert flow.oauth_session is None
        assert flow.oauth_data is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["exchange", "no_units", "wrong_account", "save"])
def test_failed_oauth_update_preserves_existing_account(tmp_path, relay, failure, caplog):
    async def scenario():
        original = config()
        flow = make_flow(tmp_path, [original])
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            await submit(flow, action="oauth", choice=original.identifier)
        receive(flow)
        account = replace(config(), token={**config().token, "refresh_token": "replacement"})
        if failure == "wrong_account":
            from test_onecta import access_token

            account.token["access_token"] = access_token("other")
        exchange_patch, api_patch = provider(
            exchange_error=ValueError("secret must not be exposed") if failure == "exchange" else None,
            gateways=[] if failure == "no_units" else None,
            account=account,
        )
        with (
            exchange_patch as exchange,
            api_patch,
            patch.object(flow.config, "commit_updates", wraps=flow.config.commit_updates) as commit,
        ):
            if failure == "save":
                commit.return_value = False
                commit.side_effect = None
            result = await submit(flow)
            await submit(flow)
            assert isinstance(result, RequestUserInput)
            assert "secret must not be exposed" not in str(result)
            if failure == "wrong_account":
                assert "Sign in with the configured OneCTA account." in str(result)
            exchange.assert_awaited_once()
        assert flow.config.get(original.identifier) == original
        assert "secret must not be exposed" not in caplog.text
        expected_stage = {
            "exchange": "token exchange",
            "wrong_account": "account identity validation",
        }.get(failure)
        if expected_stage:
            assert f"OneCTA setup failed during {expected_stage}" in caplog.text
        reloaded = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
        assert reloaded.get(original.identifier) == original
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())


def test_duplicate_cloud_add_preserves_saved_credentials(tmp_path, relay):
    async def scenario():
        original = config()
        flow = make_flow(tmp_path, [original])
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            await submit(flow, action="add")
        await submit(flow, connection_method="onecta")
        await submit(flow, client_id="client", client_secret="secret", name="Duplicate")
        await submit(flow, cloud_polling_profile="conservative")
        receive(flow)
        replacement = replace(original, token={**original.token, "refresh_token": "replacement"})
        exchange_patch, api_patch = provider(account=replacement)
        with exchange_patch as exchange, api_patch:
            assert isinstance(await submit(flow), SetupError)
            exchange.assert_awaited_once()
        assert list(flow.config.all()) == [original]
        assert BaseConfigManager(str(tmp_path), config_class=DeviceConfig).get(original.identifier) == original
        flow._await_setup_completion.assert_not_awaited()
        assert flow.oauth_session is None

    asyncio.run(scenario())


def test_oauth_preparation_failure_does_not_commit_or_reexchange(tmp_path, relay):
    async def scenario():
        original = config()
        flow = make_flow(tmp_path, [original])
        flow.driver.add_configured_device(original, connect=False)
        device = flow.driver.get_device(original.identifier)
        device.prepare_for_reconfiguration = AsyncMock(side_effect=RuntimeError("private-details"))
        device.connect = AsyncMock()
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            await submit(flow, action="oauth", choice=original.identifier)
        receive(flow)
        replacement = replace(original, token={**original.token, "refresh_token": "replacement"})
        exchange_patch, api_patch = provider(account=replacement)
        with exchange_patch as exchange, api_patch, patch.object(flow.config, "commit_updates") as commit:
            screen = await submit(flow)
            assert isinstance(screen, RequestUserInput)
            assert "private-details" not in str(screen)
            await submit(flow)
            exchange.assert_awaited_once()
            commit.assert_not_called()
        assert flow.config.get(original.identifier) == original
        assert device.device_config == original
        # Failed preparation resumes the previous runtime configuration.
        device.connect.assert_awaited_once()
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())


def test_successful_update_reconnects_account_and_preserves_other_entries(tmp_path, relay):
    async def scenario():
        original = replace(config(), cloud_polling_profile="balanced")
        local = DeviceConfig("local", "Bedroom", "10.0.0.2")
        flow = make_flow(tmp_path, [original, local])
        flow.driver.add_configured_device(original, connect=False)
        device = flow.driver.get_device(original.identifier)
        device.disconnect = AsyncMock(wraps=device.disconnect)
        device.connect = AsyncMock(return_value=True)
        device._authorization_failed = True
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            await submit(flow, action="oauth", choice=original.identifier)
        receive(flow)
        account = replace(config(), token={**config().token, "refresh_token": "replacement"})
        exchange_patch, api_patch = provider(account=account)
        with exchange_patch, api_patch:
            result = await submit(flow)
        assert isinstance(result, SetupComplete)
        assert flow.config.get(local.identifier) == local
        assert flow.config.get(original.identifier).cloud_polling_profile == "balanced"
        assert flow.config.get(original.identifier).token["refresh_token"] == "replacement"
        assert device.device_config == flow.config.get(original.identifier)
        assert device._authorization_failed is False
        device.disconnect.assert_awaited_once()
        device.connect.assert_awaited_once()
        flow.discovery.discover.assert_not_awaited()

    asyncio.run(scenario())


def test_local_account_oauth_action_does_not_open_listener(tmp_path, relay):
    async def scenario():
        flow = make_flow(tmp_path, [DeviceConfig("local", "Room", "10.0.0.2")])
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            result = await submit(flow, action="oauth", choice="local")
        assert isinstance(result, RequestUserInput)
        assert "Select a OneCTA account" in flow.oauth_error
        relay[0].assert_not_awaited()
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())


@pytest.mark.parametrize("profile,interval", [("balanced", 600), ("adaptive", 300)])
def test_ordinary_cloud_update_changes_name_and_polling_without_sign_in(tmp_path, relay, profile, interval):
    async def scenario():
        original = config()
        flow = make_flow(tmp_path, [original])
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            form = await submit(flow, action="update", choice=original.identifier)
        assert "name" in {setting["id"] for setting in form.settings}
        field = next(s for s in form.settings if s["id"] == "cloud_polling_profile")
        assert field["field"]["dropdown"]["value"] == "conservative"
        result = await submit(flow, name="New account name", cloud_polling_profile=profile)
        assert isinstance(result, SetupComplete)
        saved = flow.config.get(original.identifier)
        assert saved.name == "New account name"
        assert saved.cloud_polling_profile == profile
        assert create_device(saved).poll_interval == interval
        assert saved.token == original.token
        assert saved.client_secret == original.client_secret
        relay[0].assert_not_awaited()
        flow.discovery.discover.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("suspended", [False, True])
def test_reconfiguration_respects_standby_and_post_commit_failures(tmp_path, relay, suspended, caplog):
    async def scenario():
        original = config()
        flow = make_flow(tmp_path, [original])
        flow.driver.add_configured_device(original, connect=False)
        device = flow.driver.get_device(original.identifier)
        device.connect = AsyncMock(return_value=False)
        device._authorization_failed = True
        if suspended:
            await flow.driver.on_r2_enter_standby()
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=True, setup_data={}))
        with patch("ucapi_framework.setup.asyncio.sleep", new_callable=AsyncMock):
            await submit(flow, action="oauth", choice=original.identifier)
        receive(flow)
        account = replace(config(), token={**config().token, "refresh_token": "replacement"})
        exchange_patch, api_patch = provider(account=account)
        with exchange_patch as exchange, api_patch:
            result = await submit(flow)
            exchange.assert_awaited_once()
        assert isinstance(result, SetupComplete)
        assert flow.config.get(original.identifier).token["refresh_token"] == "replacement"
        assert device.device_config.token["refresh_token"] == "replacement"
        assert device._authorization_failed is False
        if suspended:
            device.connect.assert_not_awaited()
        else:
            device.connect.assert_awaited_once()
            assert "authorization saved" in caplog.text

    asyncio.run(scenario())


def test_env_credentials_and_rate_limit_cooldown(tmp_path, relay):
    async def scenario():
        flow = make_flow(tmp_path)
        await flow.handle_driver_setup(DriverSetupRequest(reconfigure=False, setup_data={}))
        await submit(flow, restore=False)
        await submit(flow, connection_method="onecta")
        with patch.dict(
            "os.environ", {"DAIKIN_ONECTA_CLIENT_ID": "env-id", "DAIKIN_ONECTA_CLIENT_SECRET": "env-secret"}
        ):
            await submit(flow)
            await submit(flow, cloud_polling_profile="conservative")
        assert flow._cloud_config.client_id == "env-id"
        assert flow._cloud_config.client_secret == "env-secret"
        receive(flow)
        error = OnectaRateLimitError(RateLimit(retry_after=3600), method="GET", path="/v1/gateway-devices")
        exchange_patch, api_patch = provider(exchange_error=error)
        with exchange_patch as exchange, api_patch:
            await submit(flow)
            await submit(flow)
            exchange.assert_awaited_once()
        assert not list(flow.config.all())
        await submit(flow, oauth_action="restart")
        assert "limiting requests" in flow.oauth_error
        await flow.handle_driver_setup(AbortDriverSetup(error="USER_ABORT"))

    asyncio.run(scenario())
