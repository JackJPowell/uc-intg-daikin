"""Exercise the real framework and pydaikin models with isolated network calls."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.exceptions import DaikinCommandRejected
from ucapi import IntegrationSetupError, StatusCodes, button, climate, sensor, switch
from ucapi_framework import BaseIntegrationDriver

from const import DeviceConfig
from entities import DaikinClimate, DaikinSelect, DaikinSensor, DaikinSwitch, DaikinTemperatureButton, create_entities
from local import LocalDevice as Device
from setup import DeviceSetupFlow

CONFIG = DeviceConfig("aabbccddeeff", "Living room", "10.0.0.2")
VALUES = {
    "mac": "AABBCCDDEEFF",
    "name": "Living%20room",
    "pow": "1",
    "mode": "3",
    "stemp": "22.5",
    "htemp": "23",
    "otemp": "12",
    "f_rate": "A",
    "f_dir": "0",
    "en_hol": "0",
    "adv": "",
    "hhum": "45",
    "shum": "50",
    "cmpfreq": "36",
}


@asynccontextmanager
async def connected(values=None):
    async def factory(config, session):
        client = DaikinBRP069(config.address, session)
        client.values.update(VALUES | (values or {}))
        client.update_status = AsyncMock()
        client.set = AsyncMock()
        client.set_zone = AsyncMock()
        client.set_holiday = AsyncMock()
        client.set_advanced_mode = AsyncMock()
        client.set_streamer = AsyncMock()
        return client

    device = Device(CONFIG)
    with patch("local.open_client", side_effect=factory):
        assert await device.connect()
        try:
            yield device
        finally:
            await device.disconnect()


def test_capability_factory_and_real_framework_registration():
    async def scenario():
        async with connected() as device:
            driver = BaseIntegrationDriver(Device, [create_entities], require_connection_before_registry=True)
            entities = driver.create_entities(CONFIG, device)
            for entity in entities:
                driver.api.configured_entities.add(entity)
            assert len({entity.id for entity in entities}) == len(entities)
            assert len([entity for entity in entities if isinstance(entity, DaikinSelect)]) == 4
            assert len([entity for entity in entities if isinstance(entity, DaikinSensor)]) == 6
            for entity in entities:
                await entity.sync_state()
            main = next(entity for entity in entities if isinstance(entity, DaikinClimate))
            assert main.state == climate.States.COOL
            assert main.current_temperature == 23
            assert main.target_temperature == 22.5
            humidity = next(
                entity for entity in entities if isinstance(entity, DaikinSensor) and entity.key == "target_humidity"
            )
            assert humidity.attributes["value"] == 50  # distinct from current humidity

    asyncio.run(scenario())


def test_minimal_controller_omits_unsupported_entities():
    async def scenario():
        async with connected() as device:
            for key in ("f_rate", "f_dir", "adv", "en_hol", "otemp", "hhum", "shum", "cmpfreq"):
                del device.client.values[key]
            entities = create_entities(CONFIG, device)
            assert len(entities) == 7  # climate, mode, power, inside/set temperatures, temperature buttons

    asyncio.run(scenario())


def test_local_poll_refreshes_cached_telemetry_without_subscribers():
    async def scenario():
        async with connected() as dev:
            client = dev.client
            # Use real pydaikin polling and resource caching, isolating only HTTP.
            del client.update_status
            client.values.update_by_resource("aircon/get_sensor_info", {"htemp": "23", "hhum": "45"})
            client.values.update_by_resource("aircon/get_control_info", {"stemp": "22.5"})
            samples = iter(
                [
                    {"htemp": "24", "hhum": "46"},
                    {"htemp": "25", "hhum": "47"},
                ]
            )

            async def fetch(resource):
                if resource == "aircon/get_sensor_info":
                    return next(samples)
                return {"stemp": "23"}

            with patch.object(client, "_get_resource", side_effect=fetch) as request:
                await dev.refresh()
                await dev.refresh()  # No entity reads between polls to invalidate the cache.
            assert request.await_count == 4
            assert dev.data.measurements["inside_temperature"] == 25
            assert dev.data.measurements["humidity"] == 47
            assert dev.data.target_temperature == 23

    asyncio.run(scenario())


def test_set_temperature_sensor_tracks_setpoint_and_missing_values():
    async def scenario():
        async with connected() as dev:
            entity = next(
                e for e in create_entities(CONFIG, dev) if isinstance(e, DaikinSensor) and e.key == "target_temperature"
            )
            await entity.sync_state()
            assert entity.value == 22.5
            assert entity.unit == "°C"
            dev.client.values["stemp"] = "24"
            await entity.sync_state()
            assert entity.value == 24
            dev.client.values["stemp"] = "M"
            await entity.sync_state()
            assert entity.state == sensor.States.UNKNOWN
            await dev.disconnect()
            await entity.sync_state()
            assert entity.state == sensor.States.UNAVAILABLE

    asyncio.run(scenario())


def test_temperature_buttons_adjust_local_target_and_disable_without_setpoint():
    async def scenario():
        async with connected() as dev:
            buttons = [e for e in create_entities(CONFIG, dev) if isinstance(e, DaikinTemperatureButton)]
            assert len(buttons) == 2
            up, down = buttons

            async def acknowledge(settings):
                await asyncio.sleep(0)
                dev.client.values.update(settings)

            dev.client.set.side_effect = acknowledge
            assert await asyncio.gather(*(up.command("push", websocket=None) for _ in range(3))) == [StatusCodes.OK] * 3
            assert dev.data.target_temperature == 24
            assert await down.command("push", websocket=None) == StatusCodes.OK
            assert dev.data.target_temperature == 23.5
            dev.client.values["stemp"] = "35"
            assert await up.command("push", websocket=None) == StatusCodes.OK
            assert dev.data.target_temperature == 35
            dev.client.values["stemp"] = "7"
            assert await down.command("push", websocket=None) == StatusCodes.OK
            assert dev.data.target_temperature == 7
            for mode, target in (("6", "22"), ("2", "M")):
                dev.client.values.update({"mode": mode, "stemp": target})
                await up.sync_state()
                assert up.state == button.States.UNAVAILABLE
                before = dev.client.set.await_count
                assert await up.command("push", websocket=None) == StatusCodes.BAD_REQUEST
                assert dev.client.set.await_count == before
            dev.client.values.update({"mode": "4", "stemp": "22"})
            await up.sync_state()
            assert up.state == button.States.AVAILABLE
            assert await up.command("push", websocket=None) == StatusCodes.OK
            assert dev.data.target_temperature == 22.5
            assert await up.command("bogus", websocket=None) == StatusCodes.NOT_IMPLEMENTED
            await dev.disconnect()
            await up.sync_state()
            assert up.state == button.States.UNAVAILABLE
            assert await up.command("push", websocket=None) == StatusCodes.SERVICE_UNAVAILABLE

    asyncio.run(scenario())


def test_climate_commands_validate_and_use_protocol_values():
    async def scenario():
        async with connected() as dev:
            entity = DaikinClimate(CONFIG, dev)
            assert await entity.command("hvac_mode", {"hvac_mode": "HEAT"}, websocket=None) == StatusCodes.OK
            dev.client.set.assert_awaited_with({"mode": "hot"})
            assert await entity.command("off", websocket=None) == StatusCodes.OK
            dev.client.set.assert_awaited_with({"mode": "off"})
            assert await entity.command("on", websocket=None) == StatusCodes.OK
            dev.client.set.assert_awaited_with({})
            assert await entity.command("target_temperature", {"temperature": 23.4}, websocket=None) == StatusCodes.OK
            dev.client.set.assert_awaited_with({"stemp": "23.5"})
            before = dev.client.set.await_count
            for params in ({}, {"temperature": "NaN"}, {"temperature": True}, {"temperature": 99}):
                assert await entity.command("target_temperature", params, websocket=None) == StatusCodes.BAD_REQUEST
            assert dev.client.set.await_count == before
            assert await entity.command("bogus", websocket=None) == StatusCodes.NOT_IMPLEMENTED

    asyncio.run(scenario())


def test_selects_dry_fan_swing_and_presets():
    async def scenario():
        async with connected() as dev:
            mode = DaikinSelect(CONFIG, dev, "mode")
            assert await mode.command("select_option", {"option": "Dry"}, websocket=None) == StatusCodes.OK
            dev.client.set.assert_awaited_with({"mode": "dry"})
            for kind, option, setting in (
                ("fan_speed", "Silence", {"f_rate": "silence"}),
                ("swing", "3D", {"f_dir": "3d"}),
            ):
                entity = DaikinSelect(CONFIG, dev, kind)
                assert await entity.command("select_option", {"option": option}, websocket=None) == StatusCodes.OK
                dev.client.set.assert_awaited_with(setting)
                assert (
                    await entity.command("select_option", {"option": "invalid"}, websocket=None)
                    == StatusCodes.BAD_REQUEST
                )
            preset = DaikinSelect(CONFIG, dev, "preset")
            assert await preset.command("select_option", {"option": "Away"}, websocket=None) == StatusCodes.OK
            dev.client.set_holiday.assert_awaited_with("on")
            dev.client.values["adv"] = "2/13"
            assert await preset.command("select_option", {"option": "None"}, websocket=None) == StatusCodes.OK
            dev.client.set_advanced_mode.assert_awaited_with("powerful", "off")
            streamer = DaikinSwitch(CONFIG, dev, "streamer")
            await streamer.sync_state()
            assert streamer.state == switch.States.ON
            assert await streamer.command("toggle", websocket=None) == StatusCodes.OK
            dev.client.set_streamer.assert_awaited_with("off")

    asyncio.run(scenario())


def test_missing_measurements_and_dry_state():
    async def scenario():
        async with connected({"mode": "2", "stemp": "M", "htemp": "--"}) as dev:
            entities = create_entities(CONFIG, dev)
            for entity in entities:
                await entity.sync_state()
            main = next(entity for entity in entities if isinstance(entity, DaikinClimate))
            assert main.state == climate.States.UNKNOWN
            assert main.target_temperature is None
            mode = next(entity for entity in entities if isinstance(entity, DaikinSelect) and entity.kind == "mode")
            assert mode.current_option == "Dry"
            inside = next(
                entity for entity in entities if isinstance(entity, DaikinSensor) and entity.key == "inside_temperature"
            )
            assert inside.state == sensor.States.UNKNOWN
            assert inside.value is None

    asyncio.run(scenario())


def test_entity_updates_publish_changes_and_filter_unchanged_values():
    async def scenario():
        async with connected() as dev:
            entity = DaikinClimate(CONFIG, dev)
            await entity.sync_state()
            registry = entity._api.configured_entities
            with patch.object(registry, "update_attributes", wraps=registry.update_attributes) as publish:
                dev.client.values["htemp"] = "24"
                dev.client.values["stemp"] = "23"
                await entity.sync_state()
                publish.assert_called_once_with(
                    entity.id,
                    {climate.Attributes.CURRENT_TEMPERATURE: 24.0, climate.Attributes.TARGET_TEMPERATURE: 23.0},
                )
                await entity.sync_state()
                publish.assert_called_once()
            assert entity.current_temperature == 24
            assert entity.target_temperature == 23

    asyncio.run(scenario())


def test_sensor_unit_change_publishes_unchanged_value_with_unit():
    async def scenario():
        async with connected() as dev:
            entity = next(
                e for e in create_entities(CONFIG, dev) if isinstance(e, DaikinSensor) and e.key == "inside_temperature"
            )
            await entity.sync_state()
            registry = entity._api.configured_entities
            # Isolate unit metadata changes from numeric changes: the framework
            # must retain the reading in the outgoing sensor event after filtering.
            entity.native_unit = "°F"
            with patch.object(registry, "update_attributes", wraps=registry.update_attributes) as publish:
                await entity.sync_state()
                publish.assert_called_once_with(
                    entity.id, {sensor.Attributes.UNIT: "°F", sensor.Attributes.VALUE: 23.0}
                )
                await entity.sync_state()
                publish.assert_called_once()

    asyncio.run(scenario())


def test_command_errors_and_offline_state():
    async def scenario():
        async with connected() as dev:
            entity = DaikinClimate(CONFIG, dev)
            dev.client.set.side_effect = DaikinCommandRejected("PARAM NG")
            assert await entity.command("on", websocket=None) == StatusCodes.BAD_REQUEST
            dev.client.set.side_effect = aiohttp.ClientConnectionError()
            assert await entity.command("on", websocket=None) == StatusCodes.SERVICE_UNAVAILABLE
            assert not dev.is_connected
            await entity.sync_state()
            assert entity.state == climate.States.UNAVAILABLE
            assert await entity.command("off", websocket=None) == StatusCodes.SERVICE_UNAVAILABLE

    asyncio.run(scenario())


def test_lifecycle_concurrency_cleanup_and_failed_startup():
    async def scenario():
        async with connected() as dev:
            session = dev._session
            client = dev.client
            assert await asyncio.gather(dev.connect(), dev.connect()) == [True, True]
            assert dev.client is client
            await asyncio.gather(dev.disconnect(), dev.disconnect())
            assert session.closed
            assert dev._poll_task is None
            assert dev._watchdog_task is None
        dev = Device(CONFIG)
        sessions = []

        async def fail(config, session):
            sessions.append(session)
            raise TimeoutError()

        with patch("local.open_client", side_effect=fail):
            assert not await dev.connect()
            await dev.disconnect()
        assert all(session.closed for session in sessions)

    asyncio.run(scenario())


def test_poll_failure_and_watchdog_recovery():
    async def scenario():
        async with connected() as dev:
            await dev._stop_worker(dev._poll_task)
            dev._device_config = DeviceConfig(CONFIG.identifier, CONFIG.name, CONFIG.address, poll_interval=0)
            dev._poll_task = asyncio.create_task(dev._poll())
            dev.client.update_status.side_effect = aiohttp.ClientConnectionError()
            await asyncio.wait_for(dev._poll_task, timeout=1)
            assert not dev.is_connected
            old_session = dev._session
            dev._reconnect_delay = 0.001
            await dev._reconnect()
            assert old_session.closed
            assert dev.is_connected

    asyncio.run(scenario())


def test_serialized_commands_and_polling():
    async def scenario():
        async with connected() as dev:
            active = 0

            async def write(settings):
                nonlocal active
                active += 1
                assert active == 1
                await asyncio.sleep(0)
                active -= 1

            dev.client.set.side_effect = write
            await asyncio.gather(*(dev.execute("set", {"stemp": str(20 + i)}) for i in range(6)))
            assert dev.client.set.await_count == 6
            assert dev.client.update_status.await_count == 6

    asyncio.run(scenario())


def test_zone_controls_do_not_change_main_power():
    from pydaikin.daikin_airbase import DaikinAirBase

    async def scenario():
        async with connected() as dev:
            client = DaikinAirBase(CONFIG.address, dev._session)
            client.values.update(
                VALUES
                | {
                    "mode": "2",
                    "zone_name": "Bedroom;Office;-",
                    "zone_onoff": "1;0;0",
                    "lztemp_h": "22;22;22",
                    "lztemp_c": "22;23;22",
                }
            )
            client.update_status = AsyncMock()
            client.set_zone = AsyncMock()
            client.set = AsyncMock()
            dev._client = client
            entities = create_entities(CONFIG, dev)
            zones = [entity for entity in entities if isinstance(entity, DaikinClimate) and entity.zone is not None]
            assert len(zones) == 2
            zone = zones[1]
            assert await zone.command("on", websocket=None) == StatusCodes.OK
            client.set_zone.assert_awaited_with(1, "zone_onoff", "1")
            client.set.assert_not_awaited()
            assert await zone.command("target_temperature", {"temperature": 23}, websocket=None) == StatusCodes.OK
            client.set_zone.assert_awaited_with(1, "lztemp_c", "23")
            assert (
                await zone.command("target_temperature", {"temperature": 30}, websocket=None) == StatusCodes.BAD_REQUEST
            )
            assert await zone.command("hvac_mode", {"hvac_mode": "HEAT"}, websocket=None) == StatusCodes.BAD_REQUEST
            client.values["zone_onoff"] = "1;1;0"
            await zone.sync_state()
            assert zone.state == climate.States.COOL
            zone_switch = next(e for e in entities if isinstance(e, DaikinSwitch) and e.zone == 1)
            await zone_switch.sync_state()
            assert zone_switch.state == switch.States.ON
            client.values["pow"] = "0"
            await zone.sync_state()
            assert zone.state == climate.States.OFF
            assert (
                await zone.command("target_temperature", {"temperature": 23}, websocket=None) == StatusCodes.BAD_REQUEST
            )

    asyncio.run(scenario())


def test_setup_validation_credentials_and_session_cleanup():
    async def scenario():
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock())
        calls = []

        async def factory(config, session):
            calls.append((config, session))
            client = DaikinBRP069(config.address, session)
            client.values.update(VALUES)
            return client

        with patch("setup.open_client", side_effect=factory):
            config = await flow.query_device({"address": CONFIG.address, "key": "secret", "poll_interval": 20})
        assert config.identifier == "aabbccddeeff"
        assert config.name == "Living room"
        assert config.key == "secret"
        assert config.poll_interval == 20
        assert calls[0][1].closed
        with patch("setup.open_client", side_effect=TimeoutError()):
            error = await flow.query_device({"address": CONFIG.address})
        assert error.error_type == IntegrationSetupError.TIMEOUT

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["", "http://192.0.2.1", "host/path"])
def test_invalid_addresses_do_not_connect(value):
    async def scenario():
        with patch("setup.open_client", new_callable=AsyncMock) as factory:
            await DeviceSetupFlow(MagicMock(), driver=MagicMock()).query_device({"address": value})
            factory.assert_not_awaited()

    asyncio.run(scenario())


def test_demand_controls_match_home_assistant_action():
    from entities import DaikinDemandLimit

    async def scenario():
        async with connected({"dmnd": "1"}) as dev:
            dev.client.values.update_by_resource(
                "aircon/get_demand_control",
                {"en_demand": "1", "mode": "0", "max_pow": "70"},
                key_map={"mode": "dmd_mode"},
            )
            dev.client.set_demand_control = AsyncMock()
            entities = create_entities(CONFIG, dev)
            limit = next(entity for entity in entities if isinstance(entity, DaikinDemandLimit))
            await limit.sync_state()
            assert limit.value == 70
            assert dev.mode == "cool"  # demand mode never overwrites HVAC mode
            assert await limit.command("set_value", {"value": 60}, websocket=None) == StatusCodes.OK
            dev.client.set_demand_control.assert_awaited_with(max_pow=60)
            for value in [39, 101, 50.5, "NaN", True]:
                assert await limit.command("set_value", {"value": value}, websocket=None) == StatusCodes.BAD_REQUEST
            assert await limit.command("increment", websocket=None) == StatusCodes.OK
            dev.client.set_demand_control.assert_awaited_with(max_pow=71)
            mode = next(e for e in entities if isinstance(e, DaikinSelect) and e.kind == "demand_mode")
            assert await mode.command("select_option", {"option": "Auto"}, websocket=None) == StatusCodes.OK
            dev.client.set_demand_control.assert_awaited_with(mode=2)
            enabled = next(e for e in entities if isinstance(e, DaikinSwitch) and e.kind == "demand_control")
            assert await enabled.command("off", websocket=None) == StatusCodes.OK
            dev.client.set_demand_control.assert_awaited_with(en_demand="off")

    asyncio.run(scenario())


def test_discovery_filters_unsupported_controllers_and_closes_socket():
    from discover import DeviceDiscovery

    async def scenario():
        found = [
            {"mac": "aa", "name": "Bedroom", "ip": "192.0.2.1", "port": 34567},
            {"mac": "bb", "name": "Cloud only", "ip": "192.0.2.2", "protocol": "DGC", "ver": "2_6_3"},
        ]
        with patch("discover.Discovery") as factory:
            scanner = factory.return_value
            scanner.poll.return_value = found
            discovery = DeviceDiscovery(timeout=1)
            result = await discovery.discover()
            assert len(result) == 1
            assert result[0].address == "192.0.2.1"  # UDP source port is not the HTTP port
            assert result[0].identifier == "aa"
            assert discovery.devices == result
            scanner.sock.close.assert_called_once()
        with patch("discover.Discovery") as factory:
            factory.return_value.poll.side_effect = OSError()
            with pytest.raises(OSError):
                await DeviceDiscovery().discover()
            factory.return_value.sock.close.assert_called_once()

    asyncio.run(scenario())


def test_setup_authorization_error_and_discovery_credentials():
    from aiohttp.web_exceptions import HTTPForbidden
    from ucapi_framework import DiscoveredDevice

    async def scenario():
        flow = DeviceSetupFlow(MagicMock(), driver=MagicMock())
        data = await flow.prepare_input_from_discovery(
            DiscoveredDevice("aa", "Bedroom", CONFIG.address), {"choice": "aa", "key": "secret", "poll_interval": 10}
        )
        assert data["address"] == CONFIG.address
        assert data["key"] == "secret"
        sessions = []

        async def fail(config, session):
            sessions.append(session)
            raise HTTPForbidden()

        with patch("setup.open_client", side_effect=fail):
            result = await flow.query_device(data)
        assert result.error_type == IntegrationSetupError.AUTHORIZATION_ERROR
        assert sessions[0].closed

    asyncio.run(scenario())


def test_skyfi_power_on_explicitly_enables_power():
    from pydaikin.daikin_skyfi import DaikinSkyFi

    async def scenario():
        async with connected() as dev:
            client = DaikinSkyFi(CONFIG.address, dev._session, "password")
            client.values.update(VALUES | {"pow": "0"})
            client.set = AsyncMock()
            client.update_status = AsyncMock()
            dev._client = client
            await dev.execute("power", True)
            client.set.assert_awaited_with({"pow": "1"})

    asyncio.run(scenario())
