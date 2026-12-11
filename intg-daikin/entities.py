"""Capability-based UC entities, synchronized through the framework coordinator."""

import logging
from typing import Any

import aiohttp
from aiohttp.web_exceptions import HTTPForbidden, HTTPUnauthorized
from pydaikin.exceptions import DaikinException
from ucapi import EntityTypes, StatusCodes, climate, select, sensor, switch
from ucapi import number as uc_number
from ucapi_framework import ClimateEntity, NumberEntity, SelectEntity, SensorEntity, SwitchEntity, create_entity_id

from const import MODE_OPTIONS, MODES, DeviceConfig
from device import Device, number

_LOG = logging.getLogger(__name__)


class CommandMixin:
    """Map command failures consistently for each writable entity."""

    _device: Device

    async def handle_command(
        self, _entity: Any, cmd_id: str, params: dict | None, _websocket: Any = None
    ) -> StatusCodes:
        if not self._device.is_connected:
            return StatusCodes.SERVICE_UNAVAILABLE
        try:
            return await self._dispatch(cmd_id, params or {})
        except ValueError, TypeError, KeyError, IndexError:
            return StatusCodes.BAD_REQUEST
        except NotImplementedError:
            return StatusCodes.NOT_IMPLEMENTED
        except aiohttp.ClientError, OSError, TimeoutError:
            _LOG.warning("[%s] Controller communication failed", self._device.log_id)
            return StatusCodes.SERVICE_UNAVAILABLE
        except HTTPForbidden, HTTPUnauthorized:
            return StatusCodes.SERVICE_UNAVAILABLE
        except DaikinException:
            _LOG.warning("[%s] Controller rejected command", self._device.log_id, exc_info=True)
            return StatusCodes.BAD_REQUEST

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        raise NotImplementedError


class DaikinClimate(CommandMixin, ClimateEntity):
    """Main climate or a zone climate sharing the system operating mode."""

    def __init__(self, config: DeviceConfig, device: Device, zone: int | None = None):
        self._device = device
        self.zone = zone
        suffix = "" if zone is None else f"zone_{zone}"
        features = [climate.Features.ON_OFF, climate.Features.TARGET_TEMPERATURE]
        if zone is None:
            features += [climate.Features.HEAT, climate.Features.COOL, climate.Features.CURRENT_TEMPERATURE]
            if device.client.support_fan_rate:
                features.append(climate.Features.FAN)
        name = config.name if zone is None else f"{config.name} {device.zones[zone][0]} temperature"
        super().__init__(
            create_entity_id(EntityTypes.CLIMATE, config.identifier, suffix),
            name,
            features,
            attributes={climate.Attributes.STATE: climate.States.UNKNOWN},
            options={
                climate.Options.TEMPERATURE_UNIT: "CELSIUS",
                climate.Options.MIN_TEMPERATURE: 7,
                climate.Options.MAX_TEMPERATURE: 35,
                climate.Options.TARGET_TEMPERATURE_STEP: 1
                if zone is not None
                else device.client.target_temperature_step,
                climate.Options.FAN_MODES: device.client.fan_rate if zone is None else [],
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device)

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        dev = self._device
        assert self.options is not None
        state = {
            "off": climate.States.OFF,
            "hot": climate.States.HEAT,
            "cool": climate.States.COOL,
            "auto": climate.States.HEAT_COOL,
            "fan": climate.States.FAN,
        }.get(dev.mode, climate.States.UNKNOWN)
        if self.zone is not None:
            if self.zone >= len(dev.zones) or not dev.supports_zone_temperature:
                self.set_unavailable()
                return
            if dev.zones[self.zone][1] != "1":
                state = climate.States.OFF
            target = dev.zone_temperature(self.zone)
            system_target = number(dev.client.target_temperature)
            if system_target is not None:
                self.options[climate.Options.MIN_TEMPERATURE] = system_target - 2
                self.options[climate.Options.MAX_TEMPERATURE] = system_target + 2
            self.update({climate.Attributes.STATE: state, climate.Attributes.TARGET_TEMPERATURE: target})
        else:
            self.options[climate.Options.TARGET_TEMPERATURE_STEP] = dev.client.target_temperature_step
            attrs: dict[str, Any] = {
                climate.Attributes.STATE: state,
                climate.Attributes.CURRENT_TEMPERATURE: number(dev.client.inside_temperature),
                climate.Attributes.TARGET_TEMPERATURE: number(dev.client.target_temperature),
            }
            if dev.client.support_fan_rate:
                attrs[climate.Attributes.FAN_MODE] = dev.represented("f_rate").title()
            self.update(attrs)

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        dev = self._device
        if cmd_id in (climate.Commands.ON, climate.Commands.OFF):
            on = cmd_id == climate.Commands.ON
            if self.zone is None:
                await dev.execute("power", on)
            else:
                await dev.execute("set_zone", self.zone, "zone_onoff", "1" if on else "0")
        elif cmd_id == climate.Commands.HVAC_MODE:
            mode = MODES[params["hvac_mode"]]
            if self.zone is not None:
                if mode != "off" and mode != dev.mode:
                    raise ValueError("Zone mode follows the main controller")
                await dev.execute("set_zone", self.zone, "zone_onoff", "0" if mode == "off" else "1")
            else:
                await dev.execute("set", {"mode": mode})
        elif cmd_id == climate.Commands.TARGET_TEMPERATURE:
            value = number(params["temperature"])
            if value is None or isinstance(params["temperature"], bool):
                raise ValueError("Invalid temperature")
            if self.zone is not None:
                await dev.execute("zone_temperature", self.zone, value)
            else:
                if not 7 <= value <= 35:
                    raise ValueError("Temperature outside allowed range")
                step = dev.client.target_temperature_step
                await dev.execute("set", {"stemp": str(round(value / step) * step)})
        elif cmd_id == climate.Commands.FAN_MODE and self.zone is None and dev.client.support_fan_rate:
            value = params["fan_mode"]
            if value not in dev.client.fan_rate:
                raise ValueError("Invalid fan mode")
            await dev.execute("set", {"f_rate": value.lower()})
        else:
            return StatusCodes.NOT_IMPLEMENTED
        return StatusCodes.OK


class DaikinSelect(CommandMixin, SelectEntity):
    """Expose controls that are unavailable in the UC climate UI."""

    def __init__(self, config: DeviceConfig, device: Device, kind: str):
        self._device = device
        self.kind = kind
        super().__init__(
            create_entity_id(EntityTypes.SELECT, config.identifier, kind),
            f"{config.name} {kind.replace('_', ' ').title()}",
            attributes={
                select.Attributes.STATE: select.States.UNKNOWN,
                select.Attributes.OPTIONS: self.choices,
                select.Attributes.CURRENT_OPTION: "",
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device)

    @property
    def choices(self) -> list[str]:
        match self.kind:
            case "mode":
                return list(MODE_OPTIONS)
            case "fan_speed":
                return self._device.client.fan_rate
            case "swing":
                return self._device.client.swing_modes
            case "demand_mode":
                return ["Manual", "Auto"]
            case "preset":
                client = self._device.client
                return (
                    ["None"]
                    + (["Away"] if client.support_away_mode else [])
                    + (["Eco", "Boost"] if client.support_advanced_modes else [])
                )
        return []

    @property
    def current(self) -> str:
        match self.kind:
            case "mode":
                return next((label for label, value in MODE_OPTIONS.items() if value == self._device.mode), "")
            case "demand_mode":
                return {"0": "Manual", "2": "Auto"}.get(str(self._device.client.get_demand_control().get("mode")), "")
            case "preset":
                return self._device.preset
            case _:
                return self._device.represented("f_rate" if self.kind == "fan_speed" else "f_dir").title()

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        self.update(
            {
                select.Attributes.STATE: select.States.ON,
                select.Attributes.OPTIONS: self.choices,
                select.Attributes.CURRENT_OPTION: self.current,
            }
        )

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        choices = self.choices
        match cmd_id:
            case select.Commands.SELECT_OPTION:
                choice = params["option"]
            case select.Commands.SELECT_FIRST:
                choice = choices[0]
            case select.Commands.SELECT_LAST:
                choice = choices[-1]
            case select.Commands.SELECT_NEXT | select.Commands.SELECT_PREVIOUS:
                index = choices.index(self.current) if self.current in choices else 0
                offset = 1 if cmd_id == select.Commands.SELECT_NEXT else -1
                index += offset
                choice = (
                    choices[index % len(choices)]
                    if params.get("cycle", False)
                    else choices[max(0, min(index, len(choices) - 1))]
                )
            case _:
                return StatusCodes.NOT_IMPLEMENTED
        if choice not in choices:
            raise ValueError("Unsupported option")
        if self.kind == "demand_mode":
            await self._device.execute("set_demand_control", mode=0 if choice == "Manual" else 2)
        elif self.kind == "preset":
            await self._device.execute("preset", choice)
        else:
            key = {"mode": "mode", "fan_speed": "f_rate", "swing": "f_dir"}[self.kind]
            value = MODE_OPTIONS[choice] if self.kind == "mode" else choice.lower()
            await self._device.execute("set", {key: value})
        return StatusCodes.OK


class DaikinSwitch(CommandMixin, SwitchEntity):
    """Power, streamer and per-zone switches."""

    def __init__(self, config: DeviceConfig, device: Device, kind: str, zone: int | None = None):
        self._device = device
        self.kind, self.zone = kind, zone
        suffix = kind if zone is None else f"zone_{zone}"
        label = kind.title() if zone is None else str(device.zones[zone][0])
        super().__init__(
            create_entity_id(EntityTypes.SWITCH, config.identifier, suffix),
            f"{config.name} {label}",
            [switch.Features.ON_OFF, switch.Features.TOGGLE],
            attributes={switch.Attributes.STATE: switch.States.UNKNOWN},
            device_class=switch.DeviceClasses.SWITCH,
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device)

    @property
    def on(self) -> bool:
        if self.zone is not None:
            return self._device.zones[self.zone][1] == "1"
        if self.kind == "demand_control":
            return str(self._device.client.get_demand_control().get("en_demand")) == "1"
        if self.kind == "streamer":
            return "streamer" in self._device.represented("adv")
        return self._device.mode != "off"

    async def sync_state(self) -> None:
        if not self._device.is_connected or (self.zone is not None and self.zone >= len(self._device.zones)):
            self.set_unavailable()
            return
        self.update({switch.Attributes.STATE: switch.States.ON if self.on else switch.States.OFF})

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        if cmd_id not in (switch.Commands.ON, switch.Commands.OFF, switch.Commands.TOGGLE):
            return StatusCodes.NOT_IMPLEMENTED
        on = not self.on if cmd_id == switch.Commands.TOGGLE else cmd_id == switch.Commands.ON
        if self.zone is not None:
            await self._device.execute("set_zone", self.zone, "zone_onoff", "1" if on else "0")
        elif self.kind == "demand_control":
            await self._device.execute("set_demand_control", en_demand="on" if on else "off")
        elif self.kind == "streamer":
            await self._device.execute("set_streamer", "on" if on else "off")
        else:
            await self._device.execute("power", on)
        return StatusCodes.OK


class DaikinDemandLimit(CommandMixin, NumberEntity):
    """Expose Home Assistant's demand control power limit as a percentage."""

    def __init__(self, config: DeviceConfig, device: Device):
        self._device = device
        super().__init__(
            create_entity_id(EntityTypes.NUMBER, config.identifier, "demand_limit"),
            f"{config.name} Demand power limit",
            [uc_number.Features.VALUE],
            attributes={uc_number.Attributes.STATE: uc_number.States.UNKNOWN, uc_number.Attributes.VALUE: None},
            options={
                uc_number.Options.MIN: 40,
                uc_number.Options.MAX: 100,
                uc_number.Options.STEP: 1,
                uc_number.Options.UNIT: "%",
                uc_number.Options.DECIMALS: 0,
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device)

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        value = number(self._device.client.get_demand_control().get("max_pow"))
        self.update(
            {
                uc_number.Attributes.STATE: uc_number.States.ON if value is not None else uc_number.States.UNKNOWN,
                uc_number.Attributes.VALUE: value,
            }
        )

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        if params.get("duration", 0):
            raise ValueError("Transitions are unsupported")
        if cmd_id == uc_number.Commands.SET_VALUE:
            value = number(params["value"])
            if isinstance(params["value"], bool):
                raise ValueError("Invalid limit")
        elif cmd_id in (uc_number.Commands.INCREMENT, uc_number.Commands.DECREMENT):
            current = number(self._device.client.get_demand_control().get("max_pow"))
            step = number(params.get("step", 1))
            if current is None or step is None or step <= 0:
                raise ValueError("Invalid increment")
            value = max(40, min(100, current + (step if cmd_id == uc_number.Commands.INCREMENT else -step)))
        else:
            return StatusCodes.NOT_IMPLEMENTED
        if value is None or not 40 <= value <= 100 or not value.is_integer():
            raise ValueError("Demand limit must be an integer percentage from 40 to 100")
        await self._device.execute("set_demand_control", max_pow=int(value))
        return StatusCodes.OK


# property, display label, native unit, device class, required capability
SENSORS = (
    ("inside_temperature", "Inside temperature", "°C", sensor.DeviceClasses.TEMPERATURE, None),
    (
        "outside_temperature",
        "Outside temperature",
        "°C",
        sensor.DeviceClasses.TEMPERATURE,
        "support_outside_temperature",
    ),
    ("humidity", "Humidity", "%", sensor.DeviceClasses.HUMIDITY, "support_humidity"),
    ("target_humidity", "Target humidity", "%", sensor.DeviceClasses.HUMIDITY, "support_target_humidity"),
    ("compressor_frequency", "Compressor frequency", "Hz", sensor.DeviceClasses.CUSTOM, "support_compressor_frequency"),
    (
        "current_total_power_consumption",
        "Estimated compressor power",
        "kW",
        sensor.DeviceClasses.POWER,
        "support_energy_consumption",
    ),
    (
        "last_hour_cool_energy_consumption",
        "Last hour cooling consumption",
        "kWh",
        sensor.DeviceClasses.ENERGY,
        "support_energy_consumption",
    ),
    (
        "last_hour_heat_energy_consumption",
        "Last hour heating consumption",
        "kWh",
        sensor.DeviceClasses.ENERGY,
        "support_energy_consumption",
    ),
    ("today_energy_consumption", "Energy today", "kWh", sensor.DeviceClasses.ENERGY, "support_energy_consumption"),
    (
        "today_total_energy_consumption",
        "Compressor energy today",
        "kWh",
        sensor.DeviceClasses.ENERGY,
        "support_energy_consumption",
    ),
)


class DaikinSensor(SensorEntity):
    """Read native telemetry; missing samples remain unknown rather than zero."""

    def __init__(self, config: DeviceConfig, device: Device, definition: tuple):
        self._device = device
        self.key, label, self.native_unit, device_class, _ = definition
        super().__init__(
            create_entity_id(EntityTypes.SENSOR, config.identifier, self.key),
            f"{config.name} {label}",
            [],
            attributes={sensor.Attributes.STATE: sensor.States.UNKNOWN},
            device_class=device_class,
            options={
                sensor.Options.NATIVE_UNIT: self.native_unit,
                sensor.Options.CUSTOM_UNIT: self.native_unit,
                sensor.Options.DECIMALS: 2,
            },
        )
        self.subscribe_to_device(device)

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        value = number(getattr(self._device.client, self.key))
        self.update(
            {
                sensor.Attributes.STATE: sensor.States.UNKNOWN if value is None else sensor.States.ON,
                sensor.Attributes.VALUE: value,
                sensor.Attributes.UNIT: self.native_unit,
            }
        )


def create_entities(config: DeviceConfig, device: Device) -> list:
    """Only advertise features found during the initial controller query."""
    if not device.is_connected:
        return []
    client = device.client
    entities = [
        DaikinClimate(config, device),
        DaikinSelect(config, device, "mode"),
        DaikinSwitch(config, device, "power"),
    ]
    for capability, kind in (("support_fan_rate", "fan_speed"), ("support_swing_mode", "swing")):
        if getattr(client, capability):
            entities.append(DaikinSelect(config, device, kind))
    if client.support_away_mode or client.support_advanced_modes:
        entities.append(DaikinSelect(config, device, "preset"))
    if client.support_advanced_modes:
        entities.append(DaikinSwitch(config, device, "streamer"))
    if client.support_demand_control:
        entities += [
            DaikinSwitch(config, device, "demand_control"),
            DaikinSelect(config, device, "demand_mode"),
            DaikinDemandLimit(config, device),
        ]
    for index, zone in enumerate(device.zones):
        if zone[0] == "-":
            continue
        entities.append(DaikinSwitch(config, device, "zone", index))
        if device.supports_zone_temperature:
            entities.append(DaikinClimate(config, device, index))
    for definition in SENSORS:
        if definition[4] is None or getattr(client, definition[4]):
            entities.append(DaikinSensor(config, device, definition))
    return entities
