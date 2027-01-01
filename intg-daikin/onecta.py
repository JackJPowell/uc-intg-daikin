"""OneCTA cloud account transport and API-independent views of its climate units."""

import asyncio
import hashlib
import logging
import time
from dataclasses import replace
from typing import Any

import aiohttp
from daikin_onecta import OnectaAuthenticationError, OnectaClient, OnectaRateLimitError
from daikin_onecta.models import ClimateControl, GatewayDevice, ManagementPoint
from ucapi_framework import OAuthReauthorizationRequired, OAuthTokenManager

from const import DeviceConfig
from device import Device, number
from model import ControllerState, UnitDevice
from oauth import refresh_token

_LOG = logging.getLogger(__name__)
CLOUD_MODES = {"heating": "hot", "cooling": "cool", "auto": "auto", "dry": "dry", "fanOnly": "fan", "off": "off"}
CLOUD_PRESETS = {"Eco": "econoMode", "Boost": "powerfulMode"}


class CloudDevice(Device):
    """Poll one cloud account once, sharing tokens and quota across all its units."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.gateways: list[GatewayDevice] = []
        self._retry_until = 0.0
        self._read_after = 0.0
        self._authorization_failed = False
        self._tokens: OAuthTokenManager | None = None
        self._poll_changed = asyncio.Event()

    def _persist_token(self, token: dict) -> bool:
        manager = self._config_manager
        if manager is None:
            return False
        selected = next((c for c in manager.snapshot() if c.identifier == self.identifier), None)
        if selected is None or not manager.commit_updates([replace(selected, token=token)]):
            return False
        self._device_config = manager.get(self.identifier)
        return True

    async def cleanup_resources(self) -> None:
        # close() drains shielded refresh/save work before its HTTP session closes.
        # Keep the manager if saving failed: reconnect must flush the rotated
        # credentials before creating another manager or making a provider call.
        try:
            if self._tokens is not None:
                await self._tokens.close()
                await self._tokens.flush()
        finally:
            await super().cleanup_resources()

    async def prepare_for_reconfiguration(self) -> None:
        await super().prepare_for_reconfiguration()
        if self._tokens is not None:
            await self._tokens.flush()

    async def apply_configuration(self, device_config: DeviceConfig) -> None:
        await super().apply_configuration(device_config)
        self._tokens = None
        self._authorization_failed = False

    @property
    def poll_interval(self) -> float:
        if self.device_config.cloud_polling_profile == "adaptive":
            climates = [
                point.climate_control
                for gateway in self.gateways
                for point in gateway.management_points
                if point.climate_control is not None
            ]
            # Unknown power stays on the active cadence until confirmed off.
            if climates and all(
                cc.on_off_mode.value == "off" if cc.on_off_mode else cc.current_operation_mode == "off"
                for cc in climates
            ):
                return 1800
        return self.device_config.cloud_poll_interval

    @property
    def entity_devices(self) -> list[UnitDevice]:
        return [
            CloudUnit(self, gateway.id, point.embedded_id)
            for gateway in self.gateways
            for point in gateway.management_points
            if point.climate_control is not None
        ]

    @property
    def data(self) -> ControllerState:
        return ControllerState()  # Account itself has no climate entity.

    async def open(self, session: aiohttp.ClientSession) -> OnectaClient:
        if self._authorization_failed:
            raise ConnectionError("OneCTA authorization expired. Sign in again in integration setup.")
        if time.time() < self._retry_until:
            raise ConnectionError("OneCTA requests are temporarily rate limited")
        if self._tokens is not None:
            await self._tokens.flush()
        self._tokens = OAuthTokenManager(
            initial_token=self.device_config.token or None,
            refresh=lambda current: refresh_token(self.device_config, session, current),
            persist=self._persist_token,
        )
        client = OnectaClient(session, self._tokens.access_token)
        try:
            self.gateways = await client.get_gateway_devices()
        except OnectaRateLimitError as error:
            self._limit(error)
            raise
        except OnectaAuthenticationError, OAuthReauthorizationRequired:
            self._authorization_failed = True
            raise
        if not any(g.management_points_by_type("climateControl") for g in self.gateways):
            raise ValueError("No OneCTA climate units were found in this account")
        return client

    def _limit(self, error: OnectaRateLimitError) -> None:
        self._retry_until = time.time() + max(60, error.retry_after or 900)
        if error.rate_limit.day_remaining == 0:
            reset = float(error.rate_limit.reset or 86400)
            deadline = reset if reset > time.time() else time.time() + reset
            self._retry_until = max(self._retry_until, deadline)

    async def refresh(self) -> None:
        if time.time() < max(self._retry_until, self._read_after):
            return
        try:
            gateways = await self._client.get_gateway_devices()
        except OnectaRateLimitError as error:
            self._limit(error)
            return
        self.gateways = gateways

    async def _poll(self) -> None:
        loop = asyncio.get_running_loop()
        last_poll = loop.time()
        try:
            while True:
                self._poll_changed.clear()
                delay = max(last_poll + self.poll_interval - loop.time(), self._read_after - time.time(), 0)
                try:
                    await asyncio.wait_for(self._poll_changed.wait(), timeout=delay)
                    continue
                except TimeoutError:
                    pass
                async with self._io_lock:
                    await self._refresh()
                last_poll = loop.time()
        except asyncio.CancelledError:
            raise
        except OnectaAuthenticationError, OAuthReauthorizationRequired:
            self._authorization_failed = True
            _LOG.warning("[%s] OneCTA authorization expired; sign in again in integration setup", self.log_id)
            self._healthy = False
        except Exception:
            _LOG.warning("[%s] OneCTA polling failed; connection recovery will retry", self.log_id)
            self._healthy = False

    async def after_command(self) -> None:
        # OneCTA is eventually consistent. Publish acknowledged changes and avoid
        # a GET after every PATCH, which would rapidly consume the account quota.
        self._read_after = time.time() + 30
        if self.device_config.cloud_polling_profile == "adaptive":
            self._poll_changed.set()
        self.push_update()

    async def send(self, action: str, *args: Any, **kwargs: Any) -> None:
        if time.time() < self._retry_until:
            raise ConnectionError("OneCTA requests are temporarily rate limited")
        if action != "unit":
            raise NotImplementedError(action)
        gateway_id, point_id, command, *command_args = args
        unit = CloudUnit(self, gateway_id, point_id)
        if not unit.is_connected:
            raise ConnectionError("OneCTA unit is offline")
        try:
            await unit.send(command, *command_args, **kwargs)
        except OnectaRateLimitError as error:
            self._limit(error)
            raise
        except OnectaAuthenticationError, OAuthReauthorizationRequired:
            self._authorization_failed = True
            self._healthy = False
            self.push_update()
            raise


class CloudUnit:
    """A climate management point sharing its account's lifecycle and event emitter."""

    def __init__(self, owner: CloudDevice, gateway_id: str, point_id: str):
        self.owner, self.gateway_id, self.point_id = owner, gateway_id, point_id
        self.events = owner.events
        gateway, point = self._models()
        stable_gateway = gateway.mac_address or gateway.id
        # Keep the account ID prefix so framework subscription lookup can route
        # every child entity to the configured account device. Bound the unit
        # portion to leave room for the Remote's namespace in sensor widgets.
        unit_id = hashlib.sha256(f"{stable_gateway}\0{point_id}".encode()).hexdigest()[:16]
        identifier = f"{owner.identifier}.{unit_id}"
        name = point.name.value if point.name else gateway.display_name
        self.device_config = replace(owner.device_config, identifier=identifier, name=name)

    def _models(self) -> tuple[GatewayDevice, ManagementPoint]:
        gateway = next(g for g in self.owner.gateways if g.id == self.gateway_id)
        point = gateway.management_point(self.point_id)
        if point is None:
            raise ConnectionError("OneCTA climate unit is no longer available")
        return gateway, point

    @property
    def subscription_device(self) -> Device:
        return self.owner

    @property
    def is_connected(self) -> bool:
        try:
            return self.owner.is_connected and self._models()[0].available
        except StopIteration, ConnectionError:
            return False

    @property
    def log_id(self) -> str:
        return self.device_config.name

    @property
    def climate(self) -> ClimateControl:
        climate = self._models()[1].climate_control
        if climate is None:
            raise ConnectionError("OneCTA climate unit is unavailable")
        return climate

    def _target(self) -> str | None:
        return next(
            (name for name in ("roomTemperature", "leavingWaterTemperature") if name in self.climate.setpoint_types),
            None,
        )

    @property
    def data(self) -> ControllerState:
        cc = self.climate
        target = self._target()
        setpoint = cc.setpoint(target) if target else None
        fan = cc.fan_operation()
        speed = fan.fan_speed if fan else None
        native_modes = (
            cc.operation_modes if cc.operation_mode and cc.operation_mode.settable else [cc.current_operation_mode]
        )
        modes = [CLOUD_MODES[value] for value in native_modes if value in CLOUD_MODES]
        power_control = bool(cc.on_off_mode and cc.on_off_mode.settable)
        if power_control and "off" not in modes:
            modes.insert(0, "off")
        mode = CLOUD_MODES.get(cc.current_operation_mode or "", "unknown")
        if cc.on_off_mode and cc.on_off_mode.value == "off":
            mode = "off"
        fan_modes = []
        fan_mode = ""
        if speed:
            if speed.current_mode.settable:
                fan_modes = [value.title() for value in speed.current_mode.values or [] if value != "fixed"]
            fixed = (speed.modes or {}).get("fixed")
            if (
                fixed
                and fixed.settable
                and (
                    speed.current_mode.value == "fixed"
                    or (speed.current_mode.settable and "fixed" in (speed.current_mode.values or []))
                )
            ):
                low, high, step = int(fixed.min_value or 1), int(fixed.max_value or 5), int(fixed.step_value or 1)
                fan_modes += [str(value) for value in range(low, high + 1, max(1, step))]
            fan_mode = (
                str(fixed.value) if speed.current_mode.value == "fixed" and fixed else speed.current_mode.value.title()
            )
        axes = fan.fan_direction if fan else None
        vertical, horizontal = (axes.vertical, axes.horizontal) if axes else (None, None)
        swing_modes = []
        if vertical and vertical.current_mode.settable and "swing" in (vertical.current_mode.values or []):
            swing_modes.append("Vertical")
        if horizontal and horizontal.current_mode.settable and "swing" in (horizontal.current_mode.values or []):
            swing_modes.append("Horizontal")
        if len(swing_modes) == 2:
            swing_modes.append("3D")
        if swing_modes and all(
            axis is None or (axis.current_mode.settable and "stop" in (axis.current_mode.values or []))
            for axis in (vertical, horizontal)
        ):
            swing_modes.insert(0, "Off")
        swinging = [
            label
            for axis, label in ((vertical, "Vertical"), (horizontal, "Horizontal"))
            if axis and axis.current_mode.value == "swing"
        ]
        swing_mode = "3D" if len(swinging) == 2 else next(iter(swinging), "Off")
        presets = ["None"]
        preset = "None"
        for label, characteristic in CLOUD_PRESETS.items():
            value = cc.mode_characteristic(characteristic)
            if value and value.settable:
                presets.append(label)
            if value and value.value == "on":
                preset = label
        measurements = {}
        for key, native in (
            ("inside_temperature", target or "roomTemperature"),
            ("outside_temperature", "outdoorTemperature"),
            ("humidity", "roomHumidity"),
        ):
            value = cc.sensory_data(native)
            if value:
                measurements[key] = number(value.value)
        streamer = cc.mode_characteristic("streamerMode")
        current = cc.current_temperature(target) if target else None
        return ControllerState(
            mode=mode,
            modes=modes,
            power_control=power_control or "off" in cc.operation_modes,
            target_control=bool(setpoint and setpoint.settable),
            current_temperature=number(current),
            target_temperature=number(setpoint.value) if setpoint else None,
            temperature_min=float(setpoint.min_value) if setpoint and setpoint.min_value is not None else 7,
            temperature_max=float(setpoint.max_value) if setpoint and setpoint.max_value is not None else 35,
            temperature_step=number(setpoint.step_value) if setpoint else None,
            temperature_unit="FAHRENHEIT" if setpoint and setpoint.unit == "°F" else "CELSIUS",
            fan_modes=fan_modes,
            fan_mode=fan_mode,
            swing_modes=swing_modes,
            swing_mode=swing_mode,
            presets=presets,
            preset=preset,
            measurements=measurements,
            streamer_control=bool(streamer and streamer.settable),
            streamer=bool(streamer and streamer.value == "on"),
        )

    async def execute(self, action: str, *args: Any, **kwargs: Any) -> None:
        await self.owner.execute("unit", self.gateway_id, self.point_id, action, *args, **kwargs)

    async def send(self, action: str, *args: Any, **kwargs: Any) -> None:
        cc = self.climate
        api = self.owner._client.climate_control(self.gateway_id, self.point_id)
        mode = cc.current_operation_mode
        if action == "adjust_temperature":
            value = self.data.adjusted_temperature(args[0])
            await self.send("set", {"stemp": str(value)})
        elif action == "power":
            enabled = args[0]
            if cc.on_off_mode and cc.on_off_mode.settable:
                await api.set_power(enabled)
                cc.on_off_mode.value = "on" if enabled else "off"
            elif cc.operation_mode and cc.operation_mode.settable:
                choices = [value for value in cc.operation_modes if value != "off"]
                target = next(iter(choices), None) if enabled else "off"
                if target is None or target not in cc.operation_modes:
                    raise ValueError("Power control is unavailable")
                await api.set_operation_mode(target)
                cc.operation_mode.value = target
            else:
                raise ValueError("Power control is unavailable")
        elif action == "set":
            settings = args[0]
            if "mode" in settings:
                value = settings["mode"]
                if value not in self.data.modes:
                    raise ValueError("Operating mode is unsupported")
                if value == "off":
                    await self.send("power", False)
                else:
                    native = next(
                        key for key, mapped in CLOUD_MODES.items() if mapped == value and key in cc.operation_modes
                    )
                    if not cc.operation_mode or (cc.operation_mode.value != native and not cc.operation_mode.settable):
                        raise ValueError("Operating mode cannot be changed")
                    if cc.on_off_mode and cc.on_off_mode.value == "off":
                        await self.send("power", True)
                    if cc.operation_mode.value != native:
                        await api.set_operation_mode(native)
                        cc.operation_mode.value = native
            if "stemp" in settings:
                target = self._target()
                sp = cc.setpoint(target) if target else None
                temperature = number(settings["stemp"])
                if not mode or not sp or not sp.settable or temperature is None:
                    raise ValueError("Target temperature cannot be changed in the current mode")
                if not self.data.temperature_min <= temperature <= self.data.temperature_max:
                    raise ValueError("Temperature is outside the unit's range")
                await api.set_temperature(mode, target, temperature)
                sp.value = temperature
            if "f_rate" in settings:
                choice = str(settings["f_rate"]).title()
                if choice not in self.data.fan_modes or not mode:
                    raise ValueError("Fan speed is unsupported")
                fan = cc.fan_operation()
                speed = fan.fan_speed if fan else None
                if not speed:
                    raise ValueError("Fan control is unavailable")
                if choice.isdigit():
                    if speed.current_mode.value != "fixed":
                        if not speed.current_mode.settable:
                            raise ValueError("Fixed fan mode cannot be selected")
                        await api.set_fan_mode(mode, "fixed")
                        speed.current_mode.value = "fixed"
                    await api.set_fixed_fan_speed(mode, int(choice))
                    assert speed.modes is not None
                    speed.modes["fixed"].value = int(choice)
                else:
                    await api.set_fan_mode(mode, choice.lower())
                    speed.current_mode.value = choice.lower()
            if "f_dir" in settings:
                choice = str(settings["f_dir"]).title()
                if choice not in self.data.swing_modes or not mode:
                    raise ValueError("Swing mode is unsupported")
                fan = cc.fan_operation()
                axes = fan.fan_direction if fan else None
                changes = []
                for axis_name in ("vertical", "horizontal"):
                    axis = getattr(axes, axis_name, None)
                    if not axis:
                        continue
                    target = "swing" if choice in (axis_name.title(), "3D") else "stop"
                    if target not in (axis.current_mode.values or []) or not axis.current_mode.settable:
                        raise ValueError("Swing direction is unsupported")
                    changes.append((axis_name, axis, target))
                for axis_name, axis, target in changes:
                    await api.set_fan_direction(mode, axis_name, target)
                    axis.current_mode.value = target
        elif action == "preset":
            choice = args[0]
            if choice not in self.data.presets:
                raise ValueError("Preset is unsupported")
            for label, name in CLOUD_PRESETS.items():
                value = cc.mode_characteristic(name)
                if value and value.settable and (value.value == "on") != (label == choice):
                    await api.set_mode_characteristic(name, label == choice)
                    value.value = "on" if label == choice else "off"
        elif action == "set_streamer":
            value = cc.mode_characteristic("streamerMode")
            if not value or not value.settable:
                raise ValueError("Streamer is unsupported")
            await api.set_mode_characteristic("streamerMode", args[0] == "on")
            value.value = args[0]
        else:
            raise NotImplementedError(action)
