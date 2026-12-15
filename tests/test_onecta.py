"""OneCTA API models, OAuth, config compatibility, and account-level polling."""

import asyncio
import base64
import json
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import pytest
from daikin_onecta import OnectaAuthenticationError, OnectaRateLimitError, RateLimit
from daikin_onecta.models import GatewayDevice
from ucapi import StatusCodes, UserDataResponse, climate
from ucapi_framework import BaseIntegrationDriver

from const import ConnectionMethod, DeviceConfig
from device import Device, create_device
from entities import DaikinClimate, DaikinSelect, create_entities
from local import LocalDevice
from oauth import DEFAULT_REDIRECT, Authorization, TokenManager
from onecta import CloudDevice
from setup import DeviceSetupFlow


def access_token(subject="account1"):
    claims = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


def config():
    return DeviceConfig(
        "onecta_account1",
        "OneCTA",
        "",
        connection_method="onecta",
        client_id="client",
        client_secret="secret",
        token={"access_token": access_token(), "refresh_token": "refresh", "expires_at": time.time() + 3600},
        poll_interval=900,
    )


def gateway_payload(identifier="gateway1", online=True):
    return {
        "id": identifier,
        "deviceModel": "BRP069C4x",
        "isCloudConnectionUp": {"value": online},
        "managementPoints": [
            {
                "embeddedId": "climateControl",
                "managementPointType": "climateControl",
                "name": {"value": identifier + " Living room"},
                "onOffMode": {"value": "on", "settable": True, "values": ["on", "off"]},
                "operationMode": {
                    "value": "cooling",
                    "settable": True,
                    "values": ["heating", "cooling", "auto", "fanOnly", "dry"],
                },
                "temperatureControl": {
                    "value": {
                        "operationModes": {
                            mode: {
                                "setpoints": {
                                    "roomTemperature": {
                                        "value": 22.5,
                                        "settable": True,
                                        "minValue": 16,
                                        "maxValue": 30,
                                        "stepValue": 0.5,
                                        "unit": "°C",
                                    }
                                }
                            }
                            for mode in ("heating", "cooling", "auto")
                        }
                    }
                },
                "sensoryData": {
                    "value": {
                        "roomTemperature": {"value": 24, "unit": "°C"},
                        "outdoorTemperature": {"value": 10, "unit": "°C"},
                        "roomHumidity": {"value": 45, "unit": "%"},
                    }
                },
                "fanControl": {
                    "value": {
                        "operationModes": {
                            "cooling": {
                                "fanSpeed": {
                                    "currentMode": {
                                        "value": "auto",
                                        "values": ["auto", "quiet", "fixed"],
                                        "settable": True,
                                    },
                                    "modes": {
                                        "fixed": {
                                            "value": 3,
                                            "minValue": 1,
                                            "maxValue": 5,
                                            "stepValue": 1,
                                            "settable": True,
                                        }
                                    },
                                },
                                "fanDirection": {
                                    axis: {
                                        "currentMode": {
                                            "value": "stop",
                                            "settable": True,
                                            "values": ["stop", "swing"],
                                        }
                                    }
                                    for axis in ("horizontal", "vertical")
                                },
                            }
                        }
                    }
                },
                "econoMode": {"value": "off", "settable": True, "values": ["on", "off"]},
                "powerfulMode": {"value": "off", "settable": True, "values": ["on", "off"]},
                "streamerMode": {"value": "off", "settable": True, "values": ["on", "off"]},
            }
        ],
    }


def gateway(identifier="gateway1", online=True):
    return GatewayDevice.from_dict(gateway_payload(identifier, online))


@asynccontextmanager
async def cloud(gateways=None):
    api = MagicMock()
    api.get_gateway_devices = AsyncMock(return_value=gateways or [gateway()])
    commands = MagicMock()
    for method in (
        "set_power",
        "set_operation_mode",
        "set_temperature",
        "set_fan_mode",
        "set_fixed_fan_speed",
        "set_fan_direction",
        "set_mode_characteristic",
    ):
        setattr(commands, method, AsyncMock())
    api.climate_control.return_value = commands
    device = CloudDevice(config())
    with patch("onecta.OnectaClient", return_value=api):
        assert await device.connect()
        try:
            yield device, api, commands
        finally:
            await device.disconnect()


def test_old_configs_and_explicit_transport_factory():
    async def scenario():
        old = DeviceConfig(**{"identifier": "aa", "name": "Local", "address": "10.0.0.2", "password": "local-secret"})
        assert old.connection_method == ConnectionMethod.LOCAL
        assert isinstance(create_device(old), LocalDevice)
        restored = DeviceConfig(**json.loads(json.dumps(asdict(config()))))
        assert isinstance(create_device(restored), CloudDevice)
        assert restored.connection_method == "onecta"
        assert "secret" not in repr(restored)
        with pytest.raises(TypeError):
            Device(old)  # The shared class is genuinely abstract.
        with pytest.raises(ValueError):
            create_device(replace(old, connection_method="unknown"))

    asyncio.run(scenario())


def test_upfront_choice_routes_cloud_without_udp_discovery():
    async def scenario():
        discovery = MagicMock()
        discovery.discover = AsyncMock()
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock(), discovery=discovery)
        form = await flow.get_pre_discovery_screen()
        choices = form.settings[0]["field"]["dropdown"]["items"]
        assert "OneCTA" in choices[1]["label"]["en"]
        assert "cloud" in choices[1]["label"]["en"]
        assert "Local" in choices[0]["label"]["en"]
        response = UserDataResponse(input_values={"connection_method": "onecta"})
        form = await flow.handle_pre_discovery_response(response)
        assert "client_id" in {field["id"] for field in form.settings}
        discovery.discover.assert_not_awaited()
        assert flow._pre_discovery_data["connection_method"] == "onecta"
        await flow.handle_pre_discovery_response(UserDataResponse(input_values={"connection_method": "local"}))
        assert flow._pre_discovery_data["connection_method"] == "local"

    asyncio.run(scenario())


def test_oauth_browser_response_validation():
    auth = Authorization("client", DEFAULT_REDIRECT)
    query = parse_qs(urlsplit(auth.url).query)
    assert query["scope"] == ["openid onecta:basic.integration offline_access"]
    assert "secret" not in auth.url
    returned = DEFAULT_REDIRECT + "?" + urlencode({"code": "the-code", "state": auth.state})
    assert auth.code(returned) == "the-code"
    for value in (
        returned.replace(auth.state, "wrong"),
        returned.replace("localhost", "attacker.example"),
        DEFAULT_REDIRECT + "?code=the-code",
        returned + "&code=second",
        returned + "&error=denied",
    ):
        with pytest.raises(ValueError):
            auth.code(value)
    auth.created_at -= 601
    with pytest.raises(ValueError, match="expired"):
        auth.code(returned)


def test_cloud_setup_oauth_account_validation_and_config_persistence():
    async def scenario():
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock())
        form = await flow.query_device(
            {
                "connection_method": "onecta",
                "client_id": "client",
                "client_secret": "secret",
                "redirect_uri": DEFAULT_REDIRECT,
            }
        )
        assert "response_url" in {field["id"] for field in form.settings}
        returned = DEFAULT_REDIRECT + "?" + urlencode({"code": "code", "state": flow._authorization.state})

        async def exchange(manager, code):
            assert code == "code"
            manager.config.token = config().token.copy()
            return manager.config.token

        api = MagicMock()
        api.get_gateway_devices = AsyncMock(return_value=[gateway()])
        with patch("setup.TokenManager.exchange", exchange), patch("setup.OnectaClient", return_value=api):
            result = await flow.query_device({"response_url": returned})
        assert result.connection_method == "onecta"
        assert result.identifier == "onecta_account1"
        assert result.client_secret == "secret"
        assert result.token["refresh_token"] == "refresh"
        assert result.poll_interval == 900
        assert flow._authorization is None
        assert flow._cloud_config is None

    asyncio.run(scenario())


def test_oauth_tokens_refresh_once_and_persist_rotation():
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        response = MagicMock()
        response.status = 200
        response.json = AsyncMock(
            return_value={"access_token": "new-access", "refresh_token": "rotated", "expires_in": 3600}
        )
        session = MagicMock()
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)
        saved = MagicMock()
        tokens = TokenManager(cfg, session, saved)
        assert await asyncio.gather(tokens.access_token(), tokens.access_token()) == ["new-access", "new-access"]
        session.post.assert_called_once()
        saved.assert_called_once_with(cfg.token)
        assert cfg.token["refresh_token"] == "rotated"
        data = session.post.call_args.kwargs["data"]
        assert data["client_id"] == "client"
        assert data["client_secret"] == "secret"
        assert data["grant_type"] == "refresh_token"
        # Providers may omit a refresh token on refresh; retain the current one.
        cfg.token["expires_at"] = 0
        response.json.return_value = {"access_token": "second-access", "expires_in": 3600}
        await tokens.access_token()
        assert cfg.token["refresh_token"] == "rotated"
        response.status = 400
        cfg.token["expires_at"] = 0
        with pytest.raises(OnectaAuthenticationError):
            await tokens.access_token()
        assert cfg.token["refresh_token"] == "rotated"

    asyncio.run(scenario())


def test_cloud_entities_share_account_and_use_normalized_state():
    async def scenario():
        async with cloud([gateway(), gateway("gateway2")]) as (device, api, commands):
            driver = BaseIntegrationDriver(create_device, [create_entities], require_connection_before_registry=True)
            entities = driver.create_entities(device.device_config, device)
            climates = [e for e in entities if isinstance(e, DaikinClimate)]
            assert len(climates) == 2
            assert len({e.id for e in entities}) == len(entities)
            assert all(driver.device_from_entity_id(e.id) == device.identifier for e in entities)
            for entity in entities:
                driver.api.configured_entities.add(entity)
                await entity.sync_state()
            assert climates[0].state == climate.States.COOL
            assert climates[0].current_temperature == 24
            assert climates[0].target_temperature == 22.5
            assert climates[0].options["min_temperature"] == 16
            assert climates[0].options["max_temperature"] == 30
            assert len([e for e in entities if isinstance(e, DaikinSelect)]) == 8
            api.get_gateway_devices.assert_awaited_once()
            assert (
                await climates[0].command("target_temperature", {"temperature": 23.5}, websocket=None) == StatusCodes.OK
            )
            commands.set_temperature.assert_awaited_with("cooling", "roomTemperature", 23.5)
            api.get_gateway_devices.assert_awaited_once()  # no extra GET after PATCH
            await climates[0].sync_state()
            assert climates[0].target_temperature == 23.5
            assert (
                await climates[0].command("target_temperature", {"temperature": 35}, websocket=None)
                == StatusCodes.BAD_REQUEST
            )
            assert await climates[0].command("hvac_mode", {"hvac_mode": "HEAT"}, websocket=None) == StatusCodes.OK
            commands.set_operation_mode.assert_awaited_with("heating")
            assert device.poll_interval >= 900

    asyncio.run(scenario())


def test_cloud_fan_swing_preset_power_and_offline_unit():
    async def scenario():
        async with cloud() as (device, api, commands):
            entities = create_entities(device.device_config, device)

            async def choose(kind, value):
                entity = next(e for e in entities if isinstance(e, DaikinSelect) and e.kind == kind)
                return await entity.command("select_option", {"option": value}, websocket=None)

            assert await choose("fan_speed", "5") == StatusCodes.OK
            commands.set_fan_mode.assert_awaited_with("cooling", "fixed")
            commands.set_fixed_fan_speed.assert_awaited_with("cooling", 5)
            assert await choose("swing", "3D") == StatusCodes.OK
            assert commands.set_fan_direction.await_count == 2
            assert await choose("preset", "Eco") == StatusCodes.OK
            commands.set_mode_characteristic.assert_awaited_with("econoMode", True)
            main = next(e for e in entities if isinstance(e, DaikinClimate))
            assert await main.command("off", websocket=None) == StatusCodes.OK
            commands.set_power.assert_awaited_with(False)
            device.gateways = [gateway(online=False)]
            await main.sync_state()
            assert main.state == climate.States.UNAVAILABLE
            assert await main.command("on", websocket=None) == StatusCodes.SERVICE_UNAVAILABLE

    asyncio.run(scenario())


def test_cloud_rate_limit_blocks_requests_until_retry_after():
    async def scenario():
        async with cloud() as (device, api, commands):
            error = OnectaRateLimitError(RateLimit(retry_after=3600), method="GET", path="/v1/gateway-devices")
            api.get_gateway_devices.side_effect = error
            await device.refresh()
            assert device._retry_until > time.time() + 3500
            assert device.is_connected
            await device.refresh()
            assert api.get_gateway_devices.await_count == 2  # initialization + one failed poll
            with pytest.raises(ConnectionError):
                await device.execute("unit", "gateway1", "climateControl", "power", False)
            commands.set_power.assert_not_awaited()

    asyncio.run(scenario())


def test_local_user_password_and_skyfi_password_remain_separate():
    async def scenario():
        cfg = DeviceConfig("aa", "Local", "10.0.0.2", username="user", password="pass")
        client = MagicMock()
        client.aclose = AsyncMock()
        with patch("local.open_client", new_callable=AsyncMock, return_value=client) as factory:
            device = LocalDevice(cfg)
            assert await device.connect()
            assert device._session.headers["Authorization"] == aiohttp.encode_basic_auth("user", "pass")
            factory.assert_awaited_once_with(cfg, device._session)
            await device.disconnect()
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock())
        sessions = []

        async def validate(configuration, session):
            sessions.append(session)
            assert session.headers["Authorization"] == aiohttp.encode_basic_auth("user", "pass")
            assert configuration.username == "user"
            client.mac = "aabb"
            client.values = {"name": "Local unit"}
            return client

        with patch("setup.open_client", side_effect=validate):
            result = await flow.query_device({"address": cfg.address, "username": "user", "password": "pass"})
        assert result.connection_method == "local"
        assert result.password == "pass"
        assert result.username == "user"
        assert sessions[0].closed
        from local import open_client

        with patch("local.DaikinFactory", new_callable=AsyncMock, return_value=client) as factory:
            async with aiohttp.ClientSession() as session:
                await open_client(cfg, session)
                assert factory.call_args.kwargs["password"] is None
                await open_client(replace(cfg, username=""), session)
                assert factory.call_args.kwargs["password"] == "pass"

    asyncio.run(scenario())


def test_real_onecta_client_request_shape_and_rotated_tokens_reach_config():
    async def scenario():
        cfg = config()
        cfg.token["expires_at"] = 0
        requests = []
        response = MagicMock()
        response.status = 200
        response.headers = {}
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)
        response.wait_for_close = AsyncMock()
        response.text = AsyncMock(return_value=json.dumps([gateway_payload()]))
        response.json = AsyncMock(
            return_value={"access_token": access_token(), "refresh_token": "rotated", "expires_in": 3600}
        )

        def request(session, method, url, **kwargs):
            requests.append((method, url, kwargs))
            context = MagicMock()
            context.__aenter__ = AsyncMock(return_value=response)
            context.__aexit__ = AsyncMock(return_value=False)
            return context

        manager = MagicMock()
        manager.update.return_value = True
        device = CloudDevice(cfg, config_manager=manager)
        with patch.object(aiohttp.ClientSession, "_request", new=AsyncMock(return_value=response)):
            # Token POST is isolated separately; cloud API calls use the real library.
            with patch.object(aiohttp.ClientSession, "request", request):
                assert await device.connect()
                try:
                    assert cfg.token["refresh_token"] == "rotated"
                    manager.update.assert_called_once_with(cfg)
                    unit = device.entity_devices[0]
                    await unit.execute("set", {"stemp": "24"})
                finally:
                    await device.disconnect()
        assert requests[0][0] == "GET"
        method, url, kwargs = requests[-1]
        assert method == "PATCH"
        assert url.endswith("/gateway1/management-points/climateControl/characteristics/temperatureControl")
        assert kwargs["json"] == {"value": 24.0, "path": "/operationModes/cooling/setpoints/roomTemperature"}
        assert kwargs["headers"]["Authorization"].startswith("Bearer ")

    asyncio.run(scenario())


def test_cloud_setup_env_credentials_and_rate_limited_retry():
    async def scenario():
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock())
        with patch.dict(
            "os.environ", {"DAIKIN_ONECTA_CLIENT_ID": "provided-id", "DAIKIN_ONECTA_CLIENT_SECRET": "provided-secret"}
        ):
            await flow.query_device({"connection_method": "onecta"})
        assert flow._cloud_config.client_id == "provided-id"
        assert flow._cloud_config.client_secret == "provided-secret"
        flow._cloud_config.token = config().token
        api = MagicMock()
        api.get_gateway_devices = AsyncMock(
            side_effect=OnectaRateLimitError(RateLimit(retry_after=3600), method="GET", path="/v1/gateway-devices")
        )
        with patch("setup.OnectaClient", return_value=api):
            await flow.query_device({"connection_method": "onecta"})
            await flow.query_device({"connection_method": "onecta"})
        api.get_gateway_devices.assert_awaited_once()
        assert flow._cloud_retry_until > time.time() + 3500

    asyncio.run(scenario())


def test_local_update_retains_credentials_and_ignores_previous_cloud_choice():
    async def scenario():
        saved = DeviceConfig(
            "aa", "Bedroom", "10.0.0.2", username="local-user", password="local-password", key="local-key"
        )
        manager = MagicMock()
        manager.get.return_value = saved
        flow = DeviceSetupFlow(manager, driver=MagicMock())
        flow._selected_config_id = "aa"
        flow._pre_discovery_data = {"connection_method": "onecta"}
        form = flow.get_manual_entry_form()
        fields = {item["id"]: next(iter(item["field"].values()))["value"] for item in form.settings}
        assert fields["username"] == "local-user"
        assert fields["password"] == "local-password"
        assert fields["key"] == "local-key"
        assert fields["address"] == "10.0.0.2"
        with patch("setup.open_client", side_effect=TimeoutError()) as open_local:
            result = await flow.query_device(fields)
        open_local.assert_called_once()
        assert result.error_type == "TIMEOUT"

    asyncio.run(scenario())
