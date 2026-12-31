"""Capability-based UC entities, synchronized through the framework coordinator."""

import logging
from typing import Any

import aiohttp
from aiohttp.web_exceptions import HTTPForbidden, HTTPUnauthorized
from daikin_onecta import OnectaAuthenticationError, OnectaConnectionError, OnectaRateLimitError, OnectaRequestError
from pydaikin.exceptions import DaikinException
from ucapi import EntityTypes, StatusCodes, button, climate, select, sensor, switch
from ucapi import number as uc_number
from ucapi_framework import (
    ButtonEntity,
    ClimateEntity,
    NumberEntity,
    SelectEntity,
    SensorEntity,
    SwitchEntity,
    create_entity_id,
)

from const import MODE_OPTIONS, MODES, DeviceConfig
from device import Device, number
from model import UnitDevice

_LOG = logging.getLogger(__name__)


class CommandMixin:
    """Map command failures consistently for each writable entity."""

    _device: UnitDevice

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
        except OnectaAuthenticationError, OnectaConnectionError, OnectaRateLimitError:
            return StatusCodes.SERVICE_UNAVAILABLE
        except DaikinException, OnectaRequestError:
            _LOG.warning("[%s] Controller rejected command", self._device.log_id, exc_info=True)
            return StatusCodes.BAD_REQUEST

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        raise NotImplementedError


class DaikinClimate(CommandMixin, ClimateEntity):
    """Main climate or a zone climate sharing the system operating mode."""

    def __init__(self, config: DeviceConfig, device: UnitDevice, zone: int | None = None):
        self._device = device
        self.zone = zone
        suffix = "" if zone is None else f"zone_{zone}"
        data = device.data
        features = [climate.Features.ON_OFF] if data.power_control else []
        if data.target_control or zone is not None:
            features.append(climate.Features.TARGET_TEMPERATURE)
        if zone is None:
            if "hot" in data.modes:
                features.append(climate.Features.HEAT)
            if "cool" in data.modes:
                features.append(climate.Features.COOL)
            if data.current_temperature is not None:
                features.append(climate.Features.CURRENT_TEMPERATURE)
            if bool(device.data.fan_modes):
                features.append(climate.Features.FAN)
        name = config.name if zone is None else f"{config.name} {device.data.zones[zone][0]} temperature"
        super().__init__(
            create_entity_id(EntityTypes.CLIMATE, config.identifier, suffix),
            name,
            features,
            attributes={climate.Attributes.STATE: climate.States.UNKNOWN},
            options={
                climate.Options.TEMPERATURE_UNIT: data.temperature_unit,
                climate.Options.MIN_TEMPERATURE: data.temperature_min,
                climate.Options.MAX_TEMPERATURE: data.temperature_max,
                climate.Options.TARGET_TEMPERATURE_STEP: 1 if zone is not None else data.target_temperature_step,
                climate.Options.FAN_MODES: device.data.fan_modes if zone is None else [],
            },
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device.subscription_device)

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
        }.get(dev.data.mode, climate.States.UNKNOWN)
        if self.zone is not None:
            if self.zone >= len(dev.data.zones) or not dev.data.zone_temperature_control:
                self.set_unavailable()
                return
            if dev.data.zones[self.zone][1] != "1":
                state = climate.States.OFF
            target = dev.data.zone_temperatures[self.zone]
            system_target = number(dev.data.target_temperature)
            if system_target is not None:
                self.options[climate.Options.MIN_TEMPERATURE] = system_target - 2
                self.options[climate.Options.MAX_TEMPERATURE] = system_target + 2
            self.update({climate.Attributes.STATE: state, climate.Attributes.TARGET_TEMPERATURE: target})
        else:
            self.options[climate.Options.TARGET_TEMPERATURE_STEP] = dev.data.target_temperature_step
            attrs: dict[str, Any] = {
                climate.Attributes.STATE: state,
                climate.Attributes.CURRENT_TEMPERATURE: number(dev.data.current_temperature),
                climate.Attributes.TARGET_TEMPERATURE: number(dev.data.target_temperature),
            }
            if bool(dev.data.fan_modes):
                attrs[climate.Attributes.FAN_MODE] = dev.data.fan_mode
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
            if mode not in dev.data.modes:
                raise ValueError("Operating mode is unsupported")
            if self.zone is not None:
                if mode != "off" and mode != dev.data.mode:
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
                if not dev.data.target_control or not dev.data.temperature_min <= value <= dev.data.temperature_max:
                    raise ValueError("Temperature outside allowed range")
                step = dev.data.target_temperature_step
                await dev.execute("set", {"stemp": str(round(value / step) * step)})
        elif cmd_id == climate.Commands.FAN_MODE and self.zone is None and bool(dev.data.fan_modes):
            value = params["fan_mode"]
            if value not in dev.data.fan_modes:
                raise ValueError("Invalid fan mode")
            await dev.execute("set", {"f_rate": value.lower()})
        else:
            return StatusCodes.NOT_IMPLEMENTED
        return StatusCodes.OK


class DaikinTemperatureButton(CommandMixin, ButtonEntity):
    """Adjust the active mode's setpoint by one native temperature step."""

    def __init__(self, config: DeviceConfig, device: UnitDevice, direction: int):
        self._device = device
        self.direction = direction
        suffix = "temperature_up" if direction > 0 else "temperature_down"
        label = "+" if direction > 0 else "−"
        super().__init__(
            create_entity_id(EntityTypes.BUTTON, config.identifier, suffix),
            f"{config.name} Temperature {label}",
            cmd_handler=self.handle_command,
        )
        self.attributes[button.Attributes.STATE] = self._availability()
        self.subscribe_to_device(device.subscription_device)

    def _availability(self) -> button.States:
        if self._device.is_connected and self._device.data.can_adjust_temperature:
            return button.States.AVAILABLE
        return button.States.UNAVAILABLE

    async def sync_state(self) -> None:
        self.update({button.Attributes.STATE: self._availability()})

    async def _dispatch(self, cmd_id: str, params: dict) -> StatusCodes:
        if cmd_id != button.Commands.PUSH:
            return StatusCodes.NOT_IMPLEMENTED
        await self._device.execute("adjust_temperature", self.direction)
        return StatusCodes.OK


class DaikinSelect(CommandMixin, SelectEntity):
    """Expose controls that are unavailable in the UC climate UI."""

    def __init__(self, config: DeviceConfig, device: UnitDevice, kind: str):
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
        self.subscribe_to_device(device.subscription_device)

    @property
    def choices(self) -> list[str]:
        match self.kind:
            case "mode":
                return [label for label, value in MODE_OPTIONS.items() if value in self._device.data.modes]
            case "fan_speed":
                return self._device.data.fan_modes
            case "swing":
                return self._device.data.swing_modes
            case "demand_mode":
                return ["Manual", "Auto"]
            case "preset":
                return self._device.data.presets
        return []

    @property
    def current(self) -> str:
        match self.kind:
            case "mode":
                return next((label for label, value in MODE_OPTIONS.items() if value == self._device.data.mode), "")
            case "demand_mode":
                return {"0": "Manual", "2": "Auto"}.get(str(self._device.data.demand.get("mode")), "")
            case "preset":
                return self._device.data.preset
            case _:
                return self._device.data.fan_mode if self.kind == "fan_speed" else self._device.data.swing_mode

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
        if not choices:
            return StatusCodes.NOT_IMPLEMENTED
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

    def __init__(self, config: DeviceConfig, device: UnitDevice, kind: str, zone: int | None = None):
        self._device = device
        self.kind, self.zone = kind, zone
        suffix = kind if zone is None else f"zone_{zone}"
        label = kind.title() if zone is None else str(device.data.zones[zone][0])
        super().__init__(
            create_entity_id(EntityTypes.SWITCH, config.identifier, suffix),
            f"{config.name} {label}",
            [switch.Features.ON_OFF, switch.Features.TOGGLE],
            attributes={switch.Attributes.STATE: switch.States.UNKNOWN},
            device_class=switch.DeviceClasses.SWITCH,
            cmd_handler=self.handle_command,
        )
        self.subscribe_to_device(device.subscription_device)

    @property
    def on(self) -> bool:
        if self.zone is not None:
            return self._device.data.zones[self.zone][1] == "1"
        if self.kind == "demand_control":
            return str(self._device.data.demand.get("en_demand")) == "1"
        if self.kind == "streamer":
            return self._device.data.streamer
        return self._device.data.mode != "off"

    async def sync_state(self) -> None:
        if not self._device.is_connected or (self.zone is not None and self.zone >= len(self._device.data.zones)):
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

    def __init__(self, config: DeviceConfig, device: UnitDevice):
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
        self.subscribe_to_device(device.subscription_device)

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        value = number(self._device.data.demand.get("max_pow"))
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
            current = number(self._device.data.demand.get("max_pow"))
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
    ("target_temperature", "Set temperature", "°C", sensor.DeviceClasses.TEMPERATURE, None),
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

    def __init__(self, config: DeviceConfig, device: UnitDevice, definition: tuple):
        self._device = device
        self.key, label, self.native_unit, device_class, _ = definition
        if device_class == sensor.DeviceClasses.TEMPERATURE and device.data.temperature_unit == "FAHRENHEIT":
            self.native_unit = "°F"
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
        self.subscribe_to_device(device.subscription_device)

    async def sync_state(self) -> None:
        if not self._device.is_connected:
            self.set_unavailable()
            return
        data = self._device.data
        value = number(data.target_temperature if self.key == "target_temperature" else data.measurements.get(self.key))
        self.update(
            {
                sensor.Attributes.STATE: sensor.States.UNKNOWN if value is None else sensor.States.ON,
                sensor.Attributes.VALUE: value,
                sensor.Attributes.UNIT: self.native_unit,
            }
        )


def create_unit_entities(config: DeviceConfig, device: UnitDevice) -> list:
    """Build exactly the controls exposed by either API implementation."""
    data = device.data
    entities: list = [DaikinClimate(config, device), DaikinSelect(config, device, "mode")]
    entities += [DaikinTemperatureButton(config, device, direction) for direction in (1, -1)]
    if data.power_control:
        entities.append(DaikinSwitch(config, device, "power"))
    for choices, kind in ((data.fan_modes, "fan_speed"), (data.swing_modes, "swing")):
        if choices:
            entities.append(DaikinSelect(config, device, kind))
    if len(data.presets) > 1:
        entities.append(DaikinSelect(config, device, "preset"))
    if data.streamer_control:
        entities.append(DaikinSwitch(config, device, "streamer"))
    if data.demand_control:
        entities += [
            DaikinSwitch(config, device, "demand_control"),
            DaikinSelect(config, device, "demand_mode"),
            DaikinDemandLimit(config, device),
        ]
    for index, zone in enumerate(data.zones):
        if zone[0] == "-":
            continue
        entities.append(DaikinSwitch(config, device, "zone", index))
        if data.zone_temperature_control:
            entities.append(DaikinClimate(config, device, index))
    for definition in SENSORS:
        if definition[0] in data.measurements or (
            definition[0] == "target_temperature" and (data.target_control or data.target_temperature is not None)
        ):
            entities.append(DaikinSensor(config, device, definition))
    return entities


def create_entities(config: DeviceConfig, device: Device) -> list:
    """A local controller or all climate units of one OneCTA account."""
    if not device.is_connected:
        return []
    return [entity for unit in device.entity_devices for entity in create_unit_entities(unit.device_config, unit)]
