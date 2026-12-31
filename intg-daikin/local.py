"""Local Daikin API implementation, including SKYFi and authenticated HTTP."""

import asyncio
from typing import Any

import aiohttp
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_brp069 import DaikinBRP069
from pydaikin.daikin_skyfi import DaikinSkyFi
from pydaikin.factory import DaikinFactory

from const import DeviceConfig
from device import Device, number
from model import ControllerState


async def open_client(config: DeviceConfig, session: aiohttp.ClientSession) -> Appliance:
    """Detect and initialize the controller with a caller-owned HTTP session."""
    async with asyncio.timeout(60):
        return await DaikinFactory(
            config.address,
            session=session,
            password=config.password if not config.username else None,
            key=config.key or None,
        )


class LocalDevice(Device):
    """Translate pydaikin state and commands into the shared device contract."""

    @property
    def client(self) -> Appliance:
        """Return the initialized client or reject commands during recovery."""
        if self._client is None:
            raise ConnectionError("Daikin controller is unavailable")
        return self._client

    async def open(self, session: aiohttp.ClientSession) -> Appliance:
        return await open_client(self.device_config, session)

    async def refresh(self) -> None:
        # BRP069-derived controllers cache unread resources for 15 minutes.
        # Honor our configured interval even when no entities are subscribed.
        if isinstance(self.client, DaikinBRP069):
            await self.client.update_status(force_refresh=True)
        else:
            await self.client.update_status()

    async def close_transport(self) -> None:
        await self.client.aclose()

    async def send(self, action: str, *args: Any, **kwargs: Any) -> None:
        match action:
            case "adjust_temperature":
                value = self.data.adjusted_temperature(args[0])
                await self.client.set({"stemp": str(value)})
            case "power":
                settings = (
                    {"mode": "off"} if not args[0] else ({"pow": "1"} if isinstance(self.client, DaikinSkyFi) else {})
                )
                await self.client.set(settings)
            case "preset":
                await self._set_preset(args[0])
            case "zone_temperature":
                await self._set_zone_temperature(args[0], args[1])
            case _:
                await getattr(self.client, action)(*args, **kwargs)

    def represented(self, key: str) -> str:
        return str(self.client.represent(key)[1])

    @property
    def mode(self) -> str:
        mode = self.represented("mode")
        return "auto" if mode.startswith("auto") else mode

    @property
    def preset(self) -> str:
        if self.client.support_away_mode and self.represented("en_hol") == "on":
            return "Away"
        advanced = self.represented("adv") if self.client.support_advanced_modes else ""
        return "Boost" if "powerful" in advanced else "Eco" if "econo" in advanced else "None"

    async def _set_preset(self, preset: str) -> None:
        # Clear previous presets; streamer is independent of boost/economy.
        if self.client.support_away_mode:
            await self.client.set_holiday("on" if preset == "Away" else "off")
        if self.client.support_advanced_modes:
            for label, mode in (("Boost", "powerful"), ("Eco", "econo")):
                if mode in self.represented("adv") and preset != label:
                    await self.client.set_advanced_mode(mode, "off")
            if preset in ("Boost", "Eco"):
                await self.client.set_advanced_mode("powerful" if preset == "Boost" else "econo", "on")

    @property
    def zones(self) -> list:
        return list(self.client.zones or [])

    @property
    def supports_zone_temperature(self) -> bool:
        zones = self.zones
        return bool(zones) and all(
            key in (self.client.values or {}) and len(self.client.represent(key)[1] or []) >= len(zones)
            for key in ("lztemp_h", "lztemp_c")
        )

    def zone_temperature(self, zone: int) -> float | None:
        key = {"hot": "lztemp_h", "cool": "lztemp_c"}.get(self.mode)
        if key is None or not self.supports_zone_temperature:
            return None
        return number(self.client.represent(key)[1][zone])

    async def _set_zone_temperature(self, zone: int, temperature: Any) -> None:
        target = number(self.client.target_temperature)
        value = number(temperature)
        key = {"hot": "lztemp_h", "cool": "lztemp_c"}.get(self.mode)
        if not self.supports_zone_temperature or key is None or target is None or value is None:
            raise ValueError("Zone temperature requires heat or cool mode and a system target")
        rounded = round(value)
        if not target - 2 <= rounded <= target + 2:
            raise ValueError("Zone temperature must be within 2 °C of the system target")
        await self.client.set_zone(zone, key, str(rounded))

    @property
    def data(self) -> ControllerState:
        client = self.client
        measurements = {"inside_temperature": number(client.inside_temperature)}
        for capability, keys in (
            ("support_outside_temperature", ["outside_temperature"]),
            ("support_humidity", ["humidity"]),
            ("support_target_humidity", ["target_humidity"]),
            ("support_compressor_frequency", ["compressor_frequency"]),
            (
                "support_energy_consumption",
                [
                    "current_total_power_consumption",
                    "last_hour_cool_energy_consumption",
                    "last_hour_heat_energy_consumption",
                    "today_energy_consumption",
                    "today_total_energy_consumption",
                ],
            ),
        ):
            if getattr(client, capability):
                measurements.update({key: number(getattr(client, key)) for key in keys})
        return ControllerState(
            mode=self.mode,
            modes=["off", "hot", "cool", "auto", "fan", "dry"],
            current_temperature=number(client.inside_temperature),
            target_temperature=number(client.target_temperature),
            temperature_step=client.target_temperature_step,
            fan_modes=client.fan_rate if client.support_fan_rate else [],
            fan_mode=self.represented("f_rate").title() if client.support_fan_rate else "",
            swing_modes=client.swing_modes if client.support_swing_mode else [],
            swing_mode=self.represented("f_dir").title() if client.support_swing_mode else "",
            presets=["None"]
            + (["Away"] if client.support_away_mode else [])
            + (["Eco", "Boost"] if client.support_advanced_modes else []),
            preset=self.preset,
            streamer_control=client.support_advanced_modes,
            streamer="streamer" in self.represented("adv") if client.support_advanced_modes else False,
            demand_control=client.support_demand_control,
            demand=client.get_demand_control() if client.support_demand_control else {},
            measurements=measurements,
            zones=self.zones,
            zone_temperature_control=self.supports_zone_temperature,
            zone_temperatures=[self.zone_temperature(index) for index in range(len(self.zones))],
        )
