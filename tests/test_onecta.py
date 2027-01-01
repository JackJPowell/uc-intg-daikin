"""OneCTA API models, OAuth, config compatibility, and account-level polling."""

import asyncio
import base64
import json
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from daikin_onecta import OnectaRateLimitError, RateLimit
from daikin_onecta.models import GatewayDevice
from ucapi import StatusCodes, UserDataResponse, button, climate
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, OAuthReauthorizationRequired, OAuthTokenManager

from const import ConnectionMethod, DeviceConfig
from device import Device, create_device
from entities import DaikinClimate, DaikinSelect, DaikinSensor, DaikinTemperatureButton, create_entities
from local import LocalDevice
from oauth import refresh_token
from onecta import CloudDevice, CloudUnit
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


@pytest.mark.parametrize(
    "profile,interval", [("conservative", 900), ("balanced", 600), ("aggressive", 480), ("adaptive", 300)]
)
def test_cloud_polling_profile_controls_runtime_interval(profile, interval):
    async def scenario():
        saved = replace(config(), cloud_polling_profile=profile)
        assert CloudDevice(saved).poll_interval == interval

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "powers,expected",
    [(["off"], 1800), (["on"], 300), (["off", "off"], 1800), (["off", "on"], 300), ([None], 300)],
)
def test_adaptive_polling_uses_all_units_power(powers, expected):
    async def scenario():
        device = CloudDevice(replace(config(), cloud_polling_profile="adaptive"))
        for index, power in enumerate(powers):
            payload = gateway_payload(str(index))
            point = payload["managementPoints"][0]
            if power is None:
                del point["onOffMode"]
                del point["operationMode"]
            else:
                point["onOffMode"]["value"] = power
            device.gateways.append(GatewayDevice.from_dict(payload))
        assert device.poll_interval == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,expected", [("off", 1800), ("heating", 300)])
def test_adaptive_polling_supports_operation_mode_power(mode, expected):
    async def scenario():
        device = CloudDevice(replace(config(), cloud_polling_profile="adaptive"))
        payload = gateway_payload()
        del payload["managementPoints"][0]["onOffMode"]
        payload["managementPoints"][0]["operationMode"]["value"] = mode
        device.gateways = [GatewayDevice.from_dict(payload)]
        assert device.poll_interval == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [True, False])
def test_adaptive_power_commands_reschedule_pending_poll_without_extra_get(enabled):
    async def scenario():
        async with cloud() as (device, api, _):
            await device._stop_worker(device._poll_task)
            device._device_config = replace(device.device_config, cloud_polling_profile="adaptive")
            device.gateways[0].management_points[0].climate_control.on_off_mode.value = "off" if enabled else "on"
            delays = []

            async def wait(awaitable, timeout):
                delays.append(timeout)
                if len(delays) == 1:
                    await device.execute("unit", "gateway1", "climateControl", "power", enabled)
                    return await awaitable
                awaitable.close()
                if len(delays) == 2:
                    raise TimeoutError
                raise asyncio.CancelledError

            with (
                patch("onecta.asyncio.wait_for", side_effect=wait),
                patch.object(device, "_refresh", new_callable=AsyncMock) as refresh,
            ):
                with pytest.raises(asyncio.CancelledError):
                    await device._poll()
            initial, changed = (1800, 300) if enabled else (300, 1800)
            assert initial - 1 < delays[0] <= initial
            assert changed - 1 < delays[1] <= changed
            refresh.assert_awaited_once()
            api.get_gateway_devices.assert_awaited_once()  # only the initial connection GET

    asyncio.run(scenario())


def test_missing_or_unknown_cloud_polling_profile_defaults_to_fifteen_minutes():
    async def scenario():
        saved = asdict(config())
        del saved["cloud_polling_profile"]
        saved["poll_interval"] = 15  # The shared local default must not speed up cloud polling.
        assert CloudDevice(DeviceConfig(**saved)).poll_interval == 900
        assert CloudDevice(replace(config(), cloud_polling_profile="unknown")).poll_interval == 900

    asyncio.run(scenario())


@pytest.mark.parametrize("native_unit,target", [("°C", 22.5), ("°F", 72)])
def test_cloud_set_temperature_sensor(native_unit, target):
    async def scenario():
        payload = gateway_payload()
        setpoint = payload["managementPoints"][0]["temperatureControl"]["value"]["operationModes"]["cooling"][
            "setpoints"
        ]["roomTemperature"]
        setpoint.update(unit=native_unit, value=target)
        if native_unit == "°F":
            setpoint.update(minValue=60, maxValue=86)
        async with cloud([GatewayDevice.from_dict(payload)]) as (device, _, _):
            entity = next(
                e
                for e in create_entities(device.device_config, device)
                if isinstance(e, DaikinSensor) and e.key == "target_temperature"
            )
            await entity.sync_state()
            assert entity.value == target
            assert entity.unit == native_unit
            await device.entity_devices[0].execute("set", {"stemp": str(target + 1)})
            await entity.sync_state()
            assert entity.value == target + 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "unit,step,start,expected",
    [
        ("°C", 0.5, 22.5, 23),
        ("°C", 1, 22, 23),
        ("°C", None, 22, 22.5),
        ("°C", 0, 22, 22.5),
        ("°C", -1, 22, 22.5),
        ("°C", float("nan"), 22, 22.5),
        ("°F", None, 72, 73),
        ("°F", 0.5, 72, 72.5),
    ],
)
def test_cloud_temperature_buttons_follow_mode_step_and_native_unit(unit, step, start, expected):
    async def scenario():
        payload = gateway_payload()
        point = payload["managementPoints"][0]
        setpoints = point["temperatureControl"]["value"]["operationModes"]
        cooling = setpoints["cooling"]["setpoints"]["roomTemperature"]
        cooling.update({"value": start, "unit": unit, "minValue": 10, "maxValue": 90})
        if step is None:
            del cooling["stepValue"]
        else:
            cooling["stepValue"] = step
        async with cloud([GatewayDevice.from_dict(payload)]) as (device, api, commands):
            buttons = [
                e for e in create_entities(device.device_config, device) if isinstance(e, DaikinTemperatureButton)
            ]
            assert len(buttons) == 2
            up, down = buttons
            assert await up.command("push", websocket=None) == StatusCodes.OK
            commands.set_temperature.assert_awaited_with("cooling", "roomTemperature", expected)
            assert await down.command("push", websocket=None) == StatusCodes.OK
            commands.set_temperature.assert_awaited_with("cooling", "roomTemperature", start)
            unit_device = up._device
            unit_device.climate.operation_mode.value = "heating"
            assert await up.command("push", websocket=None) == StatusCodes.OK
            commands.set_temperature.assert_awaited_with("heating", "roomTemperature", 23)
            assert unit_device.climate.setpoint("roomTemperature", "cooling").value == start
            unit_device.climate.operation_mode.value = "fanOnly"
            await up.sync_state()
            assert up.state == button.States.UNAVAILABLE
            before = commands.set_temperature.await_count
            assert await up.command("push", websocket=None) == StatusCodes.BAD_REQUEST
            assert commands.set_temperature.await_count == before
            unit_device.climate.operation_mode.value = "cooling"
            unit_device.climate.setpoint("roomTemperature").settable = False
            await up.sync_state()
            assert up.state == button.States.UNAVAILABLE
            assert await up.command("push", websocket=None) == StatusCodes.BAD_REQUEST
            assert commands.set_temperature.await_count == before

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
        flow._pre_discovery_data.update(response.input_values)
        form = await flow.handle_pre_discovery_response(response)
        assert "client_id" in {field["id"] for field in form.settings}
        discovery.discover.assert_not_awaited()
        assert flow._pre_discovery_data["connection_method"] == "onecta"
        flow._pre_discovery_data["connection_method"] = "local"
        await flow.handle_pre_discovery_response(UserDataResponse(input_values={"connection_method": "local"}))
        assert flow._pre_discovery_data["connection_method"] == "local"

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
        saved = MagicMock(return_value=True)
        tokens = OAuthTokenManager(
            initial_token=cfg.token,
            refresh=lambda current: refresh_token(cfg, session, current),
            persist=saved,
        )
        assert await asyncio.gather(tokens.access_token(), tokens.access_token()) == ["new-access", "new-access"]
        session.post.assert_called_once()
        saved.assert_called_once_with(tokens.token)
        assert tokens.token["refresh_token"] == "rotated"
        data = session.post.call_args.kwargs["data"]
        assert data["client_id"] == "client"
        assert data["client_secret"] == "secret"
        assert data["grant_type"] == "refresh_token"
        # Providers may omit a refresh token on refresh; retain the current one.
        tokens.invalidate(tokens.token["access_token"])
        response.json.return_value = {"access_token": "second-access", "expires_in": 3600}
        await tokens.access_token()
        assert tokens.token["refresh_token"] == "rotated"
        response.status = 400
        tokens.invalidate(tokens.token["access_token"])
        response.json.return_value = {"error": "invalid_grant"}
        with pytest.raises(OAuthReauthorizationRequired):
            await tokens.access_token()
        assert tokens.token["refresh_token"] == "rotated"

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


@pytest.mark.parametrize(
    "version,required",
    [
        ("0.1.0", True),
        ("0.4.0", True),
        ("0.4.1", True),
        ("v0.4.1", True),
        ("0.4.1-beta.1", True),
        ("0.4.2", False),
        ("0.5.0-beta.1", False),
        ("0.5.0", False),
        ("1.0.0", False),
        ("", False),
        ("invalid", False),
    ],
)
def test_entity_id_migration_version_boundary(version, required):
    flow = DeviceSetupFlow(MagicMock(), driver=None)
    assert flow.show_migration_in_ui
    assert asyncio.run(flow.is_migration_required(version)) is required


@pytest.mark.parametrize("mac", ["44:8a:7f:03:f1:00", None])
def test_setup_migrates_all_legacy_cloud_entities(mac):
    async def scenario():
        payload = gateway_payload("gateway1")
        if mac:
            payload["managementPoints"].append(
                {"embeddedId": "gateway", "managementPointType": "gateway", "macAddress": {"value": mac}}
            )
        payload["managementPoints"].append({**payload["managementPoints"][0], "embeddedId": "second.climateControl"})
        async with cloud([GatewayDevice.from_dict(payload), gateway("gateway2")]) as (device, api, _):
            driver = BaseIntegrationDriver(create_device, [create_entities], driver_id="daikin")
            driver._device_instances[device.identifier] = device
            entities = driver.create_entities(device.device_config, device)
            for entity in entities:
                driver.api.available_entities.add(entity)
            local = DeviceConfig("local1", "Local", "192.0.2.1")
            manager = MagicMock()
            manager.all.return_value = [local, device.device_config]
            flow = DeviceSetupFlow(manager, driver=driver)

            data = await flow.get_migration_data("0.4.1", "0.5.0")
            assert data["previous_driver_id"] == data["new_driver_id"] == "daikin"
            assert len(data["entity_mappings"]) == len(entities)
            assert {mapping["new_entity_id"] for mapping in data["entity_mappings"]} == {e.id for e in entities}
            for entity in entities:
                unit = entity._device
                stable_gateway = mac if mac and unit.gateway_id == "gateway1" else unit.gateway_id
                new_prefix = f"{entity.entity_type}.{unit.device_config.identifier}"
                legacy_prefix = f"{entity.entity_type}.{device.identifier}.{stable_gateway}_{unit.point_id}"
                assert {
                    "previous_entity_id": legacy_prefix + entity.id[len(new_prefix) :],
                    "new_entity_id": entity.id,
                } in data["entity_mappings"]
            # Candidate generation reuses runtime metadata and does not poll the cloud again.
            api.get_gateway_devices.assert_awaited_once()
            assert await flow.get_migration_data("0.4.1", "0.5.0") == data
            assert await flow.get_migration_data("0.4.1", "0.5.0-beta.1") == data
            for previous, current in [("0.5.0", "0.5.0"), ("0.4.1", "0.4.1"), ("0.4.1", "invalid")]:
                assert (await flow.get_migration_data(previous, current))["entity_mappings"] == []

            with (
                patch("ucapi_framework.setup.prepare_migration", new_callable=AsyncMock) as prepare,
                patch("ucapi_framework.setup.migrate_entities_on_remote", new_callable=AsyncMock) as migrate,
            ):
                prepare.return_value = (data, [])
                migrate.return_value = True
                result = await flow._handle_migration(
                    UserDataResponse(
                        input_values={
                            "previous_version": "0.4.1",
                            "current_version": "0.5.0",
                            "remote_url": "http://192.0.2.2",
                            "pin": "1234",
                            "automated": True,
                        }
                    )
                )
                prepare.assert_awaited_once_with("http://192.0.2.2", data, "1234", None)
                migrate.assert_awaited_once_with(
                    remote_url="http://192.0.2.2", migration_data=data, pin="1234", api_key=None
                )
                settings = {field["id"]: field["field"] for field in result.settings}
                assert settings["migration_success"]["checkbox"]["value"] is True
                assert json.loads(settings["migration_data"]["textarea"]["value"]) == data

            driver.api.available_entities.clear()
            with pytest.raises(ValueError, match="Wait for OneCTA entities"):
                await flow.get_migration_data("0.4.1", "0.5.0")
            device.gateways = []
            with pytest.raises(ValueError, match="Connect the configured OneCTA accounts"):
                await flow.get_migration_data("0.4.1", "0.5.0")

    asyncio.run(scenario())


def test_entity_id_migration_leaves_local_only_configurations_unchanged():
    manager = MagicMock()
    manager.all.return_value = [DeviceConfig("local1", "Local", "192.0.2.1")]
    flow = DeviceSetupFlow(manager, driver=None)
    assert asyncio.run(flow.get_migration_data("0.4.1", "0.5.0"))["entity_mappings"] == []


@pytest.mark.parametrize("mac", ["44:8a:7f:03:f1:00", None])
def test_cloud_ids_are_short_stable_and_distinguish_accounts_gateways_and_points(mac):
    async def scenario():
        payload = gateway_payload("gateway-" + "x" * 100)
        if mac:
            payload["managementPoints"].append(
                {"embeddedId": "gateway", "managementPointType": "gateway", "macAddress": {"value": mac}}
            )
        payload["managementPoints"].append(
            {**payload["managementPoints"][0], "embeddedId": "second-climate-point-" + "y" * 100}
        )
        async with cloud([GatewayDevice.from_dict(payload)]) as (device, _, commands):
            device._device_config = replace(device.device_config, identifier="onecta_" + "a" * 32)
            driver = BaseIntegrationDriver(create_device, [create_entities], require_connection_before_registry=True)
            entities = driver.create_entities(device.device_config, device)
            ids = {entity.id for entity in entities}
            assert len(ids) == len(entities)
            assert ids == {entity.id for entity in driver.create_entities(device.device_config, device)}
            assert all(driver.device_from_entity_id(entity.id) == device.identifier for entity in entities)
            outside = next(e for e in entities if isinstance(e, DaikinSensor) and e.key == "outside_temperature")
            assert len(outside.id) == 83
            assert len("daikin.main." + outside.id) <= 110
            assert all(len("daikin.main." + entity.id) <= 110 for entity in entities)
            unit = outside._device
            original_id = unit.device_config.identifier
            unit.climate.operation_mode.value = "heating"
            payload["managementPoints"][0]["name"]["value"] = "Renamed room"
            device.gateways = [GatewayDevice.from_dict(payload)]
            assert CloudUnit(device, payload["id"], "climateControl").device_config.identifier == original_id
            await outside._device.execute("power", False)
            commands.set_power.assert_awaited_once_with(False)
            device._client.climate_control.assert_called_with(payload["id"], "climateControl")
            if mac:
                device.gateways[0].id = "replacement-cloud-gateway-id"
                assert (
                    CloudUnit(device, device.gateways[0].id, "climateControl").device_config.identifier == original_id
                )
            other_payload = gateway_payload("another-gateway")
            device.gateways.append(GatewayDevice.from_dict(other_payload))
            assert CloudUnit(device, "another-gateway", "climateControl").device_config.identifier != original_id
            device._device_config = replace(device.device_config, identifier="onecta_" + "b" * 32)
            assert CloudUnit(device, device.gateways[0].id, "climateControl").device_config.identifier != original_id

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


def test_real_onecta_client_request_shape_and_rotated_tokens_reach_config(tmp_path):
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

        manager = BaseConfigManager(str(tmp_path), config_class=DeviceConfig)
        manager.add_or_update(cfg)
        device = CloudDevice(cfg, config_manager=manager)
        with patch.object(aiohttp.ClientSession, "_request", new=AsyncMock(return_value=response)):
            # Token POST is isolated separately; cloud API calls use the real library.
            with patch.object(aiohttp.ClientSession, "request", request):
                assert await device.connect()
                try:
                    assert device.device_config.token["refresh_token"] == "rotated"
                    assert manager.get(cfg.identifier).token["refresh_token"] == "rotated"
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
