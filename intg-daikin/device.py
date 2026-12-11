"""pydaikin lifecycle, serialized commands and polling for framework entities."""

import asyncio
import logging
import math
from asyncio import AbstractEventLoop
from typing import Any

import aiohttp
from pydaikin.daikin_base import Appliance
from pydaikin.daikin_skyfi import DaikinSkyFi
from pydaikin.factory import DaikinFactory
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, ExternalClientDevice

from const import DeviceConfig

_LOG = logging.getLogger(__name__)


def number(value: Any) -> float | None:
    """Discard protocol placeholders and non-finite measurements."""
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except ValueError, TypeError:
        return None


async def open_client(config: DeviceConfig, session: aiohttp.ClientSession) -> Appliance:
    """Detect and initialize the controller with a caller-owned HTTP session."""
    async with asyncio.timeout(60):
        return await DaikinFactory(
            config.address, session=session, password=config.password or None, key=config.key or None
        )


class Device(ExternalClientDevice):
    """Wrap pydaikin; the framework owns recovery and this class owns polling."""

    def __init__(
        self,
        device_config: DeviceConfig,
        loop: AbstractEventLoop | None = None,
        config_manager: BaseConfigManager | None = None,
        driver: BaseIntegrationDriver | None = None,
    ):
        super().__init__(
            device_config,
            loop,
            config_manager=config_manager,
            driver=driver,
            watchdog_interval=5,
            max_reconnect_attempts=0,
        )
        self._session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task | None = None
        self._healthy = False
        self._io_lock = asyncio.Lock()

    @property
    def identifier(self) -> str:
        return self.device_config.identifier

    @property
    def name(self) -> str:
        return self.device_config.name

    @property
    def address(self) -> str:
        return self.device_config.address

    @property
    def log_id(self) -> str:
        return self.name

    @property
    def client(self) -> Appliance:
        """Return the initialized client or reject commands during recovery."""
        if self._client is None:
            raise ConnectionError("Daikin controller is unavailable")
        return self._client

    async def create_client(self) -> Appliance:
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        try:
            return await open_client(self.device_config, self._session)
        except BaseException:
            await self._session.close()
            self._session = None
            raise

    async def connect_client(self) -> None:
        self._healthy = True  # DaikinFactory has already read initial state.
        self._poll_task = asyncio.create_task(self._poll())
        self.push_update()

    def check_client_connected(self) -> bool:
        return self._client is not None and self._healthy and self._session is not None and not self._session.closed

    async def disconnect_client(self) -> None:
        self._healthy = False
        try:
            await self._stop_worker(self._poll_task)
            self._poll_task = None
            async with self._io_lock:
                await self.client.aclose()
        finally:
            await self.cleanup_resources()

    async def cleanup_resources(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _refresh(self) -> None:
        async with asyncio.timeout(45):
            await self.client.update_status()
        self.push_update()

    async def _poll(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.device_config.poll_interval)
                async with self._io_lock:
                    await self._refresh()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.warning("[%s] Poll failed; framework will reconnect", self.log_id, exc_info=True)
            self._healthy = False

    async def execute(self, action: str, *args: Any, **kwargs: Any) -> None:
        """Serialize all read/modify/write operations, then publish confirmed state."""
        async with self._io_lock:
            if not self.is_connected:
                raise ConnectionError("Daikin controller is unavailable")
            try:
                async with asyncio.timeout(45):
                    match action:
                        case "power":
                            settings = (
                                {"mode": "off"}
                                if not args[0]
                                else ({"pow": "1"} if isinstance(self.client, DaikinSkyFi) else {})
                            )
                            await self.client.set(settings)
                        case "preset":
                            await self._set_preset(args[0])
                        case "zone_temperature":
                            await self._set_zone_temperature(args[0], args[1])
                        case _:
                            await getattr(self.client, action)(*args, **kwargs)
                    await self._refresh()
            except aiohttp.ClientError, OSError, TimeoutError:
                self._healthy = False
                raise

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
